# Changelog

All notable changes to LSX-VE. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/)
and the project uses [Semantic Versioning](https://semver.org/).

Versions before 1.0.0 were development builds of the ISO. They were not committed to git
separately, so they have no tags; 1.0.0 is the first tagged release (`v1.0.0`). Every version lists
what was verified. Unless a line says otherwise, a feature has been checked by unit tests, the API
smoke test, the dev-mode web UI and the ISO structure check, **not** on a real installed host.

## [Unreleased]

## [1.6.1] - 2026-12-24

Update **1.6.1** (build 20261224-2059): backups of virtual machines and LXC containers to an LSX-VE Backup Server (LSX-BS); VMs with a host CD/DVD drive or an adapter saved as bridge "default" start again; the boot menu says LSX-VE after kernel updates.

### Added
- **Backup servers.** *Storage > Datastores > New datastore* has the type *Backup server (LSX-BS over LBTP)*: paste the
  connection key of the backup server. Data travels with LBTP, the LSX Backup Transfer Protocol (TCP 8471, TLS, pinned
  certificate); only chunks the server does not have are sent.
- **Back up now** on the new tab *Backups* of every VM and LXC container. A running VM keeps running (libvirt pull backup,
  file systems flushed with the guest agent); a container stands still, or is shut down, while its files are read.
- **Backup jobs** (*Storage > Backup jobs*): schedule, all machines or selected ones, retention, read limit. A failed job
  raises the alarm *Backup job failed*.
- **Restore** as a new machine or in place of the existing one, to any datastore, with a network for each adapter
  (*Storage > Backups*, or the tab *Backups* of the machine). Backups can be protected, annotated and deleted there.
- API: `/api/v1/backup/...`, `/api/v1/vms/{uuid}/backups`, `/api/v1/containers/{name}/backups`.

### Fixed
- **VM does not start: "Driver 'host_cdrom' is not whitelisted".** A VM with a physical CD/DVD drive of the host could
  never be powered on: the QEMU of Rocky Linux 9 lacks that driver. The VM now reads the disc through a read-only loop
  device, attached at power on and released at power off. Without a disc the message says so.
- **VM does not start: "Cannot get interface MTU on 'default'".** Changing a network adapter of a running VM (also just its
  cable) saved the virtual network *default* as a host bridge of that name. The network is now recognised, and VMs that
  were already saved this way are corrected when LSX-VE starts and before power on.
- **Boot menu said *Rocky Linux* after a kernel update.** Every new kernel is now listed as LSX-VE, and the entries of
  older kernels show the installed version.

### Verified
- Unit tests, and backup and restore against a real LSX-BS server over TLS with stand-ins for libvirt, QEMU and LXC; the
  API smoke test; the web UI in dev mode. **Not verified** on a real host: no real VM or container has been backed up yet.
- The three fixes: unit tests, and the libvirt 11.10, util-linux 2.37 and kernel 5.14 sources. **Not verified** on a real host.

## [1.6.0] - 2026-12-23

Update **1.6.0** (build 20261223-0237): update channel Release or Beta on Manage > Update.

### Added
- **Update channel** on *Manage > Update*: **Release** (default) or **Beta**. With Beta the host also gets the versions
  published for testing, and every release; betas are marked **Beta**. Going back to Release does not downgrade: an
  installed beta stays until a newer release comes out. A host with its own `update_url` has no channels.
- API: `PUT /api/v1/host/update/channel`.

### Changed
- `build/publish.py` publishes to the beta channel (branch `beta`); `--release` publishes a release. A release raises
  the second number of the version, a beta the third.

### Verified
- Unit tests, the API smoke test, and the web UI in dev mode with a stand-in for GitHub: switching to Beta offers the
  beta, switching back does not. **Not verified** on a real host, nor with a beta really published.

## [1.5.0] - 2026-12-22

Update **1.5.0** (build 20261222-0228): Docker containers, next to the LXC containers.

### Added
- **Docker containers** (navigator: **Docker Containers**). They run with Podman from the Rocky Linux repositories, which
  uses the same images as Docker; there is no Docker daemon. Existing hosts get the package with the next host update.
  - Create a container from an image of Docker Hub or any other registry (optional registry login, used once and not
    saved): command, environment variables, CPU and memory limits, restart policy, published ports, volumes and
    directories of a datastore, NAT, host or no network. The download shows its progress in the task.
  - Start, stop, restart, pause, kill, log, a shell in the container, and delete.
  - Edit the settings, or update the container to the newest version of its image: the container is replaced by a new
    one with the same volumes. If the new one does not start, the previous one is put back.
  - Images (download, delete, delete unused) and volumes (list, delete).
  - Images, volumes and containers are stored in `/lsxve/datastores/datastore1/docker`.
- API: `/api/v1/docker/...`. The permissions are those of the LXC containers (`ct.*`). Environment variables and the
  command of a container are shown only to users with `ct.manage`, and are kept out of the log.

### Changed
- The navigator entry **Containers** is now **LXC Containers**.
- Maintenance mode also lists and stops running Docker containers.

Not possible yet: Docker Compose, building images, privileged containers and devices, an own address on the LAN. See
`docs/LIMITATIONS.md`.

### Verified
- Unit tests against a stand-in for Podman's API that follows the Podman 5.8 sources (`tests/test_docker.py`), the API
  smoke test, and the web console in dev mode with the same stand-in. **Not** yet run with a real Podman on a real host:
  package installation, the storage location with SELinux, networking and published ports, and the shell in a container.

## [1.4.6] - 2026-12-08

Update **1.4.6**: the bridged VM network no longer shows "setting up bridge" for ever after the host starts.

### Fixed
- After a start, DCUI ("VM network: setting up bridge...") and the web console (Networking: "Setting up the
  bridged VM network…") could show the bridge as being set up for ever, with no Retry. Some outcomes were never
  recorded: no default route within 90 seconds of the agent start (cable, DHCP or gateway not ready yet), a
  missing `nmcli`, or an error before the switch-over. The agent then did not try again until its next start.
  Every outcome is recorded now:
  - **waiting**: no default route yet. The reason is shown, and the agent tries again every minute without
    holding up other operations.
  - **failed / skipped**: shown with the reason, with Retry (F2 on the console).
  - an attempt that did not finish (agent stopped mid-way) is shown as failed after 15 minutes instead of
    "setting up".
- A bridge set up earlier that is not active after boot is activated again (`nmcli connection up br0`) and
  shown as **down** with Retry until it is. It is never converted a second time.
- DCUI says when lsxve-agent is not running instead of "setting up bridge".

Verified: unit tests (states, retry, reactivation of a configured bridge). **Not** yet run on a real host.

## [1.4.5] - 2026-12-08

ISO **1.4.5**: the installer no longer crashes when it is started from a USB stick.

### Fixed
- Installing from a USB stick on real hardware crashed after **Begin Installation** with an anaconda exception in
  `collect_language_requirements` (`dnf_base.sack.query()` on `langpacks-*`). The kickstart limits Anaconda to the
  chosen disk (`ignoredisk --only-use=<disk>`), and Anaconda then hid every other disk, including the USB stick
  with the installation media. It found no installation source ("Found no CD-ROM"), and because the
  Installation Source spoke was hidden, this error was silent until the package installation started with an
  empty package list. The disks of the installation media (USB stick, or the disk under a Ventoy /
  device-mapper copy) now stay in `--only-use`; nothing on them is formatted. Installing from a CD/DVD drive or a
  virtual CD in a VM was not affected.
- The **Installation Source** spoke of the graphical installer is visible again. If the source cannot be set up,
  Anaconda shows the error there and keeps Begin Installation disabled instead of crashing later.

Verified: unit tests and the ISO structure check (`tests/verify_iso.py`), and the cause was traced in the Anaconda
34.25 / blivet code of the Rocky Linux 9.9 install image. **Not** yet run on real hardware from a USB stick.

## [1.4.4] - 2026-12-04

Update **1.4.4** (build 20261204-1357): the web server closes the connection after a request whose body it did not read.

### Security
- The API web server answered some requests without reading their body (an unknown API address, 404 / 405; a
  body larger than allowed or sent to a web page, 413) and kept the connection open, so the body was read as the
  next request on it. A page on another site could use this to give the next request of a logged-in browser an
  answer of its choosing (client-side desync). The connection is now closed whenever a body was left unread.

### Verified
- Unit tests: a refused body is not read as a request and the connection closes; a read body keeps the connection
  for the next request (106 unit tests). Checked against the dev API before the fix (the inner request ran).
  **Not verified** on a host.

## [1.4.3] - 2026-12-03

Update **1.4.3** (build 20261203-2132): the login page shows a honeycomb pattern.

### Changed
- The decoration in the top-left corner of the login page is a honeycomb of translucent hexagons that thins
  out away from the corner, instead of triangles.

### Verified
- Dev web client: the login page; type check, web build. **Not verified** on a host.

## [1.4.2] - 2026-12-03

Update **1.4.2** (build 20261203-1613): the update progress bar moves while the Rocky Linux packages install.

The installation ISO stays 1.2.4. An update is installed by the release that is already on the host, so the
new progress shows from the update after 1.4.2 on.

### Fixed
- Manage > Update stood still at *Installing - 8%* for the whole Rocky Linux part of an update (dnf, often
  several minutes with a new kernel) and then jumped. dnf now runs without `-q` and the agent reads its output
  as it goes: repository metadata, each downloaded package (`3 / 52`), each transaction step and the verify
  step. The API reads that once a second (new agent call `host.rpm_progress`) and moves the task between 40 and
  75 %; the Rocky Linux row shows what dnf is doing, e.g. *downloading packages 12 / 52*. The bar never goes
  back. The same progress shows in the Management Console (Host > Updates reads the host's task).

### Verified
- Unit tests with real dnf output lines (download, transaction, cleanup, verify, two dnf runs) and the new
  streamed command runner (lines, error text, timeout, allow-list); 104 unit tests. **Not verified** on a real
  host.

## [1.4.1] - 2026-12-03

Update **1.4.1** (build 20261203-1555): a new login page for the host client.

The installation ISO stays 1.2.4.

### Changed
- The login page is a full-page layout instead of a centered card: the LSX-VE mark in the top-left corner, the
  form with its labels on the left, a divider, then "LSX-VE Host Client" with the product name and the host name,
  and a footer bar with a link to the documentation. On a narrow screen the product name goes above the form.

### Verified
- Dev-mode web UI: the page, a failed login message; type check. **Not verified** on a real installed host.

## [1.4.0] - 2026-12-02

Update **1.4.0** (build 20261202-2216): VMs move between hosts natively, powered off or live (while running), through the LSX-VE Management Console 1.2.0; the host summary shows the managing console and its address.

The installation ISO stays 1.2.4. Live migration has not been run on real hosts yet (see Verified).

### Added
- Migration API for the Management Console (`hypervisor.migration` = `{"version": 1, "cold": true, "live": true}`):
  - `GET /api/v1/vms/{uuid}/migration?mode=cold|live` describes a VM for a move: definition, disks, network
    adapters, CD/DVD media, PCI/USB devices, snapshots (their XML, in parent order), UEFI variables and vTPM state,
    the host CPU, and what blocks a cold or live move.
  - `POST /api/v1/migration/incoming` (target) checks the plan and either names the files the console uploads
    (cold) or creates empty disks of the same size, a one-time ticket and two ports (live);
    `/incoming/{id}/finish` registers the VM, `/incoming/{id}/abort` removes what was prepared.
  - `POST /api/v1/vms/{uuid}/migrate` (source, task `vm.migrate`) runs libvirt's live migration with storage copy
    (`migrate3`, LIVE, PERSIST_DEST, UNDEFINE_SOURCE, AUTO_CONVERGE, NON_SHARED_DISK, optional bandwidth limit);
    `/migrate/cancel` aborts it.
  - The libvirt connection, memory stream and NBD disk stream go through a TLS tunnel to the target's HTTPS port
    (`GET /api/v1/migration/tunnel`, HTTP upgrade, the target's certificate pinned by its SHA-256 thumbprint, a
    one-time ticket): no other port is opened, the hosts need no shared storage or SSH trust.
- A powered-off move keeps the UUID and MAC addresses (a copy that keeps the original gets new ones), puts each
  network adapter on its own chosen network, keeps the snapshot tree, UEFI variables, vTPM state and CD/DVD media,
  and maps PCI/USB devices to devices of the target host (or removes them). Disk files are copied as they are
  (qcow2 checked: format, no backing file, size).
- Agent operations `migration.read_state`, `migration.write_state`, `migration.remove_state` (UEFI variables and
  swtpm state of one VM; paths checked).
- The host summary shows "Management Console: Connected to {console} at {address}" (or "Not reachable" when the
  console has not called for 2 minutes), also in Configuration; the banner at the top shows the address too.

### Limits
- Live: the VM must be running, without PCI/USB devices, without snapshots (libvirt cannot move them live), and
  without a CD/DVD drive of the host; both hosts need a compatible CPU (host-passthrough needs the same model).

### Verified
- Unit tests (11 new: domain rewrite with and without identity, refusals, snapshot redefine and order, blockers,
  migrate parameters, the tunnel end to end with 3 MiB both ways, a refused ticket, thumbprint format, package
  validation); 100 tests pass, Python 3.9 compatibility check clean.
- Dev-mode API: tunnel refusals (bad ticket 403, bad channel 400), `hypervisor.migration`, version mismatch 422.
- The console's migration code against fake hosts (cold with two networks, snapshots, PCI mapping, ISO copy;
  live; OVA fallback).
- **Not verified:** a real libvirt migration (cold or live) between two installed hosts.

## [1.3.0] - 2026-12-02

Update **1.3.0** (build 20261202-0749): hosts can be managed by the LSX-VE Management Console (the vCenter Server of LSX-VE): Add host creates the account lsxmc with a token of its own; the host client shows which console manages it, and Manage > Security & SSH can disconnect it.

The installation ISO stays 1.2.4. Console: https://github.com/thangarys123/lsx-ve-management-console

### Added
- A host can be managed by an LSX-VE Management Console. "Add host" in the console signs in once with a host
  administrator's credentials and calls `POST /api/v1/host/management`: the host creates or resets the account
  `lsxmc` (Administrator, random password nobody knows; like `vpxuser` on ESXi) and returns a 256-bit token. Only
  the token's SHA-256 is stored (table `api_tokens`). Joining again replaces the previous console.
- The API accepts that token as `Authorization: Bearer`. A browser never sends it on its own, so bearer requests
  skip the Origin and CSRF checks that protect the session cookie; disabling or deleting `lsxmc` stops the token.
- The host client shows "This host is managed by LSX-VE Management Console …" at the top, with a link to the
  console. Manage > Security & SSH > LSX-MC Management Console shows the console, since when and the last
  contact, and can disconnect it (`DELETE /api/v1/host/management`: the token is revoked and `lsxmc` disabled).

### Verified
- Unit tests (bearer token resolution, disabled account, cascade delete, header parsing), a dev-mode probe
  (join 200, bearer GET 200, bearer POST without Origin accepted, wrong token 401, after disconnect 401, cookie
  POST without CSRF still 403), TypeScript check. Not yet tested against a real installed host.

## [1.2.7] - 2026-12-01

Update **1.2.7** for installed hosts (the installation ISO stays 1.2.4).

### Changed
- VM **Edit settings** looks like the vSphere Client: two tabs (Virtual Hardware, VM Options) and an
  expandable hardware list (CPU, Memory, Hard disk, Network adapter, CD/DVD drive, Video card, Sound card,
  USB controller, passthrough devices, serial ports) with the main control in the row, Connected / Remove on
  the right and the details (hot add, shares, limits, IOPS, adapter type, VBIOS) in the expanded row.
  **Add new device** menu (hard disk, network adapter, serial port, GPU, PCI, USB). CD/DVD has a
  Connected checkbox. VM Options holds name, guest OS, notes, boot order, autostart and the GPU options.
  Nothing changes in what can be configured or how it is saved.

Verified: TypeScript check, web build, the dialog rendered against mocked VM data in the dev server (both
tabs, expand / collapse, Add new device menu); saving was not exercised and not on a real host.

## [1.2.6] - 2026-12-01

Update **1.2.6** for installed hosts (the installation ISO stays 1.2.4).

### Fixed
- LXC containers did not start: "newuidmap: uid range [0-65536) -> [100000-165536) not allowed". root had no
  subordinate uid/gid range. The install and update script now adds `root:100000:65536` to /etc/subuid and
  /etc/subgid.

Verified: shell syntax check, unit tests; not on a real host yet.

## [1.2.5] - 2026-12-01

Update for installed hosts (the installation ISO stays 1.2.4).

### Changed
- The web console marks the product as a **Public Development Test Build**: a label in the top bar and an
  Edition line on the host summary.

Verified: web build; not on a real host.

## [1.2.4] - 2026-12-01

Update for installed hosts (the installation ISO stays 1.2.1). Published without package updates, like 1.2.3:
a 1.2.2 host installs with its own code, which still fails on a package its mirror does not have yet.

### Changed
- Manage > Update: when the last install failed, the sync arrows carry a red badge with an exclamation mark
  (like Windows Update) and the page says "Updates failed" with the time and the error, until an install
  succeeds. The update status gives `last_failed` (from the update history).

## [1.2.3] - 2026-12-01

Update for installed hosts (the installation ISO stays 1.2.1). Published without Rocky Linux package
updates: hosts still on 1.2.2 install updates with the 1.2.2 code, which would stop at the same package;
the package updates come with the next release.

### Fixed
- Manage > Update failed with "the Rocky Linux repositories did not provide: sqlite-libs 0:3.34.1-11.el9_8 <
  3.34.1-12.el9_9" and kept the running release: the release names package versions from dl.rockylinux.org
  at build time, and the host's mirror had not synced that package yet. Packages the mirror does not offer
  yet now wait: the rest of the update (LSX-VE and the other packages) is installed, the waiting packages are
  named in the update history and the event log and stay listed as available updates.

Verified: unit tests (new: mirror lag case), Python 3.9 check; the fix itself has not run on a host yet.

## [1.2.2] - 2026-12-01

Release **1.2.2** (build 20261201-0739), published as an update for installed hosts (the installation ISO
stays 1.2.1).

### Added
- Alarm e-mail notifications (ESXi alarm action "send a notification e-mail"): SMTP server with STARTTLS /
  TLS / none, optional login, sender, up to 10 recipients, warning+critical or critical only, optionally
  when an alarm clears; **Send test message**. Failed sends go to the event log.
- Remote syslog over TLS (RFC 5425, rsyslog-gnutls, now in the ISO and installed on existing hosts by the
  update) with server certificate check against the system CAs or a pasted CA, and a minimum severity filter.
- SNMPv3 users (authPriv: SHA-256 / SHA-512 / SHA + AES) next to or instead of the v2c community; v2c trap
  targets (coldStart, authentication failure, link up / down). The community can now be removed.
- iSCSI datastores: one-way CHAP (secret kept in libvirt's private secret store) and a custom initiator IQN.
- VM network serial ports ("Use network"): the COM port connects to a serial concentrator / vSPC / terminal
  server over telnet or raw TCP and reconnects by itself.
- VM USB controller choice: USB 3.1 (xHCI), USB 2.0 (EHCI) or none.
- Containers: grow the disk image of a stopped container (e2fsck + resize2fs) and mount points (bind mounts
  of datastore directories, optionally read-only).

### Changed
- Maintenance mode also shuts down running containers (the dialog lists them) instead of leaving them
  running.

Verified: unit tests (new: syslog rules, SNMPv3/trap config, alarm mail selection and text, CHAP pool and
secret XML, network serial ports, USB controller, container mount validation), Python 3.9 check, API smoke
test and the new endpoints against the dev API, web build; **not** on a real host yet (rsyslog TLS, snmpd v3,
iSCSI CHAP, serial concentrator, container disk grow).

## [1.2.1] - 2026-12-01

Release **1.2.1** (build 20261201-0713): installation ISO `LSX-VE-1.2.1-x86_64.iso` and update for
installed hosts.

### Added
- memtest86+ 7.20 (GPL-2.0, downloaded at build time with a pinned SHA-256) in the boot menu of the
  installation medium (UEFI and legacy BIOS) and in the installed host's GRUB menu
  (`/boot/lsxve`, `/etc/grub.d/39_lsxve_memtest`). It is not signed: on UEFI it starts only with
  Secure Boot turned off, which the entry says.
- The installed host's GRUB menu uses the installer's colours (`/etc/grub.d/05_lsxve_theme`) and is
  always shown for 5 seconds. Existing hosts get it with the update (`install-lsxve.sh` runs
  `grub2-mkconfig`).

### Changed
- LSX-VE installs only on UEFI firmware. Each install entry of the boot menu checks the firmware: in
  legacy BIOS (CSM) mode the isolinux menu opens a "LSX-VE requires UEFI firmware" page and GRUB
  shows the same message and returns to the menu, so nothing boots. The setup step (`%pre`) checks
  again before any disk is touched. Rescue and the memory test still start in BIOS mode.

Verified: unit tests, Python 3.9 compatibility check, ISO structure check (`verify_iso.py`, 0
failures); **not** booted on real UEFI / BIOS hardware yet.

## [1.2.0] - 2026-12-01

Release **1.2.0** (build 20261201-0031), published as an update for installed hosts. Highlights of the 1.1.x
updates below: GPU / PCI / USB passthrough with a custom VBIOS, a host CD/DVD drive as VM media, VM
sound in the web console, VM names with spaces and diacritics, per-thread CPU usage in the CPU chart,
the Windows-Update-style Update page with daily update checks, resizable Navigator and Recent tasks.

### Added
- **Custom VBIOS for GPU passthrough**: in *Edit settings > Passthrough devices* every GPU (already
  passed through or just added) has a *VBIOS* choice: the card's own ROM (default), a stored ROM file,
  or *Upload VBIOS file…*. The upload is checked to be a PCI option ROM (55 AA signature and PCIR
  structure) of at most 2 MiB; a header in front of the ROM, as in NVIDIA dumps from GPU-Z / nvflash,
  is removed. The page shows the ROM's PCI vendor:device and image types (x86 BIOS, UEFI) and marks a
  ROM made for another card model. The VM gets it as `<hostdev><rom file=…/>`; changes need the VM
  powered off. Files are kept in `/var/lib/lsxve/vbios` (written by the agent, SELinux type
  `virt_content_t` with a persistent file-context rule); a file used by a VM cannot be deleted
  (API `GET/POST /api/v1/vbios`, `DELETE /api/v1/vbios/{name}`).
- The VM summary shows the VBIOS file of a passed-through GPU.

### Verified
- Unit tests: ROM detection (vendor/device, BIOS + UEFI images), a GPU-Z style header cut off, files
  that are not ROMs refused, file names checked, storing and listing, `<rom file>` built, parsed, set
  and removed. Web UI (mock): a GPU added, a dump with a 1 KiB header uploaded and cut, the ROM picked
  and sent with the GPU in the save request. **Not tested with a real GPU.**

Update **1.1.27** (build 20261201-0001): VM sound in the web console.

### Added
- **Sound card** (Intel HD Audio) for VMs: *Edit settings > Sound card* and in the VM wizard (next to
  vTPM); applies at the next power on. QEMU sends the card's output over VNC (QEMU audio extension,
  backend "none", so nothing plays on the host).
- **Sound button in the web console** (when the VM has a sound card): plays the VM's sound in the
  browser with a volume slider (remembered per browser). The sound runs on its own shared VNC connection
  through the console proxy with its own one-time ticket; the screen connection is unchanged.
- The VM summary lists the sound card; a sound card or hide-the-hypervisor change on a running VM is
  listed in the "changes at the next power on" hint.

### Verified
- Unit tests: sound card, audio backend and VNC link added and removed together, pending-change hint.
  Web console against a VNC test double that speaks the QEMU audio extension: handshake with VNC
  password, format s16 / 2 channels / 44.1 kHz, enable and disable, a 440 Hz tone played with about
  45 ms delay. **Not tested with the host's QEMU and a real guest.**

Update **1.1.26** (build 20261130-2344): update package for installed hosts.

### Changed
- Published as an update (releases branch): contains everything since the last published release,
  up to the GPU / host CD/DVD / USB passthrough of 1.1.25, plus 26 Rocky Linux / EPEL package updates
  (kernel 5.14.0-741.28.1.el9_9) and the packages every host gets.

Update **1.1.25** (build 20261130-2340): GPU passthrough, host CD/DVD drive, USB passthrough.

### Added
- **GPU passthrough** in *Edit settings > Passthrough devices*: *Add graphics card (GPU)* lists the
  display adapters of the host and adds the card together with the other devices of its IOMMU group
  (HDMI / DP audio, USB-C controller). The host's primary display adapter, cards used by another VM and
  groups with blocked devices are shown but cannot be picked. Option **Hide the hypervisor from the
  guest** (KVM signature hidden, neutral Hyper-V vendor id) for older NVIDIA GeForce drivers that stop
  with code 43 in a VM. The VM summary shows a passed-through card as *GPU (passthrough)* with its name.
- **Host CD/DVD drive**: the CD/DVD media of a VM (wizard and *Edit settings*) can be a physical drive of
  the host (`/dev/srN`, with vendor, model and whether a disc is in) instead of an ISO file; the drive is
  given to one VM at a time. Switching between ISO and host drive keeps the VM's CD/DVD device.
- **USB passthrough** has its own picker with device names; a VM without a USB controller (e.g.
  imported) gets a USB 3 (xHCI) controller when the first USB device is added. Identical devices
  (same vendor:product) are marked. USB devices still work on a running VM.

### Changed
- A PCI device whose IOMMU group holds other devices the host still drives is refused before anything
  changes, with the devices to add (before, the VM failed to start with a libvirt error). Adding or
  removing PCI devices on a running VM is refused up front.
- Passed-through devices show their host names in the VM summary and in *Edit settings*.

### Verified
- Unit tests: host drive as block CD/DVD and switching to and from ISO files, hiding the hypervisor
  on and off (other Hyper-V settings stay), the IOMMU group check (GPU without its audio function is
  refused, with it accepted; PCI only powered off; USB live). Web UI (mock with an Intel iGPU and an
  RTX 3070): primary display blocked, GPU added with its audio function, the save request carries
  the host drive, both PCI functions and the hide option. **Not tested on a host with a real GPU.**

Update **1.1.24** (build 20261130-2330): Recent tasks scrolling.

### Fixed
- **Mouse wheel in a small Recent tasks pane** jumped 4-6 rows per notch (the browser scrolls about
  100 px). It now moves by whole rows: 1 row per notch while only a few rows are visible, up to 3 in a
  tall pane. Touchpad scrolling stays smooth.

### Verified
- Web UI (mock, pane with 5 visible rows): one notch down / up moves exactly one row.

Update **1.1.23** (build 20261130-2329): CPU chart.

### Changed
- **Per-thread CPU usage is part of the CPU chart** (Host and Monitor > Performance) instead of a
  separate *CPU cores* panel: every logical CPU is a thin coloured line under the bold total line,
  the tooltip lists all threads at that moment, and a row of small bars under the chart shows the
  current load of each thread. The panel header shows the busiest thread.

### Verified
- Web UI (mock with 12 threads): chart, tooltip and bars on Host and Monitor > Performance.

Update **1.1.22** (build 20261130-2326): VM names with diacritics.

### Changed
- **Virtual machine names are display names, as in ESXi**: letters with diacritics, single spaces and
  `_ . - ( ) + ,` are allowed (up to 80 characters), e.g. `Můj server (Windows 11)`, in the wizard,
  *Edit settings*, *Clone* and *Import*. Slash, colon, quotes and control characters stay refused.
  Disk files and exported OVA files on the host get a plain ASCII name derived from the VM name
  (`Muj-server-Windows-11_0.qcow2`). Snapshot and container names stay plain ASCII (libvirt, LXC
  and host names).

### Verified
- Unit tests: names and notes with diacritics, tabs and new lines go through validation and the
  domain XML unchanged. Web UI (mock): the Czech name is accepted without a hint; real key presses
  with Czech letters and spaces land in the Notes field.

Update **1.1.21** (build 20261130-2317): VM fixes.

### Fixed
- **Network adapter of a running VM.** Changing the network or bridge of an adapter on a running VM
  is tried live (libvirt switches it when both ends are bridges) instead of being refused outright;
  when libvirt cannot, the message says why and to power off. A changed adapter is reported.
  Editing an adapter whose model is not in the offered list (e.g. from an imported VM) no longer
  fails validation: the model is only sent when it is changed.
- **Adapter type of an existing network adapter** can be changed in *Edit settings* while the VM is
  powered off (virtio, e1000e, rtl8139); the adapter keeps its MAC address and gets a PCI slot that
  fits the new type.
- **"Configuration changes are pending" right after a power on.** The hint compared run-time details
  libvirt adds to a running VM (the /dev/pts path of the serial console, default video memory) and
  showed up on every freshly started VM. It now appears only for real differences and lists them
  (e.g. "4 vCPU (now 2), 8192 MiB memory (now 4096 MiB)").
- **Notes** of a running VM show the saved text (the live copy could be older); clearing the notes
  removes them instead of leaving an empty element. Typing spaces, diacritics and other characters
  was checked in the notes field.

### Changed
- **License: GNU GPL version 2 (GPL-2.0-only)** instead of MIT. `LICENSE` holds the unmodified GPLv2
  text from gnu.org, every source file carries `SPDX-License-Identifier: GPL-2.0-only`, `web/package.json`
  declares it and the README explains it. The web site (lsx-ve-web) is GPLv2 as well.

### Added
- **Updates from GitHub (Manage > Update).** Every ISO build also writes an update package
  (`dist/lsx-ve-update-<version>.tar.gz`: backend, web console, units, `install-lsxve.sh`) and a
  `latest.json` that names it with size and SHA-256. `build/publish.py` pushes both to the `releases`
  branch of the GitHub repository. Hosts check
  `https://raw.githubusercontent.com/thangarys123/lsx-ve/releases/latest.json` **every day at 17:00**
  (a host that was off at 17:00 checks once it is up again), and *Check for updates* checks at once. An
  available release is announced in the events. **Download and install** runs as a host task: lsxve-api
  downloads the package (HTTPS, certificate verified, https-only redirects, size limit, SHA-256);
  lsxve-agent copies it into a root-only work folder, checks it again, unpacks only regular files and
  folders below `lsxve/`, checks the version, keeps a copy of the running release, runs the new
  `install-lsxve.sh` (`LSXVE_UPDATE=1`: the firewall definition is reloaded instead of edited offline)
  and restarts lsxve-agent, lsxve-api and lsxve-dcui. If the installer fails, the copy is put back. VMs and
  containers keep running. The page shows progress, waits for the restarted host and reloads. Rocky
  Linux packages are not part of the update. Verified by unit tests (schedule, package, unsafe archive
  entries, checksums) and a download/verify/unpack run in dev mode, **not on an installed host**.

### Fixed
- **Install LSX-VE Guest Tools connects the ISO to the CD/DVD drive.** The media change kept nothing of
  the existing drive: it always sent a SATA drive (imported VMs often have IDE), dropped the drive's
  boot order and address, did not close the tray and did not force out a disc the guest had locked.
  Now the drive's own XML is reused with the new `<source>` and `tray='closed'`, the change is applied
  to the running VM (forced) and to the configuration, and LSX-VE checks that the running VM reports
  the guest tools ISO. A running VM without a CD/DVD drive gets a hot-plugged SCSI drive on virtio-scsi
  instead of an error; a powered-off VM gets a SATA drive as before. The VM page shows the drive as
  connected. Changing the ISO in *Edit settings* uses the same code.

Update **1.1.20** (build 20261129-2025): the virtual cable of a network adapter can be unplugged and plugged in again while the VM runs (Edit settings, Connected): the change now starts from the adapter QEMU has (address, alias, vnet, bridge) and is applied to the running VM and to its configuration separately, instead of a rebuilt adapter that libvirt refused; published on the `releases` branch (no ISO).

Update **1.1.19** (build 20261129-2020): names of VMs, snapshots and containers say while you type what is not allowed (spaces, diacritics, other characters) and offer a corrected name to take over with one click, e.g. Muj-server-1 for Můj server 1; notes say that any text including spaces and diacritics is fine; rebooting or shutting down the host asks only Yes or Cancel (no reason, no typing the host name); published on the `releases` branch (no ISO).

Update **1.1.18** (build 20261129-1954): updates also install packages every host should have (build/packages.json host_packages: htop, nload, nano, mc, net-tools, cifs-utils) with dnf from the host's Rocky Linux and EPEL repositories, so hosts installed from an older ISO get them; Manage > Update lists them as new packages next to the package updates; cifs-utils is on the next ISO as well; published on the `releases` branch (no ISO).

Update **1.1.17** (build 20261129-1853): new installer ISO; the installer and the installed host no longer load nouveau, so with integrated graphics plus an NVIDIA card (ThinkCentre M83: HD 4600 + GTX 1650) the graphical installer and the local console stay on the monitor of the integrated graphics instead of a grey screen, and the NVIDIA card stays free for passthrough; basic graphics mode is explained in the boot menu; the disk wipe touches only partitions of the chosen disk; text mode finds the installation media again if needed; verify_iso 0 failures; published on the `releases` branch.

Update **1.1.16** (build 20261129-1830): Manage > Update shows the release notes of an available update (What's new, every version since the installed one) and of the installed release, and the update history shows what changed with every installed LSX-VE update; the notes come from CHANGELOG.md through latest.json; published on the `releases` branch (no ISO).

Update **1.1.15** (build 20261129-1725): the Host page shows the same CPU cores, memory breakdown and swap as Monitor > Performance (shared panels); published on the `releases` branch (no ISO).

Update **1.1.14** (build 20261129-1607): Monitor > Performance shows every CPU core (tile with load and history), memory as a stacked chart of used, buffers, cache and free with a table (total, used, buffers, cache, free, available, shared) and a swap chart; published on the `releases` branch (no ISO).

Update **1.1.13** (build 20261129-1535): Manage > Update has a View update history row: installed LSX-VE releases and Rocky Linux updates (with kernel and packages), failed installs with their reason, kept in /var/lib/lsxve/update/history.json (older installs from the task log); the card text now says that Rocky Linux packages are updated too; published on the `releases` branch (no ISO).

Update **1.1.12** (build 20261129-1531): a VM created with an installation ISO ejects it and puts the hard disk first in the boot order once the guest OS is installed (the guest restarts or shuts down by itself after running for 2+ minutes, or its guest agent connects); option in the Create VM wizard, on by default; published on the `releases` branch (no ISO).

Update **1.1.11** (build 20261129-1514): the container console fills its window and follows every size change (window, full screen, fonts), and sends its size to the container's tty when it connects, so long lines no longer overwrite each other; published on the `releases` branch (no ISO).

Update **1.1.10** (build 20261129-1507): Manage > Update also installs the Rocky Linux / EPEL updates of the ISO's packages (26 packages in this release, kernel 5.14.0-741.28.1.el9_9) with dnf from the host's own signed repositories; a new kernel shows Restart required (never restarts by itself); published on the `releases` branch (no ISO).

Update **1.1.9** (build 20261129-1456): the sync arrows on Manage > Update turn more slowly (3.5 s per turn instead of 1.4 s); published on the `releases` branch (no ISO).

Update **1.1.8** (build 20261129-1357): version set to 1.1.8 (`bump.py --set`); Create VM asks for the creation type (new VM, or deploy from an OVF / OVA file picked on a datastore or uploaded); Storage > Datastore browser opens the first VM datastore instead of a datastore called "default"; updates that change boot-time files show "Restart required" with Restart now and Pending restart (the host never restarts on its own; `build.py --reboot` marks a release); published on the `releases` branch (no ISO).

Update **1.0.14** (build 20261129-1351): update progress like a desktop OS update (Downloading - x%, Installing - x%, restarting; polled over HTTP so it also works without the live WebSocket), install in three agent steps (prepare, install, finish), no confirmation before Download and install, update checks read the manifest through the GitHub API (no 5-minute CDN delay); published on the `releases` branch (no ISO).

Update **1.0.13** (build 20261129-1342): Manage > Update fills the window, information cards under each other, redrawn sync arrows; published on the `releases` branch (no ISO).

Update **1.0.12** (build 20261129-1302), `build.py --update-only`, published on the `releases` branch (no ISO).

ISO build **1.0.8** (build 20261129-1018), `verify_iso` 0 failures; update package `lsx-ve-update-1.0.8.tar.gz` published on the `releases` branch.

ISO build **1.0.6** (build 20261129-0936), `verify_iso` 0 failures.

ISO build **1.0.5** (build 20261129-0138), `verify_iso` 0 failures.

### Added
- **A container needs a root password.** *Create container* requires the root password (with
  confirmation); the API and the agent refuse a container without one. There are no strength
  rules for it: any non-empty password without control characters, up to 256 characters.
- **A container can be used only after it has been fully created.** While the image is downloaded
  and prepared, the container shows *Creating* and cannot be started, edited, cloned, snapshotted or
  deleted. A creation that never finished (agent restart, host reboot) shows *Incomplete*; such a
  container can only be deleted.
- **Disk size for containers.** *Create container* has a *Disk size* field (default 8 GiB): the
  root file system is an ext4 disk image of that size (LXC `loop` backend), for image-server and
  rootfs-archive containers. 0 keeps the old behaviour (a directory without a limit). The free
  space of the datastore is checked; the list and the container page show the size.
- Bluetooth is disabled on the host (`/etc/modprobe.d/lsxve-bluetooth.conf`). Laptop chips
  without firmware in Rocky Linux only logged errors at every boot.

### Changed
- **The update check is on by default (1.0.4).** LSX-VE asks
  `https://lsxve.foghost-liberec.eu/update/latest.json` once a day; `"update_url"` in
  `/etc/lsxve/lsxve.conf` sets another address, `"update_url": "off"` switches the check off.
- **The update check can be switched on (1.0.3).** Its address is `update_url` in
  `/etc/lsxve/lsxve.conf` (`https://<LSX-VE web site>/update/latest.json`, HTTPS only); when set,
  `lsxve-api` checks once a day and *Check for updates* checks at once. `build/manifest.py` writes
  the manifest (`--web ../lsx-ve-web` for the web site; every ISO build also writes
  `dist/latest.json`). The web site publishes it and shows the latest release in its footer.
- **Version and build in the top bar.** The *Live* indicator is replaced by the LSX-VE version
  and build stamp (`YYYYMMDD-HHMM`); only a lost live connection is still shown (*Reconnecting*).
  Every ISO build and every change raises the patch version and the build stamp
  (`build/bump.py`, called by `build.py`; `--no-bump` rebuilds the same release). The host summary
  shows the build too. This is 1.0.1.
- **Manage > Update** (1.0.2: laid out like a desktop update page - a large sync symbol with the
  state, *Check for updates*, a progress bar while checking, the available release with release
  notes and download links, and information rows) shows the installed version and build and the
  result of the update check.
  The check against the LSX-VE web site is prepared (`lsxve.host.update`: HTTPS manifest with
  version, build, download and release-notes links; it only reports, never downloads or installs)
  but **not active yet**: while no update address is configured the card says so and *Check now* is
  disabled. When a newer release is reported, *Update x.y.z* appears next to the version and opens
  this card.
- **Resizable Navigator and Recent tasks.** Drag the right edge of the Navigator to make it
  wider or narrower, and the top edge of *Recent tasks* to make it taller or lower; dragging it
  all the way down hides it, dragging the edge up shows it again. Double-click an edge to reset.
  The sizes are kept per browser.
- **Deleting a virtual machine or a container asks only Yes/No.** The name no longer has to be
  typed; the dialog names what is deleted and whether the disks go with it. Typed confirmation
  stays for formatting disks, datastores and host power actions.

### Fixed
- **A container with a static IPv4 address had no network (eth0 down).** LXC set the address
  itself, so NetworkManager in the container (Rocky, Alma, Fedora images) only took eth0 over as
  externally managed and never brought the link up. The address and gateway are now kept in
  `lsxve.json` and set only by the container's own network configuration (like Proxmox VE);
  existing containers are converted at their next start.
- The API closes its libvirt connection on shutdown; `virtqemud` logged "End of file while
  reading data: Input/output error" at every restart of `lsxve-api`.
- `rsync` is a checked requirement and installed explicitly: LXC copies the rootfs with it for
  container clones and snapshots.
- *Restart* of a container shuts it down and starts it through LSX-VE, so network settings changed
  meanwhile are written into the container.
- **Static IPv4 of a container did not stick.** Images such as Debian trixie start their own
  DHCP client and replace the address LXC set. LSX-VE now also writes the container's own network
  configuration before every start and after a network change: systemd-networkd, netplan,
  ifupdown, network-scripts or a NetworkManager keyfile, with the host's DNS servers (like Proxmox
  VE). The files are opened through directory file descriptors without following symlinks, and
  with DHCP only files LSX-VE wrote are changed.
- Container CPU and memory usage were empty: LXC 4.0's `lxc-info` reads cgroup v1 files, Rocky
  Linux 9 is cgroup v2 only. They are now read from the container's `lxc.payload.<name>` cgroup.
- **Containers were reported as "did not start (state unknown)" although they were running.**
  The state was read with `lxc-info -s -H`, which prints only the bare value (`RUNNING`); the
  parser expected `State: RUNNING`. The state check now uses `lxc-info -s` and the parser accepts
  both forms.
- `lsxve-ct@.service` no longer ends up "failed" when a container shuts itself down (`lxc-stop`
  reporting "not running" is ignored). `lxc-start` writes warnings and errors to
  `/var/log/lsxve/lxc-<name>.log`, and a failed start shows them in the web console.
- **Container creation failed with `Missing required tool: tar`.** `tar` is not in Rocky's
  `@core`, and the LXC download template needs it. `tar`, `xz`, `gzip`, `bzip2` and `zstd` are now
  installed explicitly (all rootfs archive formats the UI accepts).
- The build now checks that every program LSX-VE runs is installed on the host:
  `build/toolcheck.py` computes the installed package set (`@core` + packages + dependencies)
  from the repository metadata and fails the build if a program is missing. `verify_iso.py`
  repeats the check on the finished ISO, and a unit test keeps the list in sync with the code.
- Documentation and UI no longer claim that container images are GPG-verified: the LXC 4.0.12
  download template only uses HTTPS.
- The `%pre` disk step now exits with an error when it fails, so `--erroronfail` stops the
  installation with the real message instead of a later `%include /tmp/lsxve-ks.cfg` error.
- `/var/log/lsxve` (its own file system) is labelled `var_log_t` by the install script and by
  `lsxve-init`. It was unlabelled, so SELinux would have kept rsyslog from writing the LSX-VE logs.
- Log rotation for `/var/log/lsxve`: 10 MiB, 6 compressed generations, checked hourly
  (`logrotate.timer` drop-in). With the stock daily run a busy day could fill the 250 MiB partition.

### Added
- `lsxve-log-purge.timer` empties the log partition `/var/log/lsxve` every 7 days (weekly,
  `Persistent=true`, so a host that was off catches up at boot). Rotated files are deleted and the
  live logs are truncated, so rsyslog keeps writing. The journal is not affected.
- **Graphical installer failed at "Configuring storage"** with
  `DBusError: 'NoneType' object has no attribute 'type'`. Installation Destination was hidden,
  but in the GUI only that spoke applies the kickstart partitioning. Storage stayed empty, so
  Anaconda found no boot device. The spoke is visible again and applies the fixed layout on its
  own; only manual partitioning (Custom, Blivet-GUI) is hidden.

## [1.0.0] - 2026-11-26

### Changed
- **Fixed installer disk layout.** Both installers write the same GPT partition table with `sfdisk`
  after the administrator types the device name. All file systems are ext4:

  | Partition | Size | Mount |
  |---|---|---|
  | 1 | 1 GiB | `/boot` |
  | 2 | 1 GiB | swap |
  | 3 | 32 GiB | `/lsxve/iso` (ISO library) |
  | 4 | 250 MiB | `/var/log/lsxve` (LSX-VE logs, "oslog") |
  | 5 | 600 MiB / 2 MiB | EFI system partition `/boot/efi` (UEFI) or BIOS boot (legacy BIOS) |
  | 6 | rest | `/` (holds `datastore1`) |

  Root is the last partition so it can be grown in place (`sfdisk -N 6` + `resize2fs`). Anaconda
  only formats the partitions (`part --onpart`), because its own allocator would order them
  differently. NVMe disks get `p1` … `p6` names. The minimum disk size is 51 GiB.
- The graphical installer asks for the disk on a text screen (with typed confirmation) before the
  GUI starts. *Installation Destination* is hidden (reverted in Unreleased, it broke storage setup).
- `datastore1` is a directory on root (`/lsxve/datastores/datastore1`, marker `.lsxve-datastore`),
  no longer an LVM logical volume. LVM is not used for the system any more.

### Added
- rsyslog rule `40-lsxve-local.conf`: the logs of all `lsxve-*` services go to
  `/var/log/lsxve/lsxve.log` and libvirt/QEMU/LXC logs to `/var/log/lsxve/hypervisor.log`.
- logrotate policy for `/var/log/lsxve` (20 MiB, 8 compressed generations), so the 250 MiB log
  partition cannot fill up. `logrotate` was added to the package set and `rsyslog` is enabled.
- `CHANGELOG.md` and a git repository with `.gitignore` (build outputs, caches, ISO images and
  `node_modules` are excluded).

### Verified
- Unit tests 31/31 (layout for BIOS, UEFI and NVMe, rsyslog and logrotate config), `verify_iso`
  84/84. Not installed on a host.

## [0.10.0] - 2026-11-26

### Added
- **Memory hot add** (Edit settings). Memory is added live in 128 MiB DIMMs (up to 16 slots, up to
  the host RAM) on a single guest NUMA node. Hot-added DIMMs are folded into the boot memory when
  the configuration is rewritten. The `mem_hotadd` option is also accepted when creating a VM.
- **Serial ports.** Up to three extra COM ports write their output to a file on a directory or
  NFS datastore. They are added and removed while the VM is powered off. COM1 stays the console.
- The VM hardware tile shows the USB controller (USB 3.1 xHCI), serial ports and memory hot add.
- **Laptop hosts:**
  - The host never suspends or hibernates. systemd-logind ignores the lid switch (on battery,
    external power and docked), the sleep keys and idle time, and the sleep targets are masked.
  - The DCUI blanks the console and switches the backlight off after 10 idle minutes; any key wakes
    it. This only applies when SMBIOS chassis type, lid switch or battery shows a laptop. Set
    `console_blank_minutes` in `lsxve.conf` to change it (0 = never).

### Verified
- Unit tests 28/28, smoke 26/26, `verify_iso` 80/80. Edit settings panels checked in the browser
  against mock data.

## [0.9.0] - 2026-11-25 - Host operations (batch C)

### Added
- **Maintenance mode.** It can shut down the VMs first. While it is on, VMs and containers cannot
  be powered on. There is a banner and chip in the UI, and a status line on the DCUI.
- **Autostart configuration** like ESXi: per-VM order, start/stop delay, stop action, and "continue
  when the guest agent runs". The new `lsxve-vm-autostart.service` runs it (libvirt's unordered
  autostart is switched off).
- **Alarms**, evaluated every 30 s with thresholds and acknowledge, plus a badge in the top bar:
  - host CPU and memory, datastore usage, inactive datastore, uplink redundancy,
  - VM CPU, VM crashed,
  - hypervisor, certificate expiry, maintenance mode.
- **Remote syslog** (rsyslog forwarding), **SNMP v2c** read-only agent (community and source
  networks, firewalld service), **power policy** through tuned profiles.
- **Lockdown mode** (normal / strict) and the account lockout policy. In strict mode the DCUI only
  offers support information and logs, F12 is blocked and SSH cannot be enabled.
- **Support bundle** (like `vm-support`) created by the agent without secrets and downloadable in
  the UI. The DCUI gets *View Support Information*: serial number, UUID and TLS certificate
  thumbprint.
- **VM performance history** is kept on the server, so the Monitor charts are filled as soon as
  the page opens.

### Fixed
- A custom MTU of the management connection is copied to `br0` and its port.
- Bonds are bridged automatically like Ethernet and VLAN connections.

### Not implemented
- Active Directory / LDAP authentication. The UI and `LIMITATIONS.md` say so.

## [0.8.0] - 2026-11-25 - Guest tools and VM settings (batch B)

### Added
- **LSX-VE Guest Tools** (`lsx-ve-guest-tools.iso`, volume label `LSXVE_TOOLS`). The ISO holds the
  upstream virtio-win drivers (unmodified, signed by Red Hat), the EL9 `qemu-guest-agent` RPM,
  `LSX-VE-Guest-Tools-Setup.cmd` for Windows, `linux/install.sh` and a README. Built and cached by
  `build/guesttools.py` (Joliet + Rock Ridge, deduplicated with hard links, about 837 MiB);
  `--skip-guest-tools` leaves it out. In the UI: *Actions → Install / Unmount LSX-VE Guest Tools*.
- **Resource allocation:**
  - CPU shares (Low / Normal / High / custom) and a CPU limit in MHz,
  - "reserve all guest memory" (locked pages),
  - per-disk IOPS and MB/s limits.
  Changes are applied live where libvirt allows it.
- **Disk extend.** Disks only grow, and not while the VM has snapshots.
- **CPU hot add** (one core per socket, vCPUs added live), **video card** model and video memory.
- **PCI and USB passthrough.** The UI picks the devices. The IOMMU status is shown. Devices the host
  needs are refused: the management NIC, the controller of a used disk, the primary GPU and bridges.

## [0.7.0] - 2026-11-25 - Networking and migration (batch A)

### Added
- **Virtual switches and port groups with VLAN IDs.** `br0` is vSwitch0. VLAN *N* uses a backing
  bridge with the 802.1Q sub-interface of the uplink. Changes run inside a NetworkManager checkpoint
  with automatic rollback.
- **Import VM** from OVA, OVF, VMDK, VHD(X), VDI, qcow2 or raw. Disks are converted to qcow2
  (`qemu-img`, no backing files) and the source is left unchanged. OVF hardware is mapped to vCPUs,
  memory, firmware, disks and NICs. Descriptors with DTDs or entities are rejected.
- **Export to OVA**: an OVF 1.0 package with stream-optimized VMDK disks, written to a datastore.
- **Register VM**: create a VM that uses an existing qcow2/raw disk in place.
- Datastore browser **upload and download**.

### Verified
- For batches A-C together: unit tests 24/24, smoke 26/26, `verify_iso` 79/79, and a browser check
  of all new pages against the dev API and mock data.

## [0.6.0] - 2026-11-24 - Console and vSphere-style VM page

### Added
- The DCUI redirects kernel messages to **tty12 (Alt+F12)**, like the ESXi vmkernel log. The new
  `lsxve-syslog-console.service` shows the live system log on **tty11 (Alt+F11)**. tty1 is fully
  repainted every 5 s, so nothing else stays on the status screen.
- VM page modelled on vSphere:
  - a header with power, console, snapshot and edit icons, and an **Actions** menu,
  - tabs Summary / Monitor / Configure / Datastores / Networks / Snapshots,
  - Summary tiles: Guest OS (screen preview), VM details, Usage, VM Hardware, Related objects,
    Notes, Snapshots and General.
- Guest information from the QEMU guest agent: hostname, OS, kernel and time zone. The page
  refreshes when the agent connects.
- Guest IP addresses are found from the host ARP table on bridged networks even without the agent.
- Notes are applied to a running VM immediately.

### Verified
- Unit tests 18/18, smoke 26/26, `verify_iso` 66/66.

## [0.5.0] - 2026-11-24 - Bridged VM network

### Changed
- There is no NAT network any more. On first boot the NIC with the default route moves under the
  new bridge **`br0`**, which keeps its IP settings, DNS, firewall zone and MAC address. This runs
  in a NetworkManager checkpoint with automatic rollback if `br0` gets no address or the gateway
  stops answering. Retry is in *F2 → Bridged VM Network* and on the Networking page.
- The libvirt network `default` is bridged to `br0`, so VMs and containers get their addresses
  from the physical network. An old NAT `default` network is replaced once no running VM uses it.
- The management bridge can be disabled with `"management_bridge": ""` in `lsxve.conf`.

### Verified
- Unit tests 16/16 (nmcli arguments, network XML), `verify_iso` 65/65.

## [0.4.0] - 2026-11-24 - LXC containers and admin tools

### Added
- **LXC system containers** (LXC 4.0.12 and lxcfs from EPEL 9):
  - **Create** from images.linuxcontainers.org (downloaded by the host over HTTPS) or from a
    rootfs tarball in the ISO library.
  - **Unprivileged** by default.
  - **Settings:** CPU and memory limits, bridge networking with DHCP or static IPv4, root password,
    autostart.
  - **Operations:** start / shut down / restart / freeze / kill, clone, snapshots, delete.
  - **Console:** a browser terminal (xterm.js).
  - Each running container is a `lsxve-ct@NAME.service`.
  - New permissions `ct.view`, `ct.power`, `ct.console`, `ct.snapshot` and `ct.manage`.
- Packages `epel-release`, `htop`, `mc`, `nano`, `net-tools` and `nload`. Only allow-listed packages
  may come from EPEL / Extras, and a test checks that no Rocky package is replaced.

### Removed
- `vim` (excluded in both kickstarts).

### Verified
- Unit tests 14/14, smoke 26/26, `verify_iso` 64/64. The hypervisor repository has 120 RPMs.

## [0.3.0] - 2026-11-24 - Graphical installer

### Added
- The default boot entry starts the **graphical Anaconda installer** with LSX-VE branding
  (`product.img`: buildstamp, configuration drop-in, CSS, sidebar and top bar images). The software,
  source and user pages are hidden.
- The web account `admin` uses the root password chosen in the GUI. It is converted to the web
  console's own hash at the first login.
- The original console installer remains as **Install LSX-VE (text mode)**.

### Verified
- `verify_iso` 58/58.

## [0.2.0] - 2026-11-24 - Guest OS catalog and first-boot fixes

### Added
- **Guest OS catalog** (35 entries: Windows 11/10/Server, the major Linux distributions, BSDs,
  other) in the VM wizard and in Edit settings. It sets the OS family and the recommended vCPU,
  RAM, disk size and UEFI / Secure Boot / TPM.

### Fixed
- **ISO corruption.** When the ISO size was an exact multiple of 1 MiB, pycdlib added no padding
  and the backup GPT overwrote the end of `hv/driver.py`. As a result `lsxve-api` crashed with
  "null bytes". The build now always reserves space for the backup GPT. `verify_iso` checks the
  GPT position and that every payload file is byte-identical to `src/` and compiles.
- The API sandbox allows netlink sockets, which are needed to read the host addresses.
- **Time settings:**
  - `chronyc` is queried only through its Unix socket.
  - The time zone falls back to `/etc/localtime`.
  - An unknown time zone shows "(unknown)" instead of `Africa/Abidjan`, and saving is disabled.
- `lsxve-agent` no longer runs with `NoNewPrivileges`, which stopped `chronyc` and other tools from
  entering their SELinux domains.
- "Host agent unavailable" is only shown when the agent really is down. A single failed read is a
  warning.
- Charts follow the panel width (ResizeObserver) instead of a fixed 600 px.
- The VM wizard preselects the first available datastore instead of `default`.

### Verified
- On a VMware test host: the API starts after the fix, the web UI loads, firewall and SELinux are
  fine. `verify_iso` 48/48.

## [0.1.0] - 2026-11-24 - Initial platform

### Added
- **ISO builder** (`build/`):
  - `build.py` turns the Rocky Linux 9 minimal ISO into the LSX-VE ISO, bootable through UEFI
    (Secure Boot chain unchanged) and legacy BIOS, as a hybrid USB/DVD image.
  - `repotool.py` resolves and downloads the hypervisor packages into the `Hypervisor` repository,
    with a dependency closure check and no Cockpit or Webmin.
  - `fatimg.py` edits the EFI boot image.
- **Text-mode installer** on tty6:
  - a hardware and virtualization check,
  - disk selection that excludes the install media and needs a typed confirmation,
  - management network (DHCP or static, VLAN, IPv6), host name, time zone / NTP, administrator
    account,
  - a review screen.
- **First boot** (`lsxve-init`): loads KVM, prepares directories and SELinux labels, creates the TLS
  certificate, starts libvirt and prints the management URL.
- **DCUI** on tty1:
  - a status screen with URL, addresses, links, CPU/RAM and service health,
  - *F2* (root password): management network with automatic rollback, network test, host name,
    restart agents, SSH, web admin password reset, logs, diagnostics, reboot / shutdown.
- **`lsxve-agent`**, the only privileged process. It serves a fixed table of validated operations
  over a Unix socket and runs no generic commands.
- **`lsxve-api`** and the **React web console**:
  - host dashboard, VM inventory and a 6-step wizard (BIOS/UEFI, Secure Boot, vTPM),
  - power operations, edit, clone, templates, snapshots and a noVNC console,
  - datastores (directory, NFS, LVM, iSCSI), ISO library, disks with SMART and guarded
    formatting,
  - networking with checkpoint rollback, host settings, firewall, certificates,
  - users and roles (RBAC), events, tasks, audit log.
  - The API runs as an unprivileged user with TLS, CSRF and Origin checks.
- `lsxve-admin` CLI (list users, reset or unlock accounts) and systemd units, polkit rule, firewalld
  service, sysusers and tmpfiles in `packaging/`.
- Documentation: README, ARCHITECTURE, BUILDING, INSTALLATION, SECURITY, QA, LIMITATIONS.

### Fixed
- An IPv4 address without a prefix was treated as `/32`, which could cut the host off the network.
  A prefix is now required.
- On case-insensitive file systems the repository folder `LSXVE/` collided with the payload `lsxve/`.
  It is now `Hypervisor/`.

### Verified
- `verify_iso` 44/44, unit tests 8/8, smoke 26/26.

