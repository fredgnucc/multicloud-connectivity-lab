"""Scenario bgp, the Azure side of the circuit without a Virtual WAN.

Layer gateway: RG, VNet (workload subnet + GatewaySubnet) and the ExpressRoute virtual network gateway, the piece that joins the Microsoft edge (MSEE, at the peering location) to the
VNet in its region. ~30-45 min, billed hourly from creation.
Layer connect: one connection (connectionType ExpressRoute) per circuit, circuit -> gateway. From
here the MSEE advertises the VNet prefix to the Megaport Cloud Router over BGP."""

from __future__ import annotations

from labkit import config, core
from labkit.azure import arm, expressroute
from labkit.config import Circuit, Config
from labkit.azure.arm import API_NET, API_RG, NET


def vnet_id(c: core.Client, cfg: Config) -> str:
    return arm.res_id(c, cfg.vnet.resourceGroup, f"{NET}/virtualNetworks", config.vnet_name(cfg))


def vgw_id(c: core.Client, cfg: Config) -> str:
    return arm.res_id(c, cfg.vnet.resourceGroup, f"{NET}/virtualNetworkGateways", config.vgw_name(cfg))


def conn_id(c: core.Client, cfg: Config, ci: Circuit) -> str:
    return arm.res_id(c, cfg.vnet.resourceGroup, f"{NET}/connections", config.conn_name(cfg, ci))


ACI_SUBNET = "snet-aci"


def aci_subnet_body(cfg: Config) -> dict:
    return {"name": ACI_SUBNET, "properties": {
        "addressPrefix": str(config.aci_subnet(cfg)),
        "delegations": [{"name": "aci", "properties": {"serviceName": "Microsoft.ContainerInstance/containerGroups"}}]}}


def subnets(cfg: Config) -> list[dict]:
    """Every subnet of the VNet: a VNet PUT replaces the list, so the vm layer's ACI subnet is part of
    it too (else a re-run of up gateway would try to remove it while a container uses it)."""
    v = cfg.vnet
    out = [{"name": "default", "properties": {"addressPrefix": v.subnet}},
           {"name": "GatewaySubnet", "properties": {"addressPrefix": v.gatewaySubnet}}]
    return out + ([aci_subnet_body(cfg)] if config.aci_subnet(cfg) else [])


def gateway_up(c: core.Client, cfg: Config) -> None:
    v = cfg.vnet
    core.section(f"resource group {v.resourceGroup}, VNet {config.vnet_name(cfg)} {v.addressSpace} ({v.location})")
    arm.ensure_rg(c, v.resourceGroup, v.location, cfg.tags, API_RG)
    arm.put(c, vnet_id(c, cfg), API_NET, {
        "location": v.location, "tags": cfg.tags,
        "properties": {"addressSpace": {"addressPrefixes": [v.addressSpace]}, "subnets": subnets(cfg)}})
    core.section(f"ExpressRoute gateway {config.vgw_name(cfg)} {v.gatewaySku} (~30-45 min, billed hourly)")
    gid = vgw_id(c, cfg)
    cur = arm.get(c, gid, API_NET)
    if arm.state(cur) == "Succeeded" and cur["properties"]["sku"]["name"] == v.gatewaySku:
        print(f"  {core.OK} exists {config.vgw_name(cfg)} ({v.gatewaySku})")
        return
    # No public IP resource: ExpressRoute gateways get a Microsoft-managed, zone-redundant one
    # ("auto-assigned public IP"). A publicIPAddress sent here is ignored and the PIP stays orphaned.
    arm.put(c, gid, API_NET, {
        "location": v.location, "tags": cfg.tags,
        "properties": {"gatewayType": "ExpressRoute",
                       "sku": {"name": v.gatewaySku, "tier": v.gatewaySku},
                       "ipConfigurations": [{"name": "default", "properties": {
                           "privateIPAllocationMethod": "Dynamic",
                           "subnet": {"id": f"{vnet_id(c, cfg)}/subnets/GatewaySubnet"}}}]}},
        timeout=5400)


def connect_up(c: core.Client, cfg: Config) -> None:
    circuits = config.circuits(cfg)
    core.section(f"connection {', '.join(config.conn_name(cfg, x) for x in circuits)}: circuit -> ER gateway "
                f"{config.vgw_name(cfg)} (~5 min, Azure programs the MSEE routes into the gateway)")
    core.each(lambda ci: arm.ensure(c, conn_id(c, cfg, ci), API_NET, {
        "location": cfg.vnet.location, "tags": cfg.tags,
        "properties": {"connectionType": "ExpressRoute", "routingWeight": ci.routingWeight,
                       "virtualNetworkGateway1": {"id": vgw_id(c, cfg)},
                       "peer": {"id": expressroute.circuit_id(c, cfg, ci)}}}, timeout=2400), circuits)


def connect_down(c: core.Client, cfg: Config) -> None:
    if not cfg.vnet:
        return
    core.section("VNet gateway connections")
    core.each(lambda ci: arm.delete(c, conn_id(c, cfg, ci), API_NET), cfg.circuits)


def down(c: core.Client, cfg: Config) -> None:
    if not cfg.vnet:
        return
    core.section(f"VNet gateway, VNet, resource group {cfg.vnet.resourceGroup}")
    arm.delete(c, vgw_id(c, cfg), API_NET)
    arm.delete(c, vnet_id(c, cfg), API_NET)
    arm.delete(c, arm.rg_id(c, cfg.vnet.resourceGroup), API_RG)


GATEWAY_ASN = 65515   # fixed for ExpressRoute gateways; bgpSettings comes back null


def live(c: core.Client, cfg: Config) -> dict[str, str]:
    """The ER gateway's router view: BGP peers (the MSEE), routes learned, routes advertised per peer.
    Returns {prefix: AS path} of what it learned over BGP."""
    if not cfg.vnet:
        return {}
    gid, name = vgw_id(c, cfg), config.vgw_name(cfg)
    print(f"\n── Azure ER gateway {name} AS {GATEWAY_ASN} ({cfg.vnet.location}) {'─' * 20}")
    if arm.state(arm.get(c, gid, API_NET)) != "Succeeded":
        print(f"  {core.WARN} not deployed: python lab.py up gateway")
        return {}
    peers = arm.post_async(c, f"{gid}/getBgpPeerStatus", API_NET).get("value") or []
    print(f"  {core.OK} peers: {len(peers)}")
    for p in peers:
        print(f"    {p.get('neighbor'):<15} AS {p.get('asn')} {p.get('state')} "
              f"{str(p.get('connectedDuration', '')).split('.')[0]}, {p.get('routesReceived')} route(s) received")
    learned = arm.post_async(c, f"{gid}/getLearnedRoutes", API_NET).get("value") or []
    print(f"  {core.OK} learned: {len(learned)} route(s)")
    for r in learned:
        path = (r.get("asPath") or "").replace("-", " ")
        print(f"    {r.get('network'):<20} {r.get('origin'):<8} "
              + (f"via {r.get('nextHop'):<15} path {path}" if path else "(local)"))
    for p in peers:
        if p.get("state") != "Connected":
            continue
        adv = arm.post_async(c, f"{gid}/getAdvertisedRoutes?peer={p['neighbor']}", API_NET).get("value") or []
        print(f"  {core.OK} advertised to {p['neighbor']:<15} "
              + (", ".join(f"{r.get('network')} (path {r.get('asPath')})" for r in adv) or "nothing"))
    return {r["network"]: (r.get("asPath") or "").replace("-", " ") for r in learned if r.get("origin") == "EBgp"}


def show(c: core.Client, cfg: Config) -> None:
    v = cfg.vnet
    net = arm.get(c, vnet_id(c, cfg), API_NET)
    print(f"[vnet] {v.resourceGroup} {config.vnet_name(cfg)} {v.addressSpace}: "
          f"{(net['location'] + ' ' + arm.state(net)) if net else 'not deployed'}")
    g = arm.get(c, vgw_id(c, cfg), API_NET)
    print(f"  gateway {config.vgw_name(cfg)}: "
          f"{(g['properties']['sku']['name'] + ' ' + arm.state(g)) if g else 'not deployed'}")
    for ci in config.circuits(cfg):
        x = arm.get(c, conn_id(c, cfg, ci), API_NET)
        print(f"  connection {config.conn_name(cfg, ci)} -> circuit {ci.name}: " + (
            f"{arm.state(x)} {x['properties'].get('connectionStatus') or ''} weight {x['properties'].get('routingWeight')}"
            if x else "not connected"))
