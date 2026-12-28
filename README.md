# Bandwidth Limiter for Linux

**Bandwidth Limiter** is a GUI-driven per-application network bandwidth and rate limiting utility designed for Linux (built for Ubuntu 24.04 and modern GTK4/Libadwaita desktop environments).

![Bandwidth Limiter](screenshot01.png)

---

## Motivation

On Windows, applications like **NetLimiter** make it simple to monitor real-time network traffic per application and cap download/upload speeds on demand. On Linux (specifically Ubuntu 24.04), achieving per-application bandwidth shaping traditionally required complex manual terminal commands mixing `tc`, `iptables`, `nftables`, or cgroups.

This project was built to bring a native, modern, **NetLimiter-like user experience** to Ubuntu 24.04.

---

## Features

- **Modern GTK4 / Libadwaita Interface**: Dark mode GUI with process table, real-time throughput graphs, and persistent rule manager.
- **Global Limit**: A single download/upload cap for *all* traffic through the active network interface. Implemented with an interface-level HTB class, it applies to existing connections too — no need to restart downloads.
- **Egress Upload Shaping**: Uses Linux `tc` HTB (Hierarchical Token Bucket) rate classes and `nftables` `socket cgroupv2` packet marking on `output` hooks.
- **Ingress Download Policing**: Uses Linux `tc` HTB rate classes on an `ifb0` virtual interface combined with `connmark` connection tracking to shape incoming traffic.
- **Interactive Toggles & Local Persistence**: Double-click any process or check its `Enabled` toggle to apply or remove bandwidth limits instantly without losing your configured speed settings.
- **Privileged Background Daemon**: Architecture separates the unprivileged GTK GUI from a privileged background daemon started on demand over a Unix domain socket. The daemon is **not** a permanent system service: it runs only while you use the app and is stopped from the GUI or via `stop_daemon.sh`.

---

## Installation & Usage

### 1. Requirements

System dependencies (`tc`/`ip` from iproute2, `nft`, GTK4, Libadwaita, Python 3):

```bash
sudo apt update
sudo apt install -y python3-gi python3-gi-cairo libadwaita-1-0 iproute2 nftables
```

The `ifb` kernel module is required for download shaping (it is part of the standard Ubuntu kernel; the daemon loads it automatically). Python dependencies (`psutil`) are installed automatically into a local `.venv` on first run.

### 2. Running Locally

Run the launcher script directly from the project folder:

```bash
./run.sh
```

The launcher runs as your normal user, creates the virtual environment, and starts the privileged daemon through `pkexec` (or `sudo` as a fallback) only when it is not already running. You will be asked for administrator credentials once per daemon start.

### 3. Stopping the Background Daemon

To stop the daemon and remove all active kernel bandwidth limits:

```bash
./stop_daemon.sh
```

Or use the "Close & Stop Daemon" option in the GUI's exit dialog. Closing the GUI with "Close GUI (Leave Daemon)" keeps the daemon and its limits running.

### 4. Installing Desktop Shortcut

To add a launcher icon to your desktop application menu:

```bash
./install_desktop_shortcut.sh
```

---

## How to Use (Important Workflow)

### Per-application limits

Per-application limits work by tagging network connections when they are first established. Because of how Linux connection tracking works, **per-application limits are only applied to new connections established after a rule is enabled**.

If you want to throttle an active, ongoing download in applications like Firefox, Google Chrome, or LM Studio, follow this workflow:

1. **Find the App**: Locate the application (e.g., `firefox`) in the *Processes & Connections* tab.
2. **Enable the Limit**: Double-click the app or toggle its switch to set and enable your desired Download/Upload limits.
3. **Interrupt the Connection**: Go to the application and force it to open a new connection.
   - *For Web Browsers (Firefox/Chrome)*: **Pause** the active download, wait a few seconds, and click **Resume**.
   - *For other apps*: Restart the download or temporarily restart the application itself.
4. **Result**: When the download resumes, it negotiates a brand-new connection that Bandwidth Limiter classifies and throttles.

All enabled rules are persistent and are re-applied automatically whenever the daemon starts. Note that the daemon itself must be running: after a reboot, launch the app once to re-apply your rules.

### Global limit

The global limit caps **all** traffic through the currently active network interface (upload on the physical interface, download via the `ifb0` shaping path). Because it is enforced by an interface-level HTB class rather than per-connection marking, it also throttles connections that are already established — including command-line downloads.

Limitations:

- The global limit covers the interface selected at daemon start (the default-route interface). Traffic on other interfaces (a second NIC, a VPN tunnel, USB tethering) is not limited.
- Loopback traffic is never limited.
- Download shaping depends on the `ifb0` redirect path; some Wi-Fi drivers/offload configurations may need `./diagnose.py` to investigate.

---

## Monitoring Notes (Per-Process Stats)

Bandwidth Limiter uses a **two-mode system** to monitor per-process network speeds:

**1. Unmanaged Applications (No limits applied)**

To avoid the overhead of tracking every process, Bandwidth Limiter approximates speeds for unmanaged processes from the Linux `read_chars`/`write_chars` kernel counters. Downloading from the internet involves reading from a network socket, so this approximates network speed — but these counters also count local disk reads and IPC, so heavy disk activity can show up as "network traffic", and apps that use `mmap` for media caching (like Firefox streaming video) may under-report.

**2. Managed Applications (Limit currently applied)**

When a limit is enabled on an application, its processes are moved into a dedicated kernel `cgroup` and bound to `tc` HTB classes. For these applications the GUI shows the byte counters from the kernel traffic-control classes, which reflect exactly the traffic that passed through the shaping path. This is accurate for shaped traffic, but it counts what the shaper saw — it is not a measurement of the application's total network activity outside the shaped classes.

The global graph at the top of the screen monitors the physical network interface counters directly (excluding loopback and virtual interfaces).

---

## Configuration Storage

Persistent user rules are stored by the privileged daemon in a root-owned state directory:

```
/var/lib/bandwidth-limiter/rules.json
```

On first start after upgrading, rules are migrated automatically from the legacy in-project location (`config/rules.json`). The GUI never reads or writes that file directly; all changes go through the daemon.

---

## Uninstall & Cleanup

To remove the desktop shortcut and tear down all background daemon processes, kernel traffic control qdiscs, `nftables` tables, and cgroup directories:

```bash
./uninstall.sh
```

Your persistent rules in `/var/lib/bandwidth-limiter/` are kept; remove that directory manually if you no longer need them.

---

## Troubleshooting

`diagnose.py` inspects conntrack marks, `tc` filter statistics, nftables counters, active cgroups, and offload settings:

```bash
python3 diagnose.py            # auto-detects the default interface
python3 diagnose.py --interface eth0
```

### "Could not process rule: No such file or directory"

This kernel error means the nftables expressions used for per-application
rules (`socket cgroupv2` and `ct`) are unavailable because their kernel
modules (`nft_socket`, `nft_ct`) are not loaded. The daemon now loads these
modules automatically at startup and verifies them with a probe rule; if the
verification fails, startup aborts with an actionable message instead of
failing per-rule later. Manual fallback:

```bash
sudo modprobe nft_socket nft_ct
```

---

## License

This project is licensed under the **MIT + No Capture License (MITNC-1.1)**.

- SPDX identifier: `LicenseRef-MITNC-1.1`
- Full text: [LICENSE](LICENSE)

MITNC-1.1 is a **source-available** license, not an OSI Open Source license.
It permits using, copying, modifying, merging, publishing, distributing,
sublicensing and selling the work, with the exclusions in Section 2(a): text
and data mining rights are reserved, and rights are not granted to parties
that train or evaluate general-purpose AI models on third-party works while
keeping asymmetrically capped or gated public offerings. Every copy must keep
the copyright notice and the license text.
