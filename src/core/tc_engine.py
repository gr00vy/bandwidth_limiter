"""Linux Traffic Control (tc) + cgroups v2 Engine for BandwidthLimiter.

Per-application shaping:
  * Upload: nftables socket-cgroupv2 marking on the output hook plus tc HTB
    classes on the physical interface egress.
  * Download: tc ingress connmark restore + mirred redirect to ifb0, then tc
    HTB classes on ifb0 classified by the restored mark.

Global shaping (all traffic through the selected interface):
  * The shared default HTB class (1:1) of both shaping trees carries the
    global rate/ceil, so it caps aggregate traffic including per-application
    child classes. No cgroup or packet marking is involved, which means the
    global limit also applies to already-established connections.

All state mutations are serialized with a lock and roll back on failure, so a
partially applied rule never leaves untracked kernel artifacts.
"""

import hashlib
import logging
import os
import pwd
import re
import shutil
import subprocess
import threading
import time

import psutil

from src.core.targets import match_process

logger = logging.getLogger("bandwidth_limiter.tc_engine")

CGROUP_BASE_DIR = "/sys/fs/cgroup/bandwidth_limiter"
CGROUP_LEVEL = 2
IFB_INTERFACE = "ifb0"
UNLIMITED_RATE = "10Gbit"
# First classid/mark used for per-application rules. Starting above the usual
# low-numbered marks reduces collisions with fwmarks used by other tools.
FIRST_CLASS_MINOR = 1000
REQUIRED_TOOLS = ("tc", "nft", "ip", "modprobe")
# Kernel modules providing the nft expressions used by per-application rules.
# They are not reliably autoloaded; without them rule insertion fails with a
# confusing ENOENT ("Could not process rule: No such file or directory").
NFT_EXPRESSION_MODULES = ("nft_socket", "nft_ct")

# Root qdiscs installed by the kernel by default; replacing them is safe.
KERNEL_DEFAULT_ROOT_QDISCS = {
    "noqueue", "pfifo_fast", "fq_codel", "bfifo", "mq", "mqprio", "plug", "multibuf",
}


class TCEngineError(RuntimeError):
    """Raised when kernel state cannot be configured safely."""


class TCEngine:
    def __init__(self, interface: str = None, runner=None):
        self.interface = interface or self._detect_default_interface()
        self.ifb_interface = IFB_INTERFACE
        self.initialized = False
        self.active_classes = {}  # rule_id -> dict(...)
        self._next_class_minor = FIRST_CLASS_MINOR
        self._state_lock = threading.RLock()
        # Optional injectable command runner (cmd_list -> (rc, stdout, stderr))
        # used by unit tests to exercise the engine without touching the kernel.
        self._runner = runner
        # cgroup_name -> {pid: original cgroup v2 path}, recorded before a PID
        # is moved so cleanup can restore processes instead of dumping them
        # into a guessed user slice or the root cgroup.
        self._original_cgroups = {}
        self._last_tc_stats = {}
        self._last_tc_time = time.time() - 0.001

    # ------------------------------------------------------------------
    # Interface detection and rate helpers
    # ------------------------------------------------------------------

    def _detect_default_interface(self) -> str:
        """Find the active default gateway network interface."""
        try:
            output = subprocess.check_output(["ip", "route", "show", "default"], text=True)
            match = re.search(r"dev\s+(\S+)", output)
            if match:
                iface = match.group(1)
                logger.info("Detected default network interface: %s", iface)
                return iface
        except Exception as e:
            logger.warning("Failed to detect default interface via route: %s", e)

        try:
            for iface in sorted(os.listdir("/sys/class/net")):
                if iface == "lo" or iface.startswith(("ifb", "veth", "docker", "br-", "virbr", "tun", "tap")):
                    continue
                return iface
        except Exception:
            pass
        return "eth0"

    @staticmethod
    def parse_rate_to_bps(rate_str) -> int:
        """Convert a rate string to bits per second.

        Returns 0 for explicit unlimited values. Raises ValueError for
        malformed input instead of silently treating it as unlimited.
        """
        if rate_str is None:
            return 0
        s = str(rate_str).strip().lower()
        if s in ("", "0", "unlimited", "none", "off"):
            return 0

        match = re.match(r"^([\d.]+)\s*([a-z/]*)$", s)
        if not match:
            raise ValueError(f"invalid rate string: {rate_str!r}")
        try:
            val = float(match.group(1))
        except ValueError:
            raise ValueError(f"invalid rate string: {rate_str!r}")
        if val != val or val in (float("inf"), float("-inf")) or val < 0:
            raise ValueError(f"invalid rate value: {rate_str!r}")

        unit = match.group(2)
        if "mbps" in unit or "mbit" in unit:
            return int(val * 1_000_000)
        elif "mb" in unit or "mbyte" in unit:
            return int(val * 8 * 1_000_000)
        elif "kbps" in unit or "kbit" in unit:
            return int(val * 1_000)
        elif "kb" in unit or "kbyte" in unit:
            return int(val * 8 * 1_000)
        elif "gbps" in unit or "gbit" in unit:
            return int(val * 1_000_000_000)
        elif "gb" in unit or "gbyte" in unit:
            return int(val * 8 * 1_000_000_000)
        elif "bps" in unit or "bit" in unit:
            return int(val)
        elif "b/s" in unit or "byte" in unit:
            return int(val * 8)
        elif unit == "":
            # Bare number without a unit: assume Mbps (legacy behaviour).
            return int(val * 1_000_000)
        else:
            raise ValueError(f"unknown rate unit in {rate_str!r}")

    @staticmethod
    def format_bps_to_tc_rate(bps: int) -> str:
        """Format bits per second into a standard tc rate string."""
        if bps <= 0:
            return UNLIMITED_RATE
        if bps >= 1_000_000:
            return f"{bps / 1_000_000:.2f}mbit"
        elif bps >= 1_000:
            return f"{bps / 1_000:.2f}kbit"
        else:
            return f"{bps}bit"

    @staticmethod
    def _priority_number(priority) -> int:
        p = str(priority or "Normal").strip().lower()
        if p == "high":
            return 1
        if p == "low":
            return 6
        return 3

    # ------------------------------------------------------------------
    # Command execution
    # ------------------------------------------------------------------

    @staticmethod
    def _default_runner(cmd: list):
        res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        return res.returncode, res.stdout, res.stderr

    @property
    def runner(self):
        """The active command runner (injectable for testing)."""
        return self._runner

    def _run_cmd(self, cmd: list, check: bool = True, raise_on_error: bool = False):
        """Execute a system command with list arguments (never a shell)."""
        try:
            if self._runner is not None:
                returncode, stdout, stderr = self._runner(cmd)
            else:
                returncode, stdout, stderr = self._default_runner(cmd)
            if returncode != 0:
                if check:
                    logger.error("Command failed (%d): %s\nStderr: %s",
                                 returncode, " ".join(cmd), stderr.strip())
                if raise_on_error:
                    raise RuntimeError(
                        f"Command failed ({returncode}): {' '.join(cmd)} - {stderr.strip()}"
                    )
            return returncode, stdout, stderr
        except Exception as e:
            if check:
                logger.error("Exception executing %s: %s", " ".join(cmd), e)
            if raise_on_error:
                raise
            return -1, "", str(e)

    # ------------------------------------------------------------------
    # Preflight and initialization
    # ------------------------------------------------------------------

    def _qdisc_kind(self, show_output: str):
        for line in show_output.splitlines():
            m = re.match(r"\s*qdisc\s+(\S+)", line)
            if m:
                return m.group(1)
        return None

    def _has_our_htb_signature(self, dev: str) -> bool:
        """True if dev carries the HTB tree this engine creates."""
        rc, out, _ = self._run_cmd(["tc", "class", "show", "dev", dev], check=False)
        if rc != 0:
            return False
        for line in out.splitlines():
            stripped = line.strip()
            if stripped.startswith("class htb 1:1 "):
                return "rate 10Gbit" in stripped
        return False

    def _looks_like_our_config(self) -> bool:
        """True if artifacts uniquely created by this engine exist."""
        if os.path.isdir(CGROUP_BASE_DIR):
            return True
        rc, out, _ = self._run_cmd(["nft", "list", "tables"], check=False)
        if rc == 0 and "bandwidth_limiter" in out:
            return True
        return False

    def _check_root_qdisc(self, dev: str):
        rc, out, _ = self._run_cmd(["tc", "qdisc", "show", "dev", dev, "root"], check=False)
        if rc != 0 or not out.strip():
            return
        kind = self._qdisc_kind(out)
        if kind is None or kind in KERNEL_DEFAULT_ROOT_QDISCS:
            return
        if kind == "htb" and (self._has_our_htb_signature(dev) or self._looks_like_our_config()):
            logger.warning("Existing HTB root qdisc on %s matches Bandwidth Limiter config; it will be replaced", dev)
            return
        raise TCEngineError(
            f"A foreign root qdisc ({kind}) exists on {dev}; refusing to replace it. "
            f"Inspect with: tc qdisc show dev {dev} root"
        )

    def _preflight(self):
        missing = [t for t in REQUIRED_TOOLS if shutil.which(t) is None]
        if missing:
            raise TCEngineError(
                "Missing required tools: " + ", ".join(missing)
                + ". Install with: sudo apt install -y iproute2 nftables"
            )
        if not os.path.isdir(f"/sys/class/net/{self.interface}"):
            raise TCEngineError(f"Network interface '{self.interface}' does not exist")
        try:
            with open(f"/sys/class/net/{self.interface}/operstate") as f:
                if f.read().strip() == "down":
                    logger.warning("Interface %s is currently down", self.interface)
        except Exception:
            pass

        self._check_root_qdisc(self.interface)
        self._check_root_qdisc(self.ifb_interface)

        rc, out, _ = self._run_cmd(["tc", "qdisc", "show", "dev", self.interface, "ingress"], check=False)
        if rc == 0 and out.strip():
            rc2, fout, _ = self._run_cmd(["tc", "filter", "show", "dev", self.interface, "ingress"], check=False)
            if rc2 == 0 and "connmark" in fout and self.ifb_interface in fout:
                logger.info("Existing Bandwidth Limiter ingress config on %s will be replaced", self.interface)
            else:
                raise TCEngineError(
                    f"An ingress qdisc without Bandwidth Limiter filters exists on {self.interface}; "
                    "refusing to modify it. Inspect with: tc qdisc show dev "
                    f"{self.interface} ingress"
                )

    def _ensure_ifb(self):
        self._run_cmd(["modprobe", "ifb", "numifbs=1"], check=False, raise_on_error=False)
        for _ in range(10):
            ret, _, _ = self._run_cmd(["ip", "link", "set", "dev", self.ifb_interface, "up"], check=False)
            if ret == 0:
                return
            time.sleep(0.5)
        raise TCEngineError(
            f"Virtual interface '{self.ifb_interface}' could not be brought up. "
            "Ensure the 'ifb' kernel module is available."
        )

    def _clear_our_qdiscs(self):
        for cmd in (
            ["tc", "qdisc", "del", "dev", self.interface, "root"],
            ["tc", "qdisc", "del", "dev", self.interface, "ingress"],
            ["tc", "qdisc", "del", "dev", self.ifb_interface, "root"],
            ["tc", "qdisc", "del", "dev", self.ifb_interface, "ingress"],
        ):
            self._run_cmd(cmd, check=False, raise_on_error=False)

    def initialize(self):
        """One-time system setup. Raises TCEngineError on any failure."""
        with self._state_lock:
            if self.initialized:
                return
            logger.info("Initializing TCEngine on interface '%s' and IFB '%s'",
                        self.interface, self.ifb_interface)
            self._preflight()
            self._ensure_ifb()
            self._clear_our_qdiscs()
            self._setup_root_htb_tree(self.interface)
            self._setup_root_htb_tree(self.ifb_interface)
            self._setup_ingress_redirect()
            self._setup_nftables()
            self._sweep_stale_cgroups()
            self._ensure_nft_modules()
            self._verify_nft_expressions()
            self.initialized = True
            logger.info("TCEngine initialized successfully on interface %s", self.interface)

    def _setup_root_htb_tree(self, dev: str):
        self._run_cmd(["tc", "qdisc", "add", "dev", dev, "root", "handle", "1:", "htb", "default", "1"],
                      check=True, raise_on_error=True)
        self._run_cmd(["tc", "class", "add", "dev", dev, "parent", "1:", "classid", "1:1",
                       "htb", "rate", UNLIMITED_RATE, "ceil", UNLIMITED_RATE],
                      check=True, raise_on_error=True)

    def _setup_ingress_redirect(self):
        # Redirect ingress traffic from the physical interface to IFB.
        # 'action connmark' restores the conntrack mark (saved during egress)
        # to skb->mark BEFORE 'action mirred' redirects the packet to ifb0, so
        # tc filter fw on ifb0 can classify downloads by the restored mark.
        # NOTE: Do NOT add 'action ct' here, as forcing netfilter on the raw
        # wireless ingress queue crashes some drivers due to GRO conflicts.
        self._run_cmd(["tc", "qdisc", "add", "dev", self.interface, "handle", "ffff:", "ingress"],
                      check=True, raise_on_error=True)
        self._run_cmd(["tc", "filter", "add", "dev", self.interface, "parent", "ffff:",
                       "protocol", "all", "prio", "1", "u32", "match", "u32", "0", "0",
                       "action", "connmark", "action", "mirred", "egress", "redirect",
                       "dev", self.ifb_interface],
                      check=True, raise_on_error=True)

    def _setup_nftables(self):
        """Create the nftables table with the output chain for upload marking."""
        self._run_cmd(["nft", "delete", "table", "inet", "bandwidth_limiter"], check=False, raise_on_error=False)
        self._run_cmd(["nft", "add", "table", "inet", "bandwidth_limiter"], check=True, raise_on_error=True)
        self._run_cmd(["nft", "add", "chain", "inet", "bandwidth_limiter", "upload",
                       "{ type filter hook output priority 0; policy accept; }"],
                      check=True, raise_on_error=True)

    def _rebuild_nftables_rules(self, exclude_rule_id: str = None):
        """Recreate the nftables table and re-add marking rules for all active
        per-application rules except exclude_rule_id.

        Used for rollback and rule removal: nft has no delete-by-comment, and
        `add rule ... handle N` is a location specifier for an existing rule,
        so per-rule handles cannot be assigned at creation time. Rebuilding
        the small table is simple and avoids handle bookkeeping entirely.
        """
        self._run_cmd(["nft", "delete", "table", "inet", "bandwidth_limiter"],
                      check=False, raise_on_error=False)
        self._run_cmd(["nft", "add", "table", "inet", "bandwidth_limiter"],
                      check=True, raise_on_error=True)
        self._run_cmd(["nft", "add", "chain", "inet", "bandwidth_limiter", "upload",
                       "{ type filter hook output priority 0; policy accept; }"],
                      check=True, raise_on_error=True)
        for rid, data in self.active_classes.items():
            if rid == exclude_rule_id or data.get("is_global"):
                continue
            cgroup_name = data.get("cgroup_name")
            mark_hex = data.get("mark_hex")
            if not cgroup_name or not mark_hex:
                continue
            self._run_cmd(["nft", "add", "rule", "inet", "bandwidth_limiter", "upload",
                           "socket", "cgroupv2", "level", str(CGROUP_LEVEL),
                           f"bandwidth_limiter/{cgroup_name}",
                           "meta", "mark", "set", mark_hex,
                           "ct", "mark", "set", "meta", "mark"],
                          check=True, raise_on_error=True)

    def _sweep_stale_cgroups(self):
        os.makedirs(CGROUP_BASE_DIR, exist_ok=True)
        for entry in os.listdir(CGROUP_BASE_DIR):
            c_path = os.path.join(CGROUP_BASE_DIR, entry)
            if os.path.isdir(c_path):
                if not self._cleanup_cgroup(c_path, entry):
                    logger.warning("Stale cgroup %s could not be removed", c_path)

    def _ensure_nft_modules(self):
        """Load the kernel modules providing the nft expressions we use."""
        for mod in NFT_EXPRESSION_MODULES:
            rc, _, err = self._run_cmd(["modprobe", mod], check=False)
            if rc != 0:
                logger.warning("Could not load nft module %s: %s", mod, err.strip())

    def _verify_nft_expressions(self):
        """Verify rule insertion with the exact expressions we use actually works.

        The socket/cgroupv2 and ct expressions live in separate kernel modules
        which are not always autoloaded. A probe rule in a scratch table gives
        a fast, actionable failure at daemon startup instead of per-rule ENOENT
        errors later.
        """
        probe_name = "_nft_probe"
        probe_cg = os.path.join(CGROUP_BASE_DIR, probe_name)
        try:
            os.makedirs(probe_cg, exist_ok=True)
        except OSError as e:
            raise TCEngineError(f"Cannot create probe cgroup {probe_cg}: {e}") from e
        try:
            self._run_cmd(["nft", "add", "table", "inet", "bw_limiter_probe"],
                          check=True, raise_on_error=True)
            self._run_cmd(["nft", "add", "chain", "inet", "bw_limiter_probe", "p",
                           "{ type filter hook output priority 0; policy accept; }"],
                          check=True, raise_on_error=True)
            self._run_cmd(["nft", "add", "rule", "inet", "bw_limiter_probe", "p",
                           "socket", "cgroupv2", "level", "2",
                           f"bandwidth_limiter/{probe_name}",
                           "meta", "mark", "set", "0xdead",
                           "ct", "mark", "set", "meta", "mark"],
                          check=True, raise_on_error=True)
        except Exception as e:
            raise TCEngineError(
                "nftables expressions required for per-application rules are "
                "unavailable (socket/cgroupv2 or ct). The daemon attempted to "
                "load modules " + ", ".join(NFT_EXPRESSION_MODULES) + ". Details: "
                f"{e}. Try manually: sudo modprobe {' '.join(NFT_EXPRESSION_MODULES)}"
            ) from e
        finally:
            self._run_cmd(["nft", "delete", "table", "inet", "bw_limiter_probe"],
                          check=False, raise_on_error=False)
            self._safe_cleanup_cgroup(probe_cg, probe_name)

    # ------------------------------------------------------------------
    # Global limits (interface-level HTB default class)
    # ------------------------------------------------------------------

    def _apply_global_class_limits(self, dl_bps: int, ul_bps: int, prio_num: int):
        dl_ceil = self.format_bps_to_tc_rate(dl_bps)
        ul_ceil = self.format_bps_to_tc_rate(ul_bps)
        # rate == ceil on the default class gives a hard aggregate cap.
        self._run_cmd(["tc", "class", "change", "dev", self.interface, "parent", "1:",
                       "classid", "1:1", "htb", "rate", ul_ceil, "ceil", ul_ceil,
                       "prio", str(prio_num)], check=True, raise_on_error=True)
        self._run_cmd(["tc", "class", "change", "dev", self.ifb_interface, "parent", "1:",
                       "classid", "1:1", "htb", "rate", dl_ceil, "ceil", dl_ceil,
                       "prio", str(prio_num)], check=True, raise_on_error=True)

    def _parse_rates(self, dl_rate_str, ul_rate_str, dl_enabled, ul_enabled):
        """Parse rate strings, converting malformed input to TCEngineError."""
        try:
            dl_bps = self.parse_rate_to_bps(dl_rate_str) if dl_enabled else 0
            ul_bps = self.parse_rate_to_bps(ul_rate_str) if ul_enabled else 0
        except ValueError as e:
            raise TCEngineError(str(e)) from e
        return dl_bps, ul_bps

    def _set_global_rule(self, rule_id, dl_rate_str, ul_rate_str, dl_enabled, ul_enabled, priority):
        dl_bps, ul_bps = self._parse_rates(dl_rate_str, ul_rate_str, dl_enabled, ul_enabled)
        prio_num = self._priority_number(priority)

        existing = self.active_classes.get(rule_id)
        old = None
        if existing and existing.get("is_global"):
            old = (existing.get("dl_bps", 0), existing.get("ul_bps", 0), existing.get("priority", "Normal"))

        try:
            self._apply_global_class_limits(dl_bps, ul_bps, prio_num)
        except Exception as e:
            if old:
                try:
                    self._apply_global_class_limits(old[0], old[1], self._priority_number(old[2]))
                except Exception as revert_err:
                    logger.error("Failed to revert global limits: %s", revert_err)
            raise TCEngineError(f"Failed to apply global limits: {e}") from e

        self.active_classes[rule_id] = {
            "is_global": True,
            "target_type": "global",
            "target_value": "",
            "dl_rate_str": dl_rate_str,
            "ul_rate_str": ul_rate_str,
            "dl_enabled": dl_enabled,
            "ul_enabled": ul_enabled,
            "dl_bps": dl_bps,
            "ul_bps": ul_bps,
            "priority": priority,
        }
        logger.info("Global limits applied: DL=%s UL=%s",
                    self.format_bps_to_tc_rate(dl_bps), self.format_bps_to_tc_rate(ul_bps))

    # ------------------------------------------------------------------
    # Per-application rules
    # ------------------------------------------------------------------

    def _get_next_class_minor(self) -> int:
        class_id = self._next_class_minor
        self._next_class_minor += 1
        return class_id

    @staticmethod
    def _cgroup_name(target_type: str, target_value: str) -> str:
        t_type = str(target_type or "").lower()
        t_val = str(target_value or "").strip()
        sanitized = re.sub(r"[^a-zA-Z0-9_\-]", "_", t_val) or "all"
        digest = hashlib.sha1(f"{t_type}:{t_val}".encode("utf-8")).hexdigest()[:8]
        return f"{t_type}_{sanitized}_{digest}"

    def set_rule(self, rule_id: str, target_type: str, target_value: str,
                 dl_rate_str: str, ul_rate_str: str,
                 dl_enabled: bool = True, ul_enabled: bool = True,
                 priority: str = "Normal"):
        """Apply (or live-update) a rule. Raises TCEngineError on failure."""
        with self._state_lock:
            if not self.initialized:
                self.initialize()

            t_type = str(target_type or "process").strip().lower()
            t_val = str(target_value or "").strip()

            if t_type != "global" and not t_val:
                raise TCEngineError("target_value is required for process/user rules")

            # Validate rates before mutating any kernel state.
            dl_bps, ul_bps = self._parse_rates(dl_rate_str, ul_rate_str, dl_enabled, ul_enabled)
            prio_num = self._priority_number(priority)

            existing = self.active_classes.get(rule_id)
            if existing:
                # Switching a rule between global and per-application (or
                # changing its target) requires a full recreate so no kernel
                # resources from the old form are orphaned.
                if bool(existing.get("is_global")) != (t_type == "global"):
                    self.remove_rule(rule_id)
                    existing = None
                elif not existing.get("is_global"):
                    target_changed = (
                        existing.get("target_type") != t_type
                        or str(existing.get("target_value", "")).strip().lower() != t_val.lower()
                    )
                    if target_changed:
                        self.remove_rule(rule_id)
                        existing = None

            if t_type == "global":
                self._set_global_rule(rule_id, dl_rate_str, ul_rate_str,
                                      dl_enabled, ul_enabled, priority)
                return

            if existing and not existing.get("is_global"):
                self._update_existing_rule(rule_id, existing, dl_bps, ul_bps,
                                           dl_enabled, ul_enabled, prio_num,
                                           dl_rate_str, ul_rate_str, priority)
                return

            self._create_rule(rule_id, t_type, t_val, dl_bps, ul_bps,
                              dl_enabled, ul_enabled, prio_num, dl_rate_str,
                              ul_rate_str, priority)

    def _create_rule(self, rule_id, t_type, t_val, dl_bps, ul_bps,
                     dl_enabled, ul_enabled, prio_num, dl_rate_str, ul_rate_str,
                     priority="Normal"):
        class_minor = self._get_next_class_minor()
        class_id = f"1:{class_minor}"
        mark_hex = hex(class_minor)
        cgroup_name = self._cgroup_name(t_type, t_val)
        cgroup_dir = os.path.join(CGROUP_BASE_DIR, cgroup_name)
        rollback = []

        min_ul = "1kbit" if ul_bps > 0 else "1mbit"
        min_dl = "1kbit" if dl_bps > 0 else "1mbit"
        ul_tc = self.format_bps_to_tc_rate(ul_bps)
        dl_tc = self.format_bps_to_tc_rate(dl_bps)

        try:
            # Upload HTB class + SFQ on the physical interface
            self._run_cmd(["tc", "class", "add", "dev", self.interface, "parent", "1:1",
                           "classid", class_id, "htb", "rate", min_ul, "ceil", ul_tc,
                           "prio", str(prio_num)], check=True, raise_on_error=True)
            rollback.append(lambda: self._run_cmd(
                ["tc", "class", "del", "dev", self.interface, "classid", class_id], check=False))
            self._run_cmd(["tc", "qdisc", "add", "dev", self.interface, "parent", class_id,
                           "handle", f"{class_minor}:", "sfq", "perturb", "10"],
                          check=True, raise_on_error=True)
            rollback.append(lambda: self._run_cmd(
                ["tc", "qdisc", "del", "dev", self.interface, "handle", f"{class_minor}:"], check=False))

            # Download HTB class + SFQ on IFB
            self._run_cmd(["tc", "class", "add", "dev", self.ifb_interface, "parent", "1:1",
                           "classid", class_id, "htb", "rate", min_dl, "ceil", dl_tc,
                           "prio", str(prio_num)], check=True, raise_on_error=True)
            rollback.append(lambda: self._run_cmd(
                ["tc", "class", "del", "dev", self.ifb_interface, "classid", class_id], check=False))
            self._run_cmd(["tc", "qdisc", "add", "dev", self.ifb_interface, "parent", class_id,
                           "handle", f"{class_minor}:", "sfq", "perturb", "10"],
                          check=True, raise_on_error=True)
            rollback.append(lambda: self._run_cmd(
                ["tc", "qdisc", "del", "dev", self.ifb_interface, "handle", f"{class_minor}:"], check=False))

            # cgroup v2 directory and PID assignment
            os.makedirs(cgroup_dir, exist_ok=True)
            rollback.append(lambda: self._safe_cleanup_cgroup(cgroup_dir, cgroup_name))
            self._assign_target_pids_to_cgroup(t_type, t_val, cgroup_dir, cgroup_name)

            # nftables: mark packets from the cgroup and save the mark to conntrack.
            # NOTE: `add rule ... handle N` does NOT assign a handle to the new
            # rule — handle/index is a *location specifier* referencing an
            # EXISTING rule, so using it on an empty chain makes the kernel
            # reject the command with ENOENT. Plain add (append) instead;
            # rules are removed later via a full table rebuild.
            self._run_cmd(["nft", "add", "rule", "inet", "bandwidth_limiter", "upload",
                           "socket", "cgroupv2", "level", str(CGROUP_LEVEL),
                           f"bandwidth_limiter/{cgroup_name}",
                           "meta", "mark", "set", mark_hex, "ct", "mark", "set", "meta", "mark"],
                          check=True, raise_on_error=True)
            rollback.append(lambda: self._rebuild_nftables_rules())

            # tc fw filters: egress mark -> upload class, ifb mark -> download class
            self._run_cmd(["tc", "filter", "add", "dev", self.interface, "protocol", "all",
                           "parent", "1:0", "prio", "1", "handle", mark_hex, "fw",
                           "classid", class_id], check=True, raise_on_error=True)
            rollback.append(lambda: self._run_cmd(
                ["tc", "filter", "del", "dev", self.interface, "protocol", "all",
                 "parent", "1:0", "prio", "1", "handle", mark_hex, "fw"], check=False))
            self._run_cmd(["tc", "filter", "add", "dev", self.ifb_interface, "protocol", "all",
                           "parent", "1:0", "prio", "1", "handle", mark_hex, "fw",
                           "classid", class_id], check=True, raise_on_error=True)
            rollback.append(lambda: self._run_cmd(
                ["tc", "filter", "del", "dev", self.ifb_interface, "protocol", "all",
                 "parent", "1:0", "prio", "1", "handle", mark_hex, "fw"], check=False))

            self.active_classes[rule_id] = {
                "class_minor": class_minor,
                "class_id": class_id,
                "target_type": t_type,
                "target_value": t_val,
                "dl_rate_str": dl_rate_str,
                "ul_rate_str": ul_rate_str,
                "dl_enabled": dl_enabled,
                "ul_enabled": ul_enabled,
                "dl_bps": dl_bps,
                "ul_bps": ul_bps,
                "priority": priority,
                "mark_hex": mark_hex,
                "cgroup_name": cgroup_name,
            }
            logger.info("Rule '%s' applied: cgroup %s, class %s, UL=%s, DL=%s",
                        rule_id, cgroup_name, class_id, ul_tc, dl_tc)
        except Exception as e:
            self._run_rollback(rollback)
            raise TCEngineError(f"Failed to apply rule '{rule_id}': {e}") from e

    def _update_existing_rule(self, rule_id, data, dl_bps, ul_bps, dl_enabled,
                              ul_enabled, prio_num, dl_rate_str, ul_rate_str,
                              priority="Normal"):
        old_ul = data.get("ul_bps", 0)
        old_prio = data.get("priority", "Normal")
        class_id = data["class_id"]
        min_ul = "1kbit" if ul_bps > 0 else "1mbit"
        min_dl = "1kbit" if dl_bps > 0 else "1mbit"
        ul_tc = self.format_bps_to_tc_rate(ul_bps)
        dl_tc = self.format_bps_to_tc_rate(dl_bps)

        try:
            self._run_cmd(["tc", "class", "change", "dev", self.interface, "parent", "1:1",
                           "classid", class_id, "htb", "rate", min_ul, "ceil", ul_tc,
                           "prio", str(prio_num)], check=True, raise_on_error=True)
            self._run_cmd(["tc", "class", "change", "dev", self.ifb_interface, "parent", "1:1",
                           "classid", class_id, "htb", "rate", min_dl, "ceil", dl_tc,
                           "prio", str(prio_num)], check=True, raise_on_error=True)
        except Exception as e:
            # Revert the upload side if the download side failed.
            try:
                self._run_cmd(["tc", "class", "change", "dev", self.interface, "parent", "1:1",
                               "classid", class_id, "htb",
                               "rate", "1kbit" if old_ul > 0 else "1mbit",
                               "ceil", self.format_bps_to_tc_rate(old_ul),
                               "prio", str(self._priority_number(old_prio))], check=False)
            except Exception as revert_err:
                logger.error("Failed to revert rule '%s' upload class: %s", rule_id, revert_err)
            raise TCEngineError(f"Failed to update rule '{rule_id}': {e}") from e

        cgroup_dir = os.path.join(CGROUP_BASE_DIR, data["cgroup_name"])
        self._assign_target_pids_to_cgroup(data["target_type"], data["target_value"],
                                           cgroup_dir, data["cgroup_name"])

        data.update({
            "dl_rate_str": dl_rate_str,
            "ul_rate_str": ul_rate_str,
            "dl_enabled": dl_enabled,
            "ul_enabled": ul_enabled,
            "dl_bps": dl_bps,
            "ul_bps": ul_bps,
            "priority": priority,
        })
        logger.info("Rule '%s' updated: class %s, UL=%s, DL=%s", rule_id, class_id, ul_tc, dl_tc)

    def _revert_global_limits(self):
        self._apply_global_class_limits(0, 0, self._priority_number("Normal"))

    @staticmethod
    def _run_rollback(actions):
        for action in reversed(actions):
            try:
                action()
            except Exception as e:
                logger.warning("Rollback step failed: %s", e)

    # ------------------------------------------------------------------
    # Live rates
    # ------------------------------------------------------------------

    def get_live_rates(self) -> dict:
        """Parse kernel tc class statistics for actively managed classes."""
        with self._state_lock:
            if not self.initialized:
                return {}

            now = time.time()
            dt = max(now - self._last_tc_time, 0.001)
            self._last_tc_time = now

            current_stats = {}
            for dev, key in ((self.interface, "ul_bytes"), (self.ifb_interface, "dl_bytes")):
                rc, out, _ = self._run_cmd(["tc", "-s", "class", "show", "dev", dev], check=False)
                if rc != 0:
                    continue
                current_class = None
                for line in out.splitlines():
                    if line.startswith("class htb "):
                        parts = line.split()
                        if len(parts) >= 3:
                            current_class = parts[2]
                    elif "Sent " in line and current_class:
                        match = re.search(r"Sent (\d+) bytes", line)
                        if match:
                            entry = current_stats.setdefault(current_class, {"ul_bytes": 0, "dl_bytes": 0})
                            entry[key] = int(match.group(1))

            rates = {}
            for rule_id, data in self.active_classes.items():
                if data.get("is_global"):
                    continue
                cid = data["class_id"]
                if cid in current_stats:
                    cur_dl = current_stats[cid]["dl_bytes"]
                    cur_ul = current_stats[cid]["ul_bytes"]
                    if cid in self._last_tc_stats:
                        last_dl, last_ul = self._last_tc_stats[cid]
                        dl_bps = max(0, (cur_dl - last_dl) / dt * 8)
                        ul_bps = max(0, (cur_ul - last_ul) / dt * 8)
                    else:
                        dl_bps = 0.0
                        ul_bps = 0.0
                    rates[rule_id] = {"dl_bps": dl_bps, "ul_bps": ul_bps}
                    self._last_tc_stats[cid] = (cur_dl, cur_ul)
            return rates

    # ------------------------------------------------------------------
    # PID / cgroup management
    # ------------------------------------------------------------------

    def refresh_rule_pids(self, rule_id: str):
        """Re-evaluate and re-assign PIDs for an active rule."""
        with self._state_lock:
            if rule_id not in self.active_classes:
                return
            data = self.active_classes[rule_id]
            if data.get("is_global"):
                return
            cgroup_dir = os.path.join(CGROUP_BASE_DIR, data["cgroup_name"])
            self._assign_target_pids_to_cgroup(data["target_type"], data["target_value"],
                                               cgroup_dir, data["cgroup_name"])

    @staticmethod
    def _resolve_uid(value) -> int:
        v = str(value or "").strip()
        if v.isdigit():
            return int(v)
        try:
            return pwd.getpwnam(v).pw_uid
        except KeyError:
            raise TCEngineError(f"Unknown user: {value!r}")

    @staticmethod
    def _read_pid_cgroup(pid: int):
        """Read a process's cgroup v2 path, skipping our own subtree."""
        try:
            with open(f"/proc/{pid}/cgroup") as f:
                for line in f:
                    if line.startswith("0::"):
                        path = line.split("::", 1)[1].strip()
                        if path and not path.startswith("/bandwidth_limiter"):
                            return path
        except Exception:
            pass
        return None

    def _assign_target_pids_to_cgroup(self, target_type: str, target_value: str,
                                      cgroup_dir: str, cgroup_name: str):
        """Find target PIDs, record their original cgroups, and move them in."""
        pids = set()
        t_type = str(target_type or "").lower()
        t_val = str(target_value or "").strip()

        if t_type == "process":
            if t_val.isdigit():
                pids.add(int(t_val))
            else:
                for p in psutil.process_iter(["pid", "name", "exe"]):
                    try:
                        if match_process(t_val, p.info.get("name") or "",
                                         p.info.get("exe") or "", p.info.get("pid")):
                            pids.add(p.info["pid"])
                    except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
                        continue
            child_pids = set()
            for pid in list(pids):
                try:
                    for child in psutil.Process(pid).children(recursive=True):
                        child_pids.add(child.pid)
                except Exception:
                    pass
            pids.update(child_pids)
        elif t_type == "user":
            uid = self._resolve_uid(t_val)
            for p in psutil.process_iter(["pid", "uids"]):
                try:
                    if p.info["uids"] and p.info["uids"].real == uid:
                        pids.add(p.info["pid"])
                except Exception:
                    continue
        else:
            return  # global rules have no processes

        originals = self._original_cgroups.setdefault(cgroup_name, {})
        procs_file = os.path.join(cgroup_dir, "cgroup.procs")
        try:
            with open(procs_file, "a") as f:
                for pid in sorted(pids):
                    try:
                        if str(pid) not in originals:
                            orig = self._read_pid_cgroup(pid)
                            if orig:
                                originals[str(pid)] = orig
                        f.write(f"{pid}\n")
                        f.flush()
                    except Exception as e:
                        logger.debug("Could not move PID %s into %s: %s", pid, cgroup_dir, e)
        except Exception as e:
            logger.warning("Could not open %s: %s", procs_file, e)

    def _move_pid_back(self, pid_str: str, orig_path) -> bool:
        target = None
        if orig_path:
            cand = f"/sys/fs/cgroup{orig_path}"
            if os.path.isdir(cand):
                target = os.path.join(cand, "cgroup.procs")
        if target is None:
            try:
                uid = psutil.Process(int(pid_str)).uids().real
            except Exception:
                uid = None
            if uid is not None:
                for cand in (
                    f"/sys/fs/cgroup/user.slice/user-{uid}.slice/user@{uid}.service",
                    f"/sys/fs/cgroup/user.slice/user-{uid}.slice",
                ):
                    if os.path.isdir(cand):
                        target = os.path.join(cand, "cgroup.procs")
                        break
        if target is None:
            logger.warning("No safe cgroup to return PID %s to; leaving it in place", pid_str)
            return False
        try:
            with open(target, "a") as f:
                f.write(f"{pid_str}\n")
                f.flush()
            return True
        except Exception as e:
            logger.warning("Could not move PID %s back to %s: %s", pid_str, target, e)
            return False

    def _cleanup_cgroup(self, cgroup_dir: str, cgroup_name: str = None) -> bool:
        """Move processes out of a cgroup and remove the directory.

        Returns True if the directory was removed. Processes are returned to
        their recorded original cgroup when known, otherwise to the systemd
        user slice derived from each process's actual UID. Processes are never
        moved into the root cgroup.
        """
        if not os.path.isdir(cgroup_dir):
            return True

        originals = self._original_cgroups.pop(cgroup_name, {}) if cgroup_name else {}
        procs_file = os.path.join(cgroup_dir, "cgroup.procs")
        if os.path.exists(procs_file):
            try:
                with open(procs_file, "r") as f:
                    pids = [line.strip() for line in f if line.strip().isdigit()]
            except Exception as e:
                logger.warning("Could not read %s: %s", procs_file, e)
                pids = []
            for pid_str in pids:
                self._move_pid_back(pid_str, originals.get(pid_str))

        try:
            os.rmdir(cgroup_dir)
            logger.info("Removed cgroup directory %s", cgroup_dir)
            return True
        except Exception as e:
            logger.warning("Could not remove cgroup %s: %s", cgroup_dir, e)
            return False

    def _safe_cleanup_cgroup(self, cgroup_dir: str, cgroup_name: str):
        try:
            if not self._cleanup_cgroup(cgroup_dir, cgroup_name):
                logger.warning("Cgroup %s could not be fully removed", cgroup_dir)
        except Exception as e:
            logger.warning("Cgroup cleanup failed for %s: %s", cgroup_dir, e)

    def _classids_on(self, dev: str):
        """Return HTB class ids on dev, or None if they cannot be determined."""
        rc, out, _ = self._run_cmd(["tc", "class", "show", "dev", dev], check=False)
        if rc != 0:
            return None
        ids = set()
        for line in out.splitlines():
            stripped = line.strip()
            if stripped.startswith("class htb "):
                parts = stripped.split()
                if len(parts) >= 3:
                    ids.add(parts[2])
        return ids

    # ------------------------------------------------------------------
    # Removal and teardown
    # ------------------------------------------------------------------

    def remove_rule(self, rule_id: str) -> bool:
        """Remove a rule's kernel resources. Raises TCEngineError if cleanup
        cannot be confirmed, in which case the rule stays tracked for retry."""
        with self._state_lock:
            data = self.active_classes.get(rule_id)
            if data is None:
                return False

            if data.get("is_global"):
                # Revert kernel state first; only forget the rule afterwards,
                # so a failed revert stays tracked for retry.
                try:
                    self._revert_global_limits()
                except Exception as e:
                    raise TCEngineError(
                        f"Failed to revert global limits for rule '{rule_id}': {e}"
                    ) from e
                del self.active_classes[rule_id]
                logger.info("Removed global rule '%s'", rule_id)
                return True

            class_id = data["class_id"]
            mark_hex = data["mark_hex"]
            class_minor = data["class_minor"]
            cgroup_name = data.get("cgroup_name")
            cgroup_dir = os.path.join(CGROUP_BASE_DIR, cgroup_name) if cgroup_name else None

            cleanup_cmds = [
                ["tc", "filter", "del", "dev", self.interface, "protocol", "all",
                 "parent", "1:0", "prio", "1", "handle", mark_hex, "fw"],
                ["tc", "filter", "del", "dev", self.ifb_interface, "protocol", "all",
                 "parent", "1:0", "prio", "1", "handle", mark_hex, "fw"],
                ["tc", "qdisc", "del", "dev", self.interface, "handle", f"{class_minor}:"],
                ["tc", "qdisc", "del", "dev", self.ifb_interface, "handle", f"{class_minor}:"],
                ["tc", "class", "del", "dev", self.interface, "classid", class_id],
                ["tc", "class", "del", "dev", self.ifb_interface, "classid", class_id],
            ]
            errors = []
            for cmd in cleanup_cmds:
                rc, _, err = self._run_cmd(cmd, check=False)
                if rc != 0:
                    errors.append(err.strip() or f"rc={rc}")
            if errors:
                logger.warning("Cleanup for rule '%s' reported errors (resources may "
                               "already be removed): %s", rule_id, "; ".join(errors))

            if cgroup_dir is not None:
                self._cleanup_cgroup(cgroup_dir, cgroup_name)

            # Rebuild nftables without this rule (handles cannot be assigned
            # at creation time, so per-rule deletion is not available).
            try:
                self._rebuild_nftables_rules(exclude_rule_id=rule_id)
            except Exception as e:
                raise TCEngineError(
                    f"Failed to rebuild nftables rules while removing rule "
                    f"'{rule_id}': {e}"
                ) from e

            # Confirm cleanup before forgetting the rule; otherwise keep it
            # tracked so the sync loop retries. Fail closed: if the kernel
            # state cannot be inspected, do not forget the rule either.
            remaining = []
            ids_iface = self._classids_on(self.interface)
            ids_ifb = self._classids_on(self.ifb_interface)
            if ids_iface is None or ids_ifb is None:
                raise TCEngineError(
                    f"Cannot verify tc cleanup for rule '{rule_id}'; will retry"
                )
            if class_id in ids_iface:
                remaining.append(f"tc class {class_id} on {self.interface}")
            if class_id in ids_ifb:
                remaining.append(f"tc class {class_id} on {self.ifb_interface}")
            if cgroup_dir and os.path.isdir(cgroup_dir):
                remaining.append(f"cgroup {cgroup_dir}")
            if remaining:
                raise TCEngineError(
                    f"Cleanup incomplete for rule '{rule_id}': {', '.join(remaining)}; will retry"
                )

            self._last_tc_stats.pop(class_id, None)
            del self.active_classes[rule_id]
            logger.info("Removed rule '%s' (class %s)", rule_id, class_id)
            return True

    def reset_all(self):
        """Complete teardown of TC qdiscs, IFB, nftables, and cgroups."""
        with self._state_lock:
            logger.info("Resetting all bandwidth limiter rules and qdiscs...")
            if self.interface:
                self._run_cmd(["tc", "qdisc", "del", "dev", self.interface, "root"],
                              check=False, raise_on_error=False)
                self._run_cmd(["tc", "qdisc", "del", "dev", self.interface, "ingress"],
                              check=False, raise_on_error=False)
            if self.ifb_interface:
                self._run_cmd(["tc", "qdisc", "del", "dev", self.ifb_interface, "root"],
                              check=False, raise_on_error=False)
                self._run_cmd(["tc", "qdisc", "del", "dev", self.ifb_interface, "ingress"],
                              check=False, raise_on_error=False)
                self._run_cmd(["ip", "link", "set", "dev", self.ifb_interface, "down"],
                              check=False, raise_on_error=False)

            self._run_cmd(["nft", "delete", "table", "inet", "bandwidth_limiter"],
                          check=False, raise_on_error=False)

            if os.path.exists(CGROUP_BASE_DIR):
                for entry in os.listdir(CGROUP_BASE_DIR):
                    c_path = os.path.join(CGROUP_BASE_DIR, entry)
                    if os.path.isdir(c_path):
                        self._cleanup_cgroup(c_path, entry)
                try:
                    os.rmdir(CGROUP_BASE_DIR)
                except Exception:
                    pass

            self.active_classes.clear()
            self._original_cgroups.clear()
            self._last_tc_stats.clear()
            self.initialized = False
            logger.info("TCEngine reset complete.")
