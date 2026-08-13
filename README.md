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
- **Ingress Download Policing**: Uses Linux `tc` HTB rate classes on an `ifb0` virtual interface combined with `connmark` connection tracking to safely shape incoming traffic.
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

## How to Use (Important Workflow)

Bandwidth Limiter works by inspecting and tagging network connections when they are first established. Because of how the Linux kernel tracks connections, **limits are only applied to *new* connections established after a rule is enabled**.

If you want to throttle an active, ongoing download in applications like Firefox, Google Chrome, or LM Studio, follow this workflow:

1. **Find the App**: Locate the application (e.g., `firefox`) in the *Processes & Connections* tab.
2. **Enable the Limit**: Double-click the app or toggle its switch to set and enable your desired Download/Upload limits.
3. **Interrupt the Connection**: Go to the application and force it to open a new connection.
   - *For Web Browsers (Firefox/Chrome)*: **Pause** the active download, wait a few seconds, and click **Resume**.
   - *For other apps*: Restart the download or temporarily restart the application itself.
4. **Result**: When the download resumes, it will negotiate a brand-new connection with the server. Bandwidth Limiter will instantly catch this new connection and enforce your requested limits!

All enabled rules are persistent and will automatically apply to any future connections made by that application.

---

## Monitoring Quirks (Per-Process Stats)

Bandwidth Limiter uses a **dual-tracking system** to monitor per-process network speeds, which you should be aware of:

**1. Unmanaged Applications (No limits applied)**
To avoid the massive performance overhead of running an eBPF packet sniffer on your entire system, Bandwidth Limiter uses a lightweight IO heuristic to approximate network speeds for normal, unmanaged processes. It reads the Linux `read_chars` and `write_chars` kernel system call counters. 
Because downloading a file from the internet involves reading from a network socket (a system call), this accurately tracks your network speed! However, because these counters track *all* system calls, they cannot differentiate between a process downloading a file from the internet and a process reading a massive file directly off your local SSD. Therefore, heavy local disk activity or local IPC will occasionally register as "network traffic" in the per-process table for unmanaged apps. Furthermore, apps that use memory-mapped files (`mmap`) for media caching (like Firefox streaming 4K video) may under-report their bandwidth in this unmanaged state.

**2. Managed Applications (Limit currently applied)**
The moment you enable a bandwidth limit on an application, it is dynamically moved into a dedicated kernel `cgroup` and bound to a Linux Traffic Control (`tc`) firewall class. Once managed, the background daemon completely abandons the IO heuristic and instead mathematically extracts **flawless, hardware-level packet byte-counters directly from the kernel's firewall subsystem** for that specific app. 
This means that for managed applications, the per-process bandwidth shown in the GUI is **100% scientifically perfect**, ignores all local disk activity, flawlessly tracks complex video streams, and perfectly matches the global graph at the top of the screen!

*(Note: The global graph at the top of the screen monitors the physical network interface directly and is always 100% accurate).*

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
