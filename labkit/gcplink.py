"""Layer gcplink: activate each Google Partner attachment `up link` connected, then BGP. Billed by
Google from the activation (the Megaport VXC already bills since `up link`).

Per enabled gcp attachment (one not ordered is skipped: `up circuit --cloud google`):
  1. State must be PENDING_CUSTOMER (the VXC is up) or ACTIVE; PENDING_PARTNER means no VXC yet
     (`up link --cloud google --yes`).
  2. PATCH adminEnabled true: ACTIVE, traffic allowed.
  3. Megaport is a Layer 2 partner: Google auto-creates the BGP peer on the Cloud Router without
     a peer ASN. PATCH the router so that peer has the MCR's ASN, then wait for BGP UP and print
     the routes the Cloud Router learned (the Azure prefixes, through the MCR)."""

from __future__ import annotations

import time

from labkit import arm, config, gcp
from labkit.config import Config, GcpAttachment


def _router_path(cfg: Config, a: GcpAttachment) -> str:
    return gcp.router_path(cfg, a)


def up(c: arm.Client, cfg: Config) -> None:
    atts = config.gcp_attachments(cfg)
    if not atts:
        print(f"  {arm.OK} no enabled gcp attachment in lab.yaml, nothing to do")
        return
    arm.each(lambda a: _one(c, cfg, a), atts)


def _one(c: arm.Client, cfg: Config, a: GcpAttachment) -> None:
    name, asn = config.gcp_attachment_name(cfg, a), config.cloud_router(cfg, a.cloudRouter).asn
    arm.section(f"{name}: activate, BGP peer ASN {asn} ({a.cloudRouter})")
    att = gcp.get(c, gcp.attachment_path(cfg, a))
    if not att:
        print(f"  -  {name}: not ordered, skipped (python lab.py up circuit --cloud google)")
        return
    if att.get("state") not in ("PENDING_CUSTOMER", "ACTIVE"):
        raise gcp.GcpError(f"{name} is {att.get('state')}: no Megaport VXC on it yet: python lab.py up link --cloud google --yes")
    if not att.get("adminEnabled"):
        gcp.wait(c, gcp.call(c, "PATCH", gcp.attachment_path(cfg, a), {"adminEnabled": True}))
        if c.dry_run:
            print(f"  {arm.DO} [dry-run] then: ACTIVE, BGP peer ASN {asn}, wait BGP UP")
            return
        att = gcp.wait_attachment(c, cfg, a, ("ACTIVE",))
    print(f"  {arm.OK} {name} ACTIVE: Google {att.get('cloudRouterIpAddress')}, "
          f"MCR {att.get('customerRouterIpAddress')}")
    _peer_asn(c, cfg, a, asn)
    if not c.dry_run:
        _wait_bgp(c, cfg, a)

def _auto_peer(c: arm.Client, cfg: Config, a: GcpAttachment) -> tuple[dict, dict | None]:
    """The router, and the BGP peer Google created on the attachment's interface (None until then)."""
    r = gcp.get(c, _router_path(cfg, a)) or {}
    ifaces = {i["name"] for i in r.get("interfaces") or []
              if str(i.get("linkedInterconnectAttachment", "")).endswith("/" + config.gcp_attachment_name(cfg, a))}
    return r, next((p for p in r.get("bgpPeers") or [] if p.get("interfaceName") in ifaces), None)


def _peer_asn(c: arm.Client, cfg: Config, a: GcpAttachment, asn: int) -> None:
    deadline = time.time() + 300
    while True:
        r, peer = _auto_peer(c, cfg, a)
        if peer:
            break
        if time.time() > deadline:
            raise gcp.GcpError(f"no BGP peer on {r.get('name')} for {config.gcp_attachment_name(cfg, a)} after 5 min")
        print(f"  {arm.WAIT} waiting for Google to add the BGP peer on {r.get('name')}")
        time.sleep(15)
    if peer.get("peerAsn") == asn:
        print(f"  {arm.OK} BGP peer {peer['name']}: peer ASN {asn}")
        return
    peers = [{**p, "peerAsn": asn} if p["name"] == peer["name"] else p for p in r["bgpPeers"]]
    gcp.wait(c, gcp.call(c, "PATCH", _router_path(cfg, a), {"bgpPeers": peers}))
    print(f"  {arm.OK} BGP peer {peer['name']}: peer ASN {peer.get('peerAsn') or '-'} -> {asn}")


def _status(c: arm.Client, cfg: Config, a: GcpAttachment) -> tuple[dict | None, list[dict]]:
    """getRouterStatus: this attachment's peer status, and the routes the router learned (best paths)."""
    _, peer = _auto_peer(c, cfg, a)
    res = (gcp.get(c, _router_path(cfg, a) + "/getRouterStatus") or {}).get("result") or {}
    st = next((s for s in res.get("bgpPeerStatus") or [] if peer and s.get("name") == peer["name"]), None)
    return st, res.get("bestRoutes") or []


def _wait_bgp(c: arm.Client, cfg: Config, a: GcpAttachment) -> None:
    deadline, last = time.time() + 600, ""
    while True:
        st, routes = _status(c, cfg, a)
        s = (st or {}).get("status", "UNKNOWN")
        if s == "UP":
            break
        if time.time() > deadline:
            raise gcp.GcpError(f"BGP on {config.gcp_router_name(cfg, a)} still {s} ({(st or {}).get('state')}) "
                               "after 10 min: check the VXC log in portal.megaport.com (BGP), then re-run")
        if s != last:
            print(f"  {arm.WAIT} BGP {s} {(st or {}).get('state', '')}")
            last = s
        time.sleep(15)
    print(f"  {arm.OK} BGP UP ({st.get('state')}, {st.get('uptime', '')}): {st.get('numLearnedRoutes', 0)} "
          f"route(s) learned: {', '.join(sorted({x.get('destRange') for x in routes})) or '-'}")


def down(c: arm.Client, cfg: Config) -> None:
    """Deactivate (adminEnabled false): Google stops carrying traffic and billing. The attachment itself
    goes with `down circuit`, its VXC with `down link`."""
    if not cfg.gcp:
        return
    arm.section("Google VLAN attachments: deactivate")
    for a in cfg.gcp.attachments:
        att = gcp.get(c, gcp.attachment_path(cfg, a))
        if att and att.get("adminEnabled"):
            gcp.wait(c, gcp.call(c, "PATCH", gcp.attachment_path(cfg, a), {"adminEnabled": False}))
        else:
            print(f"  {arm.OK} {config.gcp_attachment_name(cfg, a)}: {'inactive' if att else 'absent'}")


def probe(c: arm.Client, cfg: Config, atts: list[GcpAttachment]) -> str | None:
    """None when every ordered attachment is ACTIVE with BGP UP, else the first that isn't."""
    for a in atts:
        att = gcp.get(c, gcp.attachment_path(cfg, a))
        if not att:
            return f"{config.gcp_attachment_name(cfg, a)} not found"
        if att.get("state") != "ACTIVE":
            return f"{att['name']} {att.get('state')}"
        st, _ = _status(c, cfg, a)
        if (st or {}).get("status") != "UP":
            return f"{att['name']} BGP {(st or {}).get('status', 'no peer')}"
    return None


def show(c: arm.Client, cfg: Config) -> None:
    if not cfg.gcp:
        return
    for a in cfg.gcp.attachments:
        if not gcp.get(c, gcp.attachment_path(cfg, a)):
            continue
        st, routes = _status(c, cfg, a)
        if st:
            print(f"[gcplink] {config.gcp_attachment_name(cfg, a)}: BGP {st.get('status')} {st.get('state', '')} "
                  f"peer ASN {st.get('peerAsn', '-')} learned {st.get('numLearnedRoutes', 0)}: "
                  f"{', '.join(sorted({x.get('destRange') for x in routes})) or '-'}")
