"""Layer connect: attach each circuit's private peering to its hub's ExpressRoute gateway.
From here the hub learns the Megaport (MCR) routes and advertises the spoke (and, with both hubs,
the other side of the Atlantic) back over BGP."""

from __future__ import annotations

from labkit import arm, circuit, config
from labkit.config import Circuit, Config
from labkit.vwan import ergw_id

API_ERCONN = "2025-05-01"


def erconn_id(c: arm.Client, cfg: Config, ci: Circuit) -> str:
    return f"{ergw_id(c, cfg, config.hub(cfg, ci.hub))}/expressRouteConnections/{config.erconn_name(cfg, ci)}"


def up(c: arm.Client, cfg: Config) -> None:
    circuits = config.circuits(cfg)
    arm.section(f"ExpressRoute connections {', '.join(config.erconn_name(cfg, x) for x in circuits)} (~5-10 min)")
    arm.each(lambda ci: _connect(c, cfg, ci), circuits)


def _connect(c: arm.Client, cfg: Config, ci: Circuit) -> None:
    # ensure: a re-PUT would drop a route-map associated by `up routemap`
    arm.ensure(c, erconn_id(c, cfg, ci), API_ERCONN, {
        "name": config.erconn_name(cfg, ci),
        "properties": {"expressRouteCircuitPeering": {"id": circuit.peering_id(c, cfg, ci)},
                       "routingWeight": ci.routingWeight, "enableInternetSecurity": False}},
        timeout=2400)


def down(c: arm.Client, cfg: Config) -> None:
    arm.section("ExpressRoute connections")
    arm.each(lambda ci: arm.delete(c, erconn_id(c, cfg, ci), API_ERCONN), [x for x in cfg.circuits if x.hub])


def show(c: arm.Client, cfg: Config) -> None:
    for ci in config.circuits(cfg):
        x = arm.get(c, erconn_id(c, cfg, ci), API_ERCONN)
        rc = ((x or {}).get("properties") or {}).get("routingConfiguration") or {}
        maps = [f"{k[:-8]} {v['id'].rsplit('/', 1)[-1]}" for k, v in rc.items()
                if k.endswith("RouteMap") and v and v.get("id")]
        print(f"[connect {ci.name}] {config.erconn_name(cfg, ci)}: " + (
            f"{arm.state(x)} weight {x['properties'].get('routingWeight')}"
            + (f" route-maps {', '.join(maps)}" if maps else "") if x else "not connected"))
