"""ExpressRoute circuits, provider Megaport: order, wait for the carrier, the private peering Megaport
builds, the live views from the Microsoft edge (MSEE), delete.

A circuit bills from its PUT (MeteredData, even while NotProvisioned). Its service key is what
Megaport needs to build the VXCs (labkit/megaport/vxc.py); Megaport then builds AzurePrivatePeering
and the BGP sessions to the MSEE (AS 12076) itself: no peering PUT here."""

from __future__ import annotations

import time

from labkit import config, core
from labkit.azure import arm
from labkit.azure.arm import API_NET, API_RG
from labkit.config import Circuit, Config

ER = "Microsoft.Network/expressRouteCircuits"


def circuit_id(c: core.Client, cfg: Config, ci: Circuit) -> str:
    return arm.res_id(c, ci.resourceGroup, ER, config.circuit_name(cfg, ci))


def peering_id(c: core.Client, cfg: Config, ci: Circuit) -> str:
    return f"{circuit_id(c, cfg, ci)}/peerings/AzurePrivatePeering"


def location(cfg: Config, ci: Circuit) -> str:
    return ci.location or config.hub(cfg, ci.hub).location


def get(c: core.Client, cfg: Config, ci: Circuit) -> dict | None:
    return arm.get(c, circuit_id(c, cfg, ci), API_NET)


def up(c: core.Client, cfg: Config) -> None:
    circuits = config.circuits(cfg)
    core.section(f"ExpressRoute circuits {', '.join(x.name for x in circuits)}")
    core.each(lambda ci: _circuit(c, cfg, ci), circuits)


def _circuit(c: core.Client, cfg: Config, ci: Circuit) -> None:
    loc = location(cfg, ci)
    arm.ensure_rg(c, ci.resourceGroup, loc, cfg.tags, API_RG)
    res = arm.put(c, circuit_id(c, cfg, ci), API_NET, {
        "location": loc, "tags": cfg.tags,
        "sku": {"name": f"{ci.skuTier}_{ci.skuFamily}", "tier": ci.skuTier, "family": ci.skuFamily},
        "properties": {"serviceProviderProperties": {
            "serviceProviderName": config.SERVICE_PROVIDER, "peeringLocation": ci.peeringLocation,
            "bandwidthInMbps": ci.bandwidthMbps}}})
    if res:
        p = res["properties"]
        print(f"  {core.OK} {config.circuit_name(cfg, ci)}: {ci.peeringLocation} {ci.bandwidthMbps} Mbps, "
              f"carrier {p.get('serviceProviderProvisioningState')}, service key {str(p.get('serviceKey'))[:8]}...")


def report(cfg: Config, ci: Circuit, r: dict) -> str:
    p = r["properties"]
    return (f"{config.circuit_name(cfg, ci)}: carrier {p.get('serviceProviderProvisioningState')}, "
            f"service key {str(p.get('serviceKey'))[:8]}...")


def service_key(cfg: Config, ci: Circuit, er: dict) -> str:
    """The key Megaport orders against; the provider must be Megaport (immutable on a circuit)."""
    p = er["properties"]
    have = (p.get("serviceProviderProperties") or {}).get("serviceProviderName")
    if have != config.SERVICE_PROVIDER:
        raise arm.ArmError(f"{config.circuit_name(cfg, ci)} has provider {have}, and a circuit's provider can't "
                           "change: give this circuit another name in lab.yaml (new circuit), or python lab.py down "
                           "circuit --cloud azure --yes")
    return p.get("serviceKey") or ""


def wait_carrier(c: core.Client, cfg: Config, ci: Circuit, want: str, timeout: int = 1800) -> None:
    """serviceProviderProvisioningState: Provisioned once the provider has built the links,
    NotProvisioned again once they are deleted (Azure refuses to delete a Provisioned circuit)."""
    if c.dry_run:
        return
    rid = circuit_id(c, cfg, ci)
    deadline, last = time.time() + timeout, ""
    while True:
        res = arm.get(c, rid, API_NET)
        s = arm.state(res, "serviceProviderProvisioningState") if res else "Missing"
        if s == want or (want != "Provisioned" and s in ("NotProvisioned", "Missing")):
            print(f"  {core.OK} {config.circuit_name(cfg, ci)}: carrier {s}")
            return
        if time.time() > deadline:
            raise arm.ArmError(f"{config.circuit_name(cfg, ci)} carrier state still {s} after {timeout}s "
                               "(check the provider links: python lab.py show)")
        if s != last:
            print(f"  {core.WAIT} {config.circuit_name(cfg, ci)}: carrier {s}, waiting for {want}")
            last = s
        time.sleep(20)


def wait_peering(c: core.Client, cfg: Config, ci: Circuit, asn: int) -> None:
    """AzurePrivatePeering is built by Megaport from the VXC partner config: only waited for and
    compared with lab.yaml here."""
    if c.dry_run:
        return
    name = config.circuit_name(cfg, ci)
    want = {"peerASN": asn, "vlanId": cfg.megaport.vlan,
            "primaryPeerAddressPrefix": ci.primarySubnet, "secondaryPeerAddressPrefix": ci.secondarySubnet}
    deadline, last = time.time() + cfg.megaport.syncTimeout, ""
    while True:
        cur = arm.get(c, peering_id(c, cfg, ci), API_NET)
        s = arm.state(cur) if cur else "Missing"
        if s == "Succeeded":
            break
        if time.time() > deadline:
            raise arm.ArmError(f"{name}: no AzurePrivatePeering from Megaport after {cfg.megaport.syncTimeout}s "
                               f"({s}); check the VXCs in portal.megaport.com, then re-run python lab.py up link --cloud azure --yes")
        if s != last:
            print(f"  {core.WAIT} {name}: private peering {s}, waiting for Megaport to build it")
            last = s
        time.sleep(20)
    got = cur["properties"]
    if diff := {k: (got.get(k), v) for k, v in want.items() if got.get(k) != v}:
        print(f"  {core.WARN} private peering differs from lab.yaml (Azure, lab.yaml): {diff}")
    else:
        print(f"  {core.OK} private peering by Megaport: vlan {got.get('vlanId')}, peerASN {asn}")


def peerings_down(c: core.Client, cfg: Config) -> None:
    """BGP closed from the Azure side while the VXCs still carry it (down link, before Megaport)."""
    core.section("private peerings")
    core.each(lambda ci: arm.delete(c, peering_id(c, cfg, ci), API_NET), cfg.circuits)


def down(c: core.Client, cfg: Config) -> None:
    core.section("circuits (once the provider has released them), then their resource groups")

    def one(ci: Circuit) -> None:
        if arm.get(c, circuit_id(c, cfg, ci), API_NET):
            wait_carrier(c, cfg, ci, "NotProvisioned")
            arm.delete(c, circuit_id(c, cfg, ci), API_NET)

    core.each(one, cfg.circuits)
    core.each(lambda g: arm.delete(c, arm.rg_id(c, g), API_RG), dict.fromkeys(x.resourceGroup for x in cfg.circuits))


def show(c: core.Client, cfg: Config) -> None:
    for ci in config.circuits(cfg):
        res = arm.get(c, circuit_id(c, cfg, ci), API_NET)
        if not res:
            print(f"[circuit {ci.name}] {config.circuit_name(cfg, ci)}: not deployed")
            continue
        p = res["properties"]
        print(f"[circuit {ci.name}] {config.circuit_name(cfg, ci)} {res['location']} {res['sku']['name']} "
              f"{ci.peeringLocation} {ci.bandwidthMbps} Mbps: {p['provisioningState']}, "
              f"carrier {p.get('serviceProviderProvisioningState')}, key {str(p.get('serviceKey'))[:8]}...")
        peer = arm.get(c, peering_id(c, cfg, ci), API_NET)
        if peer:
            q = peer["properties"]
            print(f"  private peering vlan {q.get('vlanId')} peerASN {q.get('peerASN')} "
                  f"{q.get('primaryPeerAddressPrefix')} / {q.get('secondaryPeerAddressPrefix')} {q.get('state')}")
        else:
            print("  private peering: none")


def live(c: core.Client, cfg: Config) -> None:
    """What the Microsoft edge sees on each link: ARP (layer 2 up?), BGP summary, learned routes."""
    for ci in config.circuits(cfg):
        pid = peering_id(c, cfg, ci)
        if not arm.get(c, pid, API_NET):
            print(f"[circuit {ci.name}] no private peering: python lab.py up link --cloud azure --yes")
            continue
        for side in ci.links:
            print(f"\n── Microsoft edge (MSEE) AS 12076, circuit {ci.name} / {side.upper()} {'─' * 20}")
            for kind in ("arpTables", "routeTablesSummary", "routeTables"):
                try:
                    rows = arm.post_async(c, f"{pid}/{kind}/{side}", API_NET).get("value") or []
                except arm.ArmError as e:
                    print(f"  {core.FAIL} {kind}: {str(e).splitlines()[0]}")
                    continue
                print(f"  {core.OK} {kind}: {len(rows)} row(s)")
                for r in rows[:20]:
                    if kind == "arpTables":
                        print(f"    {r.get('ipAddress'):<16} {r.get('macAddress')} age {r.get('age')}")
                    elif kind == "routeTablesSummary":
                        print(f"    neighbor {r.get('neighbor')} AS {r.get('as')} up {r.get('upDown')} "
                              f"prefixes {r.get('statePfxRcd')}")
                    else:
                        print(f"    {r.get('network'):<20} via {r.get('nextHop')} path {r.get('path')}")
