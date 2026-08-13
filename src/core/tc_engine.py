"""Linux Traffic Control (tc) + cgroups v2 Engine for BandwidthLimiter.

Implements per-application upload (physical interface HTB egress) and download (ifb0 HTB ingress)
rate shaping using cgroups v2, nftables socket marking, HTB rate classes, live parameter updates,
and robust teardown.
"""

import logging
import os
import re
import subprocess
import shutil
import glob
import psutil
import time

logger = logging.getLogger("bandwidth_limiter.tc_engine")

CGROUP_BASE_DIR = "/sys/fs/cgroup/bandwidth_limiter"
CGROUP_LEVEL = 2
IFB_INTERFACE = "ifb0"

class TCEngine:
    def __init__(self, interface: str = None):
        self.interface = interface or self._detect_default_interface()
        self.ifb_interface = IFB_INTERFACE
        self.initialized = False
        self.active_classes = {}  # rule_id -> dict(...)
        self._next_class_minor = 100

    def _detect_default_interface(self) -> str:
        """Find active default gateway network interface."""
        try:
            output = subprocess.check_output(["ip", "route", "show", "default"], text=True)
            match = re.search(r"dev\s+(\S+)", output)
            if match:
                iface = match.group(1)
                logger.info(f"Detected default network interface: {iface}")
                return iface
        except Exception as e:
            logger.warning(f"Failed to detect default interface via route: {e}")
        
        try:
            for iface in os.listdir("/sys/class/net"):
                if iface != "lo" and not iface.startswith("ifb") and not iface.startswith("veth"):
                    return iface
        except Exception:
            pass
        return "eth0"

    def parse_rate_to_bps(self, rate_str: str) -> int:
        """Convert rate string to bits per second."""
        if not rate_str or str(rate_str).strip().lower() in ("0", "unlimited", "none", "off", ""):
            return 0  # 0 indicates unlimited

        s = str(rate_str).strip().lower()
        match = re.match(r"^([\d\.]+)\s*([a-z\/]*)$", s)
        if not match:
            return 0
        
        val = float(match.group(1))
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
        else:
            return int(val * 1_000_000)

    def format_bps_to_tc_rate(self, bps: int) -> str:
        """Format bits per second into standard tc rate string."""
        if bps <= 0:
            return "10Gbit"  # Unlimited cap
        if bps >= 1_000_000:
            mbit = bps / 1_000_000
            return f"{mbit:.2f}mbit"
        elif bps >= 1_000:
            kbit = bps / 1_000
            return f"{kbit:.2f}kbit"
        else:
            return f"{bps}bit"

    def _run_cmd(self, cmd: list, check: bool = True, raise_on_error: bool = False) -> tuple[int, str, str]:
        """Execute system command safely with robust error handling."""
        try:
            res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            if res.returncode != 0:
                if check:
                    logger.error(f"Command failed ({res.returncode}): {' '.join(cmd)}\nStderr: {res.stderr.strip()}")
                if raise_on_error:
                    raise RuntimeError(f"Command failed ({res.returncode}): {' '.join(cmd)} - {res.stderr.strip()}")
            return res.returncode, res.stdout, res.stderr
        except Exception as e:
            if check:
                logger.error(f"Exception executing {' '.join(cmd)}: {e}")
            if raise_on_error:
                raise
            return -1, "", str(e)

    def initialize(self) -> bool:
        """Phase 0: One-time system setup at daemon startup."""
        if not self.interface:
            logger.error("No valid network interface specified or detected.")
            return False

        logger.info(f"Initializing TCEngine on interface '{self.interface}' and IFB '{self.ifb_interface}'")

        try:
            # 1. Reset existing root and ingress qdiscs on physical interface and IFB
            self._run_cmd(["tc", "qdisc", "del", "dev", self.interface, "root"], check=False, raise_on_error=False)
            self._run_cmd(["tc", "qdisc", "del", "dev", self.interface, "ingress"], check=False, raise_on_error=False)
            self._run_cmd(["tc", "qdisc", "del", "dev", self.ifb_interface, "root"], check=False, raise_on_error=False)
            self._run_cmd(["tc", "qdisc", "del", "dev", self.ifb_interface, "ingress"], check=False, raise_on_error=False)

            # 2. Load IFB kernel module and bring interface UP
            self._run_cmd(["modprobe", "ifb", "numifbs=1"], check=False, raise_on_error=False)
            
            ifb_up = False
            for _ in range(10):
                ret, _, _ = self._run_cmd(["ip", "link", "set", "dev", self.ifb_interface, "up"], check=False, raise_on_error=False)
                if ret == 0:
                    ifb_up = True
                    break
                time.sleep(0.5)
                
            if not ifb_up:
                logger.error(f"Critical Startup Failure: The virtual interface '{self.ifb_interface}' could not be brought up after 5 seconds. Ensure the 'ifb' kernel module is installed and supported by your system.")
                return False

            # 3. Setup root HTB qdisc tree on physical interface (Uploads / Egress)
            self._setup_root_htb_tree(self.interface)

            # 4. Setup root HTB qdisc tree on IFB interface (Downloads / Ingress)
            self._setup_root_htb_tree(self.ifb_interface)

            # 5. Redirect ingress traffic from physical interface to IFB interface
            # Uses 'action connmark' to restore conntrack mark (saved during egress output)
            # to skb->mark BEFORE 'action mirred' redirects the packet to ifb0.
            # This way tc filter fw on ifb0 can classify downloads by the restored mark.
            # NOTE: Do NOT add 'action ct' here, as forcing netfilter on the raw wireless ingress 
            # queue crashes the driver due to GRO (Generic Receive Offload) conflicts.
            self._run_cmd(["tc", "qdisc", "add", "dev", self.interface, "handle", "ffff:", "ingress"], check=True, raise_on_error=True)
            self._run_cmd(["tc", "filter", "add", "dev", self.interface, "parent", "ffff:", "protocol", "all", "prio", "1", "u32", "match", "u32", "0", "0", "action", "connmark", "action", "mirred", "egress", "redirect", "dev", self.ifb_interface], check=True, raise_on_error=True)

            # 6. Setup nftables infrastructure for upload marking + conntrack mark saving
            self._setup_nftables()

            # 8. Create cgroup v2 base directory and sweep stale orphaned cgroup directories
            os.makedirs(CGROUP_BASE_DIR, exist_ok=True)
            if os.path.exists(CGROUP_BASE_DIR):
                for entry in os.listdir(CGROUP_BASE_DIR):
                    c_path = os.path.join(CGROUP_BASE_DIR, entry)
                    if os.path.isdir(c_path):
                        self._cleanup_cgroup_dir(c_path)

            self.initialized = True
            logger.info("Phase 0 setup complete. TCEngine initialized successfully.")
            return True
        except Exception as e:
            logger.error(f"Failed to initialize TCEngine: {e}")
            self.initialized = False
            return False

    def _setup_root_htb_tree(self, dev: str):
        """Create root HTB tree on device."""
        self._run_cmd(["tc", "qdisc", "add", "dev", dev, "root", "handle", "1:", "htb", "default", "1"], check=True, raise_on_error=True)
        self._run_cmd(["tc", "class", "add", "dev", dev, "parent", "1:", "classid", "1:1", "htb", "rate", "10Gbit", "ceil", "10Gbit"], check=True, raise_on_error=True)

    def _setup_nftables(self):
        """Create nftables table with output chain for upload marking + conntrack mark saving.
        
        Downloads use conntrack mark restoration: outgoing packets get marked by cgroup
        and the mark is saved to conntrack. Incoming reply packets get their mark restored
        from conntrack by tc 'action connmark' on the ingress qdisc, before being redirected
        to ifb0 where tc filter fw classifies them into the correct HTB download class.
        """
        self._run_cmd(["nft", "delete", "table", "inet", "bandwidth_limiter"], check=False, raise_on_error=False)
        self._run_cmd(["nft", "add", "table", "inet", "bandwidth_limiter"], check=True, raise_on_error=True)
        self._run_cmd(["nft", "add", "chain", "inet", "bandwidth_limiter", "upload", "{ type filter hook output priority 0; policy accept; }"], check=True, raise_on_error=True)

    def _get_next_class_minor(self) -> int:
        class_id = self._next_class_minor
        self._next_class_minor += 1
        return class_id

    def set_rule(self, rule_id: str, target_type: str, target_value: str, dl_rate_str: str, ul_rate_str: str, dl_enabled: bool = True, ul_enabled: bool = True, priority: str = "Normal") -> bool:
        """
        Phase 1 & Phase 2: Per-application DL & UL rate enforcement & live parameter updates.
        """
        if not self.initialized:
            if not self.initialize():
                return False

        try:
            dl_bps = self.parse_rate_to_bps(dl_rate_str) if dl_enabled else 0
            ul_bps = self.parse_rate_to_bps(ul_rate_str) if ul_enabled else 0
            ul_rate_tc = self.format_bps_to_tc_rate(ul_bps)
            dl_rate_tc = self.format_bps_to_tc_rate(dl_bps)
            prio_num = 1 if priority.lower() == "high" else (6 if priority.lower() == "low" else 3)

            # Phase 2: Live In-Place Adjustment if rule is already active!
            if rule_id in self.active_classes:
                data = self.active_classes[rule_id]
                class_id_str = data["class_id"]
                
                min_ul_rate = "1kbit" if ul_bps > 0 else "1mbit"
                min_dl_rate = "1kbit" if dl_bps > 0 else "1mbit"

                # Update upload HTB class on physical interface
                self._run_cmd(["tc", "class", "change", "dev", self.interface, "parent", "1:1", "classid", class_id_str, "htb", "rate", min_ul_rate, "ceil", ul_rate_tc, "prio", str(prio_num)], check=True, raise_on_error=True)
                # Update download HTB class on IFB interface
                self._run_cmd(["tc", "class", "change", "dev", self.ifb_interface, "parent", "1:1", "classid", class_id_str, "htb", "rate", min_dl_rate, "ceil", dl_rate_tc, "prio", str(prio_num)], check=True, raise_on_error=True)

                cgroup_dir = os.path.join(CGROUP_BASE_DIR, data["cgroup_name"])
                self._assign_target_pids_to_cgroup(target_type, target_value, cgroup_dir)

                data["dl_rate_str"] = dl_rate_str
                data["ul_rate_str"] = ul_rate_str
                data["dl_enabled"] = dl_enabled
                data["ul_enabled"] = ul_enabled
                data["dl_bps"] = dl_bps
                data["ul_bps"] = ul_bps
                data["priority"] = priority
                logger.info(f"Phase 2 Live Adjustment: Updated rule '{rule_id}' -> Class {class_id_str}, UL={ul_rate_tc}, DL={dl_rate_tc}")
                return True

            # Phase 1: New Per-Application Enforcement
            class_minor = self._get_next_class_minor()
            class_id_str = f"1:{class_minor}"
            mark_hex = hex(class_minor)

            min_ul_rate = "1kbit" if ul_bps > 0 else "1mbit"
            min_dl_rate = "1kbit" if dl_bps > 0 else "1mbit"

            # Create HTB class for Uploads on physical interface
            self._run_cmd(["tc", "class", "add", "dev", self.interface, "parent", "1:1", "classid", class_id_str, "htb", "rate", min_ul_rate, "ceil", ul_rate_tc, "prio", str(prio_num)], check=True, raise_on_error=True)
            self._run_cmd(["tc", "qdisc", "add", "dev", self.interface, "parent", class_id_str, "handle", f"{class_minor}:", "sfq", "perturb", "10"], check=True, raise_on_error=True)

            # Create HTB class for Downloads on IFB interface
            self._run_cmd(["tc", "class", "add", "dev", self.ifb_interface, "parent", "1:1", "classid", class_id_str, "htb", "rate", min_dl_rate, "ceil", dl_rate_tc, "prio", str(prio_num)], check=True, raise_on_error=True)
            self._run_cmd(["tc", "qdisc", "add", "dev", self.ifb_interface, "parent", class_id_str, "handle", f"{class_minor}:", "sfq", "perturb", "10"], check=True, raise_on_error=True)

            # Create cgroup v2 directory
            cgroup_name = re.sub(r"[^a-zA-Z0-9_\-]", "_", f"{target_type}_{target_value}")
            cgroup_dir = os.path.join(CGROUP_BASE_DIR, cgroup_name)
            os.makedirs(cgroup_dir, exist_ok=True)

            # Move PIDs into cgroup v2
            self._assign_target_pids_to_cgroup(target_type, target_value, cgroup_dir)

            # Egress upload: nftables output hook cgroupv2 match -> set meta mark + save to conntrack -> tc fw on physical iface
            rel_cgroup_path = f"bandwidth_limiter/{cgroup_name}"
            self._run_cmd(["nft", "add", "rule", "inet", "bandwidth_limiter", "upload", "socket", "cgroupv2", "level", str(CGROUP_LEVEL), rel_cgroup_path, "meta", "mark", "set", mark_hex, "ct", "mark", "set", "meta", "mark"], check=True, raise_on_error=True)
            self._run_cmd(["tc", "filter", "add", "dev", self.interface, "protocol", "all", "parent", "1:0", "prio", "1", "handle", mark_hex, "fw", "classid", class_id_str], check=True, raise_on_error=True)

            # Ingress download: conntrack mark restored by tc 'action connmark' on ingress qdisc -> tc fw on ifb0
            self._run_cmd(["tc", "filter", "add", "dev", self.ifb_interface, "protocol", "all", "parent", "1:0", "prio", "1", "handle", mark_hex, "fw", "classid", class_id_str], check=True, raise_on_error=True)

            self.active_classes[rule_id] = {
                "class_minor": class_minor,
                "class_id": class_id_str,
                "target_type": target_type,
                "target_value": target_value,
                "dl_rate_str": dl_rate_str,
                "ul_rate_str": ul_rate_str,
                "dl_enabled": dl_enabled,
                "ul_enabled": ul_enabled,
                "dl_bps": dl_bps,
                "ul_bps": ul_bps,
                "priority": priority,
                "mark_hex": mark_hex,
                "cgroup_name": cgroup_name
            }

            logger.info(f"Phase 1 Enforcement Complete: Applied rule '{rule_id}' -> Cgroup {rel_cgroup_path}, Class {class_id_str}, UL={ul_rate_tc}, DL={dl_rate_tc}")
            return True
        except Exception as e:
            logger.error(f"Failed to reset original interface limit: {e}")
            return False

    def get_live_rates(self) -> dict:
        """
        Parses kernel `tc` class statistics to extract perfect, hardware-level
        bandwidth counters for all actively managed classes.
        Returns: { rule_id: {'dl_bps': float, 'ul_bps': float} }
        """
        if not self.initialized:
            return {}
            
        now = time.time()
        if not hasattr(self, '_last_tc_stats'):
            self._last_tc_stats = {}
            self._last_tc_time = now - 0.001
            
        dt = max(now - self._last_tc_time, 0.001)
        self._last_tc_time = now
        
        current_stats = {}
        
        # Parse Upload (physical interface)
        try:
            out = subprocess.check_output(["tc", "-s", "class", "show", "dev", self.interface], text=True, stderr=subprocess.DEVNULL)
            current_class = None
            for line in out.splitlines():
                if line.startswith("class htb "):
                    parts = line.split()
                    if len(parts) >= 3:
                        current_class = parts[2]
                elif "Sent " in line and current_class:
                    match = re.search(r"Sent (\d+) bytes", line)
                    if match:
                        if current_class not in current_stats:
                            current_stats[current_class] = {"ul_bytes": 0, "dl_bytes": 0}
                        current_stats[current_class]["ul_bytes"] = int(match.group(1))
        except Exception:
            pass

        # Parse Download (ifb interface)
        try:
            out = subprocess.check_output(["tc", "-s", "class", "show", "dev", self.ifb_interface], text=True, stderr=subprocess.DEVNULL)
            current_class = None
            for line in out.splitlines():
                if line.startswith("class htb "):
                    parts = line.split()
                    if len(parts) >= 3:
                        current_class = parts[2]
                elif "Sent " in line and current_class:
                    match = re.search(r"Sent (\d+) bytes", line)
                    if match:
                        if current_class not in current_stats:
                            current_stats[current_class] = {"ul_bytes": 0, "dl_bytes": 0}
                        current_stats[current_class]["dl_bytes"] = int(match.group(1))
        except Exception:
            pass
            
        rates = {}
        for rule_id, data in self.active_classes.items():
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

    def refresh_rule_pids(self, rule_id: str):
        """Continuously re-evaluates and assigns new PIDs to the rule's cgroup without tearing down the TC class."""
        if rule_id not in self.active_classes:
            return
        data = self.active_classes[rule_id]
        cgroup_dir = os.path.join(CGROUP_BASE_DIR, data["cgroup_name"])
        self._assign_target_pids_to_cgroup(data["target_type"], data["target_value"], cgroup_dir)

    def _assign_target_pids_to_cgroup(self, target_type: str, target_value: str, cgroup_dir: str):
        """Find target PIDs and move them recursively into cgroup v2 cgroup.procs."""
        pids = set()
        t_type = target_type.lower()
        t_val = str(target_value).strip()

        if t_type == "process":
            if t_val.isdigit():
                target_pid = int(t_val)
                pids.add(target_pid)
                try:
                    p = psutil.Process(target_pid)
                    for child in p.children(recursive=True):
                        pids.add(child.pid)
                except Exception:
                    pass
            else:
                t_low = t_val.lower()
                for p in psutil.process_iter(['pid', 'name', 'exe']):
                    try:
                        p_name = (p.info['name'] or "").lower()
                        p_exe = os.path.basename(p.info['exe'] or "").lower()
                        p_simple = p_name.split(" ")[0].strip()
                        
                        if t_low == p_name or t_low == p_exe or t_low == p_simple:
                            pids.add(p.info['pid'])
                    except Exception:
                        continue

            # Gather all recursive child processes across all matched PIDs
            child_pids = set()
            for pid in list(pids):
                try:
                    p = psutil.Process(pid)
                    for child in p.children(recursive=True):
                        child_pids.add(child.pid)
                except Exception:
                    pass
            pids.update(child_pids)

        elif t_type == "user":
            uid = t_val
            if not uid.isdigit():
                try:
                    import pwd
                    uid = pwd.getpwnam(t_val).pw_uid
                except Exception:
                    uid = 1000
            else:
                uid = int(uid)

            for p in psutil.process_iter(['pid', 'uids']):
                try:
                    if p.info['uids'] and p.info['uids'].real == uid:
                        pids.add(p.info['pid'])
                except Exception:
                    pass

        # Write PIDs into cgroup.procs efficiently with a single file handle
        procs_file = os.path.join(cgroup_dir, "cgroup.procs")
        try:
            with open(procs_file, "a") as f:
                for pid in pids:
                    try:
                        f.write(f"{pid}\n")
                        f.flush()  # Kernel requires flush per PID write
                    except Exception:
                        pass
        except Exception as e:
            logger.warning(f"Could not open cgroup.procs for {cgroup_dir}: {e}")

    def _cleanup_cgroup_dir(self, cgroup_dir: str):
        """Evict PIDs to user.slice and os.rmdir a cgroup directory."""
        if not os.path.exists(cgroup_dir):
            return
        procs_file = os.path.join(cgroup_dir, "cgroup.procs")
        if os.path.exists(procs_file):
            try:
                with open(procs_file, "r") as f:
                    pids_to_move = [line.strip() for line in f if line.strip().isdigit()]
                uid = os.environ.get("SUDO_UID", "1000")
                fallback_paths = [
                    f"/sys/fs/cgroup/user.slice/user-{uid}.slice/user@{uid}.service/cgroup.procs",
                    f"/sys/fs/cgroup/user.slice/user-{uid}.slice/cgroup.procs",
                    "/sys/fs/cgroup/user.slice/cgroup.procs",
                    "/sys/fs/cgroup/cgroup.procs"
                ]
                for p_str in pids_to_move:
                    for f_path in fallback_paths:
                        if os.path.exists(f_path):
                            try:
                                with open(f_path, "a") as f:
                                    f.write(f"{p_str}\n")
                                break
                            except Exception:
                                continue
            except Exception:
                pass
        try:
            os.rmdir(cgroup_dir)
            logger.info(f"Removed cgroup directory '{cgroup_dir}'")
        except Exception as e:
            logger.warning(f"Could not remove cgroup directory '{cgroup_dir}': {e}")

    def remove_rule(self, rule_id: str) -> bool:
        """Phase 3: Cleanup HTB classes, TC filters, and cgroup v2 directory."""
        if rule_id not in self.active_classes:
            return False

        data = self.active_classes.pop(rule_id)
        class_id = data["class_id"]
        mark_hex = data.get("mark_hex")
        cgroup_name = data.get("cgroup_name")

        # Delete TC fw filters on physical interface and IFB interface
        if mark_hex:
            self._run_cmd(["tc", "filter", "del", "dev", self.interface, "parent", "1:0", "prio", "1", "handle", mark_hex, "fw"], check=False, raise_on_error=False)
            self._run_cmd(["tc", "filter", "del", "dev", self.ifb_interface, "parent", "1:0", "prio", "1", "handle", mark_hex, "fw"], check=False, raise_on_error=False)

        # Delete SFQ qdiscs on physical interface and IFB interface
        class_minor = data.get("class_minor")
        if class_minor:
            self._run_cmd(["tc", "qdisc", "del", "dev", self.interface, "handle", f"{class_minor}:"], check=False, raise_on_error=False)
            self._run_cmd(["tc", "qdisc", "del", "dev", self.ifb_interface, "handle", f"{class_minor}:"], check=False, raise_on_error=False)

        # Delete TC classes on physical interface and IFB interface
        self._run_cmd(["tc", "class", "del", "dev", self.interface, "classid", class_id], check=False, raise_on_error=False)
        self._run_cmd(["tc", "class", "del", "dev", self.ifb_interface, "classid", class_id], check=False, raise_on_error=False)

        # Clean up cgroup directory
        if cgroup_name:
            cgroup_dir = os.path.join(CGROUP_BASE_DIR, cgroup_name)
            self._cleanup_cgroup_dir(cgroup_dir)

        self._rebuild_all_nftables_rules()
        logger.info(f"Phase 3 Cleanup Complete: Removed rule '{rule_id}' (Class {class_id})")
        return True

    def _rebuild_all_nftables_rules(self):
        """Re-populate nftables upload rules (with conntrack mark saving) for all active classes."""
        self._setup_nftables()
        for r_id, data in list(self.active_classes.items()):
            cgroup_name = data.get("cgroup_name")
            mark_hex = data.get("mark_hex")
            if cgroup_name and mark_hex:
                rel_cgroup_path = f"bandwidth_limiter/{cgroup_name}"
                self._run_cmd(["nft", "add", "rule", "inet", "bandwidth_limiter", "upload", "socket", "cgroupv2", "level", str(CGROUP_LEVEL), rel_cgroup_path, "meta", "mark", "set", mark_hex, "ct", "mark", "set", "meta", "mark"], check=True, raise_on_error=True)

    def reset_all(self):
        """Complete teardown of TC qdiscs, IFB interface, nftables, and cgroups."""
        logger.info("Resetting all bandwidth limiter rules and qdiscs...")
        if self.interface:
            self._run_cmd(["tc", "qdisc", "del", "dev", self.interface, "root"], check=False, raise_on_error=False)
            self._run_cmd(["tc", "qdisc", "del", "dev", self.interface, "ingress"], check=False, raise_on_error=False)
        
        if self.ifb_interface:
            self._run_cmd(["tc", "qdisc", "del", "dev", self.ifb_interface, "root"], check=False, raise_on_error=False)
            self._run_cmd(["tc", "qdisc", "del", "dev", self.ifb_interface, "ingress"], check=False, raise_on_error=False)
            self._run_cmd(["ip", "link", "set", "dev", self.ifb_interface, "down"], check=False, raise_on_error=False)

        self._run_cmd(["nft", "delete", "table", "inet", "bandwidth_limiter"], check=False, raise_on_error=False)
        
        if os.path.exists(CGROUP_BASE_DIR):
            for entry in os.listdir(CGROUP_BASE_DIR):
                c_path = os.path.join(CGROUP_BASE_DIR, entry)
                if os.path.isdir(c_path):
                    self._cleanup_cgroup_dir(c_path)
            try:
                os.rmdir(CGROUP_BASE_DIR)
            except Exception:
                pass

        self.active_classes.clear()
        self.initialized = False
        logger.info("TCEngine reset complete.")
