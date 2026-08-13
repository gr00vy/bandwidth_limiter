"""Persistent Rule Store for BandwidthLimiter.

Saves, loads, and manages user bandwidth limit rules in JSON format.
Ensures rules persist across app restarts and system reboots.
"""

import json
import logging
import os

logger = logging.getLogger("bandwidth_limiter.rule_store")

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "../.."))
DEFAULT_CONFIG_PATH = os.path.join(PROJECT_ROOT, "config", "rules.json")

class RuleStore:
    def __init__(self, config_path: str = None):
        self.config_path = config_path or DEFAULT_CONFIG_PATH
        os.makedirs(os.path.dirname(self.config_path), exist_ok=True)
        self.rules = {}  # rule_id -> dict
        self.load_rules()

    def load_rules(self) -> dict:
        """Load rules from JSON file on disk."""
        if not os.path.exists(self.config_path):
            logger.info(f"Rules file '{self.config_path}' does not exist yet. Initializing empty rules.")
            self.rules = {}
            return self.rules

        try:
            with open(self.config_path, "r") as f:
                data = json.load(f)
                if isinstance(data, dict):
                    self.rules = data
                elif isinstance(data, list):
                    self.rules = {r.get("id", f"rule_{i}"): r for i, r in enumerate(data)}

                # Automatically purge legacy numeric PID target rules (e.g. process: 8154)
                stale_ids = [rk for rk, rv in list(self.rules.items()) if rv.get("target_type", "").lower() == "process" and str(rv.get("target_value", "")).strip().isdigit()]
                if stale_ids:
                    for sid in stale_ids:
                        del self.rules[sid]
                    self.save_rules()
                logger.info(f"Loaded {len(self.rules)} rules from '{self.config_path}'")
        except Exception as e:
            logger.error(f"Failed to load rules from '{self.config_path}': {e}")
            self.rules = {}
        return self.rules

    def save_rules(self) -> bool:
        """Save rules dictionary to JSON file on disk."""
        try:
            dir_name = os.path.dirname(self.config_path)
            if not os.path.exists(dir_name):
                os.makedirs(dir_name, exist_ok=True)

            with open(self.config_path, "w") as f:
                json.dump(self.rules, f, indent=2)
            logger.info(f"Saved {len(self.rules)} rules to '{self.config_path}'")
            return True
        except Exception as e:
            logger.error(f"Failed to save rules to '{self.config_path}': {e}")
            return False

    def add_or_update_rule(self, rule_id: str, target_type: str, target_value: str, dl_limit: str = None, ul_limit: str = None, dl_enabled: bool = None, ul_enabled: bool = None, priority: str = "Normal", enabled: bool = True, name: str = "") -> dict:
        """Add a new rule or update an existing rule, preserving previously set rate strings if rule is toggled."""
        t_type_lower = target_type.lower()
        t_val_str = str(target_value).strip().lower()

        # Preserve existing rule rates if not supplied or zero during toggle
        existing = self.rules.get(rule_id)
        if not existing:
            for r_v in self.rules.values():
                if r_v.get("target_type", "").lower() == t_type_lower:
                    rv_val = str(r_v.get("target_value", "")).strip().lower()
                    if rv_val == t_val_str:
                        existing = r_v
                        rule_id = r_v.get("id", rule_id)
                        break

        if existing:
            if dl_limit is None:
                dl_limit = existing.get("dl_limit", "0")
            if ul_limit is None:
                ul_limit = existing.get("ul_limit", "0")
            if dl_enabled is None:
                dl_enabled = existing.get("dl_enabled", True)
            if ul_enabled is None:
                ul_enabled = existing.get("ul_enabled", True)
            if priority is None:
                priority = existing.get("priority", "Normal")

        # Remove any existing old rules for the exact same target entity or process family
        to_delete = []
        for r_k, r_v in list(self.rules.items()):
            if r_k != rule_id and r_v.get("target_type", "").lower() == t_type_lower:
                rv_val = str(r_v.get("target_value", "")).strip().lower()
                if rv_val == t_val_str:
                    to_delete.append(r_k)
        for dk in to_delete:
            del self.rules[dk]

        r = {
            "id": rule_id,
            "name": name or f"{target_type.capitalize()}: {target_value or 'Global'}",
            "target_type": t_type_lower,
            "target_value": target_value,
            "dl_limit": dl_limit or "0",
            "ul_limit": ul_limit or "0",
            "dl_enabled": True if dl_enabled is None else dl_enabled,
            "ul_enabled": True if ul_enabled is None else ul_enabled,
            "priority": priority,
            "enabled": enabled
        }
        self.rules[rule_id] = r
        self.save_rules()
        return r

    def delete_rule(self, rule_id: str) -> bool:
        """Delete a rule by ID."""
        if rule_id in self.rules:
            del self.rules[rule_id]
            self.save_rules()
            return True
        return False

    def toggle_rule(self, rule_id: str, enabled: bool = None) -> bool:
        """Toggle or explicitly set rule enabled state."""
        if rule_id in self.rules:
            if enabled is None:
                self.rules[rule_id]["enabled"] = not self.rules[rule_id]["enabled"]
            else:
                self.rules[rule_id]["enabled"] = enabled
            self.save_rules()
            return True
        return False

    def get_all_rules(self) -> dict:
        return self.rules

    def get_enabled_rules(self) -> dict:
        return {r_id: r for r_id, r in self.rules.items() if r.get("enabled", True)}
