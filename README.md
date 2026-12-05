<p align="center"><img src="docs/logo.png" width="140" alt="OPC V7 logo"></p>

<h1 align="center">OPC V7</h1>
<p align="center"><b>Optimal Performance Cleaner</b> for Windows 10 and 11, and now Linux<br>by Bradley Williams</p>

OptiCore v2, OPC V6 and the RDP Toolkit bundled into one lightweight app. The Windows version is below. The Linux version is in [`linux/`](linux) and has [its own section](#linux).

Nothing to install. It runs on Windows PowerShell 5.1 and .NET Framework 4.8, which come with every copy of Windows 10 and 11, including current builds.

## Download and run

1. Grab `OPC-V7.zip` from [Releases](../../releases), or click **Code > Download ZIP**.
2. Unzip it anywhere.
3. Double-click `OPC-V7.exe` and click **Yes** on the administrator prompt.

**First run:** SmartScreen may say "Windows protected your PC" because the exe is not code-signed. Click **More info**, then **Run anyway**. To avoid that, right-click the zip, choose **Properties**, tick **Unblock**, then unzip.

If an antivirus blocks the launcher, double-click `Run-OPC-V7.cmd` instead. It starts the same app.

## What it does

| Page | What you get |
|---|---|
| **Overview** | Live CPU, memory, system drive and uptime. Drive space bars. One-click Quick clean, Recommended tune-up, Full OPC V6 run, and a System Restore shortcut. |
| **Optimizer** | Every OptiCore v2 and OPC V6 step as its own switch, grouped and labelled **Safe**, **Moderate** or **Advanced**. Presets: Quick clean, Recommended, OptiCore v2 classic, Full OPC V6. |
| **Remote Desktop** | Server side: see and switch RDP, NLA, the firewall rule and the service in one click, with this PC's IP addresses. Client side: connect by IP or name, custom port, full screen, all monitors, admin session, port test and recent hosts. |
| **Console** | Live progress and log for every run, with Stop. Each run is saved to `%LOCALAPPDATA%\OPCV7\logs`. |

Steps marked **SLOW** (SFC, DISM, Disk Cleanup, defrag) can take 10 to 40 minutes. Steps marked **RESTART** need a reboot to finish.

## Undoing changes

Keep **Create a restore point** switched on (it is part of Recommended and Full OPC V6). To roll back, go to **Overview > System Restore** and pick the point named *OPC V7 - before optimization*.

## Fixed since OPC V6

- V6 promised a restore point but never made one. V7 does.
- The standby memory purge sent the wrong command and lacked the privilege it needs, so it did nothing. Fixed.
- Telemetry scheduled tasks never actually disabled (missing trailing backslash on the task path). Fixed.
- "Pause updates for 7 days" only set one of the keys Windows reads. Now sets all of them.
- Ultimate Performance was duplicated on every run. Now created once.
- Registry tweaks failed silently when the key did not exist yet. Keys are created now.
- V6 set the execution policy to Bypass machine-wide. V7 never touches it.
- TCP chimney and NetDMA were removed from Windows 10/11, so those lines are gone, along with two tweaks that only set Windows defaults.
- Firewall reset, IP release, Windows.old removal, clearing event logs, disabling Windows Search and pausing updates were always on in V6. They are now opt-in **Advanced** steps with a clear warning. Event logs get backed up before clearing.

## Files

| File | Purpose |
|---|---|
| `OPC-V7.exe` | Launcher. Starts the app elevated with no console window. Has the script built in. |
| `OPC-V7.ps1` | The app itself (PowerShell + WPF). If it sits next to the exe, the exe runs this copy, so you can edit it directly. |
| `Run-OPC-V7.cmd` | Backup launcher. |
| `source/` | Launcher source (C#), icon and build script. |

## Good to know

- If you sign in as a standard user and type an admin password at the prompt, the per-user tweaks (visual effects, background apps, ads ID) apply to the admin account. Sign in as an admin to run those.
- Run **Release and renew IP** and **Reset Windows Firewall** at the machine, not over Remote Desktop. Both can drop your session.

## Linux

<p align="center"><img src="docs/linux-screenshot.png" width="820" alt="OPC V7 for Linux, Optimizer page"></p>

The same app rebuilt for Linux: one window with Overview, Optimizer, Remote Desktop and a live console. It works on Ubuntu, Debian, Mint, Pop!_OS, Zorin, elementary, Fedora, openSUSE, Arch, Manjaro and EndeavourOS, with GNOME, KDE Plasma, Cinnamon, XFCE or MATE.

It needs Python 3 and GTK 3 for Python, which nearly every desktop distro already has. If it says GTK is missing:

| Distro | Command |
|---|---|
| Ubuntu, Debian, Mint | `sudo apt install python3-gi gir1.2-gtk-3.0` |
| Fedora | `sudo dnf install python3-gobject gtk3` |
| Arch, Manjaro | `sudo pacman -S python-gobject gtk3` |

### Install

```sh
git clone https://github.com/shanesenbradz/Optimizing-Personal-Computer.git
cd Optimizing-Personal-Computer/linux
sudo ./install.sh --system
```

That puts it in `/opt/opc-v7` and adds **OPC V7** to your app menu. Use `./install.sh` without sudo to install for your account only, or just run `./opc-v7` from the folder to try it without installing. `--uninstall` removes it.

The system install is the safer one: the files are owned by root, so nothing running as you can change the code that later runs as root.

### How it asks for root

The window runs as you. When a run includes steps that need root, OPC starts one helper with `pkexec` and your desktop asks for your password once for the whole run. Steps tagged **No password** (browser caches, thumbnails, Trash, desktop animations and the reports) never leave your account. Stop waits for apt, dnf, pacman or zypper to finish their current command, because killing a package manager mid-install can break packages.

### What it does on Linux

| Group | Steps |
|---|---|
| **Cleanup** | Timeshift or Snapper snapshot first, old files in /tmp, package cache, crash reports, journal trim, thumbnails, browser caches (including Snap and Flatpak browsers), pip and npm caches, unused packages and old kernels, unused Flatpak runtimes and old Snap revisions, Trash |
| **Repair & Health** | Fix the package database, install all updates, SMART disk report, TRIM, failed services, firmware check (fwupd), print queue, font cache |
| **Memory & Power** | Drop file cache, swappiness, performance power profile, move swap back into RAM |
| **Services & Apps** | ModemManager and cups-browsed off, Bluetooth and Avahi off, Tracker or Baloo indexing off |
| **System Tweaks** | Desktop animations off, more inotify watchers, journal size cap, faster shutdown, shorter GRUB menu |
| **Network** | Flush DNS, TCP BBR, Wi-Fi power saving off, restart networking |
| **Privacy** | Apport, Whoopsie, ABRT, popcon and Ubuntu MOTD news off |
| **Reports** | Startup apps and slow boot services, biggest folders in your home |

Same labels as Windows: **Safe**, **Moderate** and **Advanced**, plus **Slow** and **Needs restart**. Presets: Quick clean, Recommended, Deep clean and Full tune-up (every Safe and Moderate step).

**Remote Desktop** turns this machine into an RDP server with xrdp (installs it, starts it, opens port 3389 in ufw or firewalld) so Windows Remote Desktop Connection can sign in to it. The client side connects out with FreeRDP or Remmina, with full screen, all monitors, admin session, port test and recent hosts.

### Undoing changes on Linux

Keep **Create a system snapshot** on (it is part of Recommended and Deep clean) and install Timeshift if you do not have it. Overview > Snapshots offers to install it. Every system tweak OPC makes lives in its own file, so deleting the file undoes it:

| Tweak | File |
|---|---|
| Swappiness, inotify, BBR | `/etc/sysctl.d/90-opc-v7.conf` |
| Journal size cap | `/etc/systemd/journald.conf.d/90-opc-v7.conf` |
| Faster shutdown | `/etc/systemd/system.conf.d/90-opc-v7.conf` and `user.conf.d/90-opc-v7.conf` |
| Wi-Fi power saving | `/etc/NetworkManager/conf.d/90-opc-v7-wifi.conf` |
| GRUB timeout | backup of `/etc/default/grub` saved in the logs folder |

Logs go to `~/.local/state/opcv7/logs`, settings to `~/.config/opcv7`.

### Linux files

| File | Purpose |
|---|---|
| `linux/opc-v7-linux.py` | The app itself (Python + GTK 3). One file. |
| `linux/opc-v7` | Launcher. Picks a Python that has GTK. |
| `linux/install.sh` | Installs to your app menu. `--system`, `--uninstall`. |
| `linux/opc-v7.png` | Icon. |

## License

Perpetual Free License. Free to use, share and distribute, forever. Provided as is, without warranty.
Copyright (c) Bradley Williams.
