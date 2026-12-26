#!/usr/bin/env python3
"""Detailed diagnostic: check conntrack marks, action stats, and cgroup state.

Usage:
    python3 diagnose.py [--interface IFACE]

Without --interface the default-route interface is detected automatically.
All commands are executed with list arguments (never through a shell).
"""
import argparse
import os
import re
import subprocess
import sys


def run(cmd):
    """Run a command and return combined stdout+stderr."""
    try:
        r = subprocess.run(cmd, capture_output=True, text=True)
    except FileNotFoundError:
        return f"(command not found: {cmd[0]})"
    return (r.stdout + r.stderr).strip()


def detect_interface():
    out = run(["ip", "route", "show", "default"])
    m = re.search(r"dev\s+(\S+)", out)
    return m.group(1) if m else None


def main():
    parser = argparse.ArgumentParser(description="Bandwidth Limiter diagnostics")
    parser.add_argument("--interface",
                        help="network interface to inspect (auto-detected by default)")
    args = parser.parse_args()

    iface = args.interface or detect_interface()
    if not iface:
        print("Could not detect the default interface; pass --interface IFACE")
        sys.exit(1)
    print(f"=== Using interface: {iface} ===")

    print("\n=== 1. /proc/net/nf_conntrack entries with NON-ZERO marks ===")
    try:
        with open("/proc/net/nf_conntrack") as f:
            lines = f.readlines()
        marked = [l.strip() for l in lines if "mark=" in l and "mark=0 " not in l]
        print(f"Total conntrack entries: {len(lines)}")
        print(f"Entries with non-zero mark: {len(marked)}")
        for l in marked[:15]:
            print(f"  {l}")
    except Exception as e:
        print(f"Error reading nf_conntrack: {e}")

    print(f"\n=== 2. tc -s filter show on {iface} ingress (connmark action stats) ===")
    print(run(["tc", "-s", "filter", "show", "dev", iface, "parent", "ffff:"]))

    print("\n=== 3. tc -s filter show on ifb0 (fw filter stats) ===")
    print(run(["tc", "-s", "filter", "show", "dev", "ifb0"]))

    print("\n=== 4. nftables rules with counters ===")
    print(run(["nft", "list", "chain", "inet", "bandwidth_limiter", "upload"]))

    print("\n=== 5. Active Bandwidth Limiter cgroups and their PIDs ===")
    base = "/sys/fs/cgroup/bandwidth_limiter"
    try:
        entries = sorted(os.listdir(base))
        if not entries:
            print("  (cgroup directory is empty)")
        for entry in entries:
            procs_file = os.path.join(base, entry, "cgroup.procs")
            if os.path.isfile(procs_file):
                with open(procs_file) as f:
                    pids = [l.strip() for l in f if l.strip()]
                print(f"  {entry}: {len(pids)} process(es) {pids[:5]}")
    except FileNotFoundError:
        print("  (no cgroup directory yet)")

    print(f"\n=== 6. GRO/GSO status on {iface} ===")
    out = run(["ethtool", "-k", iface])
    pattern = re.compile(r"generic-receive-offload|generic-segmentation-offload|tcp-segmentation-offload")
    lines = [l.strip() for l in out.splitlines() if pattern.search(l)]
    print("\n".join(f"  {l}" for l in lines) if lines else f"  {out}")

    print("\n=== 7. Kernel module info ===")
    out = run(["lsmod"])
    module_re = re.compile(r"^(act_connmark|act_ct|cls_fw|ifb)\b")
    lines = [l for l in out.splitlines() if module_re.match(l)]
    print("\n".join(f"  {l}" for l in lines) if lines else "  (none of the expected modules are loaded)")


if __name__ == "__main__":
    main()
