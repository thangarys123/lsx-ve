# SPDX-License-Identifier: GPL-2.0-only
"""Power on a VM: what has to be in place before libvirt starts it (used by the API and by VM autostart)."""
from __future__ import annotations

import os
import xml.etree.ElementTree as ET
from typing import Callable, Dict, List, Optional

from ..common import log
from . import domxml

LOG = log.get("lsxve.hv")


def _saved(dom) -> ET.Element:
    import libvirt  # type: ignore
    # SECURE: the definition is written back, so it must contain the VNC password
    return ET.fromstring(dom.XMLDesc(libvirt.VIR_DOMAIN_XML_INACTIVE | libvirt.VIR_DOMAIN_XML_SECURE))


def networks(conn) -> Dict[str, Optional[str]]:
    """Virtual network name -> its bridge."""
    return {n.name(): domxml.parse_network(n.XMLDesc(0)).get("bridge") for n in conn.listAllNetworks(0)}


def repair(conn, dom) -> List[str]:
    """Correct settings an earlier LSX-VE saved in a form that cannot start. Returns what was changed."""
    root = _saved(dom)
    notes = domxml.repair_saved(root, networks(conn), lambda dev: os.path.exists(f"/sys/class/net/{dev}"))
    if notes:
        conn.defineXML(domxml.tostring(root))
        LOG.info("%s: %s", dom.name(), "; ".join(notes))
    return notes


def start(conn, dom, attach: Callable[[str], object], detach: Callable[[str], object]) -> None:
    """Start a powered-off VM. attach/detach make a host CD/DVD drive readable for it (lsxve.host.optical)."""
    if repair(conn, dom):
        dom = conn.lookupByUUIDString(dom.UUIDString())
    drives = domxml.host_drives(_saved(dom))
    done: List[str] = []
    try:
        for d in drives:
            attach(d)
            done.append(d)
        dom.create()
    finally:
        for d in done:      # the running VM keeps it open: released when it is powered off
            try:
                detach(d)
            except Exception as e:  # noqa: BLE001 - the VM's state is what counts
                LOG.warning("releasing %s failed: %s", d, e)
