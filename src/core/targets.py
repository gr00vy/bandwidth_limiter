"""Exact target matching shared by the daemon and the GUI.

Rules target a process by name, executable basename, or numeric PID. Matching
is exact (case-insensitive); substring matching previously conflated distinct
processes such as "chrome" and "chromedriver".
"""

import os


def normalize_target(target_value) -> str:
    return str(target_value or "").strip().lower()


def match_process(target_value, name: str = "", exe: str = "", pid=None) -> bool:
    """Return True if a process matches the rule target exactly.

    Numeric targets match the PID. Otherwise the target is compared against
    the process name, the executable basename, and the first whitespace token
    of the name (some process names carry arguments).
    """
    target = normalize_target(target_value)
    if not target:
        return False

    if target.isdigit():
        try:
            return pid is not None and int(pid) == int(target)
        except (TypeError, ValueError):
            return False

    name_l = normalize_target(name)
    exe_l = os.path.basename(str(exe or "")).lower()
    simple = name_l.split(" ")[0].strip() if name_l else ""
    return bool(target == name_l or target == exe_l or (simple and target == simple))
