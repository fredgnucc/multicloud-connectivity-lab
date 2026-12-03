"""Teardown in dependency order, then an audit of what is still billing.

Order matters here: Azure refuses to delete a circuit Megaport still holds (carrier
Provisioned), a gateway with connections, or a routeMap a connection references; Megaport
keeps billing an MCR and its VXCs until they are cancelled, whatever happens on the Azure side."""

from __future__ import annotations

from urllib.parse import quote

from labkit import circuit, core, link, vm
from labkit.azure import arm, connect, routemap, vnet, vwan
from labkit.azure.arm import API_RG
from labkit.gcp import attachment
from labkit.megaport import mcr
from labkit.config import Config

# Reverse of lab.py LAYERS: each step removes what the next one would be refused for. gateway and
# connect remove both scenarios' variants (vWAN hub / plain VNet), so switching scenario is safe.
# gcplink (deactivate) goes before link (which cancels the Azure and Google VXCs), circuit removes
# the Azure circuits and the Google attachments, routers and VPC.
DOWN = {"vm": [vm.down], "routemap": [routemap.down], "connect": [connect.down, vnet.connect_down],
        "gcplink": [attachment.deactivate],
        "link": [link.down], "circuit": [circuit.down], "gateway": [vwan.gateway_down, vnet.down],
        "vwan": [vwan.down]}


def down(c: core.Client, cfg: Config, layers: list[str]) -> None:
    for layer in DOWN:
        if layer in layers:
            for fn in DOWN[layer]:
                fn(c, cfg)


def _rgs(cfg: Config) -> list[str]:
    return list(dict.fromkeys([cfg.vwan.resourceGroup] + ([cfg.vnet.resourceGroup] if cfg.vnet else [])
                              + [x.resourceGroup for x in cfg.circuits]))


def leftovers(c: core.Client, cfg: Config, keep_rgs: set[str] = frozenset()) -> int:
    """Print anything of this lab that still exists, in Azure and at Megaport. Returns the count.
    keep_rgs: kept on purpose by `down` without --force (the gateways), reported but not counted."""
    found = []
    for g in _rgs(cfg):
        if arm.get(c, arm.rg_id(c, g), API_RG):
            if g in keep_rgs:
                print(f"  {core.OK} kept {g} (ER gateway, billed hourly: down --yes --force to delete)")
            else:
                found.append(f"resource group {g}")
    # Tagged resources outside the lab's RGs (a hand-moved resource, an RG renamed in lab.yaml)
    rgs = {g.lower() for g in _rgs(cfg)}
    lab = cfg.tags.get("lab", cfg.namePrefix)
    flt = quote(f"tagName eq 'lab' and tagValue eq '{lab}'")
    for r in (arm.get(c, f"/subscriptions/{c.subscription}/resources", f"2021-04-01&$filter={flt}") or {}).get("value", []):
        if r["id"].split("/")[4].lower() not in rgs:
            found.append(f"{r['type']} {r['id'].split('/')[4]}/{r['name']} (tag lab={lab})")
    found += mcr.leftovers(c, cfg)
    found += circuit.leftovers(c, cfg)
    found += vm.leftovers(c, cfg)
    for f in found:
        print(f"  {core.WARN} LEFT {f}")
    print(f"  {core.WARN if found else core.OK} {len(found)} leftover(s)")
    return len(found)
