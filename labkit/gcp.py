"""Google Cloud REST (Compute Engine API) and the Google half of layer circuit (`up circuit --cloud
google`): VPC, subnet, Cloud Routers and the Partner VLAN attachments. Nothing billed here.

Same rules as arm.py: every call printed as `GCP METHOD path -> status`, changes journaled (plane
"gcp"), --dry-run prints the bodies, POST never retried. The token comes from Application Default
Credentials (gcloud auth application-default login).

The Google circuit, in order:
  1. VPC network (custom subnets, global routing: Cloud Routers advertise every region's subnets).
  2. Subnet in gcp.region: what Azure learns over the MCR.
  3. One Cloud Router per attachment, ASN 16550 (fixed by Google for Partner Interconnect), which
     advertises the VPC subnets.
  4. One VLAN attachment type PARTNER per attachment, created disabled (adminEnabled false: no
     traffic, no charge), state PENDING_PARTNER. Google returns a pairing key
     (<uuid>/<region>/<domain>): the Google side of the order, like a circuit's service key.
     `up link` buys the VXC on it, `up gcplink` activates it."""

from __future__ import annotations

import time

import requests

from labkit import arm, config
from labkit.config import Config

COMPUTE = "https://compute.googleapis.com/compute/v1"
SCOPE = "https://www.googleapis.com/auth/cloud-platform"
_cred = {}


class GcpError(arm.ArmError):
    pass


def _token() -> str:
    import google.auth
    import google.auth.exceptions
    import google.auth.transport.requests

    try:
        if "c" not in _cred:
            _cred["c"], _ = google.auth.default(scopes=[SCOPE])
        if not _cred["c"].valid:
            _cred["c"].refresh(google.auth.transport.requests.Request())
    except google.auth.exceptions.GoogleAuthError as e:
        raise GcpError(f"no Google token ({type(e).__name__}): gcloud auth application-default login") from e
    return _cred["c"].token


def base(cfg: Config) -> str:
    return f"projects/{cfg.gcp.project}"


def regional(cfg: Config, kind: str, name: str = "") -> str:
    return f"{base(cfg)}/regions/{cfg.gcp.region}/{kind}" + (f"/{name}" if name else "")


def call(c: arm.Client, method: str, path: str, body: dict | None = None, ok404: bool = False,
         quiet: bool = False) -> dict | None:
    """path is relative to compute/v1 (or a full selfLink). Writes return the Operation (None in
    dry-run); 404 returns None with ok404; raises GcpError on >= 400."""
    url = path if path.startswith("https://") else f"{COMPUTE}/{path}"
    short = url.removeprefix(COMPUTE + "/")
    if c.dry_run and method != "GET":
        print(f"  {arm.DO} [dry-run] GCP {method} {short}")
        if body is not None:
            import json
            print("    " + json.dumps(body, indent=2).replace("\n", "\n    "))
        return None
    for attempt in range(arm.RETRIES):
        last = attempt == arm.RETRIES - 1 or method == "POST"
        try:
            r = requests.request(method, url, json=body, timeout=(10, 120),
                                 headers={"Authorization": f"Bearer {_token()}"})
        except (requests.ConnectionError, requests.Timeout) as e:
            if last:
                raise GcpError(f"GCP {method} {short}: {type(e).__name__}; re-run, every step is idempotent") from e
            time.sleep(2 ** attempt)
            continue
        if r.status_code in arm.RETRY_STATUS and not last:
            print(f"  {arm.WARN} GCP {method} {r.status_code}, retrying")
            time.sleep(min(2 ** (attempt + 2), 60))
            continue
        break
    arm.record(c, "gcp", method, short, r.status_code)
    if not quiet:
        print(f"  {arm.FAIL if r.status_code >= 400 else arm.DO} GCP {method} {short} -> {r.status_code}")
    if r.status_code == 404 and ok404:
        return None
    if r.status_code >= 400:
        hint = ""
        if "SERVICE_DISABLED" in r.text or "has not been used in project" in r.text:
            hint = f"\n  -> enable compute.googleapis.com in {cfg_project(url)} (gcloud services enable compute.googleapis.com)"
        raise GcpError(f"GCP {method} {short} -> {r.status_code}\n{r.text[:1500]}{hint}")
    return r.json() if r.text.strip() else {}


def cfg_project(url: str) -> str:
    parts = url.split("/projects/")
    return parts[1].split("/")[0] if len(parts) > 1 else "the project"


def get(c: arm.Client, path: str) -> dict | None:
    return call(c, "GET", path, ok404=True, quiet=True)


def wait(c: arm.Client, op: dict | None, timeout: int = 600) -> None:
    """Compute Operation: poll its selfLink until DONE, raise on error."""
    if not op:
        return
    start = time.time()
    while op.get("status") != "DONE":
        if time.time() - start > timeout:
            raise GcpError(f"{op['name']} not done after {timeout}s")
        time.sleep(2)
        op = call(c, "GET", op["selfLink"], quiet=True)
    target = op.get("targetLink", "").rsplit("/", 1)[-1]
    if "error" in op:
        errs = "; ".join(f"{e.get('code')} {e.get('message')}" for e in op["error"].get("errors", []))
        raise GcpError(f"{op.get('operationType')} {target} failed: {errs}")
    print(f"  {arm.OK} {op.get('operationType')} {target} done in {time.time() - start:.0f}s")


def ensure(c: arm.Client, collection: str, name: str, body: dict) -> dict | None:
    """GET, else POST {collection} and wait. Google resources are mostly immutable: an existing one is
    reused as is (differences are reported by the caller, not patched)."""
    cur = get(c, f"{collection}/{name}")
    if cur:
        print(f"  {arm.OK} exists {name}")
        return cur
    wait(c, call(c, "POST", collection, {"name": name, **body}))
    return get(c, f"{collection}/{name}") if not c.dry_run else None


def delete(c: arm.Client, path: str) -> None:
    if not get(c, path):
        print(f"  {arm.OK} absent {path.rsplit('/', 1)[-1]}")
        return
    wait(c, call(c, "DELETE", path))


def network_link(cfg: Config) -> str:
    return f"{COMPUTE}/{base(cfg)}/global/networks/{config.gcp_network_name(cfg)}"


def router_link(cfg: Config, a: config.GcpAttachment) -> str:
    return f"{COMPUTE}/{regional(cfg, 'routers', config.gcp_router_name(cfg, a))}"


def attachment_path(cfg: Config, a: config.GcpAttachment) -> str:
    return regional(cfg, "interconnectAttachments", config.gcp_attachment_name(cfg, a))


def router_path(cfg: Config, a: config.GcpAttachment) -> str:
    return regional(cfg, "routers", config.gcp_router_name(cfg, a))


def up(c: arm.Client, cfg: Config) -> None:
    """Order the Google circuit(s): network, routers, then one disabled Partner attachment each."""
    g, atts = cfg.gcp, config.gcp_attachments(cfg)
    if not g or not atts:
        raise GcpError("--cloud google: no gcp: section with an enabled attachment in lab.yaml")
    net = config.gcp_network_name(cfg)
    arm.section(f"VPC {net} in project {g.project}")
    cur = ensure(c, f"{base(cfg)}/global/networks", net, {
        "autoCreateSubnetworks": False, "mtu": g.mtu, "routingConfig": {"routingMode": "GLOBAL"},
        "description": f"lab {cfg.namePrefix}: multicloud-connectivity"})
    if cur and cur.get("mtu", 1460) != g.mtu:
        print(f"  {arm.WARN} {net} has MTU {cur.get('mtu', 1460)}, lab.yaml says {g.mtu} "
              "(immutable: down circuit, up circuit --cloud google)")
    sub = config.gcp_subnet_name(cfg)
    arm.section(f"subnet {sub} {g.subnet} in {g.region}")
    cur = ensure(c, regional(cfg, "subnetworks"), sub, {"network": network_link(cfg), "ipCidrRange": g.subnet,
                                                         "privateIpGoogleAccess": True})
    if cur and cur.get("ipCidrRange") != g.subnet:
        print(f"  {arm.WARN} {sub} is {cur.get('ipCidrRange')}, lab.yaml says {g.subnet}")
    for a in atts:
        name = config.gcp_router_name(cfg, a)
        arm.section(f"Cloud Router {name} (ASN {config.GOOGLE_ASN}) for attachment {a.name}")
        cur = ensure(c, regional(cfg, "routers"), name, {
            "network": network_link(cfg), "bgp": {"asn": config.GOOGLE_ASN, "advertiseMode": "DEFAULT"},
            "description": f"Partner Interconnect {a.name}, MCR {a.cloudRouter}"})
        if cur and (cur.get("bgp") or {}).get("asn") != config.GOOGLE_ASN:
            print(f"  {arm.WARN} {name} has ASN {(cur.get('bgp') or {}).get('asn')}: Partner Interconnect "
                  f"needs {config.GOOGLE_ASN} (down circuit, up circuit --cloud google)")
    for a in atts:
        name = config.gcp_attachment_name(cfg, a)
        arm.section(f"Partner attachment {name} (domain {a.domain}, disabled) on {config.gcp_router_name(cfg, a)}")
        att = ensure(c, regional(cfg, "interconnectAttachments"), name, {
            "type": "PARTNER", "router": router_link(cfg, a), "adminEnabled": False, "mtu": g.mtu,
            "edgeAvailabilityDomain": f"AVAILABILITY_DOMAIN_{a.domain}",
            "description": f"lab {cfg.namePrefix}: Megaport VXC {config.gcp_vxc_name(cfg, a)} from {a.cloudRouter}"})
        if att:
            print(f"  {arm.OK} {name}: {att.get('state')}, pairing key {short_key(att)}")


def short_key(att: dict) -> str:
    key = att.get("pairingKey") or ""
    return f"{key.split('/')[0][:8]}.../{'/'.join(key.split('/')[1:])}" if key else "-"


def wait_attachment(c: arm.Client, cfg: Config, a: config.GcpAttachment, want: tuple[str, ...]) -> dict:
    deadline, last = time.time() + cfg.megaport.syncTimeout, ""
    while True:
        att = get(c, attachment_path(cfg, a)) or {}
        s = att.get("state") or "MISSING"
        if s in want:
            return att
        if time.time() > deadline:
            raise GcpError(f"{config.gcp_attachment_name(cfg, a)} still {s} after {cfg.megaport.syncTimeout}s: "
                           "check the VXC in portal.megaport.com, then re-run python lab.py up link --cloud google --yes")
        if s != last:
            print(f"  {arm.WAIT} {config.gcp_attachment_name(cfg, a)}: {s}")
            last = s
        time.sleep(15)


def _all_routers(cfg: Config) -> list[str]:
    return [config.gcp_router_name(cfg, a) for a in cfg.gcp.attachments]


def down(c: arm.Client, cfg: Config) -> None:
    """Attachments, routers, subnet, then the VPC (Google refuses to delete a router with an attachment
    or a network that still has any)."""
    if not cfg.gcp:
        return
    arm.section(f"Google project {cfg.gcp.project}: attachments, Cloud Routers, subnet, VPC")
    for a in cfg.gcp.attachments:
        delete(c, attachment_path(cfg, a))
    for name in _all_routers(cfg):
        delete(c, regional(cfg, "routers", name))
    delete(c, regional(cfg, "subnetworks", config.gcp_subnet_name(cfg)))
    delete(c, f"{base(cfg)}/global/networks/{config.gcp_network_name(cfg)}")


def show(c: arm.Client, cfg: Config) -> None:
    if not cfg.gcp:
        return
    n = get(c, f"{base(cfg)}/global/networks/{config.gcp_network_name(cfg)}")
    if not n:
        print(f"[google] VPC {config.gcp_network_name(cfg)} ({cfg.gcp.project}): not deployed")
        return
    s = get(c, regional(cfg, "subnetworks", config.gcp_subnet_name(cfg))) or {}
    print(f"[google] VPC {n['name']} MTU {n.get('mtu', 1460)}, subnet {s.get('name', '-')} {s.get('ipCidrRange', '-')}")
    for name in _all_routers(cfg):
        r = get(c, regional(cfg, "routers", name))
        if r:
            print(f"  router {name} ASN {(r.get('bgp') or {}).get('asn')}, "
                  f"{len(r.get('bgpPeers') or [])} BGP peer(s)")
    for a in cfg.gcp.attachments:
        att = get(c, attachment_path(cfg, a))
        if not att:
            print(f"  attachment {config.gcp_attachment_name(cfg, a)}: not ordered")
            continue
        print(f"  attachment {att['name']} {att.get('state')} {att.get('bandwidth') or '-'} vlan "
              f"{att.get('vlanTag8021q') or '-'} adminEnabled {att.get('adminEnabled')}, key {short_key(att)}: "
              f"Google {att.get('cloudRouterIpAddress') or '-'} <-> MCR {att.get('customerRouterIpAddress') or '-'}")


def leftovers(c: arm.Client, cfg: Config) -> list[str]:
    if not cfg.gcp:
        return []
    found = [f"Google attachment {config.gcp_attachment_name(cfg, a)} (billed once active)"
             for a in cfg.gcp.attachments if get(c, attachment_path(cfg, a))]
    found += [f"Google router {n} ({cfg.gcp.project}, free)" for n in _all_routers(cfg)
              if get(c, regional(cfg, "routers", n))]
    if get(c, regional(cfg, "subnetworks", config.gcp_subnet_name(cfg))):
        found.append(f"Google subnet {config.gcp_subnet_name(cfg)} (free)")
    if get(c, f"{base(cfg)}/global/networks/{config.gcp_network_name(cfg)}"):
        found.append(f"Google VPC {config.gcp_network_name(cfg)} (free)")
    return found
