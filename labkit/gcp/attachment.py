"""Google Partner Interconnect VLAN attachments: order (disabled), activate, BGP peer ASN, deactivate, delete.

The life of an attachment in this lab:
  `up circuit --cloud google`  order(): type PARTNER, adminEnabled false (no traffic, no charge), state
                               PENDING_PARTNER. Google returns a pairing key (<uuid>/<region>/<domain>):
                               the Google side of the order, like a circuit's service key. Single use.
  `up link --cloud google`     Megaport buys the VXC on the pairing key (megaport/vxc.py): Megaport sets
                               the attachment's bandwidth and VLAN, the MCR's interface and BGP. State
                               PENDING_CUSTOMER (wait_state()).
  `up gcplink`                 activate(): PATCH adminEnabled true -> ACTIVE (Google bills from here).
                               Megaport is a Layer 2 partner: Google auto-creates the BGP peer on the
                               Cloud Router without a peer ASN; PATCH the router so that peer has the
                               MCR's ASN, then wait for BGP UP and print the routes the router learned.
  `down gcplink`               deactivate(): adminEnabled false, Google stops carrying traffic and billing.
  `down circuit --cloud google` delete()."""

from __future__ import annotations

import time

from labkit import config, core
from labkit.config import Config, GcpAttachment
from labkit.gcp import network, rest
from labkit.gcp.rest import GcpError, regional


def path(cfg: Config, a: GcpAttachment) -> str:
    return regional(cfg, "interconnectAttachments", config.gcp_attachment_name(cfg, a))


def get(c: core.Client, cfg: Config, a: GcpAttachment) -> dict | None:
    return rest.get(c, path(cfg, a))


def short_key(att: dict) -> str:
    key = att.get("pairingKey") or ""
    return f"{key.split('/')[0][:8]}.../{'/'.join(key.split('/')[1:])}" if key else "-"


def report(att: dict) -> str:
    state = att.get("state") + ("" if att.get("adminEnabled") else ", disabled")
    hint = ("; its VXC is gone and the key is used: python lab.py down circuit --cloud google --yes, then up circuit --cloud google"
            if att.get("state") == "DEFUNCT" else "")
    return f"{att['name']}: {state}, pairing key {short_key(att)}{hint}"


def order(c: core.Client, cfg: Config) -> None:
    """One disabled Partner attachment per enabled gcp attachment, on its Cloud Router (network.up first)."""
    for a in config.gcp_attachments(cfg):
        name = config.gcp_attachment_name(cfg, a)
        core.section(f"Partner attachment {name} (domain {a.domain}, disabled) on {config.gcp_router_name(cfg, a)}")
        att = rest.ensure(c, regional(cfg, "interconnectAttachments"), name, {
            "type": "PARTNER", "router": network.router_link(cfg, a), "adminEnabled": False, "mtu": cfg.gcp.mtu,
            "edgeAvailabilityDomain": f"AVAILABILITY_DOMAIN_{a.domain}",
            "description": f"lab {cfg.namePrefix}: Megaport VXC {config.gcp_vxc_name(cfg, a)} from {a.cloudRouter}"})
        if att:
            print(f"  {core.OK} {name}: {att.get('state')}, pairing key {short_key(att)}")


def wait_state(c: core.Client, cfg: Config, a: GcpAttachment, want: tuple[str, ...]) -> dict:
    deadline, last = time.time() + cfg.megaport.syncTimeout, ""
    while True:
        att = get(c, cfg, a) or {}
        s = att.get("state") or "MISSING"
        if s in want:
            return att
        if time.time() > deadline:
            raise GcpError(f"{config.gcp_attachment_name(cfg, a)} still {s} after {cfg.megaport.syncTimeout}s: "
                           "check the VXC in portal.megaport.com, then re-run python lab.py up link --cloud google --yes")
        if s != last:
            print(f"  {core.WAIT} {config.gcp_attachment_name(cfg, a)}: {s}")
            last = s
        time.sleep(15)


def linked(c: core.Client, cfg: Config, a: GcpAttachment) -> None:
    """After the VXC is up: wait for PENDING_CUSTOMER (or ACTIVE) and print what Megaport set."""
    att = wait_state(c, cfg, a, ("PENDING_CUSTOMER", "ACTIVE"))
    meta = att.get("partnerMetadata") or {}
    print(f"  {core.OK} {att['name']} {att.get('state')}: partner {meta.get('partnerName')} / "
          f"{meta.get('interconnectName')}, {att.get('bandwidth')}, vlan {att.get('vlanTag8021q')}"
          + ("; next: python lab.py up gcplink --yes" if att.get("state") != "ACTIVE" else ""))


def activate(c: core.Client, cfg: Config) -> None:
    """Layer gcplink."""
    atts = config.gcp_attachments(cfg)
    if not atts:
        print(f"  {core.OK} no enabled gcp attachment in lab.yaml, nothing to do")
        return
    core.each(lambda a: _activate(c, cfg, a), atts)


def _activate(c: core.Client, cfg: Config, a: GcpAttachment) -> None:
    name, asn = config.gcp_attachment_name(cfg, a), config.cloud_router(cfg, a.cloudRouter).asn
    core.section(f"{name}: activate, BGP peer ASN {asn} ({a.cloudRouter})")
    att = get(c, cfg, a)
    if not att:
        print(f"  -  {name}: not ordered, skipped (python lab.py up circuit --cloud google)")
        return
    if att.get("state") not in ("PENDING_CUSTOMER", "ACTIVE"):
        raise GcpError(f"{name} is {att.get('state')}: no Megaport VXC on it yet: python lab.py up link --cloud google --yes")
    if not att.get("adminEnabled"):
        rest.wait(c, rest.call(c, "PATCH", path(cfg, a), {"adminEnabled": True}))
        if c.dry_run:
            print(f"  {core.DO} [dry-run] then: ACTIVE, BGP peer ASN {asn}, wait BGP UP")
            return
        att = wait_state(c, cfg, a, ("ACTIVE",))
    print(f"  {core.OK} {name} ACTIVE: Google {att.get('cloudRouterIpAddress')}, "
          f"MCR {att.get('customerRouterIpAddress')}")
    _peer_asn(c, cfg, a, asn)
    if not c.dry_run:
        _wait_bgp(c, cfg, a)


def _auto_peer(c: core.Client, cfg: Config, a: GcpAttachment) -> tuple[dict, dict | None]:
    """The router, and the BGP peer Google created on the attachment's interface (None until then)."""
    r = rest.get(c, network.router_path(cfg, a)) or {}
    ifaces = {i["name"] for i in r.get("interfaces") or []
              if str(i.get("linkedInterconnectAttachment", "")).endswith("/" + config.gcp_attachment_name(cfg, a))}
    return r, next((p for p in r.get("bgpPeers") or [] if p.get("interfaceName") in ifaces), None)


def _peer_asn(c: core.Client, cfg: Config, a: GcpAttachment, asn: int) -> None:
    deadline = time.time() + 300
    while True:
        r, peer = _auto_peer(c, cfg, a)
        if peer:
            break
        if time.time() > deadline:
            raise GcpError(f"no BGP peer on {r.get('name')} for {config.gcp_attachment_name(cfg, a)} after 5 min")
        print(f"  {core.WAIT} waiting for Google to add the BGP peer on {r.get('name')}")
        time.sleep(15)
    if peer.get("peerAsn") == asn:
        print(f"  {core.OK} BGP peer {peer['name']}: peer ASN {asn}")
        return
    peers = [{**p, "peerAsn": asn} if p["name"] == peer["name"] else p for p in r["bgpPeers"]]
    rest.wait(c, rest.call(c, "PATCH", network.router_path(cfg, a), {"bgpPeers": peers}))
    print(f"  {core.OK} BGP peer {peer['name']}: peer ASN {peer.get('peerAsn') or '-'} -> {asn}")


def _status(c: core.Client, cfg: Config, a: GcpAttachment) -> tuple[dict | None, list[dict]]:
    """getRouterStatus: this attachment's peer status, and the routes the router learned (best paths)."""
    _, peer = _auto_peer(c, cfg, a)
    res = (rest.get(c, network.router_path(cfg, a) + "/getRouterStatus") or {}).get("result") or {}
    st = next((s for s in res.get("bgpPeerStatus") or [] if peer and s.get("name") == peer["name"]), None)
    return st, res.get("bestRoutes") or []


def _wait_bgp(c: core.Client, cfg: Config, a: GcpAttachment) -> None:
    deadline, last = time.time() + 600, ""
    while True:
        st, routes = _status(c, cfg, a)
        s = (st or {}).get("status", "UNKNOWN")
        if s == "UP":
            break
        if time.time() > deadline:
            raise GcpError(f"BGP on {config.gcp_router_name(cfg, a)} still {s} ({(st or {}).get('state')}) "
                           "after 10 min: check the VXC log in portal.megaport.com (BGP), then re-run")
        if s != last:
            print(f"  {core.WAIT} BGP {s} {(st or {}).get('state', '')}")
            last = s
        time.sleep(15)
    print(f"  {core.OK} BGP UP ({st.get('state')}, {st.get('uptime', '')}): {st.get('numLearnedRoutes', 0)} "
          f"route(s) learned: {', '.join(sorted({x.get('destRange') for x in routes})) or '-'}")


def deactivate(c: core.Client, cfg: Config) -> None:
    """Layer gcplink down. The attachment itself goes with `down circuit`, its VXC with `down link`."""
    if not cfg.gcp:
        return
    core.section("Google VLAN attachments: deactivate")
    for a in cfg.gcp.attachments:
        att = get(c, cfg, a)
        if att and att.get("adminEnabled"):
            rest.wait(c, rest.call(c, "PATCH", path(cfg, a), {"adminEnabled": False}))
        else:
            print(f"  {core.OK} {config.gcp_attachment_name(cfg, a)}: {'inactive' if att else 'absent'}")


def delete(c: core.Client, cfg: Config) -> None:
    for a in cfg.gcp.attachments:
        rest.delete(c, path(cfg, a))


def probe(c: core.Client, cfg: Config, atts: list[GcpAttachment]) -> str | None:
    """None when every ordered attachment is ACTIVE with BGP UP, else the first that isn't."""
    for a in atts:
        att = get(c, cfg, a)
        if not att:
            return f"{config.gcp_attachment_name(cfg, a)} not found"
        if att.get("state") != "ACTIVE":
            return f"{att['name']} {att.get('state')}"
        st, _ = _status(c, cfg, a)
        if (st or {}).get("status") != "UP":
            return f"{att['name']} BGP {(st or {}).get('status', 'no peer')}"
    return None


def _path(r: dict) -> str:
    return " ".join(str(n) for s in r.get("asPaths") or [] for n in s.get("asLists") or [])


def live(c: core.Client, cfg: Config) -> dict[str, str]:
    """Each Cloud Router's view (getRouterStatus): BGP peers, routes learned, routes advertised per peer.
    Returns {prefix: AS path} of what the routers learned."""
    found: dict[str, str] = {}
    for a in config.gcp_attachments(cfg):
        name = config.gcp_router_name(cfg, a)
        r = rest.get(c, network.router_path(cfg, a))
        print(f"\n── Google Cloud Router {name} AS {(r or {}).get('bgp', {}).get('asn', '?')} "
              f"({cfg.gcp.region}) {'─' * 20}")
        if not r:
            print(f"  {core.WARN} not deployed: python lab.py up circuit --cloud google")
            continue
        asn = {p.get("peerIpAddress"): p.get("peerAsn") for p in r.get("bgpPeers") or []}
        res = (rest.get(c, network.router_path(cfg, a) + "/getRouterStatus") or {}).get("result") or {}
        peers = res.get("bgpPeerStatus") or []
        print(f"  {core.OK} peers: {len(peers)}" + ("" if peers else ": python lab.py up gcplink"))
        for p in peers:
            print(f"    {p.get('peerIpAddress'):<15} AS {asn.get(p.get('peerIpAddress'), '?')} {p.get('status')} "
                  f"{p.get('state')} {p.get('uptime', '')}, {p.get('numLearnedRoutes', 0)} route(s) learned")
        learned = res.get("bestRoutesForRouter") or []
        print(f"  {core.OK} learned: {len(learned)} route(s)")
        for x in learned:
            print(f"    {x.get('destRange'):<20} via {x.get('nextHopIp'):<15} path {_path(x)} {x.get('routeStatus', '')}")
            found[x["destRange"]] = _path(x)
        for p in peers:
            print(f"  {core.OK} advertised to {p.get('peerIpAddress'):<15} "
                  + (", ".join(x.get("destRange", "?") for x in p.get("advertisedRoutes") or []) or "nothing"))
    return found


def show(c: core.Client, cfg: Config) -> None:
    for a in cfg.gcp.attachments:
        att = get(c, cfg, a)
        if not att:
            print(f"  attachment {config.gcp_attachment_name(cfg, a)}: not ordered")
            continue
        print(f"  attachment {att['name']} {att.get('state')} {att.get('bandwidth') or '-'} vlan "
              f"{att.get('vlanTag8021q') or '-'} adminEnabled {att.get('adminEnabled')}, key {short_key(att)}: "
              f"Google {att.get('cloudRouterIpAddress') or '-'} <-> MCR {att.get('customerRouterIpAddress') or '-'}")


def show_bgp(c: core.Client, cfg: Config) -> None:
    if not cfg.gcp:
        return
    for a in cfg.gcp.attachments:
        if not get(c, cfg, a):
            continue
        st, routes = _status(c, cfg, a)
        if st:
            print(f"[gcplink] {config.gcp_attachment_name(cfg, a)}: BGP {st.get('status')} {st.get('state', '')} "
                  f"peer ASN {st.get('peerAsn', '-')} learned {st.get('numLearnedRoutes', 0)}: "
                  f"{', '.join(sorted({x.get('destRange') for x in routes})) or '-'}")


def leftovers(c: core.Client, cfg: Config) -> list[str]:
    return [f"Google attachment {config.gcp_attachment_name(cfg, a)} (billed once active)"
            for a in cfg.gcp.attachments if get(c, cfg, a)]
