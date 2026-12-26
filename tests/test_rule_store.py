import json
import os
import sys

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import src.core.rule_store as rule_store_mod
from src.core.rule_store import RuleStore


@pytest.fixture
def store_path(tmp_path):
    return str(tmp_path / "state" / "rules.json")


def make_rule(rule_id, target="firefox", **overrides):
    rule = {
        "id": rule_id,
        "name": f"Process: {target}",
        "target_type": "process",
        "target_value": target,
        "dl_limit": "20.0 Mbps",
        "ul_limit": "2.0 Mbps",
        "dl_enabled": True,
        "ul_enabled": False,
        "priority": "Normal",
        "enabled": True,
    }
    rule.update(overrides)
    return rule


class TestRuleStoreBasics:
    def test_add_and_reload(self, store_path):
        store = RuleStore(config_path=store_path)
        rule = store.add_or_update_rule("r1", "process", "firefox",
                                        dl_limit="20.0 Mbps", ul_limit="2.0 Mbps")
        assert rule["id"] == "r1"

        reloaded = RuleStore(config_path=store_path)
        assert "r1" in reloaded.rules
        assert reloaded.rules["r1"]["dl_limit"] == "20.0 Mbps"

    def test_save_uses_envelope_and_is_valid_json(self, store_path):
        store = RuleStore(config_path=store_path)
        store.add_or_update_rule("r1", "process", "firefox")
        with open(store_path) as f:
            data = json.load(f)
        assert data["schema_version"] == 1
        assert "r1" in data["rules"]

    def test_dedup_reuses_existing_id(self, store_path):
        store = RuleStore(config_path=store_path)
        store.add_or_update_rule("r1", "process", "firefox")
        # A new id targeting the same process must reuse the existing rule id.
        rule = store.add_or_update_rule("r2", "process", "firefox",
                                        dl_limit="30.0 Mbps")
        assert rule["id"] == "r1"
        assert "r2" not in store.rules
        assert store.rules["r1"]["dl_limit"] == "30.0 Mbps"

    def test_legacy_numeric_pid_rules_purged(self, store_path):
        os.makedirs(os.path.dirname(store_path), exist_ok=True)
        with open(store_path, "w") as f:
            json.dump({
                "old_pid_rule": make_rule("old_pid_rule", target="8154"),
                "good_rule": make_rule("good_rule", target="firefox"),
            }, f)
        store = RuleStore(config_path=store_path)
        assert "old_pid_rule" not in store.rules
        assert "good_rule" in store.rules


class TestRuleStoreValidation:
    def test_corrupt_file_is_backed_up_not_wiped(self, store_path):
        os.makedirs(os.path.dirname(store_path), exist_ok=True)
        with open(store_path, "w") as f:
            f.write("{ this is not valid json ]")
        store = RuleStore(config_path=store_path)
        assert store.rules == {}
        backups = [p for p in os.listdir(os.path.dirname(store_path))
                   if os.path.basename(p).startswith("rules.json.corrupt-")]
        assert len(backups) == 1

    def test_invalid_entry_dropped_valid_kept(self, store_path):
        os.makedirs(os.path.dirname(store_path), exist_ok=True)
        with open(store_path, "w") as f:
            json.dump({
                "good": make_rule("good"),
                "bad_string": "not-a-dict",
                "bad_type": make_rule("bad_type", target_type="banana"),
                "bad_empty_target": make_rule("bad_empty_target", target=""),
            }, f)
        store = RuleStore(config_path=store_path)
        assert list(store.rules.keys()) == ["good"]

    def test_one_bad_entry_does_not_wipe_others(self, store_path):
        store = RuleStore(config_path=store_path)
        store.add_or_update_rule("r1", "process", "firefox")
        store.add_or_update_rule("r2", "process", "lm-studio")
        with open(store_path, "r") as f:
            data = json.load(f)
        data["rules"]["r2"] = 42  # corrupt a single entry
        with open(store_path, "w") as f:
            json.dump(data, f)

        reloaded = RuleStore(config_path=store_path)
        assert "r1" in reloaded.rules
        assert "r2" not in reloaded.rules


class TestRuleStoreMigration:
    def test_migrates_legacy_project_config(self, tmp_path, monkeypatch):
        legacy = tmp_path / "legacy" / "rules.json"
        legacy.parent.mkdir(parents=True)
        with open(legacy, "w") as f:
            json.dump({"old1": make_rule("old1", target="firefox")}, f)

        new_state = tmp_path / "var-lib" / "rules.json"
        monkeypatch.setattr(rule_store_mod, "RULES_FILE", str(new_state))
        monkeypatch.setattr(rule_store_mod, "LEGACY_RULES_FILE", str(legacy))

        store = RuleStore()
        assert "old1" in store.rules
        assert new_state.exists()
        # Migration persisted to the new location
        reloaded = RuleStore()
        assert "old1" in reloaded.rules


class TestRuleStoreOperations:
    def test_delete_and_toggle(self, store_path):
        store = RuleStore(config_path=store_path)
        store.add_or_update_rule("r1", "process", "firefox")
        assert store.toggle_rule("r1", False) is True
        assert store.rules["r1"]["enabled"] is False
        assert store.toggle_rule("r1", True) is True
        assert store.get_enabled_rules()["r1"]["enabled"] is True
        assert store.delete_rule("r1") is True
        assert store.delete_rule("r1") is False

    def test_global_rule_allows_empty_target(self, store_path):
        store = RuleStore(config_path=store_path)
        rule = store.add_or_update_rule("g1", "global", "",
                                        dl_limit="50.0 Mbps", ul_limit="10.0 Mbps")
        assert rule["target_type"] == "global"
        assert rule["target_value"] == ""

    def test_invalid_target_type_rejected(self, store_path):
        store = RuleStore(config_path=store_path)
        with pytest.raises(ValueError):
            store.add_or_update_rule("x1", "banana", "firefox")
