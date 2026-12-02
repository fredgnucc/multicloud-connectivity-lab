"""Scenario bgp, the Azure side of the circuit without a Virtual WAN.

Layer gateway: RG, VNet (workload subnet + GatewaySubnet), public IP and the ExpressRoute virtual
network gateway, the piece that joins the Microsoft edge (MSEE, at the peering location) to the
VNet in its region. ~30-45 min, billed hourly from creation.
Layer connect: one connection (connectionType ExpressRoute) per circuit, circuit -> gateway. From
here the MSEE advertises the VNet prefix to the Megaport Cloud Router over BGP."""

from __future__ import annotations

from labkit import arm, circuit, config
from labkit.config import Circuit, Config
from labkit.vwan import API_NET, API_RG, NET


def vnet_id(c: arm.Client, cfg: Config) -> str:
    return arm.res_id(c, cfg.vnet.resourceGroup, f"{NET}/virtualNetworks", config.vnet_name(cfg))


def vgw_id(c: arm.Client, cfg: Config) -> str:
    return arm.res_id(c, cfg.vnet.resourceGroup, f"{NET}/virtualNetworkGateways", config.vgw_name(cfg))


def pip_id(c: arm.Client, cfg: Config) -> str:
    return arm.res_id(c, cfg.vnet.resourceGroup, f"{NET}/publicIPAddresses", f"pip-{config.vgw_name(cfg)}")


def conn_id(c: arm.Client, cfg: Config, ci: Circuit) -> str:
    return arm.res_id(c, cfg.vnet.resourceGroup, f"{NET}/connections", config.conn_name(cfg, ci))


def gateway_up(c: arm.Client, cfg: Config) -> None:
    v = cfg.vnet
    arm.section(f"resource group {v.resourceGroup}, VNet {config.vnet_name(cfg)} {v.addressSpace} ({v.location})")
    arm.ensure_rg(c, v.resourceGroup, v.location, cfg.tags, API_RG)
    arm.put(c, vnet_id(c, cfg), API_NET, {
        "location": v.location, "tags": cfg.tags,
        "properties": {"addressSpace": {"addressPrefixes": [v.addressSpace]},
                       "subnets": [{"name": "default", "properties": {"addressPrefix": v.subnet}},
                                   {"name": "GatewaySubnet", "properties": {"addressPrefix": v.gatewaySubnet}}]}})
    # The *AZ SKUs want a Standard, static, zone-redundant IP. It only carries gateway management
    # traffic, nothing of the lab's data path.
    arm.ensure(c, pip_id(c, cfg), API_NET, {
        "location": v.location, "tags": cfg.tags, "sku": {"name": "Standard", "tier": "Regional"},
        "zones": ["1", "2", "3"] if v.gatewaySku.endswith("AZ") else [],
        "properties": {"publicIPAllocationMethod": "Static", "publicIPAddressVersion": "IPv4"}})
    arm.section(f"ExpressRoute gateway {config.vgw_name(cfg)} {v.gatewaySku} (~30-45 min, billed hourly)")
    gid = vgw_id(c, cfg)
    cur = arm.get(c, gid, API_NET)
    if arm.state(cur) == "Succeeded" and cur["properties"]["sku"]["name"] == v.gatewaySku:
        print(f"  {arm.OK} exists {config.vgw_name(cfg)} ({v.gatewaySku})")
        return
    arm.put(c, gid, API_NET, {
        "location": v.location, "tags": cfg.tags,
        "properties": {"gatewayType": "ExpressRoute",
                       "sku": {"name": v.gatewaySku, "tier": v.gatewaySku},
                       "ipConfigurations": [{"name": "default", "properties": {
                           "privateIPAllocationMethod": "Dynamic",
                           "subnet": {"id": f"{vnet_id(c, cfg)}/subnets/GatewaySubnet"},
                           "publicIPAddress": {"id": pip_id(c, cfg)}}}]}},
        timeout=5400)


def connect_up(c: arm.Client, cfg: Config) -> None:
    circuits = config.circuits(cfg)
    arm.section(f"connections {', '.join(config.conn_name(cfg, x) for x in circuits)} -> "
                f"{config.vgw_name(cfg)} (~5-10 min)")
    arm.each(lambda ci: arm.ensure(c, conn_id(c, cfg, ci), API_NET, {
        "location": cfg.vnet.location, "tags": cfg.tags,
        "properties": {"connectionType": "ExpressRoute", "routingWeight": ci.routingWeight,
                       "virtualNetworkGateway1": {"id": vgw_id(c, cfg)},
                       "peer": {"id": circuit.circuit_id(c, cfg, ci)}}}, timeout=2400), circuits)


def connect_down(c: arm.Client, cfg: Config) -> None:
    if not cfg.vnet:
        return
    arm.section("VNet gateway connections")
    arm.each(lambda ci: arm.delete(c, conn_id(c, cfg, ci), API_NET), cfg.circuits)


def down(c: arm.Client, cfg: Config) -> None:
    if not cfg.vnet:
        return
    arm.section(f"VNet gateway, public IP, VNet, resource group {cfg.vnet.resourceGroup}")
    arm.delete(c, vgw_id(c, cfg), API_NET)
    arm.parallel(lambda: arm.delete(c, pip_id(c, cfg), API_NET), lambda: arm.delete(c, vnet_id(c, cfg), API_NET))
    arm.delete(c, arm.rg_id(c, cfg.vnet.resourceGroup), API_RG)


def show(c: arm.Client, cfg: Config) -> None:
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
