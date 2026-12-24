# LSX-VE — Linux Server eXtended – Virtualization Environment

LSX-VE is a bare-metal hypervisor appliance built on Rocky Linux 9 with KVM/QEMU and
libvirt. You install it from its own ISO, it boots to a local text console that shows the
management address, and you run it from a browser at `https://<management-ip>/`. The
workflow is modelled on VMware ESXi. The management stack is written from scratch for this
project. It does not use Cockpit, Webmin or any other generic server panel.

![Host dashboard](docs/images/host-dashboard.png)

*Host client: host summary with hardware, configuration, VM counts, health and live CPU/memory
charts, plus the recent tasks panel.*

![Virtual machine summary](docs/images/vm-summary.png)

*Virtual machine page in the vSphere layout: icon toolbar, tabs, guest OS console preview,
QEMU guest agent details, usage, VM hardware and related objects.*

> The screenshots show the real web console (`web/dist`) served with sample inventory data.

## Highlights

- **Own installer ISO** for UEFI firmware (legacy BIOS boots only to a "UEFI required" notice), memtest86+ in the boot menu, with a fixed GPT + ext4 layout. Disks are erased only after you type the device name.
- **Local console (DCUI)** on tty1 with the management address, F2 configuration and network rollback.
- **ESXi-style web console** built with React and TypeScript. It covers VMs (wizard, snapshots, clones, templates, OVA import/export, noVNC), LXC and Docker containers, datastores, virtual switches and port groups, alarms and RBAC.
- **Safe by design.** Each request runs only through an allow-listed set of operations, and no shell is reachable from the browser. Network changes run inside NetworkManager checkpoints with automatic rollback. libvirt and QEMU are reachable only on local sockets.
- **Laptop-friendly host:** the host never suspends, ignores the lid and turns off the console display after 10 minutes.

## Requirements

- x86_64 CPU with Intel VT-x or AMD-V. Nested virtualization works on VMware Workstation/ESXi.
- At least 12 GiB RAM and a disk of at least 265 GiB.
- One wired network adapter for management.

## Architecture

![LSX-VE architecture](docs/images/architecture.svg)

## What you get

| Area | Implemented |
|---|---|
| Installer | Its own boot menus (hybrid USB/DVD image; installs only on UEFI firmware, every install entry checks it and legacy BIOS gets a "UEFI required" notice; memtest86+ entry, also in the installed host's GRUB, which keeps the installer's colours). Default: the graphical installer, rebranded as LSX-VE, with a fixed GPT + ext4 disk layout (1 `/boot` 1 GiB, 2 swap 1 GiB, 3 ISO library 32 GiB, 4 LSX-VE logs 250 MiB, 5 EFI system partition, 6 root = rest and last so it can be grown, holding `datastore1`; the disk is chosen and confirmed by typing its name before the GUI starts); the web account is `admin` with the root password. Alternative "text mode": an interactive installer checks the hardware and virtualization support. It asks for the disk and erases it only after you type the device name. It also asks for the management NIC (DHCP/static, VLAN, IPv6), host name, time zone/NTP and the administrator account. Same fixed disk layout. |
| First boot | `lsxve-init` loads KVM, prepares directories and SELinux labels, and generates the TLS certificate. It starts libvirt and writes the console banner. `lsxve-agent` moves the management NIC onto bridge `br0` (IP settings and MAC kept, automatic rollback). The API imports the administrator account and creates the default datastore, the ISO library and the virtual network `default`, **bridged to `br0`**: VMs and containers get their addresses from your physical network. There is no NAT network. |
| Local console (tty1) | A status screen with version, host name, URL, IPv4/IPv6, NIC link state, CPU/RAM, hypervisor and service health. **F2** asks for the root password and then offers: management network (with automatic rollback), network test, host name, restart management agents, SSH, web admin password reset, lockdown mode, View Support Information (serial number, UUID, TLS certificate thumbprint), logs, diagnostics, reboot/shutdown. The status screen shows maintenance and lockdown mode. Kernel messages go to Alt+F12 and the live system log to Alt+F11, so the status screen stays clean. |
| Web console | Host dashboard, live charts, VM inventory and a 6-step VM wizard (OS profile, ISO, CPU/RAM, disks and bus, NICs, BIOS/UEFI, Secure Boot, vTPM, boot order). Also: VM power, edit, clone, template, snapshots, delete, and a noVNC console. Edit settings covers CPU and memory hot add, serial ports (output to a datastore file), resource allocation (CPU shares Low/Normal/High/custom, CPU limit in MHz, reserve all memory, per-disk IOPS and MB/s limits), disk extend, video card model and memory, GPU passthrough (with the card's audio function, an option to hide the hypervisor and a custom VBIOS upload), PCI and USB passthrough, CD/DVD media from the ISO library or a physical CD/DVD drive of the host, a sound card whose output the web console plays in the browser, and per-VM autostart options. **Install LSX-VE Guest Tools** mounts an ISO with the VirtIO drivers and the QEMU guest agent; **Export to OVA** writes an OVF 1.0 package with stream-optimized VMDK disks. The VM page follows the vSphere layout: an icon toolbar with Actions, the tabs Summary / Monitor / Configure / Datastores / Networks / Snapshots, and Summary tiles (console preview, VM details with QEMU guest agent data such as DNS name, guest OS and IPs, usage in MHz/GB, VM hardware, related objects, notes, snapshots). |
| LXC containers | System containers with LXC 4.0 (from EPEL 9): create from an image of images.linuxcontainers.org (downloaded by the host over HTTPS with certificate verification) or from a rootfs tarball in the ISO library. Unprivileged by default, CPU and memory limits, bridge networking (DHCP or static IPv4), root password, autostart, start/shut down/restart/freeze/stop, clone, snapshots, delete and a browser terminal console (xterm.js). |
| Docker containers | Application containers from Docker Hub or any other registry, run by Podman (no Docker daemon): published ports, volumes and datastore directories, environment variables, CPU and memory limits, restart policy, log, shell, edit and image update with automatic return to the previous container on failure, image and volume management. |
| Storage | Datastores (directory, NFS, LVM, iSCSI), a datastore browser with upload/download, **Import VM** (OVA, OVF, VMDK, VHD(X), VDI, qcow2, raw - converted to qcow2) and **Register VM** (use an existing qcow2/raw disk in place), an ISO library with streaming upload, physical disks with SMART, and guarded disk formatting (XFS/ext4/LVM) that requires the device name to be typed. Filesystem and LVM views. |
| Backup | Backups of VMs (while they run) and LXC containers to an [LSX-VE Backup Server](https://github.com/thangarys123/lsx-bs) (LSX-BS), added as a datastore of the type *Backup server*. Deduplicated transfer over LBTP (TLS, pinned certificate), backup jobs with schedule and retention, restore as a new machine or in place of the old one. |
| Networking | Physical adapters and host connections (edit IPv4/IPv6/MTU), plus bridges, VLANs and bonds. Every change runs inside a NetworkManager checkpoint and is rolled back automatically unless you confirm it. **Virtual switches and port groups with VLAN IDs** (802.1Q tagging on the switch uplink); bonds and custom MTUs are carried over to the management bridge. Virtual networks: NAT, routed, isolated, bridge. |
| Admin tools | `htop`, `mc`, `nano`, `net-tools`, `nload` and `epel-release` are installed; `vim` is not. |
| Host | Host name, DNS, NTP/time zone, SSH, root password, firewall, allow-listed services, certificate import/regeneration, users and roles (RBAC), reboot/shutdown. **Maintenance mode**, ordered VM **autostart/autostop** (order, delays, stop action), **remote syslog**, **SNMP v2c** agent, **power policy** (tuned), **lockdown mode** (normal/strict), account lockout policy, **support bundle** download. |
| Monitoring | Performance history (host and per-VM, kept on the server), per-VM utilisation, sensors, PCI devices, **alarms** (host CPU/memory, datastore usage, uplink redundancy, VM CPU, VM crashed, hypervisor, certificate expiry - with thresholds and acknowledge), events, tasks with progress, journal viewer, audit log. |

## Repository layout

```
src/lsxve/          Python backend (stdlib + libvirt-python + dbus)
  api/              HTTPS/WebSocket server, auth/RBAC, REST routes, admin CLI
  agent/            privileged host agent (allow-listed operations)
  hv/               libvirt driver + domain/pool/network XML
  host/             hardware detection, metrics, root operations
  backup/           backups to LSX-BS: LBTP client, NBD client, worker processes
  core/             boot-time host initialisation (lsxve-init)
  dcui/             local text console (lsxve-dcui, curses)
  common/           config, logging, validation, safe subprocess, DB
web/                React + TypeScript web console (Vite)
packaging/          systemd units, sysusers/tmpfiles, polkit, firewalld, install script
installer/          kickstarts (graphical ks.cfg.in, text ks-text.cfg.in), text installer (%pre), Anaconda drop-in + CSS
build/              ISO build: build.py, repotool.py (RPM closure), fatimg.py
tests/              smoke_api.py (live API), test_units.py, test_docker.py (with fake_podman.py),
                    test_backup.py (with fake_nbd.py; needs ../lsx-ve-bs), verify_iso.py
docs/               architecture, building, installation, security, QA, limitations
```

## Quick start

* **Build the ISO:** see [docs/BUILDING.md](docs/BUILDING.md).
  ```
  python -m pip install pycdlib
  cd web && npm ci && cd ..
  python build/build.py
  python tests/verify_iso.py dist/LSX-VE-1.0.0-x86_64.iso
  ```
* **Install a host:** see [docs/INSTALLATION.md](docs/INSTALLATION.md).
* **Develop without a hypervisor:** `LSXVE_DEV=1 LSXVE_DEV_ADMIN_PASSWORD='Dev-Passw0rd!' python -m lsxve.api.app`
  from `src/`, then `npm run dev` in `web/` (see [docs/BUILDING.md](docs/BUILDING.md#development-mode)).

Further reading: [Architecture](docs/ARCHITECTURE.md) · [Security](docs/SECURITY.md) ·
[QA report](docs/QA.md) · [Known limitations](docs/LIMITATIONS.md) · [Changelog](CHANGELOG.md)

## Licensing

LSX-VE is free software: you can redistribute it and/or modify it under the terms of the
**GNU General Public License, version 2** (GPL-2.0-only) as published by the Free Software
Foundation. It is distributed in the hope that it will be useful, but WITHOUT ANY WARRANTY;
without even the implied warranty of MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See
[LICENSE](LICENSE) for the full text. Every source file carries
`SPDX-License-Identifier: GPL-2.0-only`.

Copyright (C) 2026 The LSX-VE authors.

The ISO also carries unmodified Rocky Linux packages and boot loaders under their own licenses (see
`LICENSE`, `EULA` and `COMMUNITY-CHARTER` on the media). The web console bundles React (MIT) and
noVNC (MPL-2.0), both compatible with distribution alongside GPL-2.0 code.
