import os
import sys

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import src.core.tc_engine as tc_engine_mod
from src.core.tc_engine import TCEngine, TCEngineError

TARGET = "nonexistent-process-xyz"


class FakeRunner:
    """Records commands and simulates kernel responses without touching it."""

    def __init__(self, fail_on=None, class_show_output="", qdisc_root_output=""):
        self.commands = []
        self.fail_on = fail_on
        self.class_show_output = class_show_output
        self.qdisc_root_output = qdisc_root_output

    def __call__(self, cmd):
        self.commands.append(list(cmd))
        if self.fail_on and self.fail_on(cmd):
            return 1, "", "fake failure"
        if cmd[:3] == ["tc", "class", "show"]:
            return 0, self.class_show_output, ""
        if cmd[:3] == ["tc", "qdisc", "show"] and "root" in cmd and self.qdisc_root_output:
            return 0, self.qdisc_root_output, ""
        return 0, "", ""

    @property
    def joined(self):
        return [" ".join(c) for c in self.commands]

    def has(self, *substrings):
        return any(all(s in c for s in substrings) for c in self.joined)


@pytest.fixture
def engine(tmp_path, monkeypatch):
    monkeypatch.setattr(tc_engine_mod, "CGROUP_BASE_DIR", str(tmp_path / "cgroup"))
    # Hermetic preflight: pretend all required tools exist.
    monkeypatch.setattr(tc_engine_mod.shutil, "which", lambda tool: f"/usr/bin/{tool}")
    runner = FakeRunner()
    eng = TCEngine(interface="lo", runner=runner)
    # Isolate from real process scanning in unit tests.
    monkeypatch.setattr(eng, "_assign_target_pids_to_cgroup",
                        lambda *args, **kwargs: None)
    return eng


def make_engine(tmp_path, monkeypatch, runner):
    monkeypatch.setattr(tc_engine_mod, "CGROUP_BASE_DIR", str(tmp_path / "cgroup"))
    monkeypatch.setattr(tc_engine_mod.shutil, "which", lambda tool: f"/usr/bin/{tool}")
    return TCEngine(interface="lo", runner=runner)


class TestPreflight:
    def test_missing_tools_abort(self, tmp_path, monkeypatch):
        monkeypatch.setattr(tc_engine_mod, "CGROUP_BASE_DIR", str(tmp_path / "cgroup"))
        monkeypatch.setattr(tc_engine_mod.shutil, "which", lambda tool: None)
        eng = TCEngine(interface="lo", runner=FakeRunner())
        with pytest.raises(TCEngineError, match="Missing required tools"):
            eng.initialize()
        assert not eng.initialized

    def test_foreign_root_qdisc_refused(self, tmp_path, monkeypatch):
        runner = FakeRunner(qdisc_root_output="qdisc tbf 1: root refcnt 2 rate 10mbit")
        eng = make_engine(tmp_path, monkeypatch, runner)
        with pytest.raises(TCEngineError, match="foreign root qdisc"):
            eng.initialize()
        assert not eng.initialized

    def test_kernel_default_qdisc_is_replaced(self, tmp_path, monkeypatch):
        runner = FakeRunner(qdisc_root_output="qdisc fq_codel 0: root refcnt 2 limit 1000p")
        eng = make_engine(tmp_path, monkeypatch, runner)
        eng.initialize()
        assert eng.initialized

    def test_probe_failure_blocks_initialize(self, tmp_path, monkeypatch):
        monkeypatch.setattr(tc_engine_mod, "CGROUP_BASE_DIR", str(tmp_path / "cgroup"))
        monkeypatch.setattr(tc_engine_mod.shutil, "which", lambda tool: f"/usr/bin/{tool}")

        def fail_probe_rule(cmd):
            return cmd[:2] == ["nft", "add"] and "rule" in cmd

        runner = FakeRunner(fail_on=fail_probe_rule)
        eng = TCEngine(interface="lo", runner=runner)
        with pytest.raises(TCEngineError, match="unavailable"):
            eng.initialize()
        assert not eng.initialized
        # Probe artifacts are cleaned up even on failure
        base = tc_engine_mod.CGROUP_BASE_DIR
        assert not os.path.exists(base) or not os.listdir(base)

    def test_foreign_ingress_qdisc_refused(self, tmp_path, monkeypatch):
        monkeypatch.setattr(tc_engine_mod, "CGROUP_BASE_DIR", str(tmp_path / "cgroup"))
        monkeypatch.setattr(tc_engine_mod.shutil, "which", lambda tool: f"/usr/bin/{tool}")
        runner = FakeRunner()
        original = runner.__class__.__call__

        class IngressRunner(FakeRunner):
            def __call__(self, cmd):
                self.commands.append(list(cmd))
                if cmd[:3] == ["tc", "qdisc", "show"] and "ingress" in cmd:
                    return 0, "qdisc ingress ffff: parent ffff:fff1", ""
                if cmd[:3] == ["tc", "filter", "show"]:
                    return 0, "", ""  # no connmark filter -> foreign
                return 0, "", ""

        eng = TCEngine(interface="lo", runner=IngressRunner())
        with pytest.raises(TCEngineError, match="ingress qdisc"):
            eng.initialize()
        assert not eng.initialized


class TestRuleApplication:
    def test_create_rule_success(self, engine):
        eng = engine
        eng.set_rule("rule1", "process", TARGET, "10.0 Mbps", "5.0 Mbps")
        assert "rule1" in eng.active_classes
        data = eng.active_classes["rule1"]
        assert data["class_id"] == "1:1000"
        assert data["cgroup_name"].startswith(f"process_{TARGET}_")
        # Upload cap on the physical interface, download cap on ifb0
        assert eng.runner.has("tc", "class", "add", "dev", "lo", "ceil", "5.00mbit")
        assert eng.runner.has("tc", "class", "add", "dev", "ifb0", "ceil", "10.00mbit")
        # nftables marking rule added without a handle specifier
        # (`add rule ... handle N` references an existing rule's location and
        # is rejected with ENOENT on an empty chain).
        assert eng.runner.has("nft", "add", "rule", "socket", "cgroupv2")
        add_rules = [c for c in eng.runner.joined if c.startswith("nft add rule")]
        assert add_rules and all(" handle " not in c for c in add_rules)
        # cgroup directory created under the (patched) base
        assert os.path.isdir(os.path.join(tc_engine_mod.CGROUP_BASE_DIR, data["cgroup_name"]))

    def test_invalid_rate_raises_without_kernel_mutation(self, engine):
        eng = engine
        before = len(eng.runner.commands)
        with pytest.raises(TCEngineError, match="invalid rate"):
            eng.set_rule("rule1", "process", TARGET, "garbage", "5.0 Mbps")
        assert not eng.active_classes
        new_cmds = eng.runner.commands[before:]
        assert not any("classid 1:1000" in " ".join(c) for c in new_cmds)

    def test_rollback_on_nft_failure(self, engine):
        eng = engine
        # Run startup (including the expression probe) before arming the failure.
        eng.initialize()

        def fail_nft_rule(cmd):
            return cmd[:2] == ["nft", "add"] and "rule" in cmd

        eng.runner.fail_on = fail_nft_rule
        with pytest.raises(TCEngineError):
            eng.set_rule("rule1", "process", TARGET, "10.0 Mbps", "5.0 Mbps")

        assert "rule1" not in eng.active_classes
        # Rollback removed the previously created resources
        assert eng.runner.has("tc", "class", "del", "dev", "lo", "classid", "1:1000")
        assert eng.runner.has("tc", "qdisc", "del", "dev", "lo", "handle", "1000:")
        assert eng.runner.has("tc", "class", "del", "dev", "ifb0", "classid", "1:1000")
        assert eng.runner.has("tc", "qdisc", "del", "dev", "ifb0", "handle", "1000:")
        # cgroup directory was cleaned up by the rollback
        base = tc_engine_mod.CGROUP_BASE_DIR
        assert os.path.isdir(base) and not os.listdir(base)

    def test_update_rule_reverts_on_partial_failure(self, engine):
        eng = engine
        eng.set_rule("rule1", "process", TARGET, "10.0 Mbps", "5.0 Mbps")

        def fail_dl_change(cmd):
            return (cmd[:3] == ["tc", "class", "change"]
                    and "dev" in cmd and cmd[cmd.index("dev") + 1] == "ifb0")

        eng.runner.fail_on = fail_dl_change
        with pytest.raises(TCEngineError):
            eng.set_rule("rule1", "process", TARGET, "20.0 Mbps", "7.0 Mbps")

        # Upload side was reverted to the old 5 Mbit cap
        assert eng.runner.has("tc", "class", "change", "dev", "lo",
                              "classid", "1:1000", "ceil", "5.00mbit")
        # State still reflects the old values
        assert eng.active_classes["rule1"]["dl_bps"] == 10_000_000
        assert eng.active_classes["rule1"]["ul_bps"] == 5_000_000

    def test_target_change_recreates_rule(self, engine):
        eng = engine
        eng.set_rule("rule1", "process", TARGET, "10.0 Mbps", "5.0 Mbps")
        first_class = eng.active_classes["rule1"]["class_id"]

        eng.set_rule("rule1", "process", "another-proc-abc", "10.0 Mbps", "5.0 Mbps")
        # A fresh class was allocated; the old one was removed first.
        assert eng.active_classes["rule1"]["class_id"] != first_class
        assert eng.runner.has("tc", "class", "del", "dev", "lo", "classid", first_class)


class TestRemoval:
    def test_remove_rule_confirms_cleanup(self, engine):
        eng = engine
        eng.set_rule("rule1", "process", TARGET, "10.0 Mbps", "5.0 Mbps")
        assert eng.remove_rule("rule1") is True
        assert "rule1" not in eng.active_classes
        assert eng.runner.has("tc", "filter", "del", "dev", "lo")
        assert eng.runner.has("tc", "class", "del", "dev", "lo", "classid", "1:1000")
        # nftables state is rebuilt without the removed rule
        assert eng.runner.has("nft", "delete", "table", "inet", "bandwidth_limiter")

    def test_remove_rule_keeps_state_when_cleanup_incomplete(self, engine):
        eng = engine
        eng.set_rule("rule1", "process", TARGET, "10.0 Mbps", "5.0 Mbps")

        def fail_class_del_lo(cmd):
            return (cmd[:3] == ["tc", "class", "del"]
                    and "dev" in cmd and cmd[cmd.index("dev") + 1] == "lo")

        eng.runner.fail_on = fail_class_del_lo
        # Kernel still reports the class as present -> cleanup unconfirmed.
        eng.runner.class_show_output = (
            "class htb 1:1000 root rootid 1:1000 rate 1kbit ceil 5.00mbit\n"
        )
        with pytest.raises(TCEngineError, match="Cleanup incomplete"):
            eng.remove_rule("rule1")
        # Rule stays tracked so the sync loop can retry.
        assert "rule1" in eng.active_classes


class TestGlobalLimit:
    def test_global_rule_caps_default_class(self, engine):
        eng = engine
        eng.set_rule("global1", "global", "", "50.0 Mbps", "10.0 Mbps")
        assert eng.active_classes["global1"]["is_global"] is True
        # Upload cap on the physical interface default class
        assert eng.runner.has("tc", "class", "change", "dev", "lo",
                              "classid", "1:1", "rate", "10.00mbit", "ceil", "10.00mbit")
        # Download cap on ifb0 default class
        assert eng.runner.has("tc", "class", "change", "dev", "ifb0",
                              "classid", "1:1", "rate", "50.00mbit", "ceil", "50.00mbit")
        # No per-application rules in the real upload chain (the startup probe
        # uses a scratch table and is irrelevant here)
        assert not any("bandwidth_limiter" in c and "upload" in c and "socket" in c
                       for c in eng.runner.joined)

    def test_global_rule_removal_restores_unlimited(self, engine):
        eng = engine
        eng.set_rule("global1", "global", "", "50.0 Mbps", "10.0 Mbps")
        eng.remove_rule("global1")
        assert "global1" not in eng.active_classes
        assert eng.runner.has("tc", "class", "change", "dev", "lo",
                              "classid", "1:1", "ceil", "10Gbit")

    def test_global_invalid_rate_raises(self, engine):
        eng = engine
        with pytest.raises(TCEngineError):
            eng.set_rule("global1", "global", "", "not-a-rate", "10.0 Mbps")
        assert not eng.active_classes
