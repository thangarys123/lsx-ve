# Known limitations (1.0.0)

## Not yet validated on hardware

The ISO has not been booted and the installer has not been run end to end (see [QA.md](QA.md)).
Expect first-boot issues to show up in Anaconda's `%pre`/`%post` steps or in SELinux denials
(`ausearch -m avc`) until a real installation test has been done.

## Installer

* The graphical installer is Anaconda with an LSX-VE configuration drop-in and branding in
  `product.img`. It has no LSX-VE hardware/virtualization check page (the text mode has one),
  and the web account is always `admin` with the root password.
* The text-mode dialog runs on tty6 inside kickstart `%pre`; the graphical installer runs the disk
  step there too, before the GUI starts. Both write a fixed GPT + ext4 layout with `sfdisk`: 1 `/boot` 1 GiB,
  2 swap 1 GiB, 3 `/lsxve/iso` 32 GiB, 4 `/var/log/lsxve` 250 MiB, 5 EFI system partition 600 MiB,
  6 root = rest. UEFI firmware is required: there is no legacy BIOS install. memtest86+ in the
  boot menus is not signed and starts only with Secure Boot turned off. Only LSX-VE's own logs go to the 250 MiB log partition; the journal, `/var/log/messages`
  and libvirt's per-VM QEMU logs stay on root. There is no
  LVM, no custom partitioning, no separate datastore partition, and no software RAID, multipath or
  iSCSI/FC boot. 1 GiB of swap is deliberately small: memory overcommit relies on RAM, not swap.
  Serial console installs are not supported.
* In text mode, a single management NIC. Bonds and bridges for management are configured after
  installation.
* In both modes the first web administrator password is the root password.
* There is no "verify media" boot entry, because no MD5 is implanted. Use the `.sha256` file
  instead.
* The Hypervisor repository snapshots Rocky 9.9 updates as of the build date, and it upgrades
  systemd to the matching 9.9 update. Rebuild the ISO to pick up newer updates.

## Hypervisor / VMs

* Moving VMs between hosts (powered off or live, shared-nothing) needs the LSX-VE Management Console 1.2.0 and
  LSX-VE 1.4.0 on both hosts. Live migration needs a running VM without PCI/USB devices, snapshots or a host
  CD/DVD drive, and a compatible CPU on both hosts; it has not yet been tested between real hosts. No clustering,
  HA, DRS or automatic evacuation.
* PCI passthrough needs an active IOMMU (`intel_iommu=on` / `amd_iommu=on`) and the VM powered off when the
  device is added. Devices the host needs (management NIC, controller of a used disk, primary GPU, bridges)
  are refused. A device whose IOMMU group holds other devices the host still drives is refused until
  those are added too (a GPU is added together with its audio / USB-C functions). The primary display
  adapter of the host cannot be passed through, so a host with a single GPU cannot give it to a VM.
  GPU passthrough is not tested on real hardware yet: vendor reset bugs (some AMD cards) and a GPU as
  the VM's only display are not handled. A custom VBIOS file is only checked for the option ROM format,
  not whether it really works on the card: use a ROM of the same card model. USB devices are matched by vendor:product ID;
  of two identical devices the host passes the first one it finds.
* A host CD/DVD drive (`/dev/srN`) is given to one VM at a time, read-only. A VM does not power on while the chosen
  drive has no disc; to change the disc, set the VM's drive to *Empty*, swap the disc and select the drive again.
* VM sound plays only in the web console (QEMU's VNC audio over a second console connection, 16-bit
  stereo 44.1 kHz, about 50-100 ms behind the picture); nothing is played on the host and there is no
  microphone input. Not tested against the host's QEMU yet, only against a protocol test double.
* Resource allocation: CPU shares / limit and disk IOPS / bandwidth limits use cgroups and QEMU throttling.
  There is no CPU or memory *reservation* (except "reserve all memory", which locks the guest RAM) and no
  resource pools.
* CPU hot add works for Linux guests and Windows Server editions that support it; vCPUs cannot be hot
  removed.
* Memory hot add plugs DIMMs (multiples of 128 MiB, up to 16, up to the host RAM) into a single guest NUMA
  node. The guest must support memory hotplug (Linux with memory auto-online, Windows Server Standard /
  Datacenter; desktop Windows ignores the new memory). Memory cannot be hot removed; reductions apply at the
  next power on, when hot-added DIMMs are folded into the boot memory. Enabling or disabling it needs a
  power cycle.
* Serial ports: besides the VM console (COM1), up to three serial ports write their output to a file on a
  directory or NFS datastore, or connect out to a network serial concentrator (telnet / raw TCP, client mode).
  Physical serial ports, named pipes and listening (server) network ports are not implemented, and serial
  ports are added or removed only while the VM is powered off.
* USB controller: USB 3.1 xHCI (default), USB 2.0 EHCI or none. Without a controller the console mouse is a
  relative PS/2 mouse and USB devices cannot be passed through.
* Laptops as hosts: the host never suspends or hibernates (lid switch, sleep keys and idle are ignored by
  systemd-logind, sleep targets are masked). The DCUI switches the display off after 10 idle minutes
  (`console_blank_minutes` in `/etc/lsxve/lsxve.conf`; -1 = 10 on laptops / never elsewhere, 0 = never)
  only while the status screen is shown, not while an F2 menu is open. Backlight control needs a kernel
  backlight driver (`/sys/class/backlight`); with the basic EFI framebuffer only the text is blanked.
  Battery level is not monitored.
* Disks can be extended, not shrunk, and not while the VM has snapshots. The guest's partition and file
  system must be grown inside the guest.
* Import: OVF hardware is mapped to vCPUs, memory, firmware, disks and NIC count; VMware-specific
  settings (VMware Tools, vmxnet3, PVSCSI, extra config) are not carried over. Windows guests imported from
  VMware boot on SATA/e1000e; switch to VirtIO after installing LSX-VE Guest Tools.
* Export to OVA needs the VM powered off and writes to a datastore (download it from the datastore
  browser). Snapshots, NVRAM/TPM state and passthrough devices are not exported.
* VM console uses VNC through noVNC. There is no SPICE, audio or USB redirection.
* Snapshots are internal qcow2 snapshots, so raw and block disks cannot be snapshotted (the UI
  says so). Memory-state snapshots need the VM to support them.
* Templates are VMs marked as templates. "Deploy from template" is a clone.
* Guest details (DNS name, guest OS, exact IPs) need `qemu-guest-agent` running in the guest. Without it,
  VMs on the bridged network show only the addresses the host has seen in its ARP/neighbour table.
  The Summary has no Tags, Custom Attributes or Encryption tiles, because those features do not exist in
  LSX-VE. LSX-VE Guest Tools are the upstream virtio-win drivers and installer (unmodified, signed by
  Red Hat) plus the QEMU guest agent; there is no tools auto-upgrade.
* Software emulation (TCG) works but is slow. The UI warns when KVM is unavailable.

## LXC containers

* Not tested on a real host yet (see QA). The design follows LXC 4.0.12 from EPEL 9.
* Directory backend only: a snapshot or clone is a full copy of the root filesystem, and the
  container must be stopped for snapshots, restores and clones. No ZFS/Btrfs/LVM-thin backends.
* A container's disk size is set at creation (ext4 disk image, LXC "loop" backend; 0 = directory
  without a limit). It can be grown (container stopped; e2fsck + resize2fs), not shrunk. The image is thin (sparse),
  so the datastore can be overcommitted; creation only checks that the size is free right now.
  Root password and network files inside an image are written only while the container is stopped.
* A container gets its root password at creation (required, no strength rules). It can be started only after the
  *Create container* task has finished; an interrupted creation leaves an *Incomplete* container
  that can only be deleted.
* One network interface (eth0, veth on a host bridge). A static IPv4 is written only into
  the container's own network configuration, before every start (systemd-networkd,
  netplan, ifupdown, network-scripts or a NetworkManager keyfile, whichever the image has), with
  the host's DNS servers. Images that configure the network some other way may still run DHCP. (LXC does not set the
  address itself: NetworkManager would then only "assume" eth0 and leave it down.)
* Images from images.linuxcontainers.org need Internet access from the host (HTTPS). The
  LXC 4.0.12 download template (EPEL 9) checks only the HTTPS certificate of the image server; it
  does not GPG-verify the image. Offline: upload a rootfs tarball to the ISO library.
* All unprivileged containers share the same uid/gid range (100000–165535), as on Proxmox VE.
  Isolation between containers relies on namespaces and cgroups, not on separate ranges.
* Bind mounts ("mount points") only from directories under the datastore paths (/lsxve/datastores/,
  /lsxve/iso/, /srv/, /mnt/, /data/), applied at the next start; in unprivileged containers the files keep
  their host owner (shown as nobody unless it is in the mapped range).
* No per-container CPU/memory charts, no device passthrough in the UI, no live migration. OCI/Docker images run
  as Docker containers (next section), not as LXC containers.
* Container processes run in the host's `unconfined_service_t` SELinux domain; LXC has no
  SELinux policy in Rocky Linux 9. Use unprivileged containers.

## Docker containers

* Not tested on a real host yet (see QA). The design follows Podman 5.8 from Rocky Linux 9; the containers run with
  Podman, not with Docker, and there is no `docker` command and no `/var/run/docker.sock` on the host.
* No Docker Compose, no building of images, no privileged containers, added capabilities or devices. Such containers
  can be created with `podman` on the host; they appear as *external* and can be started, stopped and deleted.
* Editing a container or updating its image replaces it. Files outside of its volumes and host directories are lost.
* Published ports are reachable on every address of the host and are not filtered by the host firewall.
* Containers get a private address behind NAT, or use the host's network. An own address on the LAN is not possible.
* Host directories follow the rules of the LXC mount points. Containers that use them run without SELinux confinement.
  Root in a container is root on the host with few capabilities (there is no user ID mapping): use trusted images.
* Images and volumes can fill the datastore: there is no disk limit per container. A container's log is limited to 10 MiB.
* Registry logins are not saved; an image from a private registry needs the login again for every update.
* Containers with the restart policy *Always* or *Always, unless stopped* are started by Podman when the host starts,
  also when the host is in maintenance mode.
* The Management Console does not show Docker containers yet. No charts, snapshots, clones or migration.

## Backup

* Not tested on a real host yet: the transfer is tested against a real LSX-BS server, with stand-ins for libvirt, QEMU and LXC.
* Every run reads the whole disk (only new chunks are sent): there is no change tracking (dirty bitmaps) between runs.
* No encryption of the backups on the server, and no restore of single files from a VM backup.
* Not included: Docker containers and their volumes, snapshots of a VM, bind mounts of a container.
* A VM with a disk outside of a datastore or shared with other VMs is refused.
* Without the QEMU guest agent a running VM is backed up as after a power failure.
* A frozen container answers nothing while its files are read. That can take minutes for large containers.
* The Management Console does not show backups yet.

## Storage

* Formatting supports XFS, ext4 and LVM VG on a whole disk. There is no partition editor.
* NFS and iSCSI datastores are libvirt pools. iSCSI supports one-way CHAP (secret in libvirt's secret
  store) and a custom initiator IQN; multipath and mutual CHAP are not exposed.
* LVM thin pools are shown, but there is no UI to create them.

## Networking

* VMs share the management bridge `br0` with the host. There is no NAT network; create one under
  Networking → Virtual networks if you need an isolated or NAT segment.
* Automatic bridging handles Ethernet, VLAN and bond management interfaces, not Wi-Fi. A custom MTU on
  the old connection is copied to `br0` and its port.
* Nested (LSX-VE inside another hypervisor): bridged VMs need promiscuous mode / forged
  transmits / MAC spoofing allowed by the outer hypervisor (see INSTALLATION.md).

* Management changes rely on NetworkManager checkpoints. Interfaces not managed by
  NetworkManager are shown but cannot be edited.
* Standard switches only: no distributed switch, no per-port-group security or traffic shaping policies,
  no NIC teaming policy per port group (use a bond as the uplink), no SR-IOV configuration. A VLAN port group
  needs a virtual switch with a physical or bond uplink; VLAN 4095 (guest tagging) is not supported.

## Platform

* x86-64 only.
* `vim` is not installed (use `nano` or `mc`); `dnf install vim-enhanced` adds it back.
* Updates: *Manage > Update* installs the LSX-VE software from the GitHub releases branch (update
  channel Beta: also from the beta branch) and the
  Rocky Linux / EPEL package updates the release names (kernel included) with `dnf` from the host's own
  Rocky Linux and EPEL repositories, so the host needs access to those mirrors. A new kernel runs after
  a restart, which only the administrator starts. Packages the ISO does not carry (added with
  `dnf install`) are updated with `dnf update` as usual.
* Remote syslog: UDP, TCP or TLS (rsyslog-gnutls, server certificate checked against the system CAs or a
  pasted CA), filtered by minimum severity; no per-facility filter. SNMP is read-only: a v2c community with
  source networks and/or SNMPv3 users (authPriv, SHA-2 + AES); v2c traps for the agent's own events
  (coldStart, authentication failure, link up/down), not for LSX-VE alarms. Alarms are shown in the UI, the
  event log and syslog and can send e-mail (SMTP, STARTTLS/TLS); there are no script alarm actions.
* Active Directory / LDAP authentication is not implemented. Users are local LSX-VE accounts.
* Lockdown mode has no exception-user list. In strict mode the host can be recovered only from the web
  console (or by booting a rescue system).
* Maintenance mode shuts VMs and containers down (it does not move them away; use Migrate in the console) and blocks
  their power-on.
* Built-in TLS certificate: RSA self-signed. There is no ACME (Let's Encrypt) client, so import
  your own certificate instead.
