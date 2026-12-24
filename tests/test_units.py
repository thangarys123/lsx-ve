# SPDX-License-Identifier: GPL-2.0-only
"""Unit tests for pure-Python parts (run anywhere): python -m unittest tests/test_units.py"""
import importlib.util
import json
import re
import os
import struct
import sys
import time
import unittest
import unittest.mock
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "build"))
sys.path.insert(0, str(ROOT / "src"))

import fatimg  # noqa: E402
import repotool  # noqa: E402
from lsxve.common import security, validate as v  # noqa: E402
from lsxve.ct import lxc  # noqa: E402
from lsxve.hv import domxml  # noqa: E402


class RpmVersion(unittest.TestCase):
    def test_vercmp(self):
        c = repotool._rpmvercmp
        self.assertEqual(c("1.0", "1.0"), 0)
        self.assertEqual(c("1.10", "1.9"), 1)
        self.assertEqual(c("1.0~rc1", "1.0"), -1)
        self.assertEqual(c("1.0^git1", "1.0"), 1)
        self.assertEqual(c("2.el9", "2.el9_9.1"), -1)
        self.assertEqual(c("a", "1"), -1)

    def test_evr(self):
        self.assertEqual(repotool.evr_cmp(("1", "1", "1"), ("0", "9", "9")), 1)
        self.assertEqual(repotool.evr_cmp(("0", "1.2", None), ("0", "1.2", "5")), 0)

    def test_rich(self):
        t, _ = repotool.parse_rich(repotool.tokenize("(a >= 1.2 if b)"))
        self.assertEqual(t[0], "if")
        self.assertEqual(t[1][0][1].name, "a")
        self.assertEqual(t[1][0][1].flags, "GE")


def make_fat12(size=1440 * 1024):
    bps, spc, res, nfats, roots, fatsz = 512, 1, 1, 2, 224, 9
    d = bytearray(size)
    struct.pack_into("<3s8sHBHBHHBH", d, 0, b"\xeb\x3c\x90", b"MSDOS5.0", bps, spc, res, nfats, roots,
                     size // bps, 0xF0, fatsz)
    for f in range(nfats):
        base = (res + f * fatsz) * bps
        d[base:base + 3] = b"\xf0\xff\xff"
    root = (res + nfats * fatsz) * bps
    data = root + roots * 32
    # directory EFI at cluster 2, file GRUB.CFG at cluster 3
    d[root:root + 11] = b"EFI        "
    d[root + 11] = 0x10
    struct.pack_into("<H", d, root + 26, 2)
    e = data
    d[e:e + 11] = b"GRUB    CFG"
    struct.pack_into("<HI", d, e + 26, 3, 5)
    d[data + 512:data + 517] = b"hello"
    img = fatimg.FatImage(bytes(d))
    img._fat_set(2, 0xFFF)
    img._fat_set(3, 0xFFF)
    return img


def _primary(*pkgs):
    """Minimal primary.xml: pkgs = (name, version, [requires])."""
    body = ""
    for name, ver, req in pkgs:
        reqs = "".join(f'<rpm:entry name="{r}"/>' for r in req)
        body += (f'<package type="rpm"><name>{name}</name><arch>x86_64</arch><version epoch="0" ver="{ver}" rel="1.el9"/>'
                 f'<checksum type="sha256">00</checksum><location href="Packages/{name}.rpm"/><size package="1"/>'
                 f'<format><rpm:sourcerpm>{name}.src.rpm</rpm:sourcerpm>'
                 f'<rpm:provides><rpm:entry name="{name}"/></rpm:provides><rpm:requires>{reqs}</rpm:requires>'
                 f'</format></package>')
    return (f'<metadata xmlns="http://linux.duke.edu/metadata/common" xmlns:rpm="http://linux.duke.edu/metadata/rpm">'
            f'{body}</metadata>').encode()


class RepoAllowlist(unittest.TestCase):
    def test_only_allowlisted_packages_come_from_third_party_repo(self):
        remote = {
            "base": repotool.parse_primary(_primary(("openssl", "3.0", []), ("wget", "1.21", [])), "base"),
            # EPEL also carries a newer openssl and wget: they must never be picked
            "epel": repotool.parse_primary(_primary(("lxc", "4.0", ["wget", "openssl"]), ("openssl", "9.9", []),
                                                    ("wget", "9.9", [])), "epel"),
        }
        orig = repotool.load_remote_repo
        repotool.load_remote_repo = lambda url, name, cache: remote[name]
        try:
            res, pkgs = repotool.resolve(_primary(), {"base": "http://b/", "epel": {"url": "http://e/", "only": ["lxc"]}},
                                         ["lxc"], [], Path("."))
        finally:
            repotool.load_remote_repo = orig
        got = {p.name: (p.repo, p.evr[1]) for p in pkgs}
        self.assertEqual(got, {"lxc": ("epel", "4.0"), "wget": ("base", "1.21"), "openssl": ("base", "3.0")})


class Fat(unittest.TestCase):
    def test_read_write(self):
        img = make_fat12()
        self.assertEqual(img.read("/EFI/grub.cfg"), b"hello")
        big = b"x" * 5000
        img.write("/efi/GRUB.CFG", big)
        img2 = fatimg.FatImage(img.bytes())
        self.assertEqual(img2.read("/EFI/GRUB.CFG"), big)
        img2.write("/EFI/GRUB.CFG", b"small")
        self.assertEqual(fatimg.FatImage(img2.bytes()).read("/EFI/GRUB.CFG"), b"small")


class Security(unittest.TestCase):
    def test_password_hash(self):
        h = security.hash_password("Corr3ct-horse")
        self.assertTrue(security.verify_password("Corr3ct-horse", h))
        self.assertFalse(security.verify_password("wrong", h))

    def test_installer_hash_compatible(self):
        spec = importlib.util.spec_from_file_location("x", ROOT / "installer" / "lsxve-setup.py")
        src = (ROOT / "installer" / "lsxve-setup.py").read_text()
        ns = {}
        start = src.index("def scrypt_hash")
        exec("import base64, hashlib, secrets\n" + src[start:src.index("def sha512_crypt")], ns)
        h = ns["scrypt_hash"]("Install3r-pass")
        self.assertTrue(security.verify_password("Install3r-pass", h))


class DiskLayout(unittest.TestCase):
    """Fixed installer layout: 1 boot 1G, 2 swap 1G, 3 isos 32G, 4 root rest (ext4); 5 ESP / BIOS boot."""

    @classmethod
    def setUpClass(cls):
        src = (ROOT / "installer" / "lsxve-setup.py").read_text(encoding="utf-8")
        ns = {}
        consts = src[src.index("GIB = 1024 ** 3"):src.index("B, DIM, RED")]
        code = (src[src.index("def human"):src.index("def read(")] +
                src[src.index("def hardware_uefi"):src.index("def make_partitions")])
        exec("import os\n" + consts + code, ns)
        cls.ns = ns

    def test_bios_layout(self):
        ns = self.ns
        label, parts = ns["plan"]("sda", 100 * 1024 ** 3, False)
        self.assertEqual(label, "gpt")
        self.assertEqual([(n, mib) for n, mib, *_ in parts],
                         [(1, 1024), (2, 1024), (3, 32768), (4, 250), (5, 2), (6, None)])
        ks = ns["partitioning"]("sda", 100 * 1024 ** 3, False)
        self.assertEqual(ks[1:7], ["part /boot --fstype=ext4 --label=lsxve-boot --onpart=sda1",
                                   "part swap --onpart=sda2",
                                   "part /lsxve/iso --fstype=ext4 --label=lsxve-iso --onpart=sda3",
                                   "part /var/log/lsxve --fstype=ext4 --label=lsxve-log --onpart=sda4",
                                   "part biosboot --fstype=biosboot --onpart=sda5",
                                   "part / --fstype=ext4 --label=lsxve-root --onpart=sda6"])
        self.assertIn("ignoredisk --only-use=sda", ks)
        # the USB stick with the installation media stays visible to Anaconda (else "Found no CD-ROM")
        ks2 = ns["partitioning"]("sda", 100 * 1024 ** 3, True, ["sdb", "sda"])
        self.assertEqual(ks2[0], "ignoredisk --only-use=sda,sdb")
        self.assertTrue(all("sdb" not in l for l in ks2[1:]))     # nothing on the media disk is formatted
        src = (ROOT / "installer" / "lsxve-setup.py").read_text(encoding="utf-8")
        self.assertEqual(src.count("hardware_uefi(), media_disks())"), 2)   # GUI and text mode
        # nouveau off on the installed host (NVIDIA card next to integrated graphics took the console)
        self.assertIn('bootloader --timeout=5 --boot-drive=sda --append="rd.driver.blacklist=nouveau modprobe.blacklist=nouveau"', ks)
        sf = ns["sfdisk_script"]("sda", 100 * 1024 ** 3, False)
        self.assertIn("label: gpt", sf)
        self.assertIn("/dev/sda4 : size=250MiB, type=0FC63DAF-8483-4772-8E79-3D69D8477DE4", sf)
        self.assertIn("/dev/sda5 : size=2MiB, type=21686148-6449-6E6F-744E-656564454649", sf)
        # root is the last partition and takes the rest, so it can be grown in place
        self.assertTrue(sf.rstrip().splitlines()[-1].startswith("/dev/sda6 : type=4F68BCE3"))
        self.assertNotIn("xfs", " ".join(ks))

    def test_uefi_layout_nvme(self):
        ns = self.ns
        size = 256 * 1024 ** 3
        ks = ns["partitioning"]("nvme0n1", size, True)
        self.assertEqual(ks[5], "part /boot/efi --fstype=efi --onpart=nvme0n1p5")
        self.assertEqual(ks[6], "part / --fstype=ext4 --label=lsxve-root --onpart=nvme0n1p6")
        sf = ns["sfdisk_script"]("nvme0n1", size, True)
        self.assertIn("/dev/nvme0n1p5 : size=600MiB, type=C12A7328-F81F-11D2-BA4B-00A0C93EC93B", sf)
        self.assertTrue(sf.rstrip().splitlines()[-1].startswith("/dev/nvme0n1p6 : type="))
        lines = ns["layout_lines"]("nvme0n1", size, True)
        self.assertIn("oslog", lines[4])
        self.assertIn("root", lines[6])

    def test_log_partition_config(self):
        pk = ROOT / "packaging"
        rs = (pk / "etc" / "lsxve-rsyslog.conf").read_text(encoding="utf-8")
        self.assertIn('/var/log/lsxve/lsxve.log', rs)
        self.assertIn('$programname startswith "lsxve"', rs)
        lr = (pk / "etc" / "lsxve-logrotate").read_text(encoding="utf-8")
        self.assertIn("size 10M", lr)
        self.assertNotIn("delaycompress", lr)
        inst = (pk / "install-lsxve.sh").read_text(encoding="utf-8")
        self.assertIn("/etc/rsyslog.d/40-lsxve-local.conf", inst)
        self.assertIn("/etc/logrotate.d/lsxve", inst)
        self.assertIn("logrotate.timer.d/90-lsxve.conf", inst)
        self.assertIn("restorecon -R /var/log/lsxve", inst)
        self.assertIn("lsxve-log-purge.timer", inst)
        self.assertIn('"$PK"/systemd/*.timer', inst)
        tm = (pk / "systemd" / "lsxve-log-purge.timer").read_text(encoding="utf-8")
        self.assertIn("OnCalendar=weekly", tm)
        self.assertIn("Persistent=true", tm)
        sv = (pk / "systemd" / "lsxve-log-purge.service").read_text(encoding="utf-8")
        self.assertIn("RequiresMountsFor=/var/log/lsxve", sv)
        self.assertIn("-xdev", sv)
        self.assertIn("OnCalendar=hourly", (pk / "etc" / "lsxve-logrotate-timer.conf").read_text(encoding="utf-8"))

    def test_installed_boot_menu(self):
        """Installed host GRUB: installer colours, menu always shown, memtest86+ entry (UEFI + BIOS)."""
        pk = ROOT / "packaging"
        theme = (pk / "grub" / "05_lsxve_theme").read_text(encoding="utf-8")
        self.assertIn("set menu_color_highlight=white/blue", theme)
        mt = (pk / "grub" / "39_lsxve_memtest").read_text(encoding="utf-8")
        self.assertIn("chainloader $REL/memtest64.efi", mt)
        self.assertIn("linux16 $REL/memtest64.bin", mt)
        self.assertIn("prepare_grub_to_access_device", mt)
        inst = (pk / "install-lsxve.sh").read_text(encoding="utf-8")
        self.assertIn('"$PK/grub/05_lsxve_theme" "$PK/grub/39_lsxve_memtest" /etc/grub.d/', inst)
        self.assertIn("GRUB_TIMEOUT_STYLE=menu", inst)
        self.assertIn("grub2-mkconfig -o /boot/grub2/grub.cfg", inst)
        setup = (ROOT / "installer" / "lsxve-setup.py").read_text(encoding="utf-8")
        self.assertIn("def main():\n    require_uefi()", setup)


class Validation(unittest.TestCase):
    def test_names(self):
        self.assertEqual(v.hostname("esx01.lab.local"), "esx01.lab.local")
        for bad in ("-bad", "a" * 300, "x;rm -rf /", "a..b"):
            with self.assertRaises(v.ValidationError):
                v.hostname(bad)
        with self.assertRaises(v.ValidationError):
            v.password("short")
        with self.assertRaises(v.ValidationError):
            v.ipv4_interface("10.0.0.1", "f")
        self.assertEqual(v.ipv4_interface("10.0.0.1/24", "f"), "10.0.0.1/24")


class DomainXml(unittest.TestCase):
    def test_build_domain(self):
        from lsxve.api.routes_vm import validate_spec
        spec = validate_spec({"name": "win01", "os_type": "windows", "vcpus": 1, "memory_mib": 2048,
                              "firmware": "uefi", "secure_boot": True, "tpm": True})
        root = domxml.build_domain(spec, "kvm", [{"path": "/lsxve/datastores/d1/win01.qcow2", "block": False,
                                                  "format": "qcow2", "bus": "sata"}],
                                   "/lsxve/iso/win.iso", True, "admin")
        xml = domxml.tostring(root)
        self.assertIn("<name>win01</name>", xml)
        self.assertIn("listen=\"127.0.0.1\"", xml)       # VNC never exposed on the network
        self.assertIn("secure-boot", xml)
        self.assertIn("<smm", xml)
        self.assertIn("tpm", xml)
        with self.assertRaises(v.ValidationError):
            validate_spec({"name": "x", "vcpus": 1, "memory_mib": 512, "firmware": "bios", "secure_boot": True})
        with self.assertRaises(v.ValidationError):
            validate_spec({"name": "../etc", "vcpus": 1, "memory_mib": 512})

    def test_display_names_and_notes_with_diacritics(self):
        """VM names are display names (spaces, diacritics); disk files get an ASCII slug; notes keep any text."""
        from lsxve.api.routes_vm import validate_spec
        name, notes = "Můj server (Windows 11)", "Poznámka: řeší DNS & DHCP <lab>\nDruhý řádek\tžluťoučký kůň"
        spec = validate_spec({"name": name, "description": notes, "vcpus": 1, "memory_mib": 1024})
        self.assertEqual(spec["name"], name)
        self.assertEqual(v.file_slug(name), "Muj-server-Windows-11")
        self.assertEqual(v.file_slug("Žluť"), "Zlut")
        self.assertEqual(v.file_slug("ŘŘŘ (((")[:3], "RRR")
        self.assertEqual(v.file_slug("中文"), "vm")
        for bad in ("a/b", "x:y", "a  b", "-x", 'say "hi"', "a\nb", "x" * 81):
            with self.assertRaises(v.ValidationError):
                v.vm_name(bad)
        info = domxml.parse_domain(domxml.tostring(domxml.build_domain(spec, "kvm", [], None, False, "admin")))
        self.assertEqual(info["name"], name)
        self.assertEqual(info["description"], notes)

    def test_host_cd_drive_and_hidden_hypervisor(self):
        """A host CD/DVD drive is a block cdrom; switching between ISO and drive keeps target and bus;
        hiding the hypervisor sets kvm/hidden (+ Hyper-V vendor id) and is undone cleanly."""
        from lsxve.api.routes_vm import _media, validate_spec
        self.assertEqual(_media("host:sr0", "cdrom"), "host:sr0")
        self.assertEqual(_media("rocky.iso", "cdrom"), "rocky.iso")
        for bad in ("host:sda", "host:../sr0", "host:sr0;x", "/dev/sr0"):
            with self.assertRaises(v.ValidationError):
                _media(bad, "cdrom")
        cd = domxml.build_cdrom("/dev/sr0", "sdb")
        self.assertEqual(cd.get("type"), "block")
        self.assertEqual(cd.find("source").get("dev"), "/dev/loop240")     # EL9's QEMU has no host_cdrom driver
        self.assertEqual(domxml.cdrom_source(cd), "/dev/sr0")
        iso = domxml.cdrom_with_media(cd, "/lsxve/iso/a.iso")
        self.assertEqual((iso.get("type"), iso.find("source").get("file")), ("file", "/lsxve/iso/a.iso"))
        back = domxml.cdrom_with_media(iso, "/dev/sr1")
        self.assertEqual((back.get("type"), back.find("source").get("dev"), back.find("target").get("dev")), ("block", "/dev/loop241", "sdb"))
        self.assertIsNone(domxml.cdrom_with_media(back, None).find("source"))

        spec = validate_spec({"name": "gpu01", "os_type": "windows", "vcpus": 2, "memory_mib": 4096})
        root = domxml.build_domain(spec, "kvm", [], "/dev/sr0", False, "admin")
        self.assertEqual(domxml.parse_domain(domxml.tostring(root))["cdroms"][0]["path"], "/dev/sr0")
        self.assertFalse(domxml.parse_domain(domxml.tostring(root))["hide_hypervisor"])
        domxml.set_hide_hypervisor(root, True)
        xml = domxml.tostring(root)
        self.assertTrue(domxml.parse_domain(xml)["hide_hypervisor"])
        self.assertIn(domxml.HV_VENDOR_ID, xml)
        domxml.set_hide_hypervisor(root, False)
        xml = domxml.tostring(root)
        self.assertFalse(domxml.parse_domain(xml)["hide_hypervisor"])
        self.assertNotIn("<kvm", xml)
        self.assertNotIn(domxml.HV_VENDOR_ID, xml)
        self.assertIn("<relaxed", xml)                   # the other Hyper-V enlightenments stay

    def test_sound_card_over_vnc(self):
        """Sound: HD Audio card + "none" backend + the backend linked to the VNC display; off removes all three."""
        from lsxve.api.routes_vm import validate_spec
        spec = validate_spec({"name": "snd01", "vcpus": 1, "memory_mib": 1024, "sound": True})
        root = domxml.build_domain(spec, "kvm", [], None, False, "admin")
        info = domxml.parse_domain(domxml.tostring(root))
        self.assertTrue(info["sound"] and info["sound_console"])
        self.assertEqual(info["sound_model"], "ich9")
        self.assertEqual(root.find("devices/audio").get("type"), "none")
        self.assertEqual(root.find("devices/graphics/audio").get("id"), root.find("devices/sound/audio").get("id"))
        self.assertEqual(domxml.pending_changes(info, info), [])  # sound listed only when it differs
        self.assertIn("sound card off", domxml.pending_changes({**info, "sound": False}, {**info, "sound": True}))
        domxml.set_sound(root, True)                       # idempotent: still one of each
        self.assertEqual(len(root.findall("devices/sound")) + len(root.findall("devices/audio")), 2)
        domxml.set_sound(root, False)
        xml = domxml.tostring(root)
        for tag in ("<sound", "<audio"):
            self.assertNotIn(tag, xml)
        self.assertIn("<graphics", xml)
        self.assertFalse(domxml.parse_domain(xml)["sound"])

    def test_vbios_rom_files(self):
        """VBIOS: a PCI option ROM is recognised (vendor/device, BIOS + UEFI images), a dump with a header in
        front (nvflash / GPU-Z) is cut to the ROM, other files are refused; the ROM goes into <hostdev><rom>."""
        import base64, struct, tempfile
        import xml.etree.ElementTree as ET
        from unittest import mock
        from pathlib import Path
        from lsxve.host import vbios

        def image(vendor, device, code, last, blocks=1):
            b = bytearray(512 * blocks)
            b[0:2] = b"\x55\xaa"
            b[2] = blocks
            struct.pack_into("<H", b, 0x18, 0x20)
            b[0x20:0x24] = b"PCIR"
            struct.pack_into("<HH", b, 0x24, vendor, device)
            struct.pack_into("<H", b, 0x30, blocks)
            b[0x34] = code
            b[0x35] = 0x80 if last else 0
            return bytes(b)
        rom = image(0x10de, 0x2484, 0, False, 2) + image(0x10de, 0x2484, 3, True)
        info = vbios.inspect(rom)
        self.assertEqual((info["offset"], info["vendor"], info["device"], info["size"]), (0, "10de", "2484", 1536))
        self.assertEqual(info["types"], ["UEFI", "x86 BIOS"])
        dumped = b"NVGI" + b"\x00" * 0x3fc + b"\x55\xaa junk" + rom + b"\xff" * 300   # header + false 55AA + trailing fill
        self.assertEqual(vbios.inspect(dumped)["offset"], 0x400 + 7)
        for bad in (b"MZ" + b"\x00" * 1000, b"\x55\xaa" + b"\x00" * 100, b"\x00" * (3 * 1024 * 1024)):
            with self.assertRaises(v.ValidationError):
                vbios.inspect(bad)
        for bad in ("../x.rom", "x.bin", "a b.rom", ".rom"):
            with self.assertRaises(v.ValidationError):
                vbios.check_name(bad)
        with tempfile.TemporaryDirectory() as td, mock.patch.object(vbios, "VBIOS_DIR", Path(td)), \
                mock.patch.object(vbios, "_label", lambda p: None), mock.patch.object(vbios, "_persist_label", lambda: None):
            res = vbios.store("rtx3070.rom", base64.b64encode(dumped).decode())
            self.assertEqual(res["stripped"], 0x407)
            self.assertEqual((Path(td) / "rtx3070.rom").read_bytes(), rom)          # header and fill removed
            self.assertEqual(vbios.list_roms()[0]["device"], "2484")
            self.assertEqual(vbios.rom_path("rtx3070.rom"), str(Path(td) / "rtx3070.rom"))
            with self.assertRaises(v.ValidationError):
                vbios.rom_path("other.rom")
        el = domxml.build_hostdev({"type": "pci", "address": "0000:01:00.0", "rom_path": "/var/lib/lsxve/vbios/rtx3070.rom"})
        h = domxml._parse_hostdev(el)
        self.assertEqual((h["rom"], h["id"]), ("rtx3070.rom", "pci:0000:01:00.0"))
        root = ET.fromstring("<domain><devices/></domain>")
        root.find("devices").append(domxml.build_hostdev({"type": "pci", "address": "0000:01:00.0"}))
        self.assertTrue(domxml.set_hostdev_rom(root, "0000:01:00.0", "/var/lib/lsxve/vbios/a.rom"))
        self.assertEqual(root.find("devices/hostdev/rom").get("file"), "/var/lib/lsxve/vbios/a.rom")
        self.assertTrue(domxml.set_hostdev_rom(root, "0000:01:00.0", None))
        self.assertIsNone(root.find("devices/hostdev/rom"))
        self.assertFalse(domxml.set_hostdev_rom(root, "0000:02:00.0", None))

    def test_hostdev_plan_needs_whole_iommu_group(self):
        from unittest import mock
        from lsxve.hv import driver
        from lsxve.host import hardware
        D = driver.Hypervisor
        peers = {"0000:01:00.0": [{"address": "0000:01:00.1", "class": "0x040300", "driver": "snd_hda_intel"}],
                 "0000:01:00.1": [{"address": "0000:01:00.0", "class": "0x030000", "driver": "nouveau"}]}
        gpu, audio = {"type": "pci", "address": "0000:01:00.0"}, {"type": "pci", "address": "0000:01:00.1"}
        with mock.patch.object(hardware, "iommu_peers", lambda a: peers.get(a, [])):
            with self.assertRaises(driver.Conflict) as e:
                D._check_hostdev_plan([], [], [gpu], False)
            self.assertIn("0000:01:00.1", str(e.exception))
            D._check_hostdev_plan([], [], [gpu, audio], False)          # whole group: fine
            with self.assertRaises(driver.Conflict):
                D._check_hostdev_plan([], [], [gpu, audio], True)       # PCI only while powered off
            D._check_hostdev_plan([], [], [{"type": "usb", "vendor": "046d", "product": "c52b"}], True)

    def test_finish_install_ejects_iso_and_boots_disk(self):
        """After the guest OS is installed: ISO out of the drive, hard disk first, marker gone."""
        import types
        from lsxve.api.routes_vm import validate_spec
        from lsxve.hv import driver
        spec = validate_spec({"name": "lin01", "vcpus": 1, "memory_mib": 1024, "boot_order": ["cdrom", "disk", "network"]})
        iso = "/lsxve/iso/rocky.iso"
        xml = domxml.tostring(domxml.build_domain(spec, "kvm", [{"path": "/lsxve/datastores/d1/lin01.qcow2", "block": False,
                                                                  "format": "qcow2", "bus": "virtio"}], iso, False, "admin"))
        info = domxml.parse_domain(xml)
        self.assertEqual(info["install_media"], iso)
        self.assertEqual(info["boot_order"][0], "cdrom")
        no = validate_spec({"name": "lin02", "vcpus": 1, "memory_mib": 1024, "auto_eject": False})
        self.assertIsNone(domxml.parse_domain(domxml.tostring(domxml.build_domain(no, "kvm", [], iso, False, "a")))["install_media"])
        self.assertEqual(domxml.disk_first(["cdrom", "disk", "network"]), ["disk", "cdrom", "network"])

        class Dom:
            def __init__(self, x): self.x = x
            def isPersistent(self): return True
            def isActive(self): return False
            def XMLDesc(self, flags): return self.x
            def name(self): return "lin01"
            def info(self): return [5]
            def updateDeviceFlags(self, dev, flags):
                import xml.etree.ElementTree as ET
                root, new = ET.fromstring(self.x), ET.fromstring(dev)
                devs = root.find("devices")
                for i, d in enumerate(list(devs)):
                    if d.tag == "disk" and d.find("target").get("dev") == new.find("target").get("dev"):
                        devs.remove(d)
                        devs.insert(i, new)
                self.x = domxml.tostring(root)
        dom = Dom(xml)
        conn = types.SimpleNamespace(lookupByUUIDString=lambda u: dom, defineXMLFlags=lambda x, f: setattr(dom, "x", x))
        fake = types.SimpleNamespace(VIR_DOMAIN_XML_SECURE=1, VIR_DOMAIN_XML_INACTIVE=2, VIR_DOMAIN_AFFECT_LIVE=1,
                                     VIR_DOMAIN_AFFECT_CONFIG=2, VIR_DOMAIN_DEVICE_MODIFY_FORCE=4, libvirtError=RuntimeError)
        saved = driver.libvirt
        events = []
        try:
            driver.libvirt = fake
            hv = driver.Hypervisor.__new__(driver.Hypervisor)
            hv.conn = lambda: conn
            hv.on_domain_event = events.append
            hv._started = {"u1": 1000.0}
            self.assertIsNone(hv.finish_install("u1", "reboot", 1060.0))         # 60 s after power on: too early
            self.assertEqual(domxml.parse_domain(dom.x)["install_media"], iso)
            res = hv.finish_install("u1", "shutdown", 1600.0)
            after = domxml.parse_domain(dom.x)
            self.assertIsNone(after["install_media"])
            self.assertTrue(all(not c["path"] for c in after["cdroms"]))        # ISO ejected
            self.assertEqual(after["boot_order"][0], "disk")                    # hard disk boots first
            self.assertEqual(res["iso"], "rocky.iso")
            self.assertEqual(events[-1]["event"], "installed")
            self.assertIsNone(hv.finish_install("u1", "agent"))                 # done once only
        finally:
            driver.libvirt = saved

    def test_notes_take_any_text_names_do_not(self):
        """Notes keep spaces and diacritics through the API and the domain XML; names stay plain ASCII."""
        from lsxve.api.routes_vm import validate_spec
        note = "Poznámka s mezerou: ěščřžýáíé ŮÚ\ndruhý řádek"
        self.assertEqual(v.text(note, "description", 1000), note)
        spec = validate_spec({"name": "web01", "vcpus": 1, "memory_mib": 1024, "description": note})
        xml = domxml.tostring(domxml.build_domain(spec, "kvm", [], None, False, "admin"))
        self.assertEqual(domxml.parse_domain(xml)["description"], note)
        for bad in ("Můj server", "web 01", "žluťoučký", "a/b"):
            with self.assertRaises(v.ValidationError, msg=bad):
                v.name(bad)
        self.assertEqual(v.name("Muj-server-1"), "Muj-server-1")

    def test_unplug_cable_on_running_vm(self):
        """Disconnecting the virtual cable keeps everything libvirt compares on a running VM."""
        import xml.etree.ElementTree as ET
        live = ET.fromstring(
            "<domain><devices><interface type='network'><mac address='52:54:00:aa:bb:cc'/>"
            "<source network='default' portid='1234' bridge='br0'/><target dev='vnet3'/><model type='virtio'/>"
            "<alias name='net0'/><address type='pci' domain='0x0000' bus='0x01' slot='0x00' function='0x0'/>"
            "</interface></devices></domain>")
        el = domxml.interface_elements(live, "52:54:00:AA:BB:CC")[0]          # MAC match ignores case
        down = domxml.nic_with_changes(el, "network", "default", False)
        x = domxml.tostring(down)
        for keep in ("target dev=\"vnet3\"", "alias name=\"net0\"", "slot=\"0x00\"", "bridge=\"br0\"", "type=\"virtio\""):
            self.assertIn(keep, x)
        self.assertEqual(down.find("link").get("state"), "down")
        up = domxml.nic_with_changes(down, "network", "default", True)
        self.assertEqual([l.get("state") for l in up.findall("link")], ["up"])   # replaced, not doubled
        moved = domxml.nic_with_changes(el, "network", "lan2", None)
        self.assertEqual(moved.find("source").get("network"), "lan2")
        self.assertIsNone(moved.find("link"))
        self.assertIsNotNone(el.find("source").get("portid"))                   # original untouched
        src = (ROOT / "src/lsxve/hv/driver.py").read_text()
        body = src.split('for n in changes.get("update_nics", []):', 1)[1].split('for n in changes.get("add_nics"', 1)[0]
        self.assertIn("VIR_DOMAIN_AFFECT_LIVE", body)                           # live and config separately
        self.assertIn("VIR_DOMAIN_AFFECT_CONFIG", body)
        self.assertNotIn("build_nic(", body)                                    # never a rebuilt device

    def test_guest_agent_channel_state(self):
        from lsxve.api.routes_vm import validate_spec
        spec = validate_spec({"name": "lin01", "vcpus": 1, "memory_mib": 1024})
        xml = domxml.tostring(domxml.build_domain(spec, "kvm", [], None, False, "admin"))
        info = domxml.parse_domain(xml)
        self.assertEqual(info["guest_agent"], "configured")      # inactive XML: channel without state
        self.assertEqual(info["created_by"], "admin")
        live = xml.replace('name="org.qemu.guest_agent.0"', 'name="org.qemu.guest_agent.0" state="connected"')
        self.assertEqual(domxml.parse_domain(live)["guest_agent"], "connected")


class Dcui(unittest.TestCase):
    def test_kernel_messages_go_to_tty12(self):
        src = (ROOT / "src/lsxve/dcui/main.py").read_text()   # curses is not importable on every build host
        for needle in ("TIOCLINUX = 0x541C", "TIOCL_SETKMSGREDIRECT = 11", "KMSG_VT = 12", "redirect_kernel_messages()"):
            self.assertIn(needle, src)
        unit = (ROOT / "packaging/systemd/lsxve-syslog-console.service").read_text()
        self.assertIn("TTYPath=/dev/tty11", unit)
        self.assertIn("lsxve-syslog-console.service", (ROOT / "packaging/install-lsxve.sh").read_text())


class BridgedNetwork(unittest.TestCase):
    def test_bridge_copies_ip_configuration(self):
        from lsxve.host import mgmtbridge
        dhcp = {"type": "ethernet", "ipv4": {"method": "auto", "addresses": [], "gateway": None, "dns": []},
                "ipv6": {"method": "auto"}}
        self.assertEqual(mgmtbridge.ip_args(dhcp, ""), ["ipv4.method", "auto", "ipv6.method", "auto"])
        static = {"type": "ethernet", "ipv4": {"method": "manual", "addresses": ["10.6.0.8/8"], "gateway": "10.0.0.138",
                                                "dns": ["10.0.0.138", "1.1.1.1"]}, "ipv6": {"method": "ignore"}}
        a = mgmtbridge.ip_args(static, "lan")
        self.assertEqual(a, ["ipv4.method", "manual", "ipv4.addresses", "10.6.0.8/8", "ipv4.gateway", "10.0.0.138",
                             "ipv4.dns", "10.0.0.138 1.1.1.1", "ipv4.dns-search", "lan", "ipv6.method", "ignore"])
        p = mgmtbridge.port_args("br0", "ens33", static)
        self.assertEqual(p[:6], ["connection", "add", "type", "ethernet", "ifname", "ens33"])
        self.assertIn("master", p)
        self.assertEqual(p[p.index("master") + 1], "br0")
        vl = mgmtbridge.port_args("br0", "ens33.10", {"type": "vlan", "vlan": {"parent": "ens33", "id": "10"}})
        self.assertEqual(vl[:10], ["connection", "add", "type", "vlan", "ifname", "ens33.10", "dev", "ens33", "id", "10"])

    def test_bridge_state_never_stays_setting_up(self):
        """Every outcome is recorded, so DCUI and the web console never show "setting up" for ever."""
        import tempfile
        from unittest import mock
        from lsxve.host import mgmtbridge as mb
        with tempfile.TemporaryDirectory() as d,                 mock.patch.object(mb, "STATE_FILE", Path(d) / "management-bridge.json"),                 mock.patch.object(mb.config, "load", return_value={"management_bridge": "br0"}),                 mock.patch.object(mb.proc, "which", return_value=True):
            # no default route: "waiting" with a reason (the agent retries every minute)
            with mock.patch.object(mb, "_default_route_dev", return_value=None):
                st = mb.ensure(wait=0)
            self.assertEqual(st["status"], "waiting")
            self.assertEqual(mb.status()["status"], "waiting")
            self.assertTrue(mb.status()["reason"])
            # an error before the switch-over: "failed" (Retry offered), not an endless "pending"
            with mock.patch.object(mb, "_default_route_dev", side_effect=OSError("boom")):
                st = mb.ensure(wait=0)
            self.assertEqual(st["status"], "failed")
            self.assertIn("boom", mb.status()["reason"])
            # nmcli missing: "skipped" and recorded
            mb.STATE_FILE.unlink()
            with mock.patch.object(mb.proc, "which", return_value=False):
                self.assertEqual(mb.ensure()["status"], "skipped")
            self.assertEqual(mb._read_state()["status"], "skipped")
            # an interrupted attempt is reported as failed once it is stale
            mb._write_state({"status": "working", "bridge": "br0"})
            self.assertEqual(mb.status()["status"], "working")
            st = json.loads(mb.STATE_FILE.read_text()); st["ts"] = 0
            mb.STATE_FILE.write_text(json.dumps(st))
            self.assertEqual(mb.status()["status"], "failed")
            # a bridge set up earlier but not up after boot: activated again, never converted twice
            mb._write_state({"status": "done", "bridge": "br0", "port": "eno1"})
            calls = []
            with mock.patch.object(mb, "is_bridge", return_value=False),                     mock.patch.object(mb.proc, "run", side_effect=lambda a, **k: calls.append(a)),                     mock.patch.object(mb, "_uptime", return_value=600),                     mock.patch.object(mb, "_convert") as conv,                     mock.patch.object(mb.time, "sleep"),                     mock.patch.object(mb.time, "time", side_effect=__import__("itertools").count(0, 30)):
                st = mb.ensure(); mb.retry()
                self.assertEqual(st["status"], "down")
                self.assertEqual(mb.status()["status"], "down")
                conv.assert_not_called()
            self.assertIn([mb.NMCLI, "connection", "up", "br0"], calls)
            self.assertEqual(mb._read_state()["status"], "done")          # record kept, not deleted
            with mock.patch.object(mb, "is_bridge", return_value=False), mock.patch.object(mb, "_uptime", return_value=20):
                self.assertEqual(mb.status()["status"], "done")              # just booted: still starting
        src = (ROOT / "src/lsxve/agent/server.py").read_text()
        self.assertIn('while st.get("status") == "waiting":', src)

    def test_default_network_is_bridged(self):
        xml = domxml.build_network({"name": "default", "mode": "bridge", "bridge": "br0"})
        self.assertIn('<forward mode="bridge"', xml)
        self.assertNotIn("<ip", xml)
        info = domxml.parse_network(xml)
        self.assertEqual((info["mode"], info["bridge"]), ("bridge", "br0"))


class Lxc(unittest.TestCase):
    CFG = """# Template used to create this container: /usr/share/lxc/templates/lxc-download
lxc.include = /usr/share/lxc/config/common.conf
lxc.idmap = u 0 100000 65536
lxc.idmap = g 0 100000 65536
lxc.rootfs.path = dir:/var/lib/lxc/web1/rootfs
lxc.uts.name = web1
lxc.net.0.type = veth
lxc.net.0.link = virbr0
lxc.cgroup2.memory.max = 268435456
"""

    def test_config_rewrite_only_touches_managed_keys(self):
        out = lxc.rewrite_config(self.CFG, {lxc.K_MEM: str(512 * 1048576), lxc.K_AUTO: "1", lxc.K_IP4: None})
        items = lxc.parse_config(out)
        self.assertEqual(lxc.cfg_get(items, lxc.K_MEM), "536870912")
        self.assertEqual(lxc.cfg_get(items, lxc.K_AUTO), "1")
        self.assertIsNone(lxc.cfg_get(items, lxc.K_IP4))
        self.assertEqual([k for k, _ in items].count(lxc.K_MEM), 1)
        self.assertIn("# Template used", out)
        self.assertEqual(lxc._rootfs(items), "/var/lib/lxc/web1/rootfs")
        self.assertEqual(lxc._cpus(lxc.parse_config("lxc.cgroup2.cpu.max = 200000 100000")), 2.0)
        self.assertEqual(lxc._cpus(items), 0.0)
        # idempotent: rewriting again does not duplicate the marker or keys
        again = lxc.rewrite_config(out, {lxc.K_AUTO: "1"})
        self.assertEqual(again.count("# managed by LSX-VE"), 1)

    def test_parse_info(self):
        i = lxc.parse_info("Name:           web1\nState:          RUNNING\nPID:            4242\n"
                           "IP:             192.168.122.50\nIP:             fd00::5\nCPU use:        123456789\n"
                           "Memory use:     52428800\nLink:           vethX\n TX bytes:      100\n")
        self.assertEqual(i["state"], "running")
        self.assertEqual(i["pid"], 4242)
        self.assertEqual(i["ips"], ["192.168.122.50", "fd00::5"])
        self.assertEqual(i["memory_bytes"], 52428800)
        self.assertEqual(i["tx_bytes"], 100)
        self.assertEqual(lxc.parse_info("State: STOPPED")["state"], "stopped")
        # "lxc-info -s -H" output: the bare value only (this was reported as "unknown")
        self.assertEqual(lxc.parse_info("RUNNING\n")["state"], "running")
        self.assertEqual(lxc.parse_info("STOPPED")["state"], "stopped")
        src = (ROOT / "src" / "lsxve" / "ct" / "lxc.py").read_text(encoding="utf-8")
        self.assertNotIn('"lxc-info", name, "-s", "-H"', src)
        unit = (ROOT / "packaging" / "systemd" / "lsxve-ct@.service").read_text(encoding="utf-8")
        self.assertIn("ExecStop=-/usr/bin/lxc-stop", unit)
        self.assertIn("--logfile=/var/log/lsxve/lxc-%i.log", unit)

    def test_parse_index(self):
        idx = lxc.parse_index("debian;bookworm;amd64;default;20250101_05:24;/images/debian/bookworm/amd64/default/x\n"
                              "debian;bookworm;arm64;default;20250101_05:24;/images/x\n"
                              "bad;rel$;amd64;default;1;/x\n"
                              "alpine;3.20;amd64;cloud;20250101;/images/alpine\n")
        self.assertEqual([(i["distro"], i["release"], i["variant"]) for i in idx],
                         [("alpine", "3.20", "cloud"), ("debian", "bookworm", "default")])

    def test_validate_spec(self):
        good = {"name": "web1", "source": {"type": "download", "distro": "debian", "release": "bookworm"},
                "bridge": "virbr0", "memory_mib": 512, "cpus": 2, "root_password": "Ctr-Pass1"}
        s = lxc.validate_spec(good)
        self.assertTrue(s["unprivileged"])
        self.assertEqual(s["ipv4"], "dhcp")
        self.assertEqual(s["source"]["variant"], "default")
        for bad in ({"name": "web_1"}, {"name": "status"}, {"name": "-x"},
                    {"source": {"type": "download", "distro": "debian;rm", "release": "x"}},
                    {"source": {"type": "tarball", "file": "../etc/shadow.tar"}},
                    {"source": {"type": "tarball", "file": "rootfs.zip"}},
                    {"bridge": "virbr0 x"}, {"ipv4": "10.0.0.5"}, {"root_password": ""},
                    {"source": {"type": "oci"}}):
            with self.assertRaises(v.ValidationError, msg=str(bad)):
                lxc.validate_spec({**good, **bad})

    def test_os_release_ignores_symlinks(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            os.makedirs(os.path.join(d, "etc"))
            with open(os.path.join(d, "etc", "os-release"), "w") as f:
                f.write('NAME="Debian GNU/Linux"\nPRETTY_NAME="Debian GNU/Linux 12 (bookworm)"\n')
            self.assertEqual(lxc.os_release(d), "Debian GNU/Linux 12 (bookworm)")
            self.assertIsNone(lxc._safe_file(d, "etc/missing"))
            if hasattr(os, "symlink"):
                try:
                    os.remove(os.path.join(d, "etc", "os-release"))
                    os.symlink("/etc/hostname", os.path.join(d, "etc", "os-release"))
                except OSError:
                    return  # no symlink privilege (Windows)
                self.assertIsNone(lxc._safe_file(d, "etc/os-release"))


class Batch2(unittest.TestCase):
    VM = {"name": "web01", "vcpus": 2, "memory_mib": 2048, "os_type": "linux", "os_variant": "Rocky Linux 9",
          "description": "test", "hardware": {"firmware": "uefi", "nics": [{"source": "default", "model": "virtio",
                                                                           "mac": "52:54:00:00:00:01"}],
                                              "disks": [{"target": "vda", "capacity": 10 * 2 ** 30}], "cdroms": []}}

    def test_ovf_roundtrip(self):
        from lsxve.hv import ovf
        text = ovf.build(self.VM, [{"file": "web01-disk1.vmdk", "size": 123456, "capacity": 10 * 2 ** 30}])
        info = ovf.parse(text)
        self.assertEqual(info["name"], "web01")
        self.assertEqual(info["vcpus"], 2)
        self.assertEqual(info["memory_mib"], 2048)
        self.assertEqual(info["firmware"], "uefi")
        self.assertEqual([d["file"] for d in info["disks"]], ["web01-disk1.vmdk"])
        self.assertEqual(info["disks"][0]["capacity"], 10 * 2 ** 30)
        self.assertEqual(len(info["nics"]), 1)
        with self.assertRaises(Exception):   # no DTD / entity expansion
            ovf.parse('<?xml version="1.0"?><!DOCTYPE x [<!ENTITY a "b">]><x>&a;</x>')
        self.assertEqual(ovf.nic_model("VmxNet3", "windows"), "e1000e")
        self.assertEqual(ovf.nic_model("VmxNet3", "linux"), "virtio")

    def test_tuning_hostdev_autostart(self):
        import xml.etree.ElementTree as ET
        from lsxve.api.routes_vm import validate_spec
        spec = {**validate_spec({"name": "t1", "vcpus": 1, "memory_mib": 1024, "cpu_hotadd": True}), "vcpus_max": 4}
        root = domxml.build_domain(spec, "kvm", [{"path": "/lsxve/datastores/d1/t1.qcow2", "block": False,
                                                  "format": "qcow2", "bus": "virtio"}], None, False, "admin")
        domxml.set_tuning(root, cpu_shares=2000, cpu_quota_us=50000, mem_lock=True)
        root.find("devices").append(domxml.build_hostdev({"type": "pci", "address": "0000:03:00.1"}))
        root.find("devices").append(domxml.build_hostdev({"type": "usb", "vendor": "046d", "product": "c52b"}))
        domxml.set_disk_iotune(root.find("devices/disk"), 500, 50 * 2 ** 20)
        domxml.set_video(root, "vga", 32)
        md = root.find("metadata")
        if md is None:
            md = ET.SubElement(root, "metadata")
        md.append(ET.fromstring(domxml.build_autostart({"enabled": True, "order": 2, "start_delay": 10,
                                                        "stop_action": "poweroff"})))
        info = domxml.parse_domain(domxml.tostring(root))
        self.assertEqual(info["cpu_shares"], 2000)
        self.assertEqual(info["cpu_quota_us"], 50000)
        self.assertTrue(info["mem_locked"])
        self.assertEqual(info["video"]["model"], "vga")
        self.assertEqual(info["video"]["vram_mib"], 32)
        self.assertEqual({h["id"] for h in info["hostdevs"]}, {"pci:0000:03:00.1", "usb:046d:c52b"})
        self.assertEqual(info["disks"][0]["iops_limit"], 500)
        self.assertEqual(info["disks"][0]["bps_limit"], 50 * 2 ** 20)
        a = info["autostart_cfg"]
        self.assertTrue(a["enabled"])
        self.assertEqual((a["order"], a["start_delay"], a["stop_action"], a["stop_delay"]), (2, 10, "poweroff", -1))
        self.assertTrue(info["cpu_hotadd"])
        self.assertEqual((info["vcpus"], info["vcpus_max"]), (1, 4))

    def test_portgroup_network(self):
        xml = domxml.build_network({"name": "VLAN20", "mode": "bridge", "bridge": "br0v20", "vswitch": "br0", "vlan": 20})
        n = domxml.parse_network(xml)
        self.assertEqual((n["vswitch"], n["vlan"], n["bridge"]), ("br0", 20, "br0v20"))

    def test_vswitch_and_bridge_helpers(self):
        from lsxve.host import mgmtbridge, vswitch
        self.assertEqual(vswitch.backing_name("br0", 20), "br0v20")
        self.assertLessEqual(len(vswitch.backing_name("averyverylongswitch", 4094)), 15)   # IFNAMSIZ
        self.assertEqual(mgmtbridge.mtu_of("9000"), 9000)
        self.assertIsNone(mgmtbridge.mtu_of("auto"))
        self.assertIsNone(mgmtbridge.mtu_of("1500"))
        args = mgmtbridge.bond_port_args("br0")
        self.assertIn("connection.master", args)
        self.assertEqual(args[args.index("ipv4.method") + 1], "disabled")

    def test_cpu_quota(self):
        from lsxve.api import routes_vm
        self.assertEqual(routes_vm.cpu_quota_from_mhz(0), 0)
        self.assertGreater(routes_vm.cpu_quota_from_mhz(1000), 0)

    def test_alarm_levels(self):
        from lsxve.api.alarms import AlarmManager
        cfg = {"warning": 80, "critical": 90}
        self.assertIsNone(AlarmManager._level(50, cfg))
        self.assertEqual(AlarmManager._level(85, cfg), "warning")
        self.assertEqual(AlarmManager._level(95, cfg), "critical")



class Batch3(unittest.TestCase):
    """Memory hot add, file-backed serial ports, laptop power handling."""

    def _dom(self, **kw):
        from lsxve.api.routes_vm import validate_spec
        spec = {**validate_spec({"name": "m1", "vcpus": 2, "memory_mib": 2048, **kw}), "vcpus_max": 4,
                "mem_max_mib": 16384}
        return domxml.build_domain(spec, "kvm", [{"path": "/d/m1.qcow2", "block": False, "format": "qcow2",
                                                  "bus": "virtio"}], None, False, "admin")

    def test_memory_hotadd(self):
        root = self._dom(mem_hotadd=True, cpu_hotadd=True)
        info = domxml.parse_domain(domxml.tostring(root))
        self.assertTrue(info["mem_hotadd"])
        self.assertEqual((info["mem_max_mib"], info["memory_mib"], info["mem_dimms"]), (16384, 2048, 0))
        cell = root.find("cpu/numa/cell")
        self.assertEqual((cell.get("cpus"), cell.get("memory")), ("0-3", "2048"))
        self.assertEqual(root.find("maxMemory").get("slots"), str(domxml.MEM_SLOTS))
        # a hot-added DIMM, as libvirt stores it in the persistent config
        root.find("devices").append(domxml.build_dimm(1024))
        root.find("memory").text = str(3072 * 1024)
        root.find("memory").set("unit", "KiB")
        info = domxml.parse_domain(domxml.tostring(root))
        self.assertEqual((info["memory_mib"], info["mem_dimms"]), (3072, 1))
        # rewriting the configuration folds the DIMMs into the boot memory
        domxml.set_memory(root, 4096, True, 16384)
        info = domxml.parse_domain(domxml.tostring(root))
        self.assertEqual((info["memory_mib"], info["mem_dimms"]), (4096, 0))
        self.assertEqual(root.find("cpu/numa/cell").get("memory"), "4096")
        domxml.set_vcpus(root, 2, False, 2)
        self.assertEqual(root.find("cpu/numa/cell").get("cpus"), "0-1")
        domxml.set_memory(root, 4096, False, 0)
        info = domxml.parse_domain(domxml.tostring(root))
        self.assertFalse(info["mem_hotadd"])
        self.assertIsNone(root.find("cpu/numa"))
        self.assertIsNone(root.find("maxMemory"))

    def test_no_hotadd_by_default(self):
        root = self._dom()
        self.assertIsNone(root.find("maxMemory"))
        self.assertIsNone(root.find("cpu/numa"))

    def test_serial_ports(self):
        root = self._dom()
        root.find("devices").append(domxml.build_serial_file(1, "/lsxve/datastores/d1/m1-com2.log"))
        info = domxml.parse_domain(domxml.tostring(root))
        self.assertEqual([(x["port"], x["type"], x["console"]) for x in info["serials"]],
                         [(0, "pty", True), (1, "file", False)])
        self.assertEqual(info["serials"][1]["path"], "/lsxve/datastores/d1/m1-com2.log")
        self.assertEqual(info["usb_controllers"], ["qemu-xhci"])

    def test_laptop_power_config(self):
        pk = ROOT / "packaging"
        logind = (pk / "etc" / "lsxve-logind.conf").read_text(encoding="utf-8")
        for k in ("HandleLidSwitch", "HandleLidSwitchExternalPower", "HandleLidSwitchDocked",
                  "HandleSuspendKey", "HandleHibernateKey", "IdleAction"):
            self.assertIn(k + "=ignore", logind.splitlines())
        self.assertIn("AllowSuspend=no", (pk / "etc" / "lsxve-sleep.conf").read_text(encoding="utf-8"))
        inst = (pk / "install-lsxve.sh").read_text(encoding="utf-8")
        self.assertIn("logind.conf.d/90-lsxve.conf", inst)
        self.assertIn("systemctl mask sleep.target suspend.target hibernate.target", inst)
        from lsxve.host import hardware
        self.assertIsInstance(hardware.is_laptop(), bool)
        self.assertIn(8 + 2, hardware.LAPTOP_CHASSIS)  # "Notebook"



class VmStart(unittest.TestCase):
    """VMs that could not be powered on: host CD/DVD drive (host_cdrom) and an adapter on "bridge default"."""

    LIVE = ("<interface type='bridge'><mac address='52:54:00:aa:bb:cc'/>"
            "<source network='default' portid='7e0c' bridge='br0'/><target dev='vnet0'/><model type='virtio'/></interface>")
    SAVED = ("<interface type='network'><mac address='52:54:00:aa:bb:cc'/><source network='default'/>"
             "<model type='virtio'/></interface>")

    def test_running_vm_reports_its_virtual_network(self):
        """libvirt shows an adapter on a bridged network as type=bridge while the VM runs."""
        dom = domxml.parse_domain(f"<domain><name>w</name><devices>{self.LIVE}</devices></domain>")
        self.assertEqual((dom["nics"][0]["type"], dom["nics"][0]["source"]), ("network", "default"))
        for xml in (self.LIVE, self.SAVED):       # unplugging the cable must leave the connection alone
            new = domxml.nic_with_changes(ET.fromstring(xml), "network", "default", False)
            self.assertEqual(new.find("source").attrib, ET.fromstring(xml).find("source").attrib)
            self.assertEqual(new.get("type"), ET.fromstring(xml).get("type"))
        new = domxml.nic_with_changes(ET.fromstring(self.LIVE), "bridge", "br1", None)
        self.assertEqual((new.get("type"), new.find("source").attrib), ("bridge", {"bridge": "br1"}))

    def _nic(self, bridge):
        return ET.fromstring("<domain><devices><interface type='bridge'><mac address='52:54:00:aa:bb:cc'/>"
                             f"<source bridge='{bridge}'/></interface></devices></domain>")

    def test_repair(self):
        nets = {"default": "br0", "br7": "br7"}
        root = self._nic("default")
        self.assertEqual(len(domxml.repair_saved(root, nets, lambda d: False)), 1)
        i = root.find("devices/interface")
        self.assertEqual((i.get("type"), i.find("source").attrib), ("network", {"network": "default"}))
        self.assertEqual(domxml.repair_saved(root, nets, lambda d: False), [])
        # left alone: a real device, a bridge that is not up yet, a name nobody knows, a network's own bridge
        for br, dev in (("default", True), ("br0", False), ("br9", False), ("br7", False)):
            root = self._nic(br)
            self.assertEqual(domxml.repair_saved(root, nets, lambda d: dev), [], br)
            self.assertEqual(root.find("devices/interface").get("type"), "bridge")

    def _start(self, xml, create=None, attach=None):
        from lsxve.hv import start
        log = []

        class Dom:
            def __init__(self):
                self.xml = xml

            def XMLDesc(self, flags):
                assert flags == 3, "the saved definition with its VNC password"
                return self.xml

            def name(self):
                return "Windows"

            def UUIDString(self):
                return "u1"

            def create(self):
                log.append("create")
                if create:
                    raise create

        dom = Dom()

        class Net:
            def name(self):
                return "default"

            def XMLDesc(self, flags):
                return "<network><name>default</name><forward mode='bridge'/><bridge name='br0'/></network>"

        class Conn:
            def listAllNetworks(self, flags):
                return [Net()]

            def defineXML(self, new):
                log.append("define")
                dom.xml = new

            def lookupByUUIDString(self, u):
                return dom
        fake = unittest.mock.Mock(VIR_DOMAIN_XML_INACTIVE=2, VIR_DOMAIN_XML_SECURE=1)

        def do_attach(d):
            log.append(f"attach {d}")
            if attach:
                raise attach
        with unittest.mock.patch.dict(sys.modules, {"libvirt": fake}):
            try:
                start.start(Conn(), dom, do_attach, lambda d: log.append(f"detach {d}"))
            except RuntimeError as e:
                log.append(str(e))
        return log, dom.xml

    def test_start(self):
        old = ("<domain><name>Windows</name><devices><disk type='block' device='cdrom'><driver name='qemu' type='raw'/>"
               "<source dev='/dev/sr0'/><target dev='sda' bus='sata'/></disk><interface type='bridge'>"
               "<source bridge='default'/></interface></devices></domain>")
        log, xml = self._start(old)
        self.assertEqual(log, ["define", "attach /dev/sr0", "create", "detach /dev/sr0"])
        self.assertIn('dev="/dev/loop240"', xml)
        self.assertNotIn("sr0", xml)
        self.assertIn('network="default"', xml)
        self.assertEqual(self._start(xml)[0], ["attach /dev/sr0", "create", "detach /dev/sr0"])      # nothing to repair
        # the drive is released when the VM does not start, and nothing is started without a disc
        self.assertEqual(self._start(xml, create=RuntimeError("no memory"))[0],
                         ["attach /dev/sr0", "create", "detach /dev/sr0", "no memory"])
        self.assertEqual(self._start(xml, attach=RuntimeError("no disc"))[0], ["attach /dev/sr0", "no disc"])
        plain = "<domain><name>x</name><devices><disk type='file' device='cdrom'><source file='/lsxve/iso/a.iso'/></disk></devices></domain>"
        self.assertEqual(self._start(plain)[0], ["create"])

    def test_loop_device(self):
        import subprocess
        import tempfile
        from lsxve.host import optical
        self.assertEqual([optical.loop_for(p) for p in ("/dev/sr0", "/dev/sr15", "/dev/sr16", "/dev/sda", "/a.iso", None)],
                         ["/dev/loop240", "/dev/loop255", "/dev/sr16", "/dev/sda", "/a.iso", None])
        self.assertEqual([optical.drive_for(p) for p in ("/dev/loop241", "/dev/loop256", "/dev/loop239", "/dev/loop0", None)],
                         ["/dev/sr1", "/dev/loop256", "/dev/loop239", "/dev/loop0", None])
        for bad in ("/dev/sda", "sr0", "/dev/sr0;x", "/dev/sr99", "/dev/loop240", None, 5):
            with self.assertRaises(v.ValidationError):
                optical.attach(bad)
        with tempfile.TemporaryDirectory() as d, unittest.mock.patch.object(optical, "SYS_BLOCK", Path(d)), \
                unittest.mock.patch.object(optical.proc, "run") as run:
            with self.assertRaisesRegex(RuntimeError, "no CD/DVD drive"):
                optical.attach("/dev/sr0")
            (Path(d) / "sr0").mkdir()
            run.return_value = subprocess.CompletedProcess([], 1, "", "losetup: /dev/loop240: failed to set up loop device: No medium found")
            with self.assertRaisesRegex(RuntimeError, "no disc"):
                optical.attach("/dev/sr0")
            run.return_value = subprocess.CompletedProcess([], 0, "", "")
            self.assertEqual(optical.attach("/dev/sr0"), {"device": "/dev/loop240"})
            self.assertEqual(run.call_args[0][0], ["/usr/sbin/losetup", "--read-only", "/dev/loop240", "/dev/sr0"])
            run.reset_mock()
            optical.detach("/dev/sr0")                                  # not attached: nothing to do
            run.assert_not_called()
            (Path(d) / "loop240" / "loop").mkdir(parents=True)
            (Path(d) / "loop240" / "loop" / "backing_file").write_text("/dev/sr0\n")
            optical.attach("/dev/sr0")                                  # another VM already reads it
            run.assert_not_called()
            optical.detach("/dev/sr0")
            self.assertEqual(run.call_args[0][0], ["/usr/sbin/losetup", "--detach", "/dev/loop240"])


class BootTitle(unittest.TestCase):
    """The boot menu says LSX-VE after a kernel update too (kernel-install names new entries after Rocky Linux)."""

    def test_titles(self):
        import shutil
        import subprocess
        import tempfile
        sh = shutil.which("sh")
        if not sh:
            self.skipTest("no POSIX shell")
        with tempfile.TemporaryDirectory() as d:
            e = Path(d) / "entries"
            e.mkdir()
            rel = Path(d) / "release"
            rel.write_bytes(b'LSXVE_VERSION="1.6.1"\n')
            tail = b"version 5.14.0\nlinux /vmlinuz\noptions root=UUID=1 quiet\n"
            titles = {"new": b"Rocky Linux (5.14.0-741.37.1.el9_9.x86_64) 9.9 (Blue Onyx)",
                      "old": b"LSX-VE 1.1.17 (5.14.0-741.22.1.el9_9.x86_64) 9.9 (Blue Onyx)",
                      "rescue": b"LSX-VE 1.1.17 (0-rescue-9d40) 9.9 (Blue Onyx)",
                      "other": b"Debian (6.1)"}
            for n, x in titles.items():
                (e / f"{n}.conf").write_bytes(b"title " + x + b"\n" + tail)
            env = {**os.environ, "LSXVE_BLS_DIR": e.as_posix(), "LSXVE_RELEASE_FILE": rel.as_posix()}
            for _ in range(2):                                          # the second run changes nothing
                subprocess.run([sh, str(ROOT / "packaging" / "bin" / "lsxve-boot-title")], env=env, check=True)
                got = {n: (e / f"{n}.conf").read_bytes().replace(b"\r", b"") for n in titles}
                self.assertEqual(got["new"], b"title LSX-VE 1.6.1 (5.14.0-741.37.1.el9_9.x86_64) 9.9 (Blue Onyx)\n" + tail)
                self.assertEqual(got["old"], b"title LSX-VE 1.6.1 (5.14.0-741.22.1.el9_9.x86_64) 9.9 (Blue Onyx)\n" + tail)
                self.assertEqual(got["rescue"], b"title LSX-VE 1.6.1 (0-rescue-9d40) 9.9 (Blue Onyx)\n" + tail)
                self.assertEqual(got["other"], b"title Debian (6.1)\n" + tail)

    def test_installed(self):
        inst = (ROOT / "packaging" / "install-lsxve.sh").read_text(encoding="utf-8")
        self.assertIn("/usr/lib/kernel/install.d/95-lsxve-title.install", inst)
        self.assertLess(inst.index("> /etc/lsxve-release"), inst.index("/usr/libexec/lsxve/lsxve-boot-title ||"))
        for f in ("bin/lsxve-boot-title", "grub/95-lsxve-title.install"):
            self.assertNotIn(b"\r", (ROOT / "packaging" / f).read_bytes())


class RequiredTools(unittest.TestCase):
    """Every program the backend, helpers and units run is in build/toolcheck.py REQUIRED, so the
    build's tool check (installed package closure) covers it."""

    def test_called_programs_are_listed(self):
        sys.path.insert(0, str(ROOT / "build"))
        import toolcheck
        pats = [re.compile(r'"/(?:usr/)?s?bin/([A-Za-z0-9_.+-]+)"'),
                re.compile(r'(?:run|call|check_output|Popen|check_call|run_text)\(\s*\[\s*"([A-Za-z0-9_.+-]+)"'),
                re.compile(r'"(lxc-[a-z]+)"'),
                re.compile(r'Exec\w*=-?/usr/s?bin/([A-Za-z0-9_.+-]+)')]
        files = (list((ROOT / "src" / "lsxve").rglob("*.py")) + list((ROOT / "packaging" / "bin").iterdir())
                 + list((ROOT / "packaging" / "systemd").iterdir()))
        found = set()
        for f in files:
            t = f.read_text(encoding="utf-8", errors="replace")
            for p in pats:
                found.update(p.findall(t))
        unlisted = sorted(n for n in found if not n.startswith("lsxve") and n not in toolcheck.REQUIRED)
        self.assertEqual(unlisted, [], "add these programs to build/toolcheck.py REQUIRED")
        # lxc-download refuses to run without these (the original "Missing required tool: tar")
        for t in ("tar", "xz", "wget"):
            self.assertIn(t, toolcheck.REQUIRED)
        pk = json.loads((ROOT / "build" / "packages.json").read_text(encoding="utf-8"))["packages"]
        for n in ("tar", "xz", "gzip", "bzip2", "zstd", "wget"):
            self.assertIn(n, pk)


class ContainerGuestNetwork(unittest.TestCase):
    """Static IPv4 is also written into the container's own network configuration, because images
    such as Debian trixie run their own DHCP client and drop the address LXC set (seen on a host:
    configured 10.25.4.10/8, running with 10.6.0.2 from DHCP)."""

    def files(self, probe, ip="10.25.4.10/8", gw="10.0.0.138", dns=("10.0.0.1",), search=("lab.local",)):
        return {f"{d}/{f}": (mode, data) for d, f, mode, data in
                lxc.guest_net_files(probe, ip, gw, list(dns), list(search))}

    def test_networkd_static_and_dhcp(self):
        out = self.files({"etc/systemd/network": True, "etc/resolv.conf": None})
        mode, data = out["etc/systemd/network/10-lsxve-eth0.network"]
        self.assertTrue(data.startswith(lxc.GUEST_MARK))
        for want in ("Name=eth0", "Address=10.25.4.10/8", "Gateway=10.0.0.138", "DNS=10.0.0.1", "Domains=lab.local"):
            self.assertIn(want, data)
        self.assertNotIn("etc/resolv.conf", out)   # symlink (systemd-resolved): left alone
        # back to DHCP: only the file LSX-VE wrote is rewritten
        out = self.files({"etc/systemd/network": True,
                          "managed": {"etc/systemd/network/10-lsxve-eth0.network"}}, ip=None, gw=None)
        self.assertIn("DHCP=true", out["etc/systemd/network/10-lsxve-eth0.network"][1])
        # DHCP and nothing written before: the image's own files stay untouched
        self.assertEqual(self.files({"etc/systemd/network": True, "etc/netplan": True,
                                     "etc/network/interfaces": "auto eth0\niface eth0 inet dhcp\n"},
                                    ip=None, gw=None), {})

    def test_netplan_ifupdown_ifcfg_keyfile(self):
        out = self.files({"etc/netplan": True})
        mode, data = out["etc/netplan/99-lsxve.yaml"]
        self.assertEqual(mode, 0o600)
        for want in ("dhcp4: false", "addresses: [10.25.4.10/8]", "via: 10.0.0.138", "addresses: [10.0.0.1]"):
            self.assertIn(want, data)
        out = self.files({"etc/network/interfaces": "auto lo\niface lo inet loopback\nauto eth0\niface eth0 inet dhcp\n"})
        data = out["etc/network/interfaces"][1]
        self.assertIn("iface eth0 inet static", data)
        self.assertIn("netmask 255.0.0.0", data)
        self.assertIn("gateway 10.0.0.138", data)
        # an interfaces file without eth0 (only lo / source lines) is not ifupdown's job here
        self.assertEqual(self.files({"etc/network/interfaces": "auto lo\niface lo inet loopback\n"}), {})
        # EL: ifcfg present -> ifcfg only, no NetworkManager keyfile next to it (two profiles for eth0)
        out = self.files({"etc/sysconfig/network-scripts/ifcfg-eth0": "BOOTPROTO=dhcp\n",
                          "etc/NetworkManager/system-connections": True})
        self.assertIn("PREFIX=8", out["etc/sysconfig/network-scripts/ifcfg-eth0"][1])
        self.assertIn("BOOTPROTO=none", out["etc/sysconfig/network-scripts/ifcfg-eth0"][1])
        self.assertNotIn("etc/NetworkManager/system-connections/eth0.nmconnection", out)
        out = self.files({"etc/NetworkManager/system-connections": True})
        mode, data = out["etc/NetworkManager/system-connections/eth0.nmconnection"]
        self.assertEqual(mode, 0o600)
        self.assertIn("address1=10.25.4.10/8,10.0.0.138", data)
        # a plain resolv.conf gets the host's name servers with a static address
        out = self.files({"etc/resolv.conf": "nameserver 10.6.0.1\n"})
        self.assertIn("nameserver 10.0.0.1", out["etc/resolv.conf"][1])

    def test_host_dns(self):
        ns, search = lxc.host_dns("# x\nnameserver 127.0.0.53\nnameserver 10.0.0.1\nnameserver 10.0.0.1\n"
                                  "nameserver fd00::1\nsearch lab.local example.com\n")
        self.assertEqual(ns, ["10.0.0.1", "fd00::1"])
        self.assertEqual(search, ["lab.local", "example.com"])

    def test_start_and_update_apply_guest_network(self):
        src = (ROOT / "src" / "lsxve" / "ct" / "lxc.py").read_text(encoding="utf-8")
        start = src.split("def _start(name: str) -> None:", 1)[1].split("\ndef ", 1)[0]
        self.assertIn("apply_guest_network(name)", start)
        upd = src.split("def update(name: str, changes: dict) -> dict:", 1)[1].split("\ndef ", 1)[0]
        self.assertIn("apply_guest_network(name)", upd)
        # files inside the container are opened relative to directory fds without following links
        self.assertIn("os.O_NOFOLLOW, dir_fd=fd", src)
        self.assertIn("os.rename(tmp, name, src_dir_fd=dfd, dst_dir_fd=dfd)", src)


class ContainerCgroup2Usage(unittest.TestCase):
    def test_reads_payload_cgroup(self):
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            proc = Path(td) / "proc" / "4242"
            proc.mkdir(parents=True)
            (proc / "cgroup").write_text("0::/system.slice/lsxve-ct@web1.service/lxc.payload.web1/init.scope\n")
            cg = Path(td) / "cg" / "system.slice" / "lsxve-ct@web1.service" / "lxc.payload.web1"
            cg.mkdir(parents=True)
            (cg / "memory.current").write_text("52428800\n")
            (cg / "cpu.stat").write_text("usage_usec 1500\nuser_usec 1000\nsystem_usec 500\n")
            u = lxc.cgroup2_usage(4242, "web1", str(Path(td) / "proc"), str(Path(td) / "cg"))
            self.assertEqual(u, {"memory_bytes": 52428800, "cpu_ns": 1500000})
            # another container's cgroup is never read
            self.assertEqual(lxc.cgroup2_usage(4242, "web2", str(Path(td) / "proc"), str(Path(td) / "cg")), {})


class ContainerDiskSize(unittest.TestCase):
    """A container can get a fixed disk size: its rootfs is then an ext4 disk image (LXC "loop")."""

    def spec(self, **kw):
        d = {"name": "web1", "source": {"type": "download", "distro": "debian", "release": "trixie"},
             "bridge": "br0", "root_password": "Ctr-Pass1"}
        d.update(kw)
        return lxc.validate_spec(d)

    def test_spec(self):
        self.assertEqual(self.spec()["disk_gib"], 0)            # API default: directory, no limit
        self.assertEqual(self.spec(disk_gib=8)["disk_gib"], 8)
        with self.assertRaises(v.ValidationError):
            self.spec(disk_gib=-1)
        with self.assertRaises(v.ValidationError):
            self.spec(disk_gib=10 ** 6)

    def test_rootfs_kinds(self):
        self.assertEqual(lxc._rootfs_spec(lxc.parse_config("lxc.rootfs.path = loop:/x/web1/rootdev")),
                         ("loop", "/x/web1/rootdev"))
        self.assertEqual(lxc._rootfs_spec(lxc.parse_config("lxc.rootfs.path = dir:/x/web1/rootfs")),
                         ("dir", "/x/web1/rootfs"))
        self.assertIsNone(lxc.disk_gib(lxc.parse_config("lxc.rootfs.path = dir:/x/web1/rootfs")))

    def test_backend_and_safety(self):
        src = (ROOT / "src" / "lsxve" / "ct" / "lxc.py").read_text(encoding="utf-8")
        self.assertIn('"-B", "loop", "--fstype", "ext4", "--fssize"', src)
        self.assertIn('"/usr/sbin/mkfs.ext4", "-q", "-F"', src)
        # an ext4 image is mounted by the host only while the container is stopped, never twice
        rd = src.split("def _rootfs_dir(name: str):", 1)[1].split("\ndef ", 1)[0]
        self.assertIn('if st != "stopped":', rd)
        self.assertIn('"-t", "ext4", "-o", "loop,nosuid,nodev"', rd)
        self.assertIn('"/usr/bin/umount"', rd)
        # free space is checked before a disk image is created
        self.assertIn("shutil.disk_usage(base).free", src)
        # the web console offers the size and shows it
        ui = (ROOT / "web" / "src" / "pages" / "Containers.tsx").read_text(encoding="utf-8")
        self.assertIn("disk_gib: diskGiB", ui)
        self.assertIn('label="Disk size"', ui)


def lsxve_version() -> str:
    import lsxve
    return lsxve.__version__


class VmPendingAndNics(unittest.TestCase):
    """Pending-restart hint only for real differences; adapter type change on a powered-off VM."""

    def test_pending_ignores_runtime_details(self):
        from lsxve.hv import domxml
        base = {"vcpus": 2, "memory_mib": 2048, "cpu_hotadd": False, "mem_hotadd": False, "mem_locked": False,
                "video": {"model": "virtio", "vram_mib": None},
                "serials": [{"port": 0, "type": "pty", "path": None, "console": True}]}
        live = dict(base, video={"model": "virtio", "vram_mib": 16},
                    serials=[{"port": 0, "type": "pty", "path": "/dev/pts/3", "console": True}])
        self.assertEqual(domxml.pending_changes(base, live), [])          # freshly started VM: nothing pending
        changed = dict(base, vcpus=4, memory_mib=4096)
        self.assertEqual(len(domxml.pending_changes(changed, live)), 2)

    def test_nic_model_change(self):
        import xml.etree.ElementTree as ET
        from lsxve.hv import domxml
        el = ET.fromstring("<interface type='bridge'><mac address='52:54:00:aa:bb:cc'/><source bridge='br0'/>"
                           "<model type='virtio'/><driver name='vhost'/><alias name='net0'/>"
                           "<address type='pci' domain='0x0000' bus='0x01' slot='0x00' function='0x0'/></interface>")
        same = domxml.nic_with_changes(el, "bridge", "br0", None, "virtio")
        self.assertIsNotNone(same.find("address"))                           # unchanged model keeps its slot
        new = domxml.nic_with_changes(el, "network", "VM Network", False, "e1000e")
        self.assertEqual(new.get("type"), "network")
        self.assertEqual(new.find("source").get("network"), "VM Network")
        self.assertEqual(new.find("model").get("type"), "e1000e")
        self.assertEqual(new.find("link").get("state"), "down")
        self.assertIsNone(new.find("address"))
        self.assertIsNone(new.find("alias"))
        self.assertEqual(new.find("mac").get("address"), "52:54:00:aa:bb:cc")


class VersionAndUpdate(unittest.TestCase):
    """Version + build stamp (build/bump.py), the update check (GitHub, daily at 17:00), the update
    package (build/manifest.py) and its safe installation (host/updater.py)."""

    def test_bump(self):
        sys.path.insert(0, str(ROOT / "build"))
        import bump
        text = '__version__ = "1.0.9"' + chr(10) + '__build__ = "20260101-0000"' + chr(10)
        t = bump.bumped(text, now=time.mktime((2026, 11, 29, 14, 5, 0, 0, 0, -1)))
        self.assertEqual(bump.current(t), ("1.0.10", "20261129-1405"))
        self.assertEqual(bump.current(bump.bumped(t, "minor"))[0], "1.1.0")
        self.assertEqual(bump.current(bump.bumped(t, "major"))[0], "2.0.0")
        self.assertEqual(bump.current(bump.with_version(t, "1.1.8"))[0], "1.1.8")   # --set
        with self.assertRaises(SystemExit):
            bump.with_version(t, "1.0.9")                                       # not higher: hosts would not update
        import lsxve
        self.assertRegex(lsxve.__build__, r"^\d{8}-\d{4}$")
        self.assertEqual(bump.current()[0], lsxve.__version__)

    def test_update_disabled(self):
        from lsxve.host import update
        self.assertEqual(update.UPDATE_URL, "https://raw.githubusercontent.com/thangarys123/lsx-ve/releases/latest.json")
        saved = update.config.load
        try:
            update.config.load = lambda: {"update_url": ""}
            self.assertEqual(update.url(), update.UPDATE_URL)     # default: the GitHub releases branch
            update.config.load = lambda: {"update_url": "off"}   # switched off: no network request at all
            st = update.status()
            self.assertFalse(st["enabled"])
            self.assertFalse(st["available"])
            self.assertFalse(update.due())
            with self.assertRaises(update.UpdateError):
                update.check()
        finally:
            update.config.load = saved

    def test_check_with_configured_url(self):
        import tempfile
        from lsxve.host import update
        sys.path.insert(0, str(ROOT / "build"))
        import manifest
        m = manifest.manifest()
        self.assertEqual(update.parse_manifest(m)["version"], m["version"])   # build output is accepted
        newer = dict(m, version="99.0.0")
        saved = (update.config.load, update._fetch, update.CACHE_FILE)
        tmp = tempfile.TemporaryDirectory()
        try:
            update.config.load = lambda: {"update_url": "https://lsx-ve.example/update/latest.json"}
            update._fetch = lambda url: newer
            update.CACHE_FILE = Path(tmp.name) / "update-check.json"
            self.assertTrue(update.enabled())
            self.assertTrue(update.due())
            st = update.check()
            self.assertTrue(st["available"])
            self.assertEqual(st["latest"]["version"], "99.0.0")
            self.assertFalse(update.due())                      # checked just now: next one at 17:00
            update.config.load = lambda: {"update_url": "http://insecure.example/x.json"}
            self.assertFalse(update.enabled())                  # https only
        finally:
            update.config.load, update._fetch, update.CACHE_FILE = saved
            tmp.cleanup()

    def test_daily_check_at_17(self):
        import tempfile
        from lsxve.host import update
        at = lambda d, h, m=0: time.mktime((2026, 12, d, h, m, 0, 0, 0, -1))
        saved = (update.config.load, update.CACHE_FILE)
        tmp = tempfile.TemporaryDirectory()
        try:
            update.config.load = lambda: {}
            update.CACHE_FILE = Path(tmp.name) / "update-check.json"
            self.assertTrue(update.due(at(3, 9)))                       # never checked
            update.CACHE_FILE.write_text(json.dumps({"checked": at(2, 17, 1)}))
            self.assertFalse(update.due(at(3, 16, 59)))                 # yesterday 17:01 covers until today 17:00
            self.assertTrue(update.due(at(3, 17, 0)))                   # 17:00: check
            self.assertTrue(update.due(at(4, 8)))                       # host was off at 17:00: catch up
            update.CACHE_FILE.write_text(json.dumps({"checked": at(3, 17, 0)}))
            self.assertFalse(update.due(at(3, 23)))
            self.assertEqual(update.next_check(at(3, 9)), at(3, 17))
            self.assertEqual(update.next_check(at(3, 18)), at(4, 17))
        finally:
            update.config.load, update.CACHE_FILE = saved
            tmp.cleanup()

    def test_update_package_and_manifest(self):
        import hashlib
        import tarfile
        import tempfile
        import manifest
        from lsxve.host import update, updater
        with tempfile.TemporaryDirectory() as tmp:
            pay = Path(tmp) / "payload"
            (pay / "python" / "lsxve").mkdir(parents=True)
            (pay / "python" / "lsxve" / "__init__.py").write_text('__version__ = "%s"\n' % lsxve_version())
            (pay / "python" / "lsxve" / "__pycache__").mkdir()
            (pay / "web").mkdir()
            (pay / "web" / "index.html").write_text("<html></html>")
            (pay / "packaging" / "bin").mkdir(parents=True)
            (pay / "install-lsxve.sh").write_text("#!/bin/bash\n")
            (pay / "VERSION").write_text("x\n")
            (pay / "guest-tools").mkdir()
            (pay / "guest-tools" / "lsx-ve-guest-tools.iso").write_bytes(b"iso")
            out = Path(tmp) / "dist"
            pkg = manifest.package(pay, out)
            self.assertEqual(pkg.read_bytes(), manifest.package(pay, out).read_bytes())   # reproducible
            with tarfile.open(pkg) as tf:
                names = tf.getnames()
                members = updater.safe_members(tf)
            self.assertIn("lsxve/python/lsxve/__init__.py", names)
            self.assertFalse(any("guest-tools" in n or "__pycache__" in n for n in names))
            self.assertEqual(len(members), len(names))
            m = update.parse_manifest(manifest.manifest(pkg))
            self.assertEqual(m["package"]["sha256"], hashlib.sha256(pkg.read_bytes()).hexdigest())
            self.assertEqual(m["package"]["file"], pkg.name)
            self.assertTrue(m["package"]["url"].startswith("https://raw.githubusercontent.com/"))
            bad = manifest.manifest(pkg)
            bad["package"] = dict(bad["package"], url="https://x.example/other.tar.gz")
            self.assertIsNone(update.parse_manifest(bad)["package"])     # file name must match the version

    def test_safe_members_refuses_escapes(self):
        import io
        import tarfile
        from lsxve.common.validate import ValidationError
        from lsxve.host import updater

        def archive(name, kind=tarfile.REGTYPE, link=""):
            buf = io.BytesIO()
            with tarfile.open(fileobj=buf, mode="w") as tf:
                ti = tarfile.TarInfo(name)
                ti.type, ti.linkname = kind, link
                tf.addfile(ti, io.BytesIO(b""))
            buf.seek(0)
            return tarfile.open(fileobj=buf)
        for name, kind, link in (("/etc/passwd", tarfile.REGTYPE, ""), ("lsxve/../../etc/x", tarfile.REGTYPE, ""),
                                 ("other/file", tarfile.REGTYPE, ""), ("lsxve/l", tarfile.SYMTYPE, "/etc/shadow"),
                                 ("lsxve/h", tarfile.LNKTYPE, "lsxve/x"), ("lsxve/dev", tarfile.CHRTYPE, "")):
            with self.assertRaises(ValidationError, msg=name):
                updater.safe_members(archive(name, kind, link))
        self.assertEqual(len(updater.safe_members(archive("lsxve/ok.py"))), 1)

    def test_update_install_route_and_agent_op(self):
        src = (ROOT / "src/lsxve/api/routes_host.py").read_text()
        self.assertIn('"/api/v1/host/update/install", update_install, "host.config"', src)
        agent = (ROOT / "src/lsxve/agent/server.py").read_text()
        self.assertIn('"host.update_apply": updater.apply', agent)
        for op in ("prepare", "install", "finish"):                 # three steps: real progress in the UI
            self.assertIn(f'"host.update_{op}": updater.{op}', agent)
            self.assertIn(f'"host.update_{op}"', src)
        from lsxve.host import update
        self.assertEqual(update.api_url(update.UPDATE_URL),          # no 5-minute CDN cache on checks
                         "https://api.github.com/repos/thangarys123/lsx-ve/contents/latest.json?ref=releases")
        self.assertIsNone(update.api_url("https://lsx-ve.example/update/latest.json"))
        from lsxve.common import proc
        with self.assertRaises(ValueError):
            proc._env({"PATH": "/tmp"})                                   # only LSXVE_* flags
        self.assertEqual(proc._env({"LSXVE_UPDATE": "1"})["LSXVE_UPDATE"], "1")
        sh = (ROOT / "packaging/install-lsxve.sh").read_text()
        self.assertIn('if [ -n "${LSXVE_UPDATE:-}" ]; then', sh)

    def test_reboot_detection_and_pending(self):
        import tempfile
        from lsxve.host import hardware, update, updater
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            new, old = t / "new", t / "installed"
            (new / "python/lsxve/core").mkdir(parents=True)
            (old / "core").mkdir(parents=True)
            (new / "python/lsxve/core/init.py").write_text("a = 1\n")
            (old / "core/init.py").write_text("a = 1\n")
            sysctl = t / "90-lsxve.conf"
            sysctl.write_text("x = 1\n")
            (new / "packaging/etc").mkdir(parents=True)
            (new / "packaging/etc/90-lsxve.sysctl").write_text("x = 1\n")
            saved = dict(updater.BOOT_FILES)
            try:
                updater.BOOT_FILES.clear()
                updater.BOOT_FILES["packaging/etc/90-lsxve.sysctl"] = (str(sysctl), "kernel settings (sysctl)")
                self.assertEqual(updater.reboot_reasons(new, old), [])                    # nothing boot-related changed
                (new / "packaging/etc/90-lsxve.sysctl").write_text("x = 2\n")
                (new / "python/lsxve/core/init.py").write_text("a = 2\n")
                self.assertEqual(updater.reboot_reasons(new, old),
                                 ["kernel settings (sysctl)", "host start-up (lsxve-init)"])
            finally:
                updater.BOOT_FILES.clear()
                updater.BOOT_FILES.update(saved)
            # pending until the host has booted after the install; the update never restarts the host
            saved_u = (update.INSTALL_FILE, update.config.load, hardware.boot_time)
            try:
                update.INSTALL_FILE = t / "install.json"
                update.config.load = lambda: {}
                update.INSTALL_FILE.write_text(json.dumps({"version": "1.1.8", "installed": 2000.0,
                                                           "reboot_required": True, "reboot_reasons": ["kernel modules"]}))
                hardware.boot_time = lambda: 1000.0
                st = update.status()
                self.assertTrue(st["reboot_pending"])
                self.assertEqual(st["reboot_reasons"], ["kernel modules"])
                hardware.boot_time = lambda: 3000.0                                      # restarted since
                self.assertFalse(update.status()["reboot_pending"])
            finally:
                update.INSTALL_FILE, update.config.load, hardware.boot_time = saved_u
        import manifest
        self.assertTrue(update.parse_manifest(manifest.manifest(reboot=True))["reboot"])
        self.assertFalse(update.parse_manifest(manifest.manifest())["reboot"])

    def test_rpm_updates(self):
        """Rocky Linux / EPEL packages of a release: version order, validation, host state, dnf upgrade."""
        import subprocess
        from lsxve.common.validate import ValidationError
        from lsxve.host import rpms, update
        cmp = rpms.evr_cmp
        self.assertGreater(cmp("5.14.0-741.28.1.el9_9", "5.14.0-741.22.1.el9_9"), 0)
        self.assertGreater(cmp("1:1.0-1", "2.0-1"), 0)                       # epoch wins
        self.assertLess(cmp("4.4.2-22.b1.el9.rocky.0.1", "4.4.2-22.b1.el9_9.1.rocky.0.1"), 0)
        self.assertLess(cmp("1.0~rc1-1", "1.0-1"), 0)                          # ~ sorts before
        self.assertEqual(cmp("252-79.el9_9.rocky.0.1", "252-79.el9_9.rocky.0.1"), 0)
        good = [{"name": "kernel-core", "arch": "x86_64", "evr": "5.14.0-741.28.1.el9_9"},
                {"name": "openssh-server", "arch": "x86_64", "evr": "9.9p1-17.el9_9.rocky.0.1"},
                {"name": "podman", "arch": "x86_64", "evr": "5.8.5-5.el9_9"}]
        self.assertEqual(rpms.parse(good), good)
        for bad in ([{"name": "-y", "arch": "x86_64", "evr": "1-1"}],           # never an option for dnf
                    [{"name": "a b", "arch": "x86_64", "evr": "1-1"}], [{"name": "x", "arch": "i686", "evr": "1-1"}],
                    [{"name": "x", "arch": "noarch", "evr": "1"}], "kernel"):
            with self.assertRaises(ValidationError):
                rpms.parse(bad)
        calls = []
        installed = {"kernel-core": "0:5.14.0-741.22.1.el9_9", "openssh-server": "0:9.9p1-16.el9_9.rocky.0.1"}

        def fake_run(argv, timeout=30, input_text=None, check=True, ok_codes=(0,), extra_env=None):
            calls.append(argv)
            if argv[0] == "/usr/bin/dnf":
                installed.update({"kernel-core": "0:5.14.0-741.28.1.el9_9", "openssh-server": "0:9.9p1-17.el9_9.rocky.0.1"})
                return subprocess.CompletedProcess(argv, 0, "", "")
            out = "".join(f"{n} x86_64 {installed[n]}\n" if n in installed else f"package {n} is not installed\n"
                          for n in argv[4:])
            return subprocess.CompletedProcess(argv, 0, out, "")
        saved = (rpms.proc.run, getattr(rpms.os, "uname", None), rpms.proc.stream)
        try:
            rpms.proc.run = fake_run
            rpms.proc.stream = lambda argv, on_line, timeout=30, unbuffered_python=False: fake_run(argv).returncode
            rpms.os.uname = lambda: type("U", (), {"release": "5.14.0-741.22.1.el9_9.x86_64"})()
            st = rpms.status(good)
            self.assertEqual([x["name"] for x in st["pending"]], ["kernel-core", "openssh-server"])   # podman not installed
            self.assertEqual(st["kernel"], "5.14.0-741.28.1.el9_9")
            self.assertFalse(st["kernel_state"]["restart_needed"])
            r = rpms.upgrade(good)
            dnf = [c for c in calls if c[0] == "/usr/bin/dnf"]
            self.assertEqual(dnf, [["/usr/bin/dnf", "-y", "--refresh", "upgrade", "kernel-core.x86_64", "openssh-server.x86_64"]])
            self.assertEqual(r["upgraded"], 2)
            self.assertTrue(r["reboot_required"])                               # new kernel, still running the old one
            self.assertEqual(r["kernel_state"]["newest"], "5.14.0-741.28.1.el9_9.x86_64")
            self.assertEqual(rpms.upgrade(good)["upgraded"], 0)                 # nothing left: dnf is not run again
            self.assertEqual(len([c for c in calls if c[0] == "/usr/bin/dnf"]), 1)
            # mirror lag (sqlite-libs -12.el9_9 on dl.rockylinux.org, not yet on the host's mirror): dnf finds
            # nothing for it; the package waits instead of failing the whole update
            lag = good + [{"name": "sqlite-libs", "arch": "x86_64", "evr": "3.34.1-12.el9_9"}]
            installed["sqlite-libs"] = "0:3.34.1-11.el9_8"
            r = rpms.upgrade(lag)
            self.assertEqual(r["upgraded"], 0)
            self.assertEqual(r["waiting"], [{"name": "sqlite-libs", "arch": "x86_64", "evr": "3.34.1-12.el9_9",
                                             "installed": "0:3.34.1-11.el9_8"}])
            self.assertEqual(rpms.status(lag)["count"], 1)                       # still listed as an available update
        finally:
            rpms.proc.run, rpms.proc.stream = saved[0], saved[2]
            if saved[1] is None:
                del rpms.os.uname
            else:
                rpms.os.uname = saved[1]
        # the manifest keeps the list; a broken list drops only the packages, not the release
        import manifest
        m = manifest.manifest(rpms=good)
        self.assertEqual(update.parse_manifest(m)["rpms"], good)
        broken = update.parse_manifest(dict(m, rpms=[{"name": "-rf", "arch": "x86_64", "evr": "1-1"}]))
        self.assertEqual(broken["rpms"], [])
        self.assertIn("rpms_error", broken)
        from lsxve.common import proc
        self.assertIn("/usr/bin/dnf", proc.ALLOWED)

    def test_update_history(self):
        import tempfile
        from lsxve.host import update
        saved = (update.HISTORY_FILE, update.UPDATE_DIR)
        with tempfile.TemporaryDirectory() as tmp:
            try:
                update.UPDATE_DIR = Path(tmp)
                update.HISTORY_FILE = Path(tmp) / "history.json"
                self.assertEqual(update.history(), [])
                update.add_history([{"id": "t1", "kind": "lsxve", "title": "LSX-VE 1.1.12", "time": 100, "ok": True}])
                update.add_history([{"id": "t2", "kind": "rpm", "title": "Rocky Linux updates: 26 packages", "time": 200,
                                     "ok": True, "kernel": "5.14.0-741.28.1.el9_9.x86_64"},
                                    {"id": "t2", "kind": "lsxve", "title": "LSX-VE 1.1.13", "time": 200, "ok": False,
                                     "error": "dnf failed"}])
                h = update.history()
                self.assertEqual([(e["id"], e["kind"]) for e in h], [("t2", "rpm"), ("t2", "lsxve"), ("t1", "lsxve")])
                self.assertFalse(h[1]["ok"])
                update.add_history([{"id": "t1", "kind": "lsxve", "title": "LSX-VE 1.1.12", "time": 100, "ok": True}])
                self.assertEqual(len(update.history()), 3)                    # same task + kind: replaced, not doubled
            finally:
                update.HISTORY_FILE, update.UPDATE_DIR = saved
        src = (ROOT / "src/lsxve/api/routes_host.py").read_text()
        self.assertIn('"/api/v1/host/update/history", update_history, "host.view"', src)
        self.assertIn("update.add_history(", src)

    def test_release_notes(self):
        """CHANGELOG.md release lines -> latest.json "changes" -> Update page and update history."""
        import tempfile
        import manifest
        from lsxve.host import update
        with tempfile.TemporaryDirectory() as tmp:
            cl = Path(tmp) / "CHANGELOG.md"
            cl.write_text("## [Unreleased]\n\n"
                          "Update **1.1.16** (build 20261129-1800): release notes on **Manage > Update**; published on the `releases` branch (no ISO).\n\n"
                          "Update **1.1.15** (build 20261129-1725): the Host page shows CPU cores; published on the `releases` branch (no ISO).\n\n"
                          "ISO build **1.0.8** (build 20261129-1018), `verify_iso` 0 failures.\n", encoding="utf-8")
            notes = manifest.changes(cl)
        self.assertEqual([n["version"] for n in notes], ["1.1.16", "1.1.15", "1.0.8"])
        self.assertEqual(notes[0]["text"], "Release notes on Manage > Update.")          # no markdown, no publish note
        self.assertEqual(notes[2]["text"], "New installer ISO (LSX-VE-1.0.8-x86_64.iso).")
        parsed = update.parse_changes(notes + [{"version": "x", "text": "bad"}, "junk"])
        self.assertEqual(len(parsed), 3)
        self.assertEqual([n["version"] for n in update.notes_between(parsed, "1.1.14", "1.1.16")], ["1.1.16", "1.1.15"])
        self.assertEqual(update.notes_between(parsed, "1.1.16", "1.1.16"), [])
        m = update.parse_manifest(dict(manifest.manifest(), changes=notes))
        self.assertEqual(m["changes"][0]["version"], "1.1.16")
        src = (ROOT / "build/publish.py").read_text()
        self.assertIn('m["changes"] = manifest.changes()', src)

    def test_host_packages_installed_by_update(self):
        """Packages every host should have (packages.json host_packages -> latest.json install): missing ones
        are installed with dnf install, present ones are left alone."""
        import json as _json
        import subprocess
        from lsxve.common.validate import ValidationError
        from lsxve.host import rpms, update
        cfg = _json.loads((ROOT / "build/packages.json").read_text())
        self.assertEqual(cfg["host_packages"], ["htop", "nload", "nano", "mc", "net-tools", "cifs-utils", "rsyslog-gnutls",
                                                "podman"])
        self.assertIn("cifs-utils", cfg["packages"])                        # on the next ISO as well
        with self.assertRaises(ValidationError):
            rpms.parse_names(["htop", "--setopt=x"])                      # never an option for dnf
        installed = {"nano": "0:5.6.1-6.el9", "mc": "1:4.8.26-5.el9"}
        calls = []

        def fake_run(argv, timeout=30, input_text=None, check=True, ok_codes=(0,), extra_env=None):
            calls.append(argv)
            if argv[0] == "/usr/bin/dnf":
                for n in argv[4:]:                                  # dnf -y --refresh install <names>
                    installed[n] = "0:1.0-1.el9"
                return subprocess.CompletedProcess(argv, 0, "", "")
            out = "".join(f"{n} x86_64 {installed[n]}\n" if n in installed else f"package {n} is not installed\n"
                          for n in argv[4:])
            return subprocess.CompletedProcess(argv, 0, out, "")
        saved = (rpms.proc.run, getattr(rpms.os, "uname", None), rpms.proc.stream)
        try:
            rpms.proc.run = fake_run
            rpms.proc.stream = lambda argv, on_line, timeout=30, unbuffered_python=False: fake_run(argv).returncode
            rpms.os.uname = lambda: type("U", (), {"release": "5.14.0-1.el9.x86_64"})()
            want = cfg["host_packages"]
            st = rpms.status([], want)
            self.assertEqual(st["missing"], ["htop", "nload", "net-tools", "cifs-utils", "rsyslog-gnutls", "podman"])
            r = rpms.upgrade([], want)
            dnf = [c for c in calls if c[0] == "/usr/bin/dnf"]
            self.assertEqual(dnf, [["/usr/bin/dnf", "-y", "--refresh", "install", "htop", "nload", "net-tools", "cifs-utils", "rsyslog-gnutls",
                                    "podman"]])
            self.assertEqual(r["installed"], ["htop", "nload", "net-tools", "cifs-utils", "rsyslog-gnutls", "podman"])
            self.assertEqual(rpms.status([], want)["missing"], [])
            self.assertEqual(rpms.upgrade([], want)["installed"], [])    # nothing left: dnf not run again
            self.assertEqual(len([c for c in calls if c[0] == "/usr/bin/dnf"]), 1)
            self.assertEqual(rpms.status([])["missing"], [])               # older consoles: no install list
        finally:
            rpms.proc.run, rpms.proc.stream = saved[0], saved[2]
            if saved[1] is None:
                del rpms.os.uname
            else:
                rpms.os.uname = saved[1]
        import manifest
        m = update.parse_manifest(manifest.manifest(install=cfg["host_packages"]))
        self.assertEqual(m["install"], cfg["host_packages"])

    def test_manifest_and_compare(self):
        from lsxve.host import update
        m = update.parse_manifest({"product": "LSX-VE", "version": "1.2.3", "build": "20261205-0930",
                                   "url": "javascript:alert(1)", "notes": "https://lsx-ve.example/changelog"})
        self.assertIsNone(m["url"])
        self.assertEqual(m["notes"], "https://lsx-ve.example/changelog")
        for bad in ({"product": "X", "version": "1.0.0", "build": "20260101-0000"},
                    {"product": "LSX-VE", "version": "1.0", "build": "20260101-0000"},
                    {"product": "LSX-VE", "version": "1.0.0", "build": "2026"}, []):
            with self.assertRaises(update.UpdateError):
                update.parse_manifest(bad)
        self.assertTrue(update.is_newer("1.0.10", "20260101-0000", "1.0.9", "20261231-2359"))
        self.assertTrue(update.is_newer("1.0.9", "20261231-2359", "1.0.9", "20261201-0000"))
        self.assertFalse(update.is_newer("1.0.9", "20261201-0000", "1.0.9", "20261201-0000"))



class CdromMedia(unittest.TestCase):
    """Install LSX-VE Guest Tools connects the ISO to the VM's CD/DVD drive without replacing the drive."""

    def test_media_change_keeps_drive(self):
        import xml.etree.ElementTree as ET
        disk = ET.fromstring(
            "<disk type='file' device='cdrom'><driver name='qemu' type='raw'/>"
            "<source file='/lsxve/iso/old.iso'/><backingStore/><target dev='hdc' bus='ide' tray='open'/>"
            "<readonly/><boot order='1'/><alias name='ide0-1-0'/>"
            "<address type='drive' controller='0' bus='1' target='0' unit='0'/></disk>")
        new = domxml.cdrom_with_media(disk, "/usr/share/lsxve/guest-tools/lsx-ve-guest-tools.iso")
        self.assertEqual(domxml.cdrom_source(new), "/usr/share/lsxve/guest-tools/lsx-ve-guest-tools.iso")
        tgt = new.find("target")
        self.assertEqual((tgt.get("dev"), tgt.get("bus"), tgt.get("tray")), ("hdc", "ide", "closed"))
        self.assertEqual(new.find("boot").get("order"), "1")
        self.assertIsNotNone(new.find("address"))
        self.assertIsNone(new.find("backingStore"))
        self.assertEqual(len(new.findall("source")), 1)
        self.assertEqual(domxml.cdrom_source(disk), "/lsxve/iso/old.iso")          # original untouched
        ej = domxml.cdrom_with_media(new, None)
        self.assertIsNone(domxml.cdrom_source(ej))
        self.assertIsNone(ej.find("target").get("tray"))
        self.assertEqual(domxml.build_cdrom("/x.iso", "sdb", bus="scsi").find("target").get("bus"), "scsi")

    def test_driver_uses_media_change(self):
        src = (ROOT / "src/lsxve/hv/driver.py").read_text()
        body = src.split("def mount_media_path(", 1)[1].split("\n    # -- host devices", 1)[0]
        self.assertIn("VIR_DOMAIN_DEVICE_MODIFY_FORCE", body)         # a disc the guest locked is still swapped
        self.assertIn('bus="scsi"', body)                             # hot-plug while running
        self.assertIn("did not take the media", body)                 # verified in the running VM



class HostMetrics(unittest.TestCase):
    """Per-CPU load and the RAM / swap breakdown of a sample (Monitor > Performance)."""

    def test_per_cpu_and_memory(self):
        from lsxve.host import metrics
        stat = ["cpu  200 0 100 700 0 0 0 0\ncpu0 100 0 50 350 0 0 0 0\ncpu1 100 0 50 350 0 0 0 0\nintr 1\n",
                "cpu  300 0 100 1100 0 0 0 0\ncpu0 200 0 50 350 0 0 0 0\ncpu1 100 0 50 750 0 0 0 0\nintr 1\n"]
        kb = lambda n: f"{n} kB"
        meminfo = "\n".join(f"{k}: {kb(v)}" for k, v in {
            "MemTotal": 16000000, "MemFree": 2000000, "MemAvailable": 9000000, "Buffers": 500000, "Cached": 6000000,
            "SReclaimable": 500000, "Shmem": 300000, "SwapTotal": 1000000, "SwapFree": 750000, "SwapCached": 10000}.items())
        state = {"i": 0}

        def fake_read(path):
            if path == "/proc/stat":
                return stat[min(state["i"], 1)]
            if path == "/proc/meminfo":
                return meminfo
            if path == "/proc/loadavg":
                return "0.10 0.20 0.30 1/100 1"
            return ""
        saved = metrics._read
        try:
            metrics._read = fake_read
            s = metrics.HostSampler(10)
            state["i"] = 1
            x = s.sample()
            self.assertEqual(x["cpus"], [100.0, 0.0])        # cpu0 busy the whole interval, cpu1 idle
            self.assertEqual(x["cpu"], 20.0)
            m = x["memory"]
            k = 1024
            self.assertEqual(m["free"], 2000000 * k)
            self.assertEqual(m["buffers"], 500000 * k)
            self.assertEqual(m["cache"], 6500000 * k)          # Cached + SReclaimable
            self.assertEqual(m["used"], (16000000 - 2000000 - 500000 - 6500000) * k)
            self.assertEqual(m["used"] + m["buffers"] + m["cache"] + m["free"], x["mem_total"])   # stacks to the total
            self.assertEqual(x["mem_used"], (16000000 - 9000000) * k)                           # unchanged meaning
            self.assertEqual((x["swap_total"], x["swap_used"]), (1000000 * k, 250000 * k))
        finally:
            metrics._read = saved


class ContainerStaticIp(unittest.TestCase):
    """A static IPv4 address is kept in lsxve.json, not as LXC keys: with LXC keys NetworkManager in
    the container only assumed eth0 and left it down."""

    def setUp(self):
        import tempfile
        self.tmp = tempfile.TemporaryDirectory()
        self.saved = lxc.lxcpath
        lxc.lxcpath = lambda: self.tmp.name
        self.dir = Path(self.tmp.name) / "web1"
        self.dir.mkdir()

    def tearDown(self):
        lxc.lxcpath = self.saved
        self.tmp.cleanup()

    def test_old_config_is_migrated(self):
        (self.dir / "config").write_text("lxc.net.0.link = br0\nlxc.net.0.ipv4.address = 10.30.30.198/8\n"
                                         "lxc.net.0.ipv4.gateway = 10.0.0.138\n")
        lxc._write_meta("web1", {"description": "x"})
        self.assertEqual(lxc._net("web1"), ("10.30.30.198/8", "10.0.0.138"))
        lxc._migrate_net("web1")
        items = lxc.parse_config((self.dir / "config").read_text())
        self.assertIsNone(lxc.cfg_get(items, lxc.K_IP4))
        self.assertIsNone(lxc.cfg_get(items, lxc.K_GW4))
        self.assertEqual(lxc.cfg_get(items, lxc.K_LINK), "br0")
        self.assertEqual(lxc._net("web1"), ("10.30.30.198/8", "10.0.0.138"))
        self.assertEqual(lxc._read_meta("web1")["description"], "x")

    def test_dhcp_drops_gateway(self):
        (self.dir / "config").write_text("lxc.net.0.link = br0\n")
        lxc._set_net("web1", "", "10.0.0.1")
        self.assertEqual(lxc._net("web1"), ("", ""))

    def test_create_and_start_do_not_write_lxc_address(self):
        import inspect
        src = inspect.getsource(lxc._create)
        self.assertNotIn("K_IP4", src)
        self.assertIn("_migrate_net(name)", inspect.getsource(lxc._start))


class ContainerCreationGuard(unittest.TestCase):
    """No container without a root password; no use of a container before its creation has finished."""

    def setUp(self):
        import tempfile
        self.tmp = tempfile.TemporaryDirectory()
        self.saved = (lxc.lxcpath, lxc._require_lxc)
        lxc.lxcpath = lambda: self.tmp.name
        lxc._require_lxc = lambda: None
        d = Path(self.tmp.name) / "web1"
        d.mkdir()
        (d / "config").write_text("lxc.rootfs.path = dir:/x\n")
        self.dir = d

    def tearDown(self):
        lxc.lxcpath, lxc._require_lxc = self.saved
        lxc._creating.discard("web1")
        self.tmp.cleanup()

    def test_root_password_required(self):
        spec = {"name": "web1", "source": {"type": "download", "distro": "debian", "release": "trixie"}, "bridge": "br0"}
        for pw in (None, "", "a" + chr(10) + "b", "x" * 257):
            with self.assertRaises(v.ValidationError):
                lxc.validate_spec({**spec, "root_password": pw} if pw is not None else spec)
        # no strength rules: the administrator chooses the container's password
        for pw in ("Ctr-Pass1", "a", "1234", "heslo heslo"):
            self.assertEqual(lxc.validate_spec({**spec, "root_password": pw})["root_password"], pw)

    def test_states(self):
        self.assertIsNone(lxc.creation_state("web1"))
        lxc._creating.add("web1")
        self.assertEqual(lxc.creation_state("web1"), "creating")
        lxc._creating.discard("web1")
        lxc._write_meta("web1", {"creating": True})
        self.assertEqual(lxc.creation_state("web1"), "incomplete")
        lxc._write_meta("web1", {"created": 1})
        self.assertIsNone(lxc.creation_state("web1"))
        (self.dir / "partial").write_text("")        # LXC's own marker of an unfinished lxc-create
        self.assertEqual(lxc.creation_state("web1"), "incomplete")

    def test_blocked_while_creating(self):
        lxc._creating.add("web1")
        for call in (lambda: lxc.action("web1", "start"), lambda: lxc.update("web1", {"autostart": True}),
                     lambda: lxc.clone("web1", "web2"), lambda: lxc.snapshot_create("web1"),
                     lambda: lxc.open_console("web1"), lambda: lxc.delete("web1")):
            with self.assertRaises(lxc.CtError) as e:
                call()
            self.assertEqual(e.exception.kind, "conflict")
            self.assertIn("being created", str(e.exception))

    def test_incomplete_cannot_start(self):
        lxc._write_meta("web1", {"creating": True})
        with self.assertRaises(lxc.CtError) as e:
            lxc.action("web1", "start")
        self.assertIn("did not finish", str(e.exception))

    def test_create_marks_and_ui(self):
        src = (ROOT / "src" / "lsxve" / "ct" / "lxc.py").read_text(encoding="utf-8")
        body = src.split("def _create(s: dict) -> dict:", 1)[1].split("\ndef ", 1)[0]
        self.assertEqual(body.count('_write_meta(name, {"creating": True'), 2)   # download and tarball
        self.assertIn("set_root_password(rootfs, s[\"root_password\"])", body)
        ui = (ROOT / "web" / "src" / "pages" / "Containers.tsx").read_text(encoding="utf-8")
        self.assertIn("passwordProblem(pw1)", ui)
        self.assertIn('creating: "Creating"', ui)


class HostHygiene(unittest.TestCase):
    def test_bluetooth_blacklisted(self):
        conf = (ROOT / "packaging" / "etc" / "lsxve-modprobe-bluetooth.conf").read_text(encoding="utf-8")
        self.assertIn("blacklist btusb", conf)
        self.assertIn("install bluetooth /bin/false", conf)
        inst = (ROOT / "packaging" / "install-lsxve.sh").read_text(encoding="utf-8")
        self.assertIn("/etc/modprobe.d/lsxve-bluetooth.conf", inst)

    def test_libvirt_connection_closed_on_shutdown(self):
        app = (ROOT / "src" / "lsxve" / "api" / "app.py").read_text(encoding="utf-8")
        self.assertIn("ctx.hv.close()", app)
        drv = (ROOT / "src" / "lsxve" / "hv" / "driver.py").read_text(encoding="utf-8")
        self.assertIn("def close(self) -> None:", drv)


class UpdateFailedBadge(unittest.TestCase):
    def test_last_failed(self):
        from lsxve.host import update
        cases = [([], None),
                 ([{"time": 2, "ok": True, "kind": "lsxve"}, {"time": 1, "ok": False, "error": "x"}], None),
                 ([{"time": 2, "ok": True, "kind": "rpm"}, {"time": 2, "ok": False, "kind": "lsxve", "error": "boom"}], "boom")]
        for hist, err in cases:
            with unittest.mock.patch.object(update, "history", return_value=hist):
                lf = update.status()["last_failed"]
            self.assertEqual(lf and lf["error"], err)


class Limitations13(unittest.TestCase):
    """1.3.0: alarm e-mail, syslog TLS / severity, SNMPv3 + traps, iSCSI CHAP, network serial ports, USB controller
    choice, container disk grow and bind mounts."""

    def test_syslog_rules(self):
        from lsxve.host import hostcfg
        txt = hostcfg.syslog_rules([{"host": "log.example.com", "port": 6514, "protocol": "tls", "verify": True},
                                    {"host": "10.0.0.5", "port": 514, "protocol": "udp", "verify": True}],
                                   "warning", "/etc/pki/tls/certs/ca-bundle.crt")
        self.assertIn('*.warning action(type="omfwd" protocol="tcp" target="log.example.com" port="6514"', txt)
        self.assertIn('StreamDriver="gtls" StreamDriverMode="1" StreamDriverAuthMode="x509/name" '
                      'StreamDriverPermittedPeers="log.example.com"', txt)
        self.assertIn('StreamDriver.CAFile="/etc/pki/tls/certs/ca-bundle.crt"', txt)
        self.assertIn('*.warning action(type="omfwd" protocol="udp" target="10.0.0.5"', txt)
        self.assertIn("*.* action", hostcfg.syslog_rules([{"host": "a", "port": 514, "protocol": "tcp"}], "debug", "x"))
        anon = hostcfg.syslog_rules([{"host": "a", "port": 6514, "protocol": "tls", "verify": False}], "info", "x")
        self.assertIn('StreamDriverAuthMode="anon"', anon)

    def test_syslog_ca_validation(self):
        from lsxve.host import hostcfg
        with self.assertRaises(v.ValidationError):
            hostcfg._pem_ca("not a certificate")

    def test_snmp_v3_and_traps(self):
        from lsxve.host import hostcfg
        users = hostcfg._snmp_users([{"name": "nms", "auth": "SHA-256", "priv": "AES", "auth_password": "authpass1",
                                      "priv_password": "privpass1"}], [])
        traps = hostcfg._snmp_traps([{"host": "10.1.1.1", "port": 162, "community": "trapcom"}])
        conf = hostcfg.snmpd_conf({"location": "", "contact": "", "community": "", "sources": [], "users": users,
                                   "traps": traps, "internal_password": "0123456789abcdef"}, "esx1")
        self.assertIn('createUser nms SHA-256 "authpass1" AES "privpass1"', conf)
        self.assertIn("rouser nms authpriv", conf)
        self.assertIn("trap2sink 10.1.1.1:162 trapcom", conf)
        self.assertIn("linkUpDownNotifications yes", conf)
        self.assertNotIn("rocommunity", conf)
        # an empty password keeps the stored one; a new user needs both passwords
        kept = hostcfg._snmp_users([{"name": "nms", "auth": "SHA", "priv": "AES"}], users)
        self.assertEqual(kept[0]["auth_password"], "authpass1")
        with self.assertRaises(v.ValidationError):
            hostcfg._snmp_users([{"name": "new", "auth": "SHA", "priv": "AES", "auth_password": "x y z 12"}], [])
        with self.assertRaises(v.ValidationError):
            hostcfg._snmp_users([{"name": "new", "auth": "SHA", "priv": "AES"}], [])

    def test_alarm_mail(self):
        from lsxve.api import alarms
        m = alarms.AlarmManager.__new__(alarms.AlarmManager)
        cfg = {**alarms.EMAIL_DEFAULTS, "enabled": True, "recipients": ["a@example.com"], "min_severity": "critical"}
        a = {"name": "Host CPU usage", "object": "host", "severity": "warning", "message": "CPU 85%"}
        self.assertFalse(m.wants_mail(cfg, a, "triggered"))
        self.assertTrue(m.wants_mail(cfg, {**a, "severity": "critical"}, "triggered"))
        self.assertFalse(m.wants_mail({**cfg, "on_clear": False}, {**a, "severity": "critical"}, "cleared"))
        subj, body = m.mail_text({**a, "severity": "critical"}, "triggered", "esx1")
        self.assertEqual(subj, "[LSX-VE esx1] Critical: Host CPU usage")
        self.assertIn("CPU 85%", body)

    def test_iscsi_chap_pool(self):
        from lsxve.api.routes_storage import _pool_spec
        spec = _pool_spec({"type": "iscsi", "name": "san1", "host": "10.0.0.9", "iqn": "iqn.2003-01.org.example:t1",
                           "initiator": "iqn.2025-01.local.lsxve:h1", "chap_user": "lsx", "chap_password": "0123456789ab"})
        xml = domxml.build_pool(spec)
        self.assertIn('<auth type="chap" username="lsx"><secret usage="lsxve-iscsi-san1" /></auth>', xml)
        self.assertIn('<initiator><iqn name="iqn.2025-01.local.lsxve:h1" /></initiator>', xml)
        self.assertNotIn("0123456789ab", xml)
        sec = domxml.build_chap_secret("san1")
        self.assertIn('private="yes"', sec)
        self.assertIn("<target>lsxve-iscsi-san1</target>", sec)
        with self.assertRaises(v.ValidationError):
            _pool_spec({"type": "iscsi", "name": "s", "host": "h", "iqn": "iqn.2003-01.org.example:t1",
                        "chap_user": "u", "chap_password": "short"})

    def test_network_serial_port(self):
        el = domxml.build_serial_tcp(1, "vspc.example.com", 7001, "telnet")
        root = ET.fromstring("<domain><devices/></domain>")
        root.find("devices").append(el)
        sp = domxml.parse_serials(root)[0]
        self.assertEqual((sp["type"], sp["host"], sp["service"], sp["mode"], sp["protocol"]),
                         ("tcp", "vspc.example.com", 7001, "connect", "telnet"))
        self.assertEqual(domxml.tostring(domxml.serial_element(sp)), domxml.tostring(el))

    def test_usb_controller(self):
        from lsxve.api.routes_vm import validate_spec
        spec = {**validate_spec({"name": "u1", "vcpus": 1, "memory_mib": 1024}), "vcpus_max": 1, "mem_max_mib": 1024}
        root = domxml.build_domain(spec, "kvm", [], None, False, "admin")
        self.assertEqual(domxml.usb_controller_kind(domxml.parse_domain(domxml.tostring(root))["usb_controllers"]), "usb3")
        domxml.set_usb_controller(root, "none")
        info = domxml.parse_domain(domxml.tostring(root))
        self.assertEqual(domxml.usb_controller_kind(info["usb_controllers"]), "none")
        self.assertFalse([i for i in root.findall("devices/input") if i.get("bus") == "usb"])
        domxml.set_usb_controller(root, "usb2")
        self.assertEqual(domxml.usb_controller_kind(domxml.parse_domain(domxml.tostring(root))["usb_controllers"]), "usb2")
        self.assertTrue([i for i in root.findall("devices/input") if i.get("bus") == "usb"])
        live = domxml.parse_domain(domxml.tostring(root))
        domxml.set_usb_controller(root, "usb3")
        self.assertIn("USB controller", domxml.pending_changes(domxml.parse_domain(domxml.tostring(root)), live))

    def test_container_mounts(self):
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            src = os.path.join(td, "share")
            os.mkdir(src)
            real = os.path.realpath(src)
            with unittest.mock.patch.object(lxc, "MOUNT_SOURCE_PREFIXES", (os.path.realpath(td) + os.sep,)):
                ms = lxc.validate_mounts([{"source": real.replace("\\", "/") if os.sep == "/" else real,
                                           "target": "/mnt/share", "readonly": True}]) if os.sep == "/" else None
            if ms:
                self.assertEqual(lxc.mount_entry(ms[0]), f"{real} mnt/share none bind,create=dir,ro 0 0")
        for bad in ("/", "/etc", "/proc/x", "/dev", "relative", "/mnt/../etc"):
            with self.assertRaises(v.ValidationError, msg=bad):
                lxc.validate_mounts([{"source": "/lsxve/datastores/datastore1/x", "target": bad}])
        with self.assertRaises(v.ValidationError):
            lxc.validate_mounts([{"source": "/etc", "target": "/mnt/x"}])
        self.assertEqual(lxc.mount_entry({"source": "/lsxve/datastores/d1/s", "target": "/mnt/s", "readonly": False}),
                         "/lsxve/datastores/d1/s mnt/s none bind,create=dir 0 0")

    def test_packages_and_routes(self):
        pk = json.loads((ROOT / "build" / "packages.json").read_text(encoding="utf-8"))
        self.assertIn("rsyslog-gnutls", pk["packages"])
        self.assertIn("rsyslog-gnutls", pk["host_packages"])
        adm = (ROOT / "src" / "lsxve" / "api" / "routes_admin.py").read_text(encoding="utf-8")
        for route in ('"/api/v1/alarms/email"', '"/api/v1/alarms/email/test"'):
            self.assertIn(route, adm)
        self.assertIn('"running_cts"', adm)
        srv = (ROOT / "src" / "lsxve" / "agent" / "server.py").read_text(encoding="utf-8")
        for k in ("auth_password", "priv_password", "chap_password"):
            self.assertIn(f'"{k}"', srv)


class ManagementConsoleToken(unittest.TestCase):
    """1.3.0: the LSX-VE Management Console works with a bearer token of the account lsxmc."""

    def test_bearer(self):
        import tempfile
        from lsxve.api import auth
        from lsxve.common import db as dbm
        with tempfile.TemporaryDirectory() as td:
            db = dbm.Database(Path(td) / "t.db")
            svc = auth.AuthService(db, {})
            uid = dbm.create_user(db, auth.CONSOLE_USER, security.hash_password("x" * 20), "Administrator", "MC")
            tok = security.new_token()
            db.execute("INSERT INTO api_tokens(token_hash, user_id, created) VALUES(?,?,?)",
                       (security.token_digest(tok), uid, time.time()))
            s, u = svc.resolve_bearer(tok, "10.0.0.9")
            self.assertTrue(s["bearer"])
            self.assertEqual(s["csrf"], "")
            self.assertEqual(u["username"], "lsxmc")
            self.assertIsNone(svc.resolve_bearer(tok + "x"))
            self.assertIsNone(svc.resolve_bearer(""))
            self.assertIsNone(svc.resolve_bearer("a" * 200))
            db.execute("UPDATE users SET enabled=0 WHERE id=?", (uid,))
            self.assertIsNone(svc.resolve_bearer(tok))          # a disabled account stops the token
            db.execute("UPDATE users SET enabled=1 WHERE id=?", (uid,))
            db.execute("DELETE FROM users WHERE id=?", (uid,))
            self.assertIsNone(db.one("SELECT * FROM api_tokens"))   # tokens go with the account
            db._conn.close()

    def test_bearer_header(self):
        from lsxve.api import auth

        class R:
            def __init__(self, h):
                self.headers = h
        self.assertEqual(auth.bearer_token(R({"authorization": "Bearer abc"})), "abc")
        self.assertEqual(auth.bearer_token(R({"authorization": "bearer  abc "})), "abc")
        self.assertEqual(auth.bearer_token(R({"authorization": "Basic abc"})), "")
        self.assertEqual(auth.bearer_token(R({})), "")


SRC_DOMAIN = """<domain type='kvm' xmlns:qemu='http://libvirt.org/schemas/domain/qemu/1.0'>
  <name>web01</name>
  <uuid>6f1c2b0e-1a2b-4c3d-9e8f-0123456789ab</uuid>
  <memory unit='KiB'>2097152</memory>
  <vcpu placement='static'>2</vcpu>
  <os firmware='efi'>
    <type arch='x86_64' machine='pc-q35-rhel9.4.0'>hvm</type>
    <loader readonly='yes' secure='yes' type='pflash'>/usr/share/edk2/ovmf/OVMF_CODE.secboot.fd</loader>
    <nvram template='/usr/share/edk2/ovmf/OVMF_VARS.secboot.fd'>/var/lib/libvirt/qemu/nvram/web01_VARS.fd</nvram>
  </os>
  <cpu mode='host-passthrough' check='none' migratable='on'/>
  <devices>
    <emulator>/usr/libexec/qemu-kvm</emulator>
    <disk type='file' device='disk'>
      <driver name='qemu' type='qcow2' cache='none' io='threads'/>
      <source file='/lsxve/datastores/datastore1/web01_0.qcow2'><seclabel model='dac' relabel='no'/></source>
      <target dev='vda' bus='virtio'/>
      <boot order='1'/>
      <address type='pci' domain='0x0000' bus='0x04' slot='0x00' function='0x0'/>
    </disk>
    <disk type='block' device='disk'>
      <driver name='qemu' type='raw'/>
      <source dev='/dev/vg0/web01_1'/>
      <target dev='sdb' bus='sata'/>
    </disk>
    <disk type='file' device='cdrom'>
      <driver name='qemu' type='raw'/>
      <source file='/lsxve/iso/rocky.iso'/>
      <target dev='sdc' bus='sata' tray='closed'/>
      <readonly/>
    </disk>
    <interface type='network'>
      <mac address='52:54:00:aa:bb:01'/>
      <source network='default'/>
      <target dev='vnet3'/>
      <model type='virtio'/>
      <address type='pci' domain='0x0000' bus='0x01' slot='0x00' function='0x0'/>
    </interface>
    <interface type='bridge'>
      <mac address='52:54:00:aa:bb:02'/>
      <source bridge='br1'/>
      <model type='e1000e'/>
    </interface>
    <serial type='pty'><target type='isa-serial' port='0'/></serial>
    <serial type='file'><source path='/lsxve/datastores/datastore1/web01-com2.log'/><target port='1'/></serial>
    <graphics type='vnc' port='5901' autoport='yes' listen='127.0.0.1' passwd='oldpass1'/>
    <hostdev mode='subsystem' type='pci' managed='yes'>
      <source><address domain='0x0000' bus='0x01' slot='0x00' function='0x0'/></source>
      <rom file='/var/lib/lsxve/vbios/gpu.rom'/>
    </hostdev>
  </devices>
  <seclabel type='dynamic' model='selinux' relabel='yes'/>
  <qemu:commandline><qemu:arg value='-foo'/></qemu:commandline>
</domain>"""


class Migration14(unittest.TestCase):
    """1.4.0: VMs move between hosts (Management Console), cold with the same identity and live."""

    def plan(self, **kw):
        p = {"disks": {"vda": {"path": "/lsxve/datastores/ds2/web01_0.qcow2", "block": False, "format": "qcow2"},
                       "sdb": {"path": "/dev/vg9/web01_1", "block": True, "format": "raw"}},
             "cdroms": {"sdc": "/lsxve/iso/rocky.iso"},
             "nics": [{"type": "network", "source": "prod"}, {"type": "network", "source": "backup"}],
             "hostdevs": {"pci:0000:01:00.0": {"type": "pci", "address": "0000:41:00.0",
                                               "rom_path": "/var/lib/lsxve/vbios/gpu.rom"}},
             "nvram": "/var/lib/libvirt/qemu/nvram/web01_VARS.fd", "serial_dir": "/lsxve/datastores/ds2",
             "vnc_password": "newpass1"}
        p.update(kw)
        return p

    def test_rewrite_keeps_identity(self):
        from lsxve.hv import migration as mig
        out = ET.fromstring(mig.rewrite_domain_xml(SRC_DOMAIN, self.plan()))
        self.assertEqual(out.findtext("uuid"), "6f1c2b0e-1a2b-4c3d-9e8f-0123456789ab")
        self.assertEqual([m.get("address") for m in out.findall("devices/interface/mac")],
                         ["52:54:00:aa:bb:01", "52:54:00:aa:bb:02"])
        disks = {d.find("target").get("dev"): d for d in out.findall("devices/disk")}
        self.assertEqual(disks["vda"].find("source").get("file"), "/lsxve/datastores/ds2/web01_0.qcow2")
        self.assertIsNone(disks["vda"].find("source/seclabel"))
        self.assertIsNotNone(disks["vda"].find("address"))          # PCI slot kept: same hardware for the guest
        self.assertEqual(disks["sdb"].get("type"), "block")
        self.assertEqual(disks["sdb"].find("source").get("dev"), "/dev/vg9/web01_1")
        self.assertEqual(disks["sdc"].find("source").get("file"), "/lsxve/iso/rocky.iso")
        nics = out.findall("devices/interface")
        self.assertEqual([(n.get("type"), n.find("source").get("network")) for n in nics],
                         [("network", "prod"), ("network", "backup")])
        self.assertIsNone(nics[0].find("target"))                    # vnet3 belongs to the source host
        self.assertEqual(nics[1].find("model").get("type"), "e1000e")
        a = out.find("devices/hostdev/source/address")
        self.assertEqual((a.get("bus"), a.get("slot")), ("0x41", "0x00"))
        self.assertEqual(out.find("devices/hostdev/rom").get("file"), "/var/lib/lsxve/vbios/gpu.rom")
        self.assertEqual(out.find("devices/serial[@type='file']/source").get("path"),
                         "/lsxve/datastores/ds2/web01-com2.log")
        self.assertEqual(out.find("devices/graphics").get("passwd"), "newpass1")
        self.assertIsNone(out.find("seclabel"))
        self.assertIsNone(out.find("{http://libvirt.org/schemas/domain/qemu/1.0}commandline"))
        self.assertEqual(out.findtext("os/nvram"), "/var/lib/libvirt/qemu/nvram/web01_VARS.fd")

    def test_rewrite_new_identity_and_eject(self):
        from lsxve.hv import migration as mig
        out = ET.fromstring(mig.rewrite_domain_xml(SRC_DOMAIN, self.plan(
            uuid=None, macs=[None, None], cdroms={}, hostdevs={}, serial_dir=None, drop_loader=True)))
        self.assertIsNone(out.find("uuid"))
        self.assertEqual(out.findall("devices/interface/mac"), [])
        cd = [d for d in out.findall("devices/disk") if d.get("device") == "cdrom"][0]
        self.assertIsNone(cd.find("source"))
        self.assertIsNone(cd.find("target").get("tray"))
        self.assertEqual(out.findall("devices/hostdev"), [])
        self.assertEqual(out.findall("devices/serial[@type='file']"), [])
        self.assertEqual(len(out.findall("devices/serial")), 1)       # the console port stays
        ld = out.find("os/loader")
        self.assertEqual((ld.get("secure"), ld.text), ("yes", None))   # firmware picked by libvirt, Secure Boot kept
        self.assertIsNone(out.find("os/nvram").get("template"))

    def test_rewrite_refuses(self):
        from lsxve.hv import migration as mig
        with self.assertRaises(mig.MigrationError):            # a disk without target
            mig.rewrite_domain_xml(SRC_DOMAIN, self.plan(disks={"vda": self.plan()["disks"]["vda"]}))
        with self.assertRaises(mig.MigrationError):            # one network for two adapters
            mig.rewrite_domain_xml(SRC_DOMAIN, self.plan(nics=[{"type": "network", "source": "x"}]))
        direct = SRC_DOMAIN.replace("<interface type='bridge'>", "<interface type='direct'>")
        with self.assertRaises(mig.MigrationError):
            mig.rewrite_domain_xml(direct, self.plan())
        fs = SRC_DOMAIN.replace("<graphics", "<filesystem type='mount'><source dir='/srv'/><target dir='x'/></filesystem><graphics")
        with self.assertRaises(mig.MigrationError):
            mig.rewrite_domain_xml(fs, self.plan())

    def test_snapshot_redefine(self):
        from lsxve.hv import migration as mig
        old = SRC_DOMAIN.replace("<disk type='block' device='disk'>", "<disk type='file' device='disk'>") \
            .replace("<source dev='/dev/vg0/web01_1'/>", "<source file='/x/old.qcow2'/>") \
            .replace("<target dev='sdb' bus='sata'/>", "<target dev='sdd' bus='sata'/>")
        snap = (f"<domainsnapshot><name>before-update</name><state>shutoff</state><creationTime>1700000000"
                f"</creationTime><disks><disk name='vda' snapshot='internal'/><disk name='sdd' snapshot='internal'/>"
                f"</disks>{old}</domainsnapshot>")
        plan = {**self.plan(), "uuid": "11111111-2222-3333-4444-555555555555", "macs": ["52:54:00:00:00:01", None]}
        out = ET.fromstring(mig.rewrite_snapshot_xml(snap, plan))
        self.assertEqual(out.findtext("domain/uuid"), "11111111-2222-3333-4444-555555555555")
        self.assertEqual([d.get("name") for d in out.findall("disks/disk")], ["vda"])   # sdd no longer exists
        self.assertEqual([d.find("target").get("dev") for d in out.findall("domain/devices/disk")], ["vda", "sdc"])
        self.assertEqual(out.find("domain/devices/interface/mac").get("address"), "52:54:00:00:00:01")

    def test_snapshot_order(self):
        from lsxve.hv import migration as mig
        snaps = [{"name": "c", "parent": "b", "created": 1}, {"name": "a", "parent": None, "created": 3},
                 {"name": "b", "parent": "a", "created": 2}, {"name": "x", "parent": "gone", "created": 0}]
        self.assertEqual([s["name"] for s in mig.snapshot_order(snaps)], ["x", "a", "b", "c"])

    def test_blockers(self):
        from lsxve.hv import migration as mig
        pkg = {"state": "running", "disks": [{"target": "vda", "datastore": "ds1"}], "hostdevs": [], "snapshots": [],
               "cdroms": []}
        self.assertEqual(mig.blockers(pkg), {"cold": [], "live": []})
        b = mig.blockers({**pkg, "state": "shutoff", "snapshots": [{"name": "s"}],
                          "hostdevs": [{"id": "pci:0000:01:00.0"}], "cdroms": [{"target": "sdc", "host_drive": "sr0"}]})
        self.assertEqual(b["cold"], [])
        self.assertEqual(len(b["live"]), 4)
        b = mig.blockers({**pkg, "disks": [{"target": "vda", "datastore": None}, {"target": "vdb", "datastore": "d",
                                                                                   "backing": "/x/base.qcow2"}]})
        self.assertEqual(len(b["cold"]), 2)
        self.assertTrue(set(b["cold"]) <= set(b["live"]))

    def test_migrate_params(self):
        from lsxve.hv import migration as mig
        p, flags = mig.migrate_params("<d/>", "<p/>", 49160, 49161, ["vda", "sdb"], 200)
        self.assertEqual(p["migrate_uri"], "tcp://127.0.0.1:49160")
        self.assertEqual(p["disks_uri"], "tcp://127.0.0.1:49161")
        self.assertEqual(p["listen_address"], "127.0.0.1")
        self.assertEqual(p["migrate_disks"], ["vda", "sdb"])
        self.assertEqual(p["bandwidth"], 200)
        self.assertTrue(flags & mig.MIGRATE_LIVE and flags & mig.MIGRATE_NON_SHARED_DISK and
                        flags & mig.MIGRATE_UNDEFINE_SOURCE and flags & mig.MIGRATE_PERSIST_DEST)

    def test_tunnel_end_to_end(self):
        """Bytes pass both ways through Forwarder -> HTTP upgrade -> serve_tunnel -> a local service, including
        data the service sends first (NBD servers speak first)."""
        import asyncio
        import socket
        import threading
        from lsxve.hv import migration as mig
        svc = socket.socket()
        svc.bind(("127.0.0.1", 0))
        svc.listen(4)
        svc_port = svc.getsockname()[1]

        def service():
            c, _ = svc.accept()
            c.sendall(b"HELLO")                      # server speaks first
            data = b""
            while not data.endswith(b"END"):
                chunk = c.recv(65536)
                if not chunk:
                    break
                data += chunk
            c.sendall(data[::-1])
            c.close()
        threading.Thread(target=service, daemon=True).start()
        loop = asyncio.new_event_loop()
        seen = {}

        async def handle(reader, writer):
            head = await reader.readuntil(b"\r\n\r\n")
            seen["head"] = head.decode()
            await mig.serve_tunnel(reader, writer, ("tcp", svc_port))
            writer.close()

        srv = loop.run_until_complete(asyncio.start_server(handle, "127.0.0.1", 0))
        gw_port = srv.sockets[0].getsockname()[1]
        th = threading.Thread(target=loop.run_forever, daemon=True)
        th.start()
        try:
            tun = mig.Tunnel("127.0.0.1", gw_port, "", "tkt", tls=False)
            fwd = mig.Forwarder(tun, "nbd", 0)
            c = socket.create_connection(("127.0.0.1", fwd.port), timeout=10)
            self.assertEqual(c.recv(5), b"HELLO")
            payload = os.urandom(3 * 1024 * 1024) + b"END"
            c.sendall(payload)
            got = b""
            while len(got) < len(payload):
                chunk = c.recv(1024 * 1024)
                if not chunk:
                    break
                got += chunk
            self.assertEqual(got, payload[::-1])
            c.close()
            fwd.close()
            self.assertIn("channel=nbd", seen["head"])
            self.assertIn("ticket=tkt", seen["head"])
            self.assertIn("Upgrade: lsxve-migration", seen["head"])
        finally:
            loop.call_soon_threadsafe(srv.close)
            loop.call_soon_threadsafe(loop.stop)
            th.join(5)
            svc.close()

    def test_tunnel_refused(self):
        import asyncio
        import threading
        from lsxve.hv import migration as mig
        loop = asyncio.new_event_loop()

        async def handle(reader, writer):
            await reader.readuntil(b"\r\n\r\n")
            body = b'{"error":{"message":"invalid or expired migration ticket"}}'
            writer.write(b"HTTP/1.1 403 Forbidden\r\nContent-Length: %d\r\n\r\n" % len(body) + body)
            await writer.drain()
            writer.close()
        srv = loop.run_until_complete(asyncio.start_server(handle, "127.0.0.1", 0))
        port = srv.sockets[0].getsockname()[1]
        th = threading.Thread(target=loop.run_forever, daemon=True)
        th.start()
        try:
            with self.assertRaises(mig.MigrationError) as cm:
                mig.Tunnel("127.0.0.1", port, "", "bad", tls=False).open("rpc")
            self.assertIn("403", str(cm.exception))
            self.assertIn("expired", str(cm.exception))
        finally:
            loop.call_soon_threadsafe(srv.close)
            loop.call_soon_threadsafe(loop.stop)
            th.join(5)

    def test_thumbprint_format(self):
        from lsxve.hv import migration as mig
        t = mig.thumbprint(b"abc")
        self.assertEqual(len(t), 95)
        self.assertEqual(t, t.upper())

    def test_routes_package_validation(self):
        from lsxve.api import routes_migration as rm
        pkg = {"version": 1, "uuid": "6f1c2b0e-1a2b-4c3d-9e8f-0123456789ab", "name": "web01", "xml": SRC_DOMAIN,
               "firmware": "uefi", "disks": [{"target": "vda", "format": "qcow2", "capacity": 10, "datastore": "d"}],
               "snapshots": [], "hostdevs": [{"id": "pci:0000:01:00.0"}, {"id": "evil"}]}
        out = rm._package(pkg)
        self.assertEqual(out["nic_count"], 2)
        self.assertEqual([h["id"] for h in out["hostdevs"]], ["pci:0000:01:00.0"])
        with self.assertRaises(v.ValidationError):
            rm._package({**pkg, "version": 2})
        with self.assertRaises(v.ValidationError):
            rm._package({**pkg, "disks": [{"target": "../../etc", "format": "qcow2"}]})
        with self.assertRaises(v.ValidationError):
            rm._package({**pkg, "xml": "<domain"})


class RpmProgress(unittest.TestCase):
    """The update progress bar reads dnf's own output while the Rocky Linux packages install."""

    DNF = """Rocky Linux 9 - BaseOS                          2.1 MB/s | 2.4 MB     00:01
Dependencies resolved.
Transaction Summary
Upgrade  2 Packages
Total download size: 3.1 M
Downloading Packages:
(1/2): libcurl-7.76.1-44.el9_9.1.x86_64.rpm     1.5 MB/s | 284 kB     00:00
(2/2): kernel-core-5.14.0-741.29.1.el9_9.x86_64  12 MB/s |  20 MB     00:01
Running transaction check
Running transaction
  Preparing        :                                                        1/1
  Upgrading        : libcurl-7.76.1-44.el9_9.1.x86_64                       1/4
  Upgrading        : kernel-core-5.14.0-741.29.1.el9_9.x86_64               2/4
  Running scriptlet: kernel-core-5.14.0-741.29.1.el9_9.x86_64               2/4
  Cleanup          : libcurl-7.76.1-44.el9_9.x86_64                         3/4
  Cleanup          : kernel-core-5.14.0-741.28.1.el9_9.x86_64               4/4
  Verifying        : libcurl-7.76.1-44.el9_9.1.x86_64                       1/4
  Verifying        : kernel-core-5.14.0-741.29.1.el9_9.x86_64               4/4
Complete!"""

    def test_tracker_follows_dnf(self):
        from lsxve.host import rpms
        t = rpms._Tracker(1)
        seen = []
        for line in self.DNF.splitlines():
            t.line(line)
            seen.append((rpms.progress()["percent"], rpms.progress()["phase"]))
        pcts = [p for p, _ in seen]
        self.assertEqual(pcts, sorted(pcts))                      # never goes back
        self.assertIn((25, "downloading"), seen)                  # 1 of 2 downloaded: 5 + 40/2
        self.assertIn((45, "downloading"), seen)
        self.assertIn((56, "installing"), seen)                   # 1 of 4 transaction steps
        self.assertEqual(seen[-2], (99, "verifying"))             # 100 only when dnf has finished
        p = rpms.progress()
        self.assertEqual((p["done"], p["total"]), (4, 4))

    def test_two_runs_share_the_bar(self):
        from lsxve.host import rpms
        t = rpms._Tracker(2)                                      # dnf install, then dnf upgrade
        t.line("(2/2): htop-3.3.0-1.el9.x86_64.rpm  1 MB/s | 100 kB  00:00")
        self.assertEqual(rpms.progress()["percent"], 22)          # 45 % of the first half
        t.run += 1
        t.line("  Verifying        : x-1-1.el9.x86_64        3/3")
        self.assertEqual(rpms.progress()["percent"], 99)

    def test_upgrade_uses_streamed_dnf(self):
        from lsxve.host import rpms
        calls = []

        def fake_stream(argv, on_line, timeout, unbuffered_python):
            calls.append((argv, unbuffered_python))
            for line in self.DNF.splitlines():
                on_line(line)
            return 0
        st = {"pending": [{"name": "libcurl", "arch": "x86_64", "evr": "7.76.1-44.el9_9.1", "installed": "7.76.1-44.el9_9"}],
              "count": 1, "missing": [], "kernel": None, "kernel_state": {"restart_needed": False}}
        done = {**st, "pending": [], "count": 0}
        with unittest.mock.patch.object(rpms.proc, "stream", fake_stream), \
                unittest.mock.patch.object(rpms, "status", side_effect=[st, done]):
            r = rpms.upgrade([], [])
        self.assertEqual(r["upgraded"], 1)
        self.assertEqual(calls[0][0][:3], ["/usr/bin/dnf", "-y", "--refresh"])
        self.assertNotIn("-q", calls[0][0])
        self.assertTrue(calls[0][1])
        p = rpms.progress()
        self.assertEqual((p["running"], p["percent"]), (False, 100))

    def test_stream_lines_and_errors(self):
        from lsxve.common import proc
        exe = sys.executable
        with unittest.mock.patch.object(proc, "ALLOWED", {exe}):
            got = []
            proc.stream([exe, "-c", "print('a'); print('b')"], got.append, timeout=30)
            self.assertEqual(got, ["a", "b"])
            with self.assertRaises(proc.CommandError) as cm:
                proc.stream([exe, "-c", "import sys; sys.stderr.write('boom'); sys.exit(3)"], got.append, timeout=30)
            self.assertIn("boom", str(cm.exception))
            with self.assertRaises(proc.CommandError) as cm:
                proc.stream([exe, "-c", "import time; time.sleep(30)"], got.append, timeout=1)
            self.assertIn("killed after", str(cm.exception))
        with self.assertRaises(PermissionError):
            proc.stream(["/bin/sh", "-c", "true"], got.append)


class HttpBodyLeftOnConnection(unittest.TestCase):
    """A request answered without reading its body must close the connection: the body bytes would otherwise
    be read as the next request on it (a desync a cross-site page could use)."""

    def _exchange(self, raw: bytes, max_body: int = 1024):
        import asyncio
        import tempfile as _tf
        from pathlib import Path as _P
        from lsxve.api import httpd
        seen = []
        router = httpd.Router()

        async def echo(req):
            seen.append(req.path)
            return httpd.json_response({"ok": True})
        router.add("POST", "/api/v1/echo", echo, auth=False, csrf=False, max_body=max_body)
        router.add("GET", "/api/v1/probe", echo, auth=False, csrf=False)

        async def before(req, route):
            return None
        srv_obj = httpd.HTTPServer(router, _P(_tf.mkdtemp()), before)

        async def main():
            srv = await asyncio.start_server(srv_obj.handle_connection, "127.0.0.1", 0)
            port = srv.sockets[0].getsockname()[1]
            r, w = await asyncio.open_connection("127.0.0.1", port)
            w.write(raw)
            await w.drain()
            data = await asyncio.wait_for(r.read(), 10)      # until the server closes the connection
            w.close()
            srv.close()
            await srv.wait_closed()
            return data
        loop = asyncio.new_event_loop()
        try:
            return loop.run_until_complete(main()), seen
        finally:
            loop.close()

    def _post(self, path: bytes, body: bytes) -> bytes:
        return (b"POST " + path + b" HTTP/1.1\r\nHost: x\r\nContent-Length: %d\r\n\r\n" % len(body) + body)

    inner = b"GET /api/v1/probe HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n"

    def test_refused_bodies_close_the_connection(self):
        for path, max_body in ((b"/api/v1/nope", 1024), (b"/index.html", 1024), (b"/api/v1/echo", 10)):
            with self.subTest(path=path):
                data, seen = self._exchange(self._post(path, self.inner), max_body)
                self.assertEqual(data.count(b"HTTP/1.1 "), 1, data)
                self.assertIn(b"Connection: close", data)
                self.assertNotIn("/api/v1/probe", seen)

    def test_read_body_keeps_the_connection(self):
        data, seen = self._exchange(self._post(b"/api/v1/echo", b"{}") + self.inner)
        self.assertEqual(data.count(b"HTTP/1.1 200"), 2, data)
        self.assertEqual(seen, ["/api/v1/echo", "/api/v1/probe"])



class UpdateChannel(unittest.TestCase):
    """Release / beta (Manage > Update): which manifest is offered, and what stays on the host."""

    def setUp(self):
        import tempfile
        from unittest import mock
        import urllib.error
        from lsxve.host import update
        self.u = update
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cfg = {}
        self.web = {update.UPDATE_URL: self.rel("5.0.0", "20261201-1000")}
        self.asked = []

        def fetch(url):
            self.asked.append(url)
            m = self.web.get(url)
            if isinstance(m, Exception):
                raise m
            if m is None:
                raise urllib.error.HTTPError(url, 404, "Not Found", None, None)
            return m
        for name, new in (("CHANNEL_FILE", Path(tmp.name) / "update-channel.json"), ("CACHE_FILE", Path(tmp.name) / "c.json"),
                          ("INSTALL_FILE", Path(tmp.name) / "install.json"), ("HISTORY_FILE", Path(tmp.name) / "h.json"),
                          ("__version__", "5.0.0"), ("__build__", "20261201-1000"), ("_fetch", fetch)):
            p = mock.patch.object(update, name, new)
            p.start()
            self.addCleanup(p.stop)
        d = update.is_newer.__defaults__                  # bound to the running version when the module was loaded
        update.is_newer.__defaults__ = ("5.0.0", "20261201-1000")
        self.addCleanup(setattr, update.is_newer, "__defaults__", d)
        p = mock.patch.object(update.config, "load", lambda: self.cfg)
        p.start()
        self.addCleanup(p.stop)

    @staticmethod
    def rel(version, build):
        from lsxve import PRODUCT
        return {"product": PRODUCT, "version": version, "build": build, "changes": [{"version": version, "build": build, "text": "New."}],
                "package": {"url": f"https://x.example/lsx-ve-update-{version}.tar.gz", "sha256": "a" * 64, "size": 10}}

    def test_release_channel_never_asks_for_betas(self):
        self.web[self.u.BETA_URL] = self.rel("5.1.0", "20261210-1000")
        st = self.u.check()
        self.assertEqual((st["channel"], st["available"], self.asked), ("release", False, [self.u.UPDATE_URL]))

    def test_beta_takes_the_newer_one(self):
        self.u.set_channel("beta")
        self.assertEqual(self.u.check()["latest"]["channel"], "release")         # no beta published: 404 is no error
        self.assertIsNone(self.u.status()["error"])
        self.web[self.u.BETA_URL] = self.rel("5.1.0", "20261210-1000")
        st = self.u.check()
        self.assertEqual((st["latest"]["version"], st["latest"]["channel"], st["installable"]), ("5.1.0", "beta", True))
        self.web[self.u.UPDATE_URL] = self.rel("5.1.0", "20261212-1000")         # the final release: later build
        self.assertEqual(self.u.check()["latest"]["channel"], "release")
        self.web[self.u.BETA_URL] = self.rel("4.9.0", "20261220-1000")           # an old beta is never offered
        self.assertEqual(self.u.check()["latest"]["build"], "20261212-1000")
        self.web[self.u.BETA_URL] = OSError("timed out")                         # any other failure is shown
        st = self.u.check()
        self.assertEqual((st["error"], st["available"]), ("timed out", False))

    def test_back_to_release_keeps_the_installed_beta(self):
        self.u.set_channel("beta")
        self.u.INSTALL_FILE.write_text(json.dumps({"version": "5.0.0", "build": "20261201-1000", "channel": "beta", "installed": 1}))
        self.web[self.u.UPDATE_URL] = self.rel("4.8.0", "20261101-1000")
        self.u.set_channel("release")
        st = self.u.check()
        self.assertEqual((st["channel"], st["available"], st["beta_installed"]), ("release", False, True))
        self.web[self.u.UPDATE_URL] = self.rel("5.0.0", "20261203-1000")         # same version, later build
        st = self.u.check()
        self.assertTrue(st["available"])
        self.assertEqual([c["version"] for c in st["changes"]], ["5.0.0"])
        self.web[self.u.UPDATE_URL] = self.rel("5.0.0", "20261201-1000")         # the beta itself was released
        st = self.u.check()
        self.assertEqual((st["available"], st["beta_installed"]), (False, False))

    def test_own_source_has_no_channels(self):
        self.u.set_channel("beta")
        self.cfg["update_url"] = "https://mirror.example/latest.json"
        self.assertEqual((self.u.channel(), self.u.channel_selectable()), ("release", False))
        with self.assertRaises(self.u.UpdateError):
            self.u.set_channel("beta")
        self.cfg.clear()
        with self.assertRaises(self.u.UpdateError):
            self.u.set_channel("nightly")
        self.u.CHANNEL_FILE.write_text("broken")
        self.assertEqual(self.u.channel(), "release")

    def test_publish_version_numbers(self):
        sys.path.insert(0, str(ROOT / "build"))
        import publish
        publish.check_number("1.7.0", True)
        publish.check_number("1.7.1", False)
        for version, release in (("1.7.1", True), ("1.7.0", False)):
            with self.assertRaises(SystemExit):
                publish.check_number(version, release)

    def test_publish_beta_manifest(self):
        sys.path.insert(0, str(ROOT / "build"))
        import manifest
        import publish
        m = dict(self.rel("5.1.0", "20261210-1000"))
        m["package"] = dict(m["package"], url=f"{manifest.RAW}/lsx-ve-update-5.1.0.tar.gz")
        b = publish.beta_manifest(m)
        self.assertEqual(b["package"]["url"].rsplit("/", 1)[0], self.u.BETA_URL.rsplit("/", 1)[0])
        self.assertEqual(self.u.parse_manifest(b)["package"]["file"], "lsx-ve-update-5.1.0.tar.gz")
        self.assertEqual(m["package"]["url"].rsplit("/", 1)[0], manifest.RAW)      # the release manifest is not touched


if __name__ == "__main__":
    unittest.main()
