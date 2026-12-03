"""Megaport Cloud Router (MCR): the router between the clouds, found by name (ASN checked), bought by
default in the metro of the circuit's Azure ports (else the Google ports): the shortest, cheapest VXCs.
Billed hourly from the buy (megaport.term 1 = no minimum term) until CANCEL_NOW, which down() sends
once no VXC is left on it."""

from __future__ import annotations

import ipaddress
import time

from labkit import config, core
from labkit.config import CloudRouter, Config
from labkit.megaport import api, vxc
from labkit.megaport.api import MpError


def location(m: api.Client, r: CloudRouter, azure: list[dict], google: list[dict]) -> int:
    if str(r.location).isdigit():
        return int(r.location)
    if r.location:
        want = r.location.lower()
        live = [x for x in api.locations(m) if str(x.get("status")) == "Active"]
        hits = [x for x in live if str(x.get("name")).lower() == want] \
            or [x for x in live if want in str(x.get("name")).lower()]
        if len(hits) != 1:
            raise MpError(f"cloud router {r.name}: location {r.location!r} matches "
                          f"{[(x.get('id'), x.get('name')) for x in hits[:10]]}; set one id in lab.yaml")
        return int(hits[0]["id"])
    if azure:
        return int(azure[0]["locationId"])
    if len(locs := {x.get("locationId") for x in google}) == 1:
        return int(locs.pop())
    if not locs and m.c.dry_run:
        return 0   # filled in from the provider ports on the real run
    raise MpError(f"cloud router {r.name}: no location in lab.yaml and no Azure port to take it from; the "
                  f"Google ports are in Megaport locations {sorted(map(str, locs)) or '-'}: set "
                  f"cloudRouters[{r.name}].location in lab.yaml")


def ensure(m: api.Client, cfg: Config, r: CloudRouter, azure: list[dict], google: list[dict]) -> dict:
    """The MCR, ready (CONFIGURED / LIVE); bought if missing. azure / google: the provider ports its
    VXCs will go to, for the default location."""
    core.section(f"Megaport MCR {r.name} (ASN {r.asn}, {r.capacity})")
    cur = api.mcr(m, r.name)
    if cur:
        if api.asn(cur) and api.asn(cur) != r.asn:
            raise MpError(f"MCR {r.name} exists with ASN {api.asn(cur)}, lab.yaml says {r.asn}: "
                          "python lab.py down link --yes, then up link again")
        print(f"  {core.OK} exists {r.name} ({cur['productUid'][:8]}, {cur.get('provisioningStatus')})")
        if str(cur.get("provisioningStatus")).upper() in api.READY:
            return cur
        return api.wait(m, cur["productUid"], f"MCR {r.name}", api.READY, cfg.megaport.syncTimeout)
    body = [{"locationId": location(m, r, azure, google), "productName": r.name, "productType": "MCR2",
             "portSpeed": config.mbps(r.capacity), "term": cfg.megaport.term, "costCentre": "",
             "config": {"mcrAsn": r.asn}, "resourceTags": vxc.tags(cfg)}]
    res = api.buy(m, body)
    if res is None:
        return {"productUid": f"<{r.name}>", "locationId": body[0]["locationId"]}
    return api.wait(m, res[0]["technicalServiceUid"], f"MCR {r.name}", api.READY, cfg.megaport.syncTimeout)


def down(c: core.Client, cfg: Config, clouds=vxc.CLOUDS) -> None:
    """Cancel these clouds' VXCs (Azure releases the circuit once they are gone), then each MCR with
    nothing else on it."""
    if not cfg.cloudRouters:
        return
    if not api.has_key(cfg):
        print(f"  {core.WARN} no Megaport key: MCRs and VXCs left as they are (see leftovers)")
        return
    m, names = api.client(c, cfg), vxc.names(cfg, clouds)
    for r in cfg.cloudRouters:
        x = api.mcr(m, r.name)
        if not x:
            core.section(f"Megaport {r.name}")
            print(f"  {core.OK} absent (no MCR, no VXC: nothing billed at Megaport)")
            continue
        mine = [v for v in api.vxcs(x) if v.get("productName") in names]
        core.section(f"Megaport {r.name}: {len(mine)} lab VXC(s)")
        for v in mine:
            api.cancel(m, v["productUid"], f"VXC {v['productName']}")
        others = [v.get("productName") for v in api.vxcs(x) if v.get("productName") not in names]
        if c.dry_run:
            print(f"  {core.DO} [dry-run] then: wait VXCs DECOMMISSIONED, cancel MCR {r.name}"
                  + (f" (no: others on it {others})" if others else ""))
            continue
        for v in mine:
            api.wait(m, v["productUid"], f"VXC {v['productName']}", api.GONE, 900)
        if others:
            print(f"  {core.WARN} keeping {r.name}: other VXCs on it {others}")
            continue
        api.cancel(m, x["productUid"], f"MCR {r.name}")
        api.wait(m, x["productUid"], f"MCR {r.name}", api.GONE, 900)


def show(c: core.Client, cfg: Config) -> None:
    routers = config.routers(cfg)
    if not routers:
        return
    if not api.has_key(cfg):
        print("[link] no Megaport key in lab.local.yaml: Megaport state not shown")
        return
    m = api.client(c, cfg)
    for r in routers:
        x = api.mcr(m, r.name)
        if not x:
            print(f"[link] MCR {r.name}: not deployed")
            continue
        loc = (x.get("locationDetail") or {}).get("name") or x.get("locationId")
        print(f"[link] MCR {r.name} {x['productUid'][:8]} ASN {api.asn(x)} {x.get('portSpeed')} Mbps {loc} "
              f"{x.get('provisioningStatus')}")
        for v in api.vxcs(x):
            a, b = v.get("aEnd") or {}, v.get("bEnd") or {}
            print(f"  {v.get('productName')}: {v.get('rateLimit')} Mbps -> {b.get('productName')}, "
                  f"MCR vlan {a.get('vlan')}, {v.get('provisioningStatus')}")


def _diag(m: api.Client, uid: str, suffix: str, **query) -> list[dict]:
    """Looking Glass: the GET returns an operation id; its result comes from .../routes/operation
    (a message "available soon" until then, ~5 s)."""
    qs = "&".join(f"{k}={v}" for k, v in {**query, "async": "true"}.items())
    op = api.get(m, f"/v2/product/mcr2/{uid}/diagnostics/routes{suffix}?{qs}")
    for _ in range(40):
        r = api.get(m, f"/v2/product/mcr2/{uid}/diagnostics/routes/operation?operationId={op}", ok404=True)
        if isinstance(r, list):
            return r
        time.sleep(3)
    raise MpError(f"MCR Looking Glass {suffix}: no result after 2 min, re-run python lab.py live")


def looking_glass(c: core.Client, cfg: Config) -> None:
    """What the MCR sees (the portal's MCR Looking Glass): its BGP table, and per neighbor what it
    receives and advertises. Neighbors: the Microsoft side of each Azure link /30, plus every
    source in the table (the Google Cloud Router once its session is up)."""
    if not config.routers(cfg) or not api.has_key(cfg):
        return
    m = api.client(c, cfg)
    for r in config.routers(cfg):
        x = api.mcr(m, r.name)
        if not x:
            continue
        uid = x["productUid"]
        print(f"\n── MCR {r.name} AS {api.asn(x)} (Megaport Looking Glass) {'─' * 20}")
        table = _diag(m, uid, "/bgp")
        print(f"  {core.OK} BGP table: {len(table)} prefix(es)")
        for t in table:
            via = (t.get("nextHop") or {}).get("vxc", {}).get("name") or "-"
            print(f"    {t.get('prefix'):<20} from {t.get('source'):<15} path {t.get('asPath') or '(local)':<10} "
                  f"vxc {via}{'  best' if t.get('best') else ''}")
        peers = [str(list(ipaddress.ip_network(getattr(ci, f"{side}Subnet")).hosts())[1])
                 for ci in config.circuits(cfg) if ci.cloudRouter == r.name for side in ci.links]
        peers += [t["source"] for t in table if t.get("source") not in (None, "0.0.0.0")]
        for peer in dict.fromkeys(peers):
            for direction in ("received", "advertised"):
                rows = _diag(m, uid, "/bgp/neighbor", direction=direction, peer_ip_address=peer)
                print(f"  {core.OK} {direction:<10} {'from' if direction == 'received' else 'to  '} {peer:<15} "
                      + (", ".join(t.get("prefix", "?") for t in rows) or "nothing"))


def leftovers(c: core.Client, cfg: Config) -> list[str]:
    if not cfg.cloudRouters:
        return []
    if not api.has_key(cfg):
        print(f"  {core.WARN} no Megaport key: MCRs / VXCs not checked")
        return []
    m, names, found = api.client(c, cfg), vxc.names(cfg), []
    for x in api.mcrs(m):
        if x.get("productName") in {r.name for r in cfg.cloudRouters}:
            found.append(f"Megaport MCR {x['productName']} {x['productUid'][:8]} (billed hourly)")
        found += [f"Megaport VXC {v['productName']} on {x.get('productName')} (billed hourly)"
                  for v in api.vxcs(x) if v.get("productName") in names]
    return found
