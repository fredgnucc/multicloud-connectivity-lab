"""Layer vwan: RG, Virtual WAN, one hub per enabled hub entry, its spoke VNet and hub connection.
Layer gateway: an ExpressRoute gateway inside each hub (the slow, billed-by-the-hour part).

A hub reports provisioningState Succeeded long before its router is up (routingState
Provisioning, ~10-20 min more); connections and gateways PUT before that fail, so the hub
step waits for routingState Provisioned."""

from __future__ import annotations

from labkit import config, core
from labkit.azure import arm
from labkit.azure.arm import API_NET, API_RG, NET
from labkit.config import Config, Hub

API_ERGW = "2025-07-01"


def rg(c: core.Client, cfg: Config) -> str:
    return arm.rg_id(c, cfg.vwan.resourceGroup)


def vwan_id(c: core.Client, cfg: Config) -> str:
    return arm.res_id(c, cfg.vwan.resourceGroup, f"{NET}/virtualWans", config.vwan_name(cfg))


def hub_id(c: core.Client, cfg: Config, h: Hub) -> str:
    return arm.res_id(c, cfg.vwan.resourceGroup, f"{NET}/virtualHubs", config.hub_name(cfg, h))


def spoke_id(c: core.Client, cfg: Config, h: Hub) -> str:
    return arm.res_id(c, cfg.vwan.resourceGroup, f"{NET}/virtualNetworks", config.spoke_name(cfg, h))


def hvconn_id(c: core.Client, cfg: Config, h: Hub) -> str:
    return f"{hub_id(c, cfg, h)}/hubVirtualNetworkConnections/{config.hvconn_name(cfg, h)}"


def ergw_id(c: core.Client, cfg: Config, h: Hub) -> str:
    return arm.res_id(c, cfg.vwan.resourceGroup, f"{NET}/expressRouteGateways", config.ergw_name(cfg, h))


def up(c: core.Client, cfg: Config) -> None:
    core.section(f"resource group {cfg.vwan.resourceGroup}, Virtual WAN {config.vwan_name(cfg)} ({cfg.vwan.location})")
    arm.ensure_rg(c, rg(c, cfg).rsplit("/", 1)[-1], cfg.vwan.location, cfg.tags, API_RG)
    arm.put(c, vwan_id(c, cfg), API_NET, {
        "location": cfg.vwan.location, "tags": cfg.tags,
        "properties": {"type": cfg.vwan.type, "allowBranchToBranchTraffic": True, "disableVpnEncryption": False}})
    hubs = config.hubs(cfg)
    core.section(f"hubs {', '.join(h.name for h in hubs)} in parallel (~10-20 min until the hub router is up)")
    core.each(lambda h: _hub(c, cfg, h), hubs)


def _hub(c: core.Client, cfg: Config, h: Hub) -> None:
    hid = hub_id(c, cfg, h)
    # ensure: a re-PUT of a live hub is a slow no-op (addressPrefix can't change anyway)
    arm.ensure(c, hid, API_NET, {
        "location": h.location, "tags": cfg.tags,
        "properties": {"virtualWan": {"id": vwan_id(c, cfg)}, "addressPrefix": h.addressPrefix, "sku": "Standard"}},
        timeout=3600)
    if not c.dry_run:
        arm.wait(c, hid, API_NET, timeout=3600, prop="routingState", want="Provisioned")
    if not h.spoke:
        return
    vid = spoke_id(c, cfg, h)
    arm.put(c, vid, API_NET, {
        "location": h.location, "tags": cfg.tags,
        "properties": {"addressSpace": {"addressPrefixes": [h.spoke.addressSpace]},
                       "subnets": [{"name": "default", "properties": {"addressPrefix": h.spoke.subnet}}]}})
    # ensure: a re-PUT would drop a route-map associated by `up routemap`
    arm.ensure(c, hvconn_id(c, cfg, h), API_NET, {
        "properties": {"remoteVirtualNetwork": {"id": vid}, "enableInternetSecurity": False}})


def gateway_up(c: core.Client, cfg: Config) -> None:
    hubs = [h for h in config.hubs(cfg) if h.erGateway]
    core.section(f"ExpressRoute gateways in hubs {', '.join(h.name for h in hubs)} (parallel, ~20-30 min)")
    core.each(lambda h: _gateway(c, cfg, h), hubs)


def _gateway(c: core.Client, cfg: Config, h: Hub) -> None:
    gid = ergw_id(c, cfg, h)
    bounds = {"min": h.gatewayScaleUnits, "max": h.gatewayScaleUnits}
    cur = arm.get(c, gid, API_ERGW)
    if arm.state(cur) == "Succeeded" and cur["properties"].get("autoScaleConfiguration", {}).get("bounds") == bounds:
        print(f"  {core.OK} exists {config.ergw_name(cfg, h)} ({h.gatewayScaleUnits} scale unit)")
        return
    arm.put(c, gid, API_ERGW, {
        "location": h.location, "tags": cfg.tags,
        "properties": {"virtualHub": {"id": hub_id(c, cfg, h)}, "autoScaleConfiguration": {"bounds": bounds}}},
        timeout=5400)


def gateway_down(c: core.Client, cfg: Config) -> None:
    core.section("ExpressRoute gateways (their connections went first)")
    core.each(lambda h: arm.delete(c, ergw_id(c, cfg, h), API_ERGW), cfg.hubs)


def down(c: core.Client, cfg: Config) -> None:
    core.section("hub connections, then hubs and spokes")
    core.each(lambda h: arm.delete(c, hvconn_id(c, cfg, h), API_NET), cfg.hubs)
    core.each(lambda h: core.parallel(lambda: arm.delete(c, hub_id(c, cfg, h), API_NET),
                                    lambda: arm.delete(c, spoke_id(c, cfg, h), API_NET)), cfg.hubs)
    core.section(f"Virtual WAN, resource group {cfg.vwan.resourceGroup}")
    arm.delete(c, vwan_id(c, cfg), API_NET)
    arm.delete(c, rg(c, cfg), API_RG)


def show(c: core.Client, cfg: Config) -> None:
    v = arm.get(c, vwan_id(c, cfg), API_NET)
    print(f"[vwan] {cfg.vwan.resourceGroup} {config.vwan_name(cfg)}: "
          f"{(v['location'] + ' ' + v['properties']['type'] + ' ' + arm.state(v)) if v else 'not deployed'}")
    for h in config.hubs(cfg):
        x = arm.get(c, hub_id(c, cfg, h), API_NET)
        print(f"  hub {config.hub_name(cfg, h)} {h.location} {h.addressPrefix}: " + (
            f"{arm.state(x)} routing {arm.state(x, 'routingState')} "
            f"routers {','.join(x['properties'].get('virtualRouterIps') or []) or '-'}" if x else "not deployed"))
        if h.spoke:
            conn = arm.get(c, hvconn_id(c, cfg, h), API_NET)
            print(f"    spoke {config.spoke_name(cfg, h)} {h.spoke.addressSpace}: "
                  f"{('connected ' + arm.state(conn)) if conn else 'not connected'}")
        if h.erGateway:
            g = arm.get(c, ergw_id(c, cfg, h), API_ERGW)
            print(f"    gateway {config.ergw_name(cfg, h)}: " + (
                f"{arm.state(g)} scale {g['properties'].get('autoScaleConfiguration', {}).get('bounds')}"
                if g else "not deployed"))
