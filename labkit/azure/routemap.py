"""Layer routemap (optional): route-maps on hub connections.

A routeMap is a hub child that holds rules only; it takes effect once a connection references
it in routingConfiguration.inboundRouteMap / outboundRouteMap (associatedInbound/Outbound
Connections on the routeMap are read-only echoes). The first routeMap on a hub upgrades the
hub's routing (~30 min); later PUTs are faster. An identical Succeeded routeMap is not re-PUT."""

from __future__ import annotations

from labkit import config, core
from labkit.azure import arm
from labkit.config import Config, RouteMap
from labkit.azure.connect import API_ERCONN, erconn_id
from labkit.azure.arm import API_NET
from labkit.azure.vwan import hub_id, hvconn_id

API_RM = "2025-07-01"
_KEYS = ("routePrefix", "asPath", "community")


def rm_id(c: core.Client, cfg: Config, m: RouteMap) -> str:
    return f"{hub_id(c, cfg, config.hub(cfg, m.hub))}/routeMaps/{config.route_map_name(cfg, m)}"


def target(c: core.Client, cfg: Config, m: RouteMap) -> tuple[str, str]:
    """(connection id, api version) the route-map is wired on."""
    if m.connection == "er":
        return erconn_id(c, cfg, config.circuit(cfg, m.circuit)), API_ERCONN
    return hvconn_id(c, cfg, config.hub(cfg, m.hub)), API_NET


def _params(x: dict) -> dict:
    return {k: [str(v) for v in x[k]] for k in _KEYS if x.get(k)}


def rules(m: RouteMap) -> list[dict]:
    out = []
    for r in m.rules:
        rule = {"name": r["name"], "nextStepIfMatched": r.get("next", "Terminate")}
        if r.get("match"):
            rule["matchCriteria"] = [{"matchCondition": r["match"].get("condition", "Equals"),
                                      **_params(r["match"])}]
        rule["actions"] = [{"type": a["type"], "parameters": [_params(a)] if _params(a) else []}
                           for a in r.get("actions") or []]
        out.append(rule)
    return out


def _norm(rs: list[dict]) -> list:
    """ARM echoes empty arrays we never send: compare on content only."""
    def t(x: dict) -> tuple:
        return tuple(tuple(sorted(str(v) for v in x.get(k) or [])) for k in _KEYS)

    return [(r.get("name"), r.get("nextStepIfMatched"),
             tuple((x.get("matchCondition"), t(x)) for x in r.get("matchCriteria") or []),
             tuple((a.get("type"), t((a.get("parameters") or [{}])[0] if a.get("parameters") else {}))
                   for a in r.get("actions") or []))
            for r in rs]


def up(c: core.Client, cfg: Config) -> None:
    maps = config.route_maps(cfg)
    if not maps:
        print(f"  {core.OK} no route-maps configured")
        return
    core.section(f"route-maps {', '.join(config.route_map_name(cfg, m) for m in maps)} "
                "(first one on a hub ~30 min: hub routing upgrade)")
    for m in maps:   # one at a time: concurrent routeMap PUTs on a hub conflict
        _route_map(c, cfg, m)


def _route_map(c: core.Client, cfg: Config, m: RouteMap) -> None:
    cid, capi = target(c, cfg, m)
    conn = arm.get(c, cid, capi)
    if not c.dry_run and (not conn or arm.state(conn) != "Succeeded"):
        raise arm.ArmError(f"route-map {m.name}: {cid.rsplit('/', 1)[-1]} is "
                           f"{arm.state(conn) if conn else 'missing'}: python lab.py up "
                           f"{'connect' if m.connection == 'er' else 'vwan'}")
    rid, want = rm_id(c, cfg, m), rules(m)
    cur = arm.get(c, rid, API_RM)
    if cur and arm.state(cur) == "Succeeded" and _norm(cur["properties"].get("rules") or []) == _norm(want):
        print(f"  {core.OK} exists {config.route_map_name(cfg, m)} (rules unchanged)")
    else:
        arm.put(c, rid, API_RM, {"properties": {"rules": want}}, timeout=3600)
    _wire(c, conn, cid, capi, m.direction, rid)


def _wire(c: core.Client, conn: dict | None, cid: str, capi: str, direction: str, rid: str | None) -> None:
    """Set (rid) or clear (None) the route-map refs on the connection; the rest of the connection
    is PUT back as read, so its routing tables and the connection itself are untouched."""
    if not conn:
        return
    props = {k: v for k, v in (conn.get("properties") or {}).items() if k != "provisioningState"}
    rc = dict(props.get("routingConfiguration") or {})
    keys = [k for d, k in (("inbound", "inboundRouteMap"), ("outbound", "outboundRouteMap"))
            if direction in (d, "both")]
    before = {k: (rc.get(k) or {}).get("id") for k in keys}
    for k in keys:
        if rid:
            rc[k] = {"id": rid}
        else:
            rc.pop(k, None)
    if all((v or "").lower() == (rid or "").lower() for v in before.values()):
        print(f"  {core.OK} route-map already {'wired on' if rid else 'cleared from'} {cid.rsplit('/', 1)[-1]} ({direction})")
        return
    props["routingConfiguration"] = rc
    arm.put(c, cid, capi, {"name": conn.get("name"), "properties": props}, timeout=3600)


def down(c: core.Client, cfg: Config) -> None:
    """Detach from the connection first: Azure refuses to delete a referenced routeMap."""
    core.section("route-maps")
    for m in cfg.routeMaps:
        rid = rm_id(c, cfg, m)
        if not arm.get(c, rid, API_RM):
            continue
        cid, capi = target(c, cfg, m)
        _wire(c, arm.get(c, cid, capi), cid, capi, m.direction, None)
        arm.delete(c, rid, API_RM)


def show(c: core.Client, cfg: Config) -> None:
    for m in config.route_maps(cfg):
        x = arm.get(c, rm_id(c, cfg, m), API_RM)
        if not x:
            print(f"[routemap {m.name}] {config.route_map_name(cfg, m)}: not deployed")
            continue
        p = x["properties"]
        wired = [str(i).rstrip("/").rsplit("/", 1)[-1] for i in
                 (p.get("associatedInboundConnections") or []) + (p.get("associatedOutboundConnections") or [])]
        print(f"[routemap {m.name}] {config.route_map_name(cfg, m)}: {arm.state(x)}, "
              f"{len(p.get('rules') or [])} rule(s), on {', '.join(wired) or 'no connection'}")
