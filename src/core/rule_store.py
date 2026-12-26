"""Persistent Rule Store for BandwidthLimiter.

Saves, loads, and manages user bandwidth limit rules. State lives in a
root-owned directory (/var/lib/bandwidth-limiter) written only by the
privileged daemon. Writes are atomic (temp file + os.replace) and every entry
is validated on load, so a single corrupt record can no longer wipe all rules.
"""

import json
import logging
import os
import tempfile
import threading
import time

from src.core.paths import LEGACY_RULES_FILE, RULES_FILE

logger = logging.getLogger("bandwidth_limiter.rule_store")

SCHEMA_VERSION = 1
VALID_TARGET_TYPES = {"process", "user", "global"}
VALID_PRIORITIES = {"high", "normal", "low"}


def _coerce_bool(value, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in ("true", "1", "yes", "on")
    if value is None:
        return default
    return bool(value)


def _validate_rule(raw, key: str):
    """Return a normalized rule dict, or None if the entry is unusable."""
    if not isinstance(raw, dict):
        logger.warning("Dropping rule entry %r: not an object", key)
        return None

    rule_id = raw.get("id")
    if not isinstance(rule_id, str) or not rule_id.strip():
        if isinstance(key, str) and key.strip():
            rule_id = key.strip()
        else:
            logger.warning("Dropping rule entry %r: missing id", key)
            return None

    target_type = str(raw.get("target_type", "")).strip().lower()
    if target_type not in VALID_TARGET_TYPES:
        logger.warning("Dropping rule %r: invalid target_type %r", rule_id, raw.get("target_type"))
        return None

    target_value = str(raw.get("target_value", "") or "").strip()
    if target_type != "global" and not target_value:
        logger.warning("Dropping rule %r: empty target_value for type %r", rule_id, target_type)
        return None

    priority = str(raw.get("priority", "Normal") or "Normal").strip().title()
    if priority.lower() not in VALID_PRIORITIES:
        priority = "Normal"

    dl_limit = str(raw.get("dl_limit", "0") or "0").strip() or "0"
    ul_limit = str(raw.get("ul_limit", "0") or "0").strip() or "0"

    return {
        "id": rule_id,
        "name": str(raw.get("name", "") or "").strip() or f"{target_type.capitalize()}: {target_value or 'Global'}",
        "target_type": target_type,
        "target_value": target_value,
        "dl_limit": dl_limit,
        "ul_limit": ul_limit,
        "dl_enabled": _coerce_bool(raw.get("dl_enabled"), True),
        "ul_enabled": _coerce_bool(raw.get("ul_enabled"), True),
        "priority": priority,
        "enabled": _coerce_bool(raw.get("enabled"), True),
    }


class RuleStore:
    def __init__(self, config_path: str = None):
        self.config_path = config_path or RULES_FILE
        self._lock = threading.RLock()
        self.rules = {}
        self.load_rules()

    def _read_rules_file(self, path: str):
        """Parse a rules file. Returns (rules_dict, ok, dropped_count).

        On a corrupt file the content is backed up next to the original and
        an empty rule set is returned, so user data is never silently lost.
        """
        if not os.path.exists(path):
            return {}, True, 0

        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception as e:
            backup = f"{path}.corrupt-{int(time.time())}"
            try:
                os.replace(path, backup)
                logger.error("Rules file %s is corrupt (%s); backed up to %s and starting empty", path, e, backup)
            except Exception as be:
                logger.error("Rules file %s is corrupt (%s) and could not be backed up (%s)", path, e, be)
            return {}, False, 0

        rules = {}
        if isinstance(data, dict) and isinstance(data.get("rules"), dict):
            # New envelope format: {"schema_version": N, "rules": {...}}
            data = data["rules"]
        if isinstance(data, dict):
            items = list(data.items())
        elif isinstance(data, list):
            items = [(f"rule_{i}", r) for i, r in enumerate(data)]
        else:
            logger.error("Rules file %s has unexpected top-level type %s", path, type(data).__name__)
            return {}, False, 0

        for key, raw in items:
            rule = _validate_rule(raw, key)
            if rule is not None:
                rules[rule["id"]] = rule

        dropped = len(items) - len(rules)
        if dropped:
            logger.warning("Dropped %d invalid rule entries from %s", dropped, path)
        return rules, True, dropped

    def load_rules(self) -> dict:
        """Load and validate rules, migrating from the legacy project config once."""
        with self._lock:
            rules, ok, dropped = self._read_rules_file(self.config_path)
            migrated = dropped > 0

            if not rules and os.path.abspath(self.config_path) == os.path.abspath(RULES_FILE):
                if os.path.exists(LEGACY_RULES_FILE):
                    legacy_rules, _, _ = self._read_rules_file(LEGACY_RULES_FILE)
                    if legacy_rules:
                        logger.info("Migrating %d rules from legacy %s", len(legacy_rules), LEGACY_RULES_FILE)
                        rules = legacy_rules
                        migrated = True

            # Automatically purge legacy numeric PID target rules.
            stale_ids = [
                rk for rk, rv in rules.items()
                if rv.get("target_type") == "process" and str(rv.get("target_value", "")).strip().isdigit()
            ]
            for sid in stale_ids:
                del rules[sid]
                migrated = True

            self.rules = rules
            logger.info("Loaded %d rules from %s", len(self.rules), self.config_path)

            if migrated or not os.path.exists(self.config_path):
                self._save_rules_unlocked()
            return self.rules

    def _save_rules_unlocked(self) -> bool:
        dir_name = os.path.dirname(self.config_path) or "."
        tmp_path = None
        try:
            os.makedirs(dir_name, exist_ok=True)
            fd, tmp_path = tempfile.mkstemp(prefix=".rules-", suffix=".tmp", dir=dir_name)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump({"schema_version": SCHEMA_VERSION, "rules": self.rules}, f, indent=2)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_path, self.config_path)
            tmp_path = None
            try:
                dir_fd = os.open(dir_name, os.O_DIRECTORY)
                try:
                    os.fsync(dir_fd)
                finally:
                    os.close(dir_fd)
            except Exception:
                pass
            logger.info("Saved %d rules to %s", len(self.rules), self.config_path)
            return True
        except Exception as e:
            logger.error("Failed to save rules to %s: %s", self.config_path, e)
            return False
        finally:
            if tmp_path and os.path.exists(tmp_path):
                try:
                    os.unlink(tmp_path)
                except Exception:
                    pass

    def save_rules(self) -> bool:
        with self._lock:
            return self._save_rules_unlocked()

    def add_or_update_rule(self, rule_id: str, target_type: str, target_value: str,
                           dl_limit: str = None, ul_limit: str = None,
                           dl_enabled: bool = None, ul_enabled: bool = None,
                           priority: str = "Normal", enabled: bool = True,
                           name: str = "") -> dict:
        """Add or update a rule, preserving previously set rates when toggling.

        Returns the stored rule; callers must use ``rule["id"]`` because a
        new rule targeting an existing entity reuses that entity's rule id.
        """
        with self._lock:
            t_type = str(target_type or "process").strip().lower()
            t_val = str(target_value or "").strip()
            t_val_low = t_val.lower()

            existing = self.rules.get(rule_id)
            if existing is None and t_type != "global":
                for r_v in self.rules.values():
                    if (r_v.get("target_type") == t_type
                            and str(r_v.get("target_value", "")).strip().lower() == t_val_low):
                        existing = r_v
                        rule_id = r_v.get("id", rule_id)
                        break
            elif existing is None and t_type == "global":
                for r_v in self.rules.values():
                    if r_v.get("target_type") == "global":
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
                if not name:
                    name = existing.get("name", "")

            # Remove any other rules for the exact same target entity.
            to_delete = [
                rk for rk, r_v in self.rules.items()
                if rk != rule_id and r_v.get("target_type") == t_type
                and (t_type == "global" or str(r_v.get("target_value", "")).strip().lower() == t_val_low)
            ]
            for dk in to_delete:
                del self.rules[dk]

            rule = _validate_rule({
                "id": rule_id,
                "name": name,
                "target_type": t_type,
                "target_value": t_val if t_type != "global" else "",
                "dl_limit": dl_limit if dl_limit is not None else "0",
                "ul_limit": ul_limit if ul_limit is not None else "0",
                "dl_enabled": True if dl_enabled is None else dl_enabled,
                "ul_enabled": True if ul_enabled is None else ul_enabled,
                "priority": priority or "Normal",
                "enabled": enabled,
            }, rule_id)
            if rule is None:
                raise ValueError(f"Invalid rule data for target {t_type}:{t_val}")

            self.rules[rule["id"]] = rule
            self._save_rules_unlocked()
            return rule

    def delete_rule(self, rule_id: str) -> bool:
        with self._lock:
            if rule_id in self.rules:
                del self.rules[rule_id]
                self._save_rules_unlocked()
                return True
            return False

    def toggle_rule(self, rule_id: str, enabled: bool = None) -> bool:
        with self._lock:
            if rule_id in self.rules:
                if enabled is None:
                    self.rules[rule_id]["enabled"] = not self.rules[rule_id].get("enabled", True)
                else:
                    self.rules[rule_id]["enabled"] = bool(enabled)
                self._save_rules_unlocked()
                return True
            return False

    def get_all_rules(self) -> dict:
        with self._lock:
            return dict(self.rules)

    def get_enabled_rules(self) -> dict:
        with self._lock:
            return {rid: r for rid, r in self.rules.items() if r.get("enabled", True)}
