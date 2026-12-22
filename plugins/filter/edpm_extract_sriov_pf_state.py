#!/usr/bin/python
# Copyright 2026 Red Hat, Inc.
# All Rights Reserved.
#
# Licensed under the Apache License, Version 2.0 (the "License"); you may
# not use this file except in compliance with the License. You may obtain
# a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS, WITHOUT
# WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied. See the
# License for the specific language governing permissions and limitations
# under the License.

"""Build nmstate phase-1 SR-IOV PF state from a full desired-state dict."""


def _sriov_section(iface):
    ethernet = iface.get("ethernet")
    if not isinstance(ethernet, dict):
        return None
    sriov = ethernet.get("sr-iov")
    return sriov if isinstance(sriov, dict) else None


def _total_vfs(sriov):
    total = sriov.get("total-vfs")
    if total is not None:
        try:
            return int(total)
        except (TypeError, ValueError):
            return None
    vfs = sriov.get("vfs")
    if not isinstance(vfs, list) or not vfs:
        return None
    ids = []
    for entry in vfs:
        if isinstance(entry, dict) and entry.get("id") is not None:
            try:
                ids.append(int(entry["id"]))
            except (TypeError, ValueError):
                continue
    if ids:
        return max(ids) + 1
    return len(vfs)


def extract_sriov_pf_state(state):
    """Return {interfaces: [...]} for VF creation, else empty interfaces.

    Per-VF ``vfs`` lists, bonds, bridges, VLANs, routes, and DNS are dropped.
    PF IPv4/IPv6 and ``dispatch`` (e.g. VF driver bind) are kept so they run
    when VFs are created.
    """
    if not isinstance(state, dict):
        return {"interfaces": []}

    extracted = []
    for iface in state.get("interfaces") or []:
        if not isinstance(iface, dict) or not iface.get("name"):
            continue
        iface_type = iface.get("type")
        if iface_type not in (None, "ethernet"):
            continue
        sriov = _sriov_section(iface)
        if not sriov:
            continue
        total_vfs = _total_vfs(sriov)
        if total_vfs is None or total_vfs < 1:
            continue
        sriov_out = {"total-vfs": total_vfs}
        if "drivers-autoprobe" in sriov:
            sriov_out["drivers-autoprobe"] = sriov["drivers-autoprobe"]
        pf = {
            "name": iface["name"],
            "type": "ethernet",
            "state": "up",
            "ethernet": {"sr-iov": sriov_out},
        }
        if iface.get("mtu") is not None:
            pf["mtu"] = iface["mtu"]
        if isinstance(iface.get("ipv4"), dict):
            pf["ipv4"] = iface["ipv4"]
        if isinstance(iface.get("ipv6"), dict):
            pf["ipv6"] = iface["ipv6"]
        if iface.get("dispatch") is not None:
            pf["dispatch"] = iface["dispatch"]
        extracted.append(pf)
    return {"interfaces": extracted}


class FilterModule:
    def filters(self):
        return {"edpm_extract_sriov_pf_state": self.edpm_extract_sriov_pf_state}

    def edpm_extract_sriov_pf_state(self, data):
        """Derive phase-1 SR-IOV PF desired state from a full nmstate dict."""
        return extract_sriov_pf_state(data)
