"""Layer circuit: order the circuits of the clouds named on the command line, nothing else:
  python lab.py up circuit --cloud azure          one ExpressRoute circuit per enabled circuit entry, in
                                                  its location (default: its hub's region), provider
                                                  Megaport: its service key is what `up link` hands to
                                                  Megaport. Billed from here (MeteredData, even while
                                                  NotProvisioned).
  python lab.py up circuit --cloud google         VPC, subnet, Cloud Router and one disabled Partner
                                                  attachment per enabled gcp attachment (gcp.py): its
                                                  pairing key is the Google side. Free until activated.
  python lab.py up circuit --cloud azure,google   both.
`up link` then builds the MCR and VXCs only for what `ordered()` finds here, so a cloud not ordered
never gets a half-built link.

Also the live views of a provisioned circuit: ARP and route tables per link, read from the
Microsoft edge (MSEE) with POST + 202 polling."""

from __future__ import annotations

import time

from labkit import arm, config, gcp
from labkit.config import Circuit, Config, GcpAttachment
from labkit.vwan import API_NET, API_RG

ER = "Microsoft.Network/expressRouteCircuits"
CLOUDS = ("azure", "google")


def circuit_id(c: arm.Client, cfg: Config, ci: Circuit) -> str:
    return arm.res_id(c, ci.resourceGroup, ER, config.circuit_name(cfg, ci))


def peering_id(c: arm.Client, cfg: Config, ci: Circuit) -> str:
    return f"{circuit_id(c, cfg, ci)}/peerings/AzurePrivatePeering"


def location(cfg: Config, ci: Circuit) -> str:
    return ci.location or config.hub(cfg, ci.hub).location


def up(c: arm.Client, cfg: Config) -> None:
    if not c.clouds:
        raise arm.ArmError("which circuits? python lab.py up circuit --cloud azure|google|azure,google")
    if "azure" in c.clouds:
        circuits = config.circuits(cfg)
        arm.section(f"ExpressRoute circuits {', '.join(x.name for x in circuits)}")
        arm.each(lambda ci: _circuit(c, cfg, ci), circuits)
    if "google" in c.clouds:
        gcp.up(c, cfg)


def ordered(c: arm.Client, cfg: Config) -> tuple[list[tuple[Circuit, dict]], list[tuple[GcpAttachment, dict]]]:
    """What exists now, per cloud: (Azure circuit, its resource) and (Google attachment, its resource).
    The lab builds links only for these. Google unreadable (no ADC token) counts as nothing ordered, with
    a warning: a link skipped now is built by the next run, a guessed one could be left pending."""
    az = [(ci, r) for ci in config.circuits(cfg) if (r := arm.get(c, circuit_id(c, cfg, ci), API_NET))]
    try:
        gg = [(a, x) for a in config.gcp_attachments(cfg) if (x := gcp.get(c, gcp.attachment_path(cfg, a)))]
    except gcp.GcpError as e:
        print(f"  {arm.WARN} Google not readable, its circuits count as not ordered: {str(e).splitlines()[0]}")
        gg = []
    return az, gg


def report(cfg: Config, az: list, gg: list) -> None:
    """One line per configured circuit: ordered (and how far) or not."""
    have = {ci.name for ci, _ in az}
    for ci, r in az:
        p = r["properties"]
        print(f"  {arm.OK} azure  {ci.name:<8} {config.circuit_name(cfg, ci)}: carrier "
              f"{p.get('serviceProviderProvisioningState')}, service key {str(p.get('serviceKey'))[:8]}...")
    for ci in config.circuits(cfg):
        if ci.name not in have:
            print(f"  -  azure  {ci.name:<8} not ordered (python lab.py up circuit --cloud azure)")
    have = {a.name for a, _ in gg}
    for a, x in gg:
        state = x.get("state") + ("" if x.get("adminEnabled") else ", disabled")
        hint = ("; its VXC is gone and the key is used: python lab.py down circuit --cloud google --yes, then up circuit --cloud google"
                if x.get("state") == "DEFUNCT" else "")
        print(f"  {arm.OK} google {a.name:<8} {x['name']}: {state}, pairing key {gcp.short_key(x)}{hint}")
    for a in config.gcp_attachments(cfg):
        if a.name not in have:
            print(f"  -  google {a.name:<8} not ordered (python lab.py up circuit --cloud google)")


def _circuit(c: arm.Client, cfg: Config, ci: Circuit) -> None:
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
        print(f"  {arm.OK} {config.circuit_name(cfg, ci)}: {ci.peeringLocation} {ci.bandwidthMbps} Mbps, "
              f"carrier {p.get('serviceProviderProvisioningState')}, service key {str(p.get('serviceKey'))[:8]}...")


def wait_carrier(c: arm.Client, cfg: Config, ci: Circuit, want: str, timeout: int = 1800) -> None:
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
            print(f"  {arm.OK} {config.circuit_name(cfg, ci)}: carrier {s}")
            return
        if time.time() > deadline:
            raise arm.ArmError(f"{config.circuit_name(cfg, ci)} carrier state still {s} after {timeout}s "
                               "(check the provider links: python lab.py show)")
        if s != last:
            print(f"  {arm.WAIT} {config.circuit_name(cfg, ci)}: carrier {s}, waiting for {want}")
            last = s
        time.sleep(20)


def down(c: arm.Client, cfg: Config) -> None:
    """Azure circuits, then the Google side (attachments, routers, VPC), even if Azure fails.
    With --cloud, only those clouds."""
    clouds = c.clouds or CLOUDS
    try:
        if "azure" in clouds:
            _azure_down(c, cfg)
    finally:
        if "google" in clouds:
            gcp.down(c, cfg)


def _azure_down(c: arm.Client, cfg: Config) -> None:
    arm.section("circuits (once the provider has released them), then their resource groups")

    def one(ci: Circuit) -> None:
        if arm.get(c, circuit_id(c, cfg, ci), API_NET):
            wait_carrier(c, cfg, ci, "NotProvisioned")
            arm.delete(c, circuit_id(c, cfg, ci), API_NET)

    arm.each(one, cfg.circuits)
    arm.each(lambda g: arm.delete(c, arm.rg_id(c, g), API_RG), dict.fromkeys(x.resourceGroup for x in cfg.circuits))


def show(c: arm.Client, cfg: Config) -> None:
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


def live(c: arm.Client, cfg: Config) -> None:
    """What the Microsoft edge sees on each link: ARP (layer 2 up?), BGP summary, learned routes."""
    for ci in config.circuits(cfg):
        pid = peering_id(c, cfg, ci)
        if not arm.get(c, pid, API_NET):
            print(f"[circuit {ci.name}] no private peering: python lab.py up link --cloud azure --yes")
            continue
        for side in ci.links:
            print(f"\n── circuit {ci.name} / {side.upper()} {'─' * 40}")
            for kind in ("arpTables", "routeTablesSummary", "routeTables"):
                try:
                    rows = arm.post_async(c, f"{pid}/{kind}/{side}", API_NET).get("value") or []
                except arm.ArmError as e:
                    print(f"  {arm.FAIL} {kind}: {str(e).splitlines()[0]}")
                    continue
                print(f"  {arm.OK} {kind}: {len(rows)} row(s)")
                for r in rows[:20]:
                    if kind == "arpTables":
                        print(f"    {r.get('ipAddress'):<16} {r.get('macAddress')} age {r.get('age')}")
                    elif kind == "routeTablesSummary":
                        print(f"    neighbor {r.get('neighbor')} AS {r.get('asn')} up {r.get('upDown')} "
                              f"prefixes {r.get('statePfxRcd')}")
                    else:
                        print(f"    {r.get('network'):<20} via {r.get('nextHop')} path {r.get('path')}")
