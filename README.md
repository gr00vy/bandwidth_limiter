# Bandwidth Limiter for Linux

**Bandwidth Limiter** is a GUI-driven per-application network bandwidth and rate limiting utility designed for Linux (built for Ubuntu 24.04 and modern GTK4/Libadwaita desktop environments).

![Bandwidth Limiter](screenshot01.png)

---

## Motivation
On Windows, applications like **NetLimiter** make it simple to monitor real-time network traffic per application and cap download/upload speeds on demand. On Linux (specifically Ubuntu 24.04), achieving per-application bandwidth shaping traditionally required complex manual terminal commands mixing `tc`, `iptables`, `nftables`, or cgroups.

This project was built to bring a native, modern, **NetLimiter-like user experience** to Ubuntu 24.04.

---

## Features

- **Modern GTK4 / Libadwaita Interface**: Sleek dark mode GUI with process tree table, real-time throughput graphs, and persistent rule manager.
- **Egress Upload Shaping**: Uses Linux `tc` HTB (Hierarchical Token Bucket) rate classes and `nftables` `socket cgroupv2` packet marking on `output` hooks.
- **Ingress Download Policing**: Uses native `BPF_CGROUP_INET_INGRESS` eBPF token-bucket programs attached to `cgroup v2` paths for direct, zero-IFB download rate policing.
- **Interactive Toggles & Local Persistence**: Double-click any process or check its `Enabled` toggle to apply or remove bandwidth limits instantly without losing your configured speed settings.
- **Privileged Background Daemon**: Architecture separates the unprivileged GTK GUI from a privileged background daemon running over Unix domain sockets.

---

## Installation & Usage

### 1. Requirements
Ensure system dependencies (BCC eBPF, GTK4, Libadwaita, and Python 3) are installed:
```bash
sudo apt update
sudo apt install -y python3-gi python3-gi-cairo libadwaita-1-0 bpfcc-tools python3-bpfcc linux-headers-$(uname -r)
```

### 2. Running Locally
Run the launcher script directly from the project folder:
```bash
./run.sh
```

### 3. Stopping the Background Daemon
To stop the background daemon and remove all active kernel bandwidth limits without uninstalling the app:
```bash
./stop_daemon.sh
```

### 4. Installing Desktop Shortcut
To add a launcher icon to your desktop application menu:
```bash
./install_desktop.sh
```

---

## Configuration Storage

All persistent user rules are saved locally inside the main project directory at:
```
config/rules.json
```

---

## Uninstall & Cleanup

To remove the desktop application shortcut and tear down all background daemon processes, kernel traffic control qdiscs, `nftables` tables, eBPF programs, and cgroup directories:
```bash
./uninstall.sh
```
