"""Megaport VXCs: one per Azure circuit link (to the Microsoft port behind the service key) and one per
Google attachment (to a Google port behind the pairing key). Megaport bills each by the hour from the
buy; mcr.down() cancels them.

Azure: the VXC's partner config carries the private peering (VLAN, the MCR's ASN as peerASN, the two
/30s): Megaport builds AzurePrivatePeering on the circuit and the MCR's BGP to the MSEE (12076) itself.
Google: partnerConfig {connectType GOOGLE, pairingKey}: Megaport sets the attachment's bandwidth and
VLAN, the MCR's interface and BGP (to 16550, 169.254.x.x/29)."""

from __future__ import annotations

import time

from labkit import config, core
from labkit.config import Circuit, Config, GcpAttachment
from labkit.megaport import api
from labkit.megaport.api import MpError

CLOUDS = ("azure", "google")


def tags(cfg: Config) -> list[dict]:
    return [{"key": k, "value": str(v)} for k, v in cfg.tags.items()]


def names(cfg: Config, clouds=CLOUDS) -> set[str]:
    """Every VXC name of lab.yaml for these clouds, enabled or not (down / leftovers walk them all)."""
    out = {config.link_name(cfg, ci, s) for ci in cfg.circuits for s in config.SIDES} if "azure" in clouds else set()
    if "google" in clouds:
        out |= {config.gcp_vxc_name(cfg, a) for a in (cfg.gcp.attachments if cfg.gcp else [])}
    return out


def _lookup(m: api.Client, cfg: Config, path: str, what: str, retry: str) -> list[dict]:
    """GET a /v2/secure/... key lookup; a fresh key answers 400/404 for a while: retry until syncTimeout."""
    deadline = time.time() + cfg.megaport.syncTimeout
    while True:
        try:
            return (api.get(m, path) or {}).get("megaports") or []
        except MpError as e:
            if not any(f"-> {s}" in str(e) for s in (400, 404)) or time.time() > deadline:
                raise MpError(f"Megaport can't look up {what}: wait, then re-run {retry}\n{e}") from None
            print(f"  {core.WAIT} Megaport doesn't see {what} yet, retrying in 30s")
            time.sleep(30)


def azure_ports(m: api.Client, cfg: Config, ci: Circuit, key: str) -> dict[str, dict]:
    """The Azure port behind the service key for each link (primary / secondary)."""
    if not key:
        print(f"  {core.DO} [dry-run] {ci.name}: no circuit yet, Azure ports looked up from its service key")
        return {}
    found = _lookup(m, cfg, f"/v2/secure/azure/{key}",
                    f"service key {key[:8]}... of {ci.name} ({ci.peeringLocation}, provider {config.SERVICE_PROVIDER}); "
                    "don't recreate the circuit (new key)", "python lab.py up link --cloud azure --yes")
    out = {}
    for side in ci.links:
        hits = [x for x in found if side in str(x.get("type") or "").lower()] \
            or [x for x in found if side in str(x.get("name") or "").lower()]
        if not hits:
            raise MpError(f"{ci.name}: no {side} Azure port behind service key {key[:8]}...; Megaport returned "
                          f"{[(x.get('name'), x.get('type')) for x in found]}")
        out[side] = hits[0]
        print(f"  {core.OK} {ci.name} {side}: Azure port {hits[0].get('name')} (location {hits[0].get('locationId')})")
    return out


def google_ports(m: api.Client, cfg: Config, a: GcpAttachment, key: str) -> list[dict]:
    """The Google ports Megaport offers for this pairing key (several metros possible)."""
    found = _lookup(m, cfg, f"/v2/secure/google/{key}", f"the pairing key of {config.gcp_attachment_name(cfg, a)}",
                    "python lab.py up link --cloud google --yes")
    fits = [x for x in found if int(x.get("portSpeed") or 0) >= a.bandwidthMbps] or found
    if not fits:
        raise MpError(f"no Google port behind the pairing key of {config.gcp_attachment_name(cfg, a)}")
    print(f"  {core.OK} google {a.name}: {len(fits)} Google port(s), locations "
          f"{sorted({str(x.get('locationId')) for x in fits})}")
    return fits


def _uid(x: dict) -> str:
    return x.get("vxcJTechnicalServiceUid") or x.get("technicalServiceUid")


def azure(m: api.Client, cfg: Config, ci: Circuit, mcr: dict, key: str, ports: dict[str, dict]) -> bool:
    """Buy the missing VXCs of this circuit and wait until all are up. False in dry-run."""
    asn = config.cloud_router(cfg, ci.cloudRouter).asn
    have = {v.get("productName"): v for v in api.vxcs(mcr)}
    todo, new = [], []
    for side in ci.links:
        vname = config.link_name(cfg, ci, side)
        if vname in have:
            print(f"  {core.OK} exists VXC {vname} ({have[vname].get('provisioningStatus')})")
            todo.append((vname, have[vname]["productUid"]))
            continue
        port = ports.get(side) or {"productUid": f"<Azure {side} port>"}
        new.append({"productName": vname, "rateLimit": ci.bandwidthMbps, "term": cfg.megaport.term,
                    "shutdown": False, "costCentre": "", "aEnd": {"productUid": mcr["productUid"]},
                    "bEnd": {"productUid": port["productUid"], "partnerConfig": {
                        "connectType": "AZURE", "serviceKey": key or "<serviceKey>",
                        "peers": [{"type": "private", "peer_asn": str(asn), "vlan": cfg.megaport.vlan,
                                   "primary_subnet": ci.primarySubnet, "secondary_subnet": ci.secondarySubnet}]}},
                    "resourceTags": tags(cfg)})
    if new:
        res = api.buy(m, [{"productUid": mcr["productUid"], "associatedVxcs": new}])
        if res is None:
            print(f"  {core.DO} [dry-run] then: wait VXCs LIVE, carrier Provisioned, and the AzurePrivatePeering "
                  f"Megaport builds (vlan {cfg.megaport.vlan}, peerASN {asn}, {ci.primarySubnet} / {ci.secondarySubnet})")
            return False
        todo += [(v["productName"], _uid(x)) for v, x in zip(new, res)]
    for vname, uid in todo:
        api.wait(m, uid, f"VXC {vname}", api.READY, cfg.megaport.syncTimeout)
    return not m.c.dry_run


def google(m: api.Client, cfg: Config, a: GcpAttachment, att: dict, mcr: dict, ports: list[dict]) -> bool:
    """Buy this attachment's VXC if missing and wait until it is up. False in dry-run."""
    name, vname = config.gcp_attachment_name(cfg, a), config.gcp_vxc_name(cfg, a)
    have = {v.get("productName"): v for v in api.vxcs(mcr)}
    if vname in have:
        print(f"  {core.OK} exists VXC {vname} ({have[vname].get('provisioningStatus')})")
        uid = have[vname]["productUid"]
    elif att.get("state") != "PENDING_PARTNER":
        raise MpError(f"{name} is {att.get('state')} but {a.cloudRouter} has no VXC {vname}: its pairing key is "
                      "used (single use). python lab.py down circuit --cloud google --yes, then up circuit --cloud google")
    else:
        # Same building first, then same metro (ZUR1 MCR -> Equinix ZH4 Google port): any other port
        # sends the traffic across Europe and back (Stockholm measured ~96 ms Google <-> Azure vs ~30).
        metro = {l["id"]: l.get("metro") for l in api.locations(m)}
        here = metro.get(mcr.get("locationId"))
        local = sorted((x for x in ports if x.get("locationId") == mcr.get("locationId")
                        or metro.get(x.get("locationId")) == here), key=lambda x: x.get("name") or "")
        if not local:
            offered = sorted({f"{metro.get(x.get('locationId'))} ({x.get('locationId')})" for x in ports})
            raise MpError(f"no Google port in {here}, the metro of {a.cloudRouter}: the pairing key of {name} offers "
                          f"{', '.join(offered)}. Move cloudRouters[].location to one of these metros, nothing "
                          "was bought")
        port = local[0]
        print(f"  {core.OK} Google port {port.get('name') or port.get('productUid')} "
              f"(location {port.get('locationId')}, metro {here}, like the MCR)")
        res = api.buy(m, [{"productUid": mcr["productUid"], "associatedVxcs": [{
            "productName": vname, "rateLimit": a.bandwidthMbps, "term": cfg.megaport.term, "shutdown": False,
            "costCentre": "", "aEnd": {"productUid": mcr["productUid"]},
            "bEnd": {"productUid": port["productUid"],
                     "partnerConfig": {"connectType": "GOOGLE", "pairingKey": att["pairingKey"]}},
            "resourceTags": tags(cfg)}]}])
        if res is None:
            print(f"  {core.DO} [dry-run] then: wait VXC LIVE, attachment PENDING_CUSTOMER "
                  "(then python lab.py up gcplink --yes activates it)")
            return False
        uid = _uid(res[0])
    api.wait(m, uid, f"VXC {vname}", api.READY, cfg.megaport.syncTimeout)
    return not m.c.dry_run


def google_state(c: core.Client, cfg: Config, a: GcpAttachment) -> str | None:
    """Megaport's state of the attachment's VXC, None if absent. Google's attachment state lags a
    cancelled VXC by minutes (ACTIVE, later DEFUNCT), so status asks Megaport."""
    if not api.has_key(cfg):
        return "unknown (no Megaport key)"
    m = api.client(c, cfg)
    x = api.mcr(m, a.cloudRouter)
    v = next((v for v in api.vxcs(x) if v.get("productName") == config.gcp_vxc_name(cfg, a)), None) if x else None
    return str(v.get("provisioningStatus")) if v else None
