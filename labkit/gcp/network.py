"""Google network for Partner Interconnect: the VPC, its subnet and one Cloud Router per attachment.
All free. `up circuit --cloud google` builds these before ordering the attachments (attachment.py).

  1. VPC network: custom subnets, global routing (Cloud Routers advertise every region's subnets).
  2. Subnet in gcp.region: what Azure learns over the MCR.
  3. One Cloud Router per attachment, ASN 16550 (fixed by Google for Partner Interconnect), which
     advertises the VPC subnets."""

from __future__ import annotations

from labkit import config, core
from labkit.config import Config, GcpAttachment
from labkit.gcp import rest
from labkit.gcp.rest import base, regional


def network_path(cfg: Config) -> str:
    return f"{base(cfg)}/global/networks/{config.gcp_network_name(cfg)}"


def network_link(cfg: Config) -> str:
    return f"{rest.COMPUTE}/{network_path(cfg)}"


def subnet_path(cfg: Config) -> str:
    return regional(cfg, "subnetworks", config.gcp_subnet_name(cfg))


def router_path(cfg: Config, a: GcpAttachment) -> str:
    return regional(cfg, "routers", config.gcp_router_name(cfg, a))


def router_link(cfg: Config, a: GcpAttachment) -> str:
    return f"{rest.COMPUTE}/{router_path(cfg, a)}"


def _all_routers(cfg: Config) -> list[str]:
    return [config.gcp_router_name(cfg, a) for a in cfg.gcp.attachments]


def up(c: core.Client, cfg: Config) -> None:
    g = cfg.gcp
    net = config.gcp_network_name(cfg)
    core.section(f"VPC {net} in project {g.project}")
    cur = rest.ensure(c, f"{base(cfg)}/global/networks", net, {
        "autoCreateSubnetworks": False, "mtu": g.mtu, "routingConfig": {"routingMode": "GLOBAL"},
        "description": f"lab {cfg.namePrefix}: multicloud-connectivity"})
    if cur and cur.get("mtu", 1460) != g.mtu:
        print(f"  {core.WARN} {net} has MTU {cur.get('mtu', 1460)}, lab.yaml says {g.mtu} "
              "(immutable: down circuit, up circuit --cloud google)")
    sub = config.gcp_subnet_name(cfg)
    core.section(f"subnet {sub} {g.subnet} in {g.region}")
    cur = rest.ensure(c, regional(cfg, "subnetworks"), sub, {"network": network_link(cfg), "ipCidrRange": g.subnet,
                                                              "privateIpGoogleAccess": True})
    if cur and cur.get("ipCidrRange") != g.subnet:
        print(f"  {core.WARN} {sub} is {cur.get('ipCidrRange')}, lab.yaml says {g.subnet}")
    for a in config.gcp_attachments(cfg):
        name = config.gcp_router_name(cfg, a)
        core.section(f"Cloud Router {name} (ASN {config.GOOGLE_ASN}) for attachment {a.name}")
        cur = rest.ensure(c, regional(cfg, "routers"), name, {
            "network": network_link(cfg), "bgp": {"asn": config.GOOGLE_ASN, "advertiseMode": "DEFAULT"},
            "description": f"Partner Interconnect {a.name}, MCR {a.cloudRouter}"})
        if cur and (cur.get("bgp") or {}).get("asn") != config.GOOGLE_ASN:
            print(f"  {core.WARN} {name} has ASN {(cur.get('bgp') or {}).get('asn')}: Partner Interconnect "
                  f"needs {config.GOOGLE_ASN} (down circuit, up circuit --cloud google)")


def down(c: core.Client, cfg: Config) -> None:
    """Routers, subnet, then the VPC (Google refuses to delete a router with an attachment, or a network
    that still has any): the attachments go first (attachment.delete)."""
    for name in _all_routers(cfg):
        rest.delete(c, regional(cfg, "routers", name))
    rest.delete(c, subnet_path(cfg))
    rest.delete(c, network_path(cfg))


def show(c: core.Client, cfg: Config) -> bool:
    """False when the VPC is not deployed (nothing else to show)."""
    n = rest.get(c, network_path(cfg))
    if not n:
        print(f"[google] VPC {config.gcp_network_name(cfg)} ({cfg.gcp.project}): not deployed")
        return False
    s = rest.get(c, subnet_path(cfg)) or {}
    print(f"[google] VPC {n['name']} MTU {n.get('mtu', 1460)}, subnet {s.get('name', '-')} {s.get('ipCidrRange', '-')}")
    for name in _all_routers(cfg):
        r = rest.get(c, regional(cfg, "routers", name))
        if r:
            print(f"  router {name} ASN {(r.get('bgp') or {}).get('asn')}, "
                  f"{len(r.get('bgpPeers') or [])} BGP peer(s)")
    return True


def leftovers(c: core.Client, cfg: Config) -> list[str]:
    found = [f"Google router {n} ({cfg.gcp.project}, free)" for n in _all_routers(cfg)
             if rest.get(c, regional(cfg, "routers", n))]
    if rest.get(c, subnet_path(cfg)):
        found.append(f"Google subnet {config.gcp_subnet_name(cfg)} (free)")
    if rest.get(c, network_path(cfg)):
        found.append(f"Google VPC {config.gcp_network_name(cfg)} (free)")
    return found
