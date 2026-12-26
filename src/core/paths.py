"""Shared filesystem paths for the launcher, privileged daemon, and GUI.

The daemon runs on demand (launched by run.sh through pkexec/sudo) and owns
all kernel state. Runtime files live in a root-owned directory under /run so
that no local user can pre-create or substitute them. Persistent rule state
lives under /var/lib and is written only by the root daemon.
"""

import os

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "../.."))

# On-demand privileged daemon runtime directory (root-owned, tmpfs).
RUNTIME_DIR = "/run/bandwidth-limiter"
SOCKET_PATH = os.path.join(RUNTIME_DIR, "daemon.sock")
PID_FILE = os.path.join(RUNTIME_DIR, "daemon.pid")
LOG_FILE = os.path.join(RUNTIME_DIR, "daemon.log")

# Persistent rule state, root-owned, written only by the daemon.
STATE_DIR = "/var/lib/bandwidth-limiter"
RULES_FILE = os.path.join(STATE_DIR, "rules.json")

# Legacy in-project rule location, migrated once on first daemon start.
LEGACY_RULES_FILE = os.path.join(PROJECT_ROOT, "config", "rules.json")
