"""lab.yaml -> plain structs, lookups by name, and every resource name derived from it."""

from __future__ import annotations

import ipaddress
import os
import re
from dataclasses import dataclass, field
from pathlib import Path

import yaml

SIDES = ("primary", "secondary")
SCENARIOS = ("bgp", "vwan")   # bgp: circuit + provider link + BGP only; vwan: the full integration
MSEE_ASN = 12076   # Microsoft's side of every ExpressRoute BGP session
SERVICE_PROVIDER = "Megaport"   # ExpressRoute serviceProviderName of every circuit
MCR_SPEEDS = (1000, 2500, 5000, 10000, 25000, 50000, 100000)           # Megaport MCR portSpeed (Mbps)
MEGAPORT_TERMS = (1, 12, 24, 36, 48, 60)                               # months; 1 = no minimum term
GOOGLE_ASN = 16550   # every Cloud Router used for Partner Interconnect
GCP_SPEEDS = (50, 100, 200, 300, 400, 500, 1000, 2000, 5000, 10000, 20000, 50000)   # Partner attachment, Mbps
GCP_MTUS = (1440, 1460, 1500, 8896)

# Route-map enums and Azure guardrails (learn.microsoft.com virtual-wan/route-maps-about).
MATCH_CONDITIONS = ("Contains", "Equals", "NotContains", "NotEquals")
ACTION_TYPES = ("Add", "Remove", "Replace", "Drop")
NEXT_STEPS = ("Continue", "Terminate")
RESERVED_ASNS = {8074, 8075, 12076, 65515, 65517, 65518, 65519, 65520}
RESERVED_COMMUNITIES = {"65517:12001", "65517:12002", "65517:12003", "65517:12005", "65517:12006",
                        "65518:65518", "65517:65517", "65517:12076", "65518:12076", "65515:10000", "65515:20000"}


@dataclass
class Spoke:
    addressSpace: str
    subnet: str


@dataclass
class Hub:
    name: str
    location: str
    addressPrefix: str
    spoke: Spoke | None = None
    erGateway: bool = True
    gatewayScaleUnits: int = 1
    enabled: bool = True


@dataclass
class CloudRouter:
    """A Megaport Cloud Router (MCR)."""
    name: str
    asn: int
    capacity: str
    location: str = ""               # Megaport location id or name; default: where the circuit's Azure ports are


@dataclass
class Circuit:
    name: str
    cloudRouter: str
    resourceGroup: str
    peeringLocation: str
    bandwidthMbps: int
    primarySubnet: str
    secondarySubnet: str
    hub: str = ""            # scenario vwan: the hub whose ER gateway it connects to
    location: str = ""       # Azure region of the circuit resource; default: its hub's region
    links: list[str] = field(default_factory=lambda: list(SIDES))
    skuTier: str = "Standard"
    skuFamily: str = "MeteredData"
    routingWeight: int = 10
    enabled: bool = True


@dataclass
class RouteMap:
    name: str
    hub: str
    connection: str          # spoke | er
    rules: list[dict]
    direction: str = "inbound"
    circuit: str = ""        # connection: er


@dataclass
class Vwan:
    resourceGroup: str
    location: str
    type: str = "Standard"


@dataclass
class Vnet:
    """Scenario bgp: the VNet behind the circuits, with its ExpressRoute virtual network gateway."""
    resourceGroup: str
    location: str
    addressSpace: str
    subnet: str
    gatewaySubnet: str
    gatewaySku: str = "ErGw1AZ"


@dataclass
class GcpAttachment:
    """A Partner Interconnect VLAN attachment, paired with one Megaport VXC from an MCR."""
    name: str
    cloudRouter: str                 # the MCR (cloudRouters) its VXC starts from
    bandwidthMbps: int
    domain: int = 1                  # edge availability domain 1 | 2 (Megaport diversity zone red / blue)
    enabled: bool = True


@dataclass
class Gcp:
    """Google Cloud side: one VPC + subnet, one Cloud Router (ASN 16550) per attachment."""
    project: str
    region: str
    subnet: str
    attachments: list[GcpAttachment] = field(default_factory=list)
    mtu: int = 1500                  # VPC and attachments: 1440 | 1460 | 1500 | 8896 (must match each other)


@dataclass
class Vm:
    """Layer vm (scenario bgp): a ping target in Azure and a small VM in Google, to ping across the MCR."""
    azureTarget: str = "aci"         # aci: netshoot container (Container Instances) | vm: Ubuntu VM
    aciSubnet: str = ""              # azureTarget aci: delegated subnet inside vnet.addressSpace
    aciImage: str = "nicolaka/netshoot"
    azureSize: str = "Standard_B2ts_v2"
    googleMachineType: str = "e2-micro"
    googleZone: str = ""             # default: <gcp.region>-a


@dataclass
class Megaport:
    endpoint: str = "https://api.megaport.com"   # or https://api-staging.megaport.com (own keys, no billing)
    term: int = 1                                # months, MCR and VXCs; 1 = no minimum, billed hourly
    vlan: int = 100                              # private peering VLAN (Azure side), both links
    syncTimeout: int = 1800


@dataclass
class Config:
    tenantId: str
    subscriptionId: str
    namePrefix: str
    tags: dict
    vwan: Vwan
    hubs: list[Hub]
    cloudRouters: list[CloudRouter]
    circuits: list[Circuit]
    routeMaps: list[RouteMap]
    scenario: str = "vwan"
    vnet: Vnet | None = None
    gcp: Gcp | None = None
    vm: Vm | None = None
    megaport: Megaport = field(default_factory=Megaport)
    providers: list[str] = field(default_factory=list)
    megaportKey: str = ""
    megaportSecret: str = ""
    azureConfigDir: str = ""
    root: Path = Path(".")
    env: str = ""


def _local(path: Path) -> dict:
    """Tenant, subscription, az profile and provider keys: env vars, else lab.local.yaml next to
    lab.yaml (git-ignored, so none of it reaches the repo)."""
    local = path.with_name("lab.local.yaml")
    raw = (yaml.safe_load(local.read_text(encoding="utf-8")) or {}) if local.exists() else {}
    out = {"tenantId": os.environ.get("AZURE_TENANT_ID") or raw.get("tenantId"),
           "subscriptionId": os.environ.get("AZURE_SUBSCRIPTION_ID") or raw.get("subscriptionId"),
           "azureConfigDir": os.environ.get("AZURE_CONFIG_DIR") or raw.get("azureConfigDir") or "",
           "megaportKey": os.environ.get("MEGAPORT_ACCESS_KEY") or raw.get("megaportKey") or "",
           "megaportSecret": os.environ.get("MEGAPORT_SECRET_KEY") or raw.get("megaportSecret") or ""}
    if not out["tenantId"] or not out["subscriptionId"]:
        raise ValueError(f"tenantId/subscriptionId missing: copy lab.local.example.yaml to {local.name} "
                         "and fill it in, or set AZURE_TENANT_ID and AZURE_SUBSCRIPTION_ID")
    for k in ("megaportKey", "megaportSecret"):
        out[k] = str(out[k]).strip().strip("'\"")   # pasted from a .env, quotes and all
        if "xxxxxxxx" in out[k]:                   # the example's placeholder
            out[k] = ""
    return {k: str(v) for k, v in out.items()}


def _merge(base, over):
    """Overlay wins; dicts merge key by key, anything else (lists included) is replaced."""
    if isinstance(base, dict) and isinstance(over, dict):
        return {**base, **{k: _merge(base.get(k), v) for k, v in over.items()}}
    return over


def _fill(x, prefix: str):
    if isinstance(x, dict):
        return {k: _fill(v, prefix) for k, v in x.items()}
    if isinstance(x, list):
        return [_fill(v, prefix) for v in x]
    return x.replace("{namePrefix}", prefix) if isinstance(x, str) else x


def load(path: str | Path, env: str = "") -> Config:
    """lab.yaml, then lab.<env>.yaml over it (a second instance: own prefix, so own RGs and names)."""
    base = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    if not isinstance(base, dict) or "namePrefix" not in base:
        raise ValueError(f"{Path(path).name} has no namePrefix: not the labkit format (old lab.yaml?). "
                         "Move-Item -Force lab.yaml.new lab.yaml")
    raw = base
    if env:
        over = Path(path).with_name(f"lab.{env}.yaml")
        if not over.exists():
            raise ValueError(f"--env {env}: {over.name} not found; create it with at least a namePrefix "
                             f"other than {base['namePrefix']!r}")
        raw = _merge(base, yaml.safe_load(over.read_text(encoding="utf-8")) or {})
        if raw["namePrefix"] == base["namePrefix"]:
            raise ValueError(f"--env {env}: {over.name} must set its own namePrefix, or it would deploy "
                             "over the main lab")
    raw = _fill(raw, raw["namePrefix"])
    cfg = Config(
        **_local(Path(path).resolve()),
        namePrefix=raw["namePrefix"],
        scenario=raw.get("scenario", "vwan"),
        tags={**raw.get("tags", {}), **({"env": env} if env else {})},
        vwan=Vwan(**raw["vwan"]),
        vnet=Vnet(**raw["vnet"]) if raw.get("vnet") else None,
        gcp=Gcp(**{**raw["gcp"], "attachments": [GcpAttachment(**{**a, "bandwidthMbps": int(a["bandwidthMbps"])})
                                                  for a in raw["gcp"].get("attachments") or []]})
        if raw.get("gcp") else None,
        vm=Vm(**raw["vm"]) if raw.get("vm") is not None else None,
        providers=list(raw.get("providers") or []),
        hubs=[Hub(**{**h, "spoke": Spoke(**h["spoke"]) if h.get("spoke") else None}) for h in raw["hubs"]],
        cloudRouters=[CloudRouter(**{**r, "asn": int(r["asn"])}) for r in raw["cloudRouters"]],
        circuits=[Circuit(**{**c, "bandwidthMbps": int(c["bandwidthMbps"])}) for c in raw["circuits"]],
        routeMaps=[RouteMap(**m) for m in raw.get("routeMaps") or []],
        megaport=Megaport(**(raw.get("megaport") or {})),
        root=Path(path).resolve().parent,
        env=env,
    )
    check(cfg)
    return cfg


def mbps(s: str) -> int:
    m = re.fullmatch(r"\s*(\d+)\s*(Mbps|Gbps)\s*", str(s), re.I)
    if not m:
        raise ValueError(f"lab.yaml: capacity {s!r} must look like 100Mbps or 1Gbps")
    return int(m[1]) * (1000 if m[2].lower() == "gbps" else 1)


def check(cfg: Config) -> None:
    """Fail on dangling references and values Azure or the providers would reject, before any call."""
    if cfg.scenario not in SCENARIOS:
        raise ValueError(f"lab.yaml: scenario must be one of {list(SCENARIOS)}, got {cfg.scenario!r}")
    if cfg.megaport.term not in MEGAPORT_TERMS:
        raise ValueError(f"lab.yaml: megaport.term must be one of {list(MEGAPORT_TERMS)} (months)")
    for r in cfg.cloudRouters:
        if mbps(r.capacity) not in MCR_SPEEDS:
            raise ValueError(f"lab.yaml: cloud router {r.name}: a Megaport MCR capacity is one of "
                             f"{[f'{s}Mbps' for s in MCR_SPEEDS]}")
    for x in (cfg.hubs, cfg.cloudRouters, cfg.circuits, cfg.routeMaps):
        names = [i.name for i in x]
        if dups := {n for n in names if names.count(n) > 1}:
            raise ValueError(f"lab.yaml: duplicate names {sorted(dups)}")
    nets = [(f"hub {h.name}", ipaddress.ip_network(h.addressPrefix)) for h in cfg.hubs]
    nets += [(f"spoke {h.name}", ipaddress.ip_network(h.spoke.addressSpace)) for h in cfg.hubs if h.spoke]
    if v := cfg.vnet:
        space = ipaddress.ip_network(v.addressSpace)
        nets.append(("vnet", space))
        subs = [ipaddress.ip_network(v.subnet), ipaddress.ip_network(v.gatewaySubnet)]
        if not all(s.subnet_of(space) for s in subs) or subs[0].overlaps(subs[1]):
            raise ValueError(f"lab.yaml: vnet: subnet and gatewaySubnet must be distinct and inside {space}")
        if subs[1].prefixlen > 27:
            raise ValueError("lab.yaml: vnet: gatewaySubnet must be /27 or larger (ExpressRoute gateway)")
    elif cfg.scenario == "bgp":
        raise ValueError("lab.yaml: scenario bgp needs a vnet: section (the VNet behind the circuit)")
    if g := cfg.gcp:
        nets.append(("gcp subnet", ipaddress.ip_network(g.subnet)))
        if g.mtu not in GCP_MTUS:
            raise ValueError(f"lab.yaml: gcp.mtu must be one of {list(GCP_MTUS)}")
        names = [a.name for a in g.attachments]
        if dups := {n for n in names if names.count(n) > 1}:
            raise ValueError(f"lab.yaml: gcp: duplicate attachment names {sorted(dups)}")
    if cfg.vm and not (cfg.vnet and cfg.gcp):
        raise ValueError("lab.yaml: vm: needs both a vnet: and a gcp: section (one VM on each side)")
    if cfg.vm and cfg.vm.azureTarget not in ("aci", "vm"):
        raise ValueError(f"lab.yaml: vm.azureTarget must be aci or vm, not {cfg.vm.azureTarget}")
    if cfg.vm and cfg.vnet and (s := aci_subnet(cfg)):
        taken = [ipaddress.ip_network(cfg.vnet.subnet), ipaddress.ip_network(cfg.vnet.gatewaySubnet)]
        if not s.subnet_of(ipaddress.ip_network(cfg.vnet.addressSpace)) or any(s.overlaps(t) for t in taken):
            raise ValueError(f"lab.yaml: vm.aciSubnet {s} must be inside vnet.addressSpace and apart from "
                             "vnet.subnet and vnet.gatewaySubnet")
    elif cfg.vm and cfg.vm.azureTarget == "aci":
        raise ValueError("lab.yaml: vm.azureTarget aci needs vm.aciSubnet (e.g. 10.74.2.0/24)")
    for i, (a, na) in enumerate(nets):
        for b, nb in nets[i + 1:]:
            if na.overlaps(nb):
                raise ValueError(f"lab.yaml: {a} {na} overlaps {b} {nb}")
    for h in cfg.hubs:
        if h.spoke and not ipaddress.ip_network(h.spoke.subnet).subnet_of(ipaddress.ip_network(h.spoke.addressSpace)):
            raise ValueError(f"lab.yaml: hub {h.name}: spoke subnet {h.spoke.subnet} is outside {h.spoke.addressSpace}")
    load_per_router: dict[str, int] = {}
    for c in cfg.circuits:
        r = cloud_router(cfg, c.cloudRouter)
        if c.hub:
            hub(cfg, c.hub)
        elif not c.location:
            raise ValueError(f"lab.yaml: circuit {c.name} needs a location (Azure region), or a hub to take it from")
        if c.enabled and cfg.scenario == "vwan":
            if not c.hub:
                raise ValueError(f"lab.yaml: scenario vwan: circuit {c.name} needs a hub to connect to")
            h = hub(cfg, c.hub)
            if not h.enabled:
                raise ValueError(f"lab.yaml: circuit {c.name} is enabled but its hub {h.name} is not")
            if not h.erGateway:
                raise ValueError(f"lab.yaml: circuit {c.name} lands on hub {h.name}, which has erGateway: false")
        if not c.links or any(s not in SIDES for s in c.links):
            raise ValueError(f"lab.yaml: circuit {c.name}: links must be a non-empty subset of {list(SIDES)}")
        subnets = [ipaddress.ip_network(c.primarySubnet), ipaddress.ip_network(c.secondarySubnet)]
        if any(s.prefixlen != 30 for s in subnets) or subnets[0].overlaps(subnets[1]):
            raise ValueError(f"lab.yaml: circuit {c.name}: primarySubnet / secondarySubnet must be two distinct /30")
        if c.enabled:
            load_per_router[r.name] = load_per_router.get(r.name, 0) + len(c.links) * c.bandwidthMbps
    for a in gcp_attachments(cfg):
        r = cloud_router(cfg, a.cloudRouter)
        if a.domain not in (1, 2):
            raise ValueError(f"lab.yaml: gcp attachment {a.name}: domain must be 1 or 2")
        if a.bandwidthMbps not in GCP_SPEEDS:
            raise ValueError(f"lab.yaml: gcp attachment {a.name}: a Partner Interconnect capacity is one of "
                             f"{list(GCP_SPEEDS)} Mbps")
        load_per_router[r.name] = load_per_router.get(r.name, 0) + a.bandwidthMbps
    used = [r for r in cfg.cloudRouters if r.name in load_per_router]
    asns = [r.asn for r in used]
    if cfg.scenario == "vwan" and len(set(asns)) != len(asns):
        raise ValueError(f"lab.yaml: cloud routers in use need distinct ASNs (transit across the vWAN), got {asns}")
    for r in used:
        if r.asn in RESERVED_ASNS:
            raise ValueError(f"lab.yaml: cloud router {r.name}: ASN {r.asn} is reserved by Azure")
        if mbps(r.capacity) < load_per_router[r.name]:
            raise ValueError(f"lab.yaml: cloud router {r.name}: capacity {r.capacity} < {load_per_router[r.name]}Mbps "
                             "(links x bandwidth of the circuits landing on it)")
    for m in cfg.routeMaps:
        _check_route_map(cfg, m)


def _check_route_map(cfg: Config, m: RouteMap) -> None:
    where = f"lab.yaml: routeMap {m.name}"
    h = hub(cfg, m.hub)
    if m.direction not in ("inbound", "outbound", "both"):
        raise ValueError(f"{where}: direction must be inbound | outbound | both")
    if m.connection == "spoke":
        if not h.spoke:
            raise ValueError(f"{where}: hub {h.name} has no spoke")
    elif m.connection == "er":
        if circuit(cfg, m.circuit).hub != h.name:
            raise ValueError(f"{where}: circuit {m.circuit} does not land on hub {h.name}")
    else:
        raise ValueError(f"{where}: connection must be spoke | er")
    for rule in m.rules:
        what = f"{where} rule {rule.get('name')}"
        match = rule.get("match") or {}
        if match and match.get("condition", "Equals") not in MATCH_CONDITIONS:
            raise ValueError(f"{what}: match condition must be one of {MATCH_CONDITIONS}")
        if rule.get("next", "Terminate") not in NEXT_STEPS:
            raise ValueError(f"{what}: next must be one of {NEXT_STEPS}")
        for act in rule.get("actions") or []:
            t = act.get("type")
            if t not in ACTION_TYPES:
                raise ValueError(f"{what}: action type must be one of {ACTION_TYPES}")
            for asn in act.get("asPath") or []:
                if not str(asn).isdigit() or int(asn) > 65535:
                    raise ValueError(f"{what}: AS-PATH {asn!r}: route-maps take 2-byte ASNs only")
                if t in ("Add", "Replace") and int(asn) in RESERVED_ASNS:
                    raise ValueError(f"{what}: ASN {asn} is reserved by Azure, it cannot be prepended")
            if t == "Remove" and (bad := set(act.get("community") or []) & RESERVED_COMMUNITIES):
                raise ValueError(f"{what}: refusing to Remove Azure-reserved communities {sorted(bad)}")


def hub(cfg: Config, name: str) -> Hub:
    for h in cfg.hubs:
        if h.name == name:
            return h
    raise KeyError(f"lab.yaml: no hub named {name!r}")


def circuit(cfg: Config, name: str) -> Circuit:
    for c in cfg.circuits:
        if c.name == name:
            return c
    raise KeyError(f"lab.yaml: no circuit named {name!r}")


def cloud_router(cfg: Config, name: str) -> CloudRouter:
    for r in cfg.cloudRouters:
        if r.name == name:
            return r
    raise KeyError(f"lab.yaml: no cloud router named {name!r}")


def hubs(cfg: Config) -> list[Hub]:
    """Hubs to deploy: none in scenario bgp (down still walks cfg.hubs, so a switch cleans up)."""
    return [h for h in cfg.hubs if h.enabled] if cfg.scenario == "vwan" else []


def circuits(cfg: Config) -> list[Circuit]:
    return [c for c in cfg.circuits if c.enabled]


def routers(cfg: Config) -> list[CloudRouter]:
    """MCRs that an enabled circuit or gcp attachment lands on."""
    used = {c.cloudRouter for c in circuits(cfg)} | {a.cloudRouter for a in gcp_attachments(cfg)}
    return [r for r in cfg.cloudRouters if r.name in used]


def gcp_attachments(cfg: Config) -> list[GcpAttachment]:
    return [a for a in cfg.gcp.attachments if a.enabled] if cfg.gcp else []


def route_maps(cfg: Config) -> list[RouteMap]:
    if cfg.scenario != "vwan":
        return []
    return [m for m in cfg.routeMaps if hub(cfg, m.hub).enabled
            and (m.connection != "er" or circuit(cfg, m.circuit).enabled)]


# Names: nothing here is globally unique, so prefix + config name is enough and re-runs find them.

def _p(cfg: Config) -> str:
    return cfg.namePrefix.lower()


def vwan_name(cfg: Config) -> str:
    return f"vwan-{_p(cfg)}"


def hub_name(cfg: Config, h: Hub) -> str:
    return f"hub-{_p(cfg)}-{h.name}"


def spoke_name(cfg: Config, h: Hub) -> str:
    return f"vnet-{_p(cfg)}-{h.name}"


def hvconn_name(cfg: Config, h: Hub) -> str:
    return f"hvconn-{_p(cfg)}-{h.name}"


def ergw_name(cfg: Config, h: Hub) -> str:
    return f"ergw-{_p(cfg)}-{h.name}"


def circuit_name(cfg: Config, c: Circuit) -> str:
    return f"erc-{_p(cfg)}-{c.name}"


def erconn_name(cfg: Config, c: Circuit) -> str:
    return f"erconn-{_p(cfg)}-{c.name}"


def vnet_name(cfg: Config) -> str:
    return f"vnet-{_p(cfg)}"


def vgw_name(cfg: Config) -> str:
    return f"vgw-{_p(cfg)}"


def conn_name(cfg: Config, c: Circuit) -> str:
    return f"conn-{_p(cfg)}-{c.name}"


def route_map_name(cfg: Config, m: RouteMap) -> str:
    return f"rm-{_p(cfg)}-{m.name}"


def link_name(cfg: Config, c: Circuit, side: str) -> str:
    """How re-runs find a link at Megaport: the VXC name."""
    return f"{_p(cfg)}-{c.name}-{side}"


# Google: names are per project (lowercase, digits, hyphens), so the prefix is enough here too.

def gcp_network_name(cfg: Config) -> str:
    return f"vpc-{_p(cfg)}"


def gcp_subnet_name(cfg: Config) -> str:
    return f"snet-{_p(cfg)}"


def gcp_router_name(cfg: Config, a: GcpAttachment) -> str:
    return f"cr-{_p(cfg)}-{a.name}"


def gcp_attachment_name(cfg: Config, a: GcpAttachment) -> str:
    return f"vlan-{_p(cfg)}-{a.name}"


def gcp_vxc_name(cfg: Config, a: GcpAttachment) -> str:
    return f"{_p(cfg)}-gcp-{a.name}"


def vm_name(cfg: Config) -> str:
    """Both test VMs (Azure and Google) and the Google network tag their firewall rules target."""
    return f"vm-{_p(cfg)}"


def azure_vm_ip(cfg: Config) -> str:
    """Static: the Google side pings a known address. Azure keeps .1-.3 of every subnet, so .4."""
    return str(list(ipaddress.ip_network(cfg.vnet.subnet).hosts())[3])


def aci_subnet(cfg: Config) -> ipaddress.IPv4Network | None:
    """The delegated subnet for the netshoot container, only when vm.azureTarget is aci."""
    if cfg.vm and cfg.vm.azureTarget == "aci" and cfg.vm.aciSubnet:
        return ipaddress.ip_network(cfg.vm.aciSubnet)
    return None


def google_vm_zone(cfg: Config) -> str:
    return cfg.vm.googleZone or f"{cfg.gcp.region}-a"
