"""Layer link: a Megaport Cloud Router (MCR) and one VXC per ordered circuit, Azure and Google.

`up link --cloud azure|google|azure,google`: the cloud is required, like for `circuit`. First the
inventory (circuit.ordered): which circuits exist now. Every cloud in --cloud must be ordered
(`up circuit --cloud ...`), else nothing is bought: no MCR, no half-built side. Clouds left out of
--cloud are listed and skipped. Then:
  1. Azure: the ports behind each service key (GET /v2/secure/azure/{key}), one per link. Google:
     the ports behind each pairing key still PENDING_PARTNER (GET /v2/secure/google/{key}). Both
     retried until Megaport sees a fresh key (up to megaport.syncTimeout).
  2. MCR, found by name (ASN checked), bought at the router's location, by default where the
     circuit's Azure ports (else the Google ports) are: same metro, the shortest, cheapest VXCs.
  3. Azure: one VXC per link, MCR -> that link's Azure port, at the circuit bandwidth. Its partner
     config carries the private peering (VLAN, the MCR's ASN as peerASN, the two /30s): Megaport
     itself builds AzurePrivatePeering on the circuit and the MCR's BGP sessions to the MSEE
     (12076): no peering PUT and no BGP call here. Then carrier Provisioned and the peering.
  4. Google: one VXC per attachment, MCR -> a Google port in the MCR's metro, partnerConfig
     {connectType GOOGLE, pairingKey}. Megaport sets the attachment's bandwidth and VLAN and the MCR's
     interface and BGP (to 16550, 169.254.x.x/29). Then the attachment PENDING_CUSTOMER: `up gcplink`
     activates it.
`up link --router-only` stops after step 2 (MCR ready, no VXC) and lists the VXCs the next run buys.
`down link --cloud X` cancels only X's VXCs (and, for azure, the private peerings); the MCR goes only
once no VXC is left on it.

Megaport bills by the hour from the buy (megaport.term 1 = no minimum term) and stops at
CANCEL_NOW, which `down link` sends."""

from __future__ import annotations

import time

from labkit import arm, circuit, config, gcp
from labkit import megaport as mp
from labkit.config import Circuit, CloudRouter, Config, GcpAttachment
from labkit.vwan import API_NET


def _tags(cfg: Config) -> list[dict]:
    return [{"key": k, "value": str(v)} for k, v in cfg.tags.items()]


def up(c: arm.Client, cfg: Config) -> None:
    arm.section("ordered circuits: links are built for these only")
    az, gg = circuit.ordered(c, cfg)
    circuit.report(cfg, az, gg)
    if not c.clouds:
        raise arm.ArmError("which cloud? python lab.py up link --cloud azure|google|azure,google")
    if missing := [x for x, got in (("azure", az), ("google", gg)) if x in c.clouds and not got]:
        raise arm.ArmError(f"--cloud {','.join(missing)}: not ordered, so nothing bought (no MCR, no VXC): "
                           f"python lab.py up circuit --cloud {','.join(missing)}")
    for x, got in (("azure", az), ("google", gg)):
        if got and x not in c.clouds:
            print(f"  -  {x}: ordered, skipped (not in --cloud)")
    az, gg = (az if "azure" in c.clouds else []), (gg if "google" in c.clouds else [])
    m = mp.client(c, cfg)
    keys = {ci.name: _key(cfg, ci, er) for ci, er in az}
    ports = {ci.name: _ports(m, cfg, ci, keys[ci.name]) for ci, _ in az}
    # a pairing key is single use: once past PENDING_PARTNER its VXC exists, no lookup
    gports = {a.name: _google_ports(m, cfg, a, att["pairingKey"]) for a, att in gg
              if att.get("state") == "PENDING_PARTNER"}
    mcrs = {}
    for r in cfg.cloudRouters:
        if r.name in {x.cloudRouter for x, _ in az + gg}:
            mcrs[r.name] = _mcr(m, cfg, r, [p for ci, _ in az if ci.cloudRouter == r.name for p in ports[ci.name].values()],
                                [p for a, _ in gg if a.cloudRouter == r.name for p in gports.get(a.name, [])])
    if c.router_only:
        plan = [f"{config.link_name(cfg, ci, s)} (azure {ci.name} {s})" for ci, _ in az for s in ci.links]
        plan += [f"{config.gcp_vxc_name(cfg, a)} (google {a.name})" for a, _ in gg]
        print(f"  {arm.OK} --router-only: MCR(s) ready, no VXC bought; check portal.megaport.com, then\n"
              f"    python lab.py up link --cloud {','.join(c.clouds)} --yes   # buys or checks: {', '.join(plan)}")
        return
    jobs = [lambda ci=ci: _circuit(c, m, cfg, ci, mcrs[ci.cloudRouter], keys[ci.name], ports[ci.name])
            for ci, _ in az]
    jobs += [lambda a=a, att=att: _google(c, m, cfg, a, att, mcrs[a.cloudRouter], gports.get(a.name, []))
             for a, att in gg]
    arm.parallel(*jobs)


def _key(cfg: Config, ci: Circuit, er: dict) -> str:
    p = er["properties"]
    have = (p.get("serviceProviderProperties") or {}).get("serviceProviderName")
    if have != config.SERVICE_PROVIDER:
        raise arm.ArmError(f"{config.circuit_name(cfg, ci)} has provider {have}, and a circuit's provider can't "
                           "change: give this circuit another name in lab.yaml (new circuit), or python lab.py down "
                           "circuit --yes")
    return p.get("serviceKey") or ""


def _ports(m: mp.Client, cfg: Config, ci: Circuit, key: str) -> dict[str, dict]:
    if not key:
        print(f"  {arm.DO} [dry-run] {ci.name}: no circuit yet, Azure ports looked up from its service key")
        return {}
    deadline = time.time() + cfg.megaport.syncTimeout
    while True:
        try:
            found = mp.azure_ports(m, key).get("megaports") or []
            break
        except mp.MpError as e:
            if not any(f"-> {s}" in str(e) for s in (400, 404)) or time.time() > deadline:
                raise mp.MpError(f"Megaport can't look up service key {key[:8]}... of {ci.name} ({ci.peeringLocation}, "
                                 f"provider {config.SERVICE_PROVIDER}). Don't recreate the circuit (new key); wait, then "
                                 f"re-run python lab.py up link --cloud azure --yes\n{e}") from None
            print(f"  {arm.WAIT} {ci.name}: Megaport doesn't see service key {key[:8]}... yet, retrying in 30s")
            time.sleep(30)
    out = {}
    for side in ci.links:
        hits = [x for x in found if side in str(x.get("type") or "").lower()] \
            or [x for x in found if side in str(x.get("name") or "").lower()]
        if not hits:
            raise mp.MpError(f"{ci.name}: no {side} Azure port behind service key {key[:8]}...; Megaport returned "
                             f"{[(x.get('name'), x.get('type')) for x in found]}")
        out[side] = hits[0]
        print(f"  {arm.OK} {ci.name} {side}: Azure port {hits[0].get('name')} (location {hits[0].get('locationId')})")
    return out


def _location(m: mp.Client, r: CloudRouter, azure: list[dict], google: list[dict]) -> int:
    if str(r.location).isdigit():
        return int(r.location)
    if r.location:
        want = r.location.lower()
        live = [x for x in mp.locations(m) if str(x.get("status")) == "Active"]
        hits = [x for x in live if str(x.get("name")).lower() == want] \
            or [x for x in live if want in str(x.get("name")).lower()]
        if len(hits) != 1:
            raise mp.MpError(f"cloud router {r.name}: location {r.location!r} matches "
                             f"{[(x.get('id'), x.get('name')) for x in hits[:10]]}; set one id in lab.yaml")
        return int(hits[0]["id"])
    if azure:
        return int(azure[0]["locationId"])
    if len(locs := {x.get("locationId") for x in google}) == 1:
        return int(locs.pop())
    if not locs and m.arm.dry_run:
        return 0   # filled in from the provider ports on the real run
    raise mp.MpError(f"cloud router {r.name}: no location in lab.yaml and no Azure port to take it from; the "
                     f"Google ports are in Megaport locations {sorted(map(str, locs)) or '-'}: set "
                     f"cloudRouters[{r.name}].location in lab.yaml")


def _mcr(m: mp.Client, cfg: Config, r: CloudRouter, azure: list[dict], google: list[dict]) -> dict:
    arm.section(f"Megaport MCR {r.name} (ASN {r.asn}, {r.capacity})")
    cur = mp.mcr(m, r.name)
    if cur:
        if mp.asn(cur) and mp.asn(cur) != r.asn:
            raise mp.MpError(f"MCR {r.name} exists with ASN {mp.asn(cur)}, lab.yaml says {r.asn}: "
                             "python lab.py down link --yes, then up link again")
        print(f"  {arm.OK} exists {r.name} ({cur['productUid'][:8]}, {cur.get('provisioningStatus')})")
        if str(cur.get("provisioningStatus")).upper() in mp.READY:
            return cur
        return mp.wait(m, cur["productUid"], f"MCR {r.name}", mp.READY, cfg.megaport.syncTimeout)
    body = [{"locationId": _location(m, r, azure, google), "productName": r.name, "productType": "MCR2",
             "portSpeed": config.mbps(r.capacity), "term": cfg.megaport.term, "costCentre": "",
             "config": {"mcrAsn": r.asn}, "resourceTags": _tags(cfg)}]
    res = mp.buy(m, body)
    if res is None:
        return {"productUid": f"<{r.name}>", "locationId": body[0]["locationId"]}
    uid = res[0]["technicalServiceUid"]
    return mp.wait(m, uid, f"MCR {r.name}", mp.READY, cfg.megaport.syncTimeout)


def _circuit(c: arm.Client, m: mp.Client, cfg: Config, ci: Circuit, mcr: dict, key: str,
             ports: dict[str, dict]) -> None:
    name = config.circuit_name(cfg, ci)
    arm.section(f"{name}: {len(ci.links)} Megaport VXC(s) at {ci.bandwidthMbps} Mbps on {ci.cloudRouter}")
    asn = config.cloud_router(cfg, ci.cloudRouter).asn
    have = {v.get("productName"): v for v in mp.vxcs(mcr)}
    todo, new = [], []
    for side in ci.links:
        vname = config.link_name(cfg, ci, side)
        if vname in have:
            print(f"  {arm.OK} exists VXC {vname} ({have[vname].get('provisioningStatus')})")
            todo.append((vname, have[vname]["productUid"]))
            continue
        port = ports.get(side) or {"productUid": f"<Azure {side} port>"}
        new.append({"productName": vname, "rateLimit": ci.bandwidthMbps, "term": cfg.megaport.term,
                    "shutdown": False, "costCentre": "", "aEnd": {"productUid": mcr["productUid"]},
                    "bEnd": {"productUid": port["productUid"], "partnerConfig": {
                        "connectType": "AZURE", "serviceKey": key or "<serviceKey>",
                        "peers": [{"type": "private", "peer_asn": str(asn), "vlan": cfg.megaport.vlan,
                                   "primary_subnet": ci.primarySubnet, "secondary_subnet": ci.secondarySubnet}]}},
                    "resourceTags": _tags(cfg)})
    if new:
        res = mp.buy(m, [{"productUid": mcr["productUid"], "associatedVxcs": new}])
        if res is None:
            print(f"  {arm.DO} [dry-run] then: wait VXCs LIVE, carrier Provisioned, and the AzurePrivatePeering "
                  f"Megaport builds (vlan {cfg.megaport.vlan}, peerASN {asn}, {ci.primarySubnet} / {ci.secondarySubnet})")
            return
        todo += [(v["productName"], x.get("vxcJTechnicalServiceUid") or x.get("technicalServiceUid"))
                 for v, x in zip(new, res)]
    for vname, uid in todo:
        mp.wait(m, uid, f"VXC {vname}", mp.READY, cfg.megaport.syncTimeout)
    circuit.wait_carrier(c, cfg, ci, "Provisioned")
    _peering(c, cfg, ci, asn)


def _peering(c: arm.Client, cfg: Config, ci: Circuit, asn: int) -> None:
    """Built by Megaport from the VXC partner config: only waited for and compared here."""
    if c.dry_run:
        return
    name = config.circuit_name(cfg, ci)
    want = {"peerASN": asn, "vlanId": cfg.megaport.vlan,
            "primaryPeerAddressPrefix": ci.primarySubnet, "secondaryPeerAddressPrefix": ci.secondarySubnet}
    deadline, last = time.time() + cfg.megaport.syncTimeout, ""
    while True:
        cur = arm.get(c, circuit.peering_id(c, cfg, ci), API_NET)
        s = arm.state(cur) if cur else "Missing"
        if s == "Succeeded":
            break
        if time.time() > deadline:
            raise arm.ArmError(f"{name}: no AzurePrivatePeering from Megaport after {cfg.megaport.syncTimeout}s "
                               f"({s}); check the VXCs in portal.megaport.com, then re-run python lab.py up link --cloud azure --yes")
        if s != last:
            print(f"  {arm.WAIT} {name}: private peering {s}, waiting for Megaport to build it")
            last = s
        time.sleep(20)
    got = cur["properties"]
    if diff := {k: (got.get(k), v) for k, v in want.items() if got.get(k) != v}:
        print(f"  {arm.WARN} private peering differs from lab.yaml (Azure, lab.yaml): {diff}")
    else:
        print(f"  {arm.OK} private peering by Megaport: vlan {got.get('vlanId')}, peerASN {asn}")


def _google_ports(m: mp.Client, cfg: Config, a: GcpAttachment, key: str) -> list[dict]:
    """The Google ports Megaport offers for this pairing key (several metros possible)."""
    deadline = time.time() + cfg.megaport.syncTimeout
    while True:
        try:
            found = (mp.get(m, f"/v2/secure/google/{key}") or {}).get("megaports") or []
            break
        except mp.MpError as e:
            if not any(f"-> {s}" in str(e) for s in (400, 404)) or time.time() > deadline:
                raise mp.MpError(f"Megaport can't look up the pairing key of {config.gcp_attachment_name(cfg, a)}: "
                                 f"wait, then re-run python lab.py up link --cloud google --yes\n{e}") from None
            print(f"  {arm.WAIT} {a.name}: Megaport doesn't see the pairing key yet, retrying in 30s")
            time.sleep(30)
    fits = [x for x in found if int(x.get("portSpeed") or 0) >= a.bandwidthMbps] or found
    if not fits:
        raise mp.MpError(f"no Google port behind the pairing key of {config.gcp_attachment_name(cfg, a)}")
    print(f"  {arm.OK} google {a.name}: {len(fits)} Google port(s), locations "
          f"{sorted({str(x.get('locationId')) for x in fits})}")
    return fits


def _google(c: arm.Client, m: mp.Client, cfg: Config, a: GcpAttachment, att: dict, mcr: dict,
            ports: list[dict]) -> None:
    name, vname = config.gcp_attachment_name(cfg, a), config.gcp_vxc_name(cfg, a)
    arm.section(f"{name}: Megaport VXC {vname} {a.bandwidthMbps} Mbps on {a.cloudRouter}")
    have = {v.get("productName"): v for v in mp.vxcs(mcr)}
    if vname in have:
        print(f"  {arm.OK} exists VXC {vname} ({have[vname].get('provisioningStatus')})")
        uid = have[vname]["productUid"]
    elif att.get("state") != "PENDING_PARTNER":
        raise mp.MpError(f"{name} is {att.get('state')} but {a.cloudRouter} has no VXC {vname}: its pairing key is "
                         "used (single use). python lab.py down circuit --cloud google --yes, then up circuit --cloud google")
    else:
        local = [x for x in ports if x.get("locationId") == mcr.get("locationId")]
        port = (local or ports)[0]
        where = "same metro as the MCR" if local else f"location {port.get('locationId')}, not the MCR's metro"
        print(f"  {arm.OK} Google port {port.get('name') or port.get('productUid')} ({where})")
        res = mp.buy(m, [{"productUid": mcr["productUid"], "associatedVxcs": [{
            "productName": vname, "rateLimit": a.bandwidthMbps, "term": cfg.megaport.term, "shutdown": False,
            "costCentre": "", "aEnd": {"productUid": mcr["productUid"]},
            "bEnd": {"productUid": port["productUid"],
                     "partnerConfig": {"connectType": "GOOGLE", "pairingKey": att["pairingKey"]}},
            "resourceTags": _tags(cfg)}]}])
        if res is None:
            print(f"  {arm.DO} [dry-run] then: wait VXC LIVE, attachment PENDING_CUSTOMER "
                  "(then python lab.py up gcplink --yes activates it)")
            return
        uid = res[0].get("vxcJTechnicalServiceUid") or res[0].get("technicalServiceUid")
    mp.wait(m, uid, f"VXC {vname}", mp.READY, cfg.megaport.syncTimeout)
    if c.dry_run:
        return
    att = gcp.wait_attachment(c, cfg, a, ("PENDING_CUSTOMER", "ACTIVE"))
    meta = att.get("partnerMetadata") or {}
    print(f"  {arm.OK} {name} {att.get('state')}: partner {meta.get('partnerName')} / "
          f"{meta.get('interconnectName')}, {att.get('bandwidth')}, vlan {att.get('vlanTag8021q')}"
          + ("; next: python lab.py up gcplink --yes" if att.get("state") != "ACTIVE" else ""))


def google_vxc(c: arm.Client, cfg: Config, a: GcpAttachment) -> str | None:
    """Megaport's state of the attachment's VXC, None if absent. Google's attachment state lags a
    cancelled VXC by minutes (ACTIVE, later DEFUNCT), so status asks Megaport."""
    if not (cfg.megaportKey and cfg.megaportSecret):
        return "unknown (no Megaport key)"
    m = mp.client(c, cfg)
    x = mp.mcr(m, a.cloudRouter)
    v = next((v for v in mp.vxcs(x) if v.get("productName") == config.gcp_vxc_name(cfg, a)), None) if x else None
    return str(v.get("provisioningStatus")) if v else None


def _configured(cfg: Config, clouds=circuit.CLOUDS) -> tuple[list[CloudRouter], set[str]]:
    """Every MCR and VXC name of lab.yaml for these clouds, enabled or not (down / leftovers walk them all)."""
    names = {config.link_name(cfg, ci, s) for ci in cfg.circuits for s in config.SIDES} if "azure" in clouds else set()
    if "google" in clouds:
        names |= {config.gcp_vxc_name(cfg, a) for a in (cfg.gcp.attachments if cfg.gcp else [])}
    return cfg.cloudRouters, names


def down(c: arm.Client, cfg: Config) -> None:
    """Private peerings first (BGP closed from the Azure side while the VXCs still carry it), then
    the VXCs and MCRs. Megaport is cancelled even if a peering DELETE fails: it must not keep billing.
    With --cloud, only that cloud's side; the MCR stays while the other cloud's VXCs are on it."""
    clouds = c.clouds or circuit.CLOUDS
    try:
        if "azure" in clouds:
            arm.section("private peerings")
            arm.each(lambda ci: arm.delete(c, circuit.peering_id(c, cfg, ci), API_NET), cfg.circuits)
    finally:
        _megaport_down(c, cfg, clouds)


def _megaport_down(c: arm.Client, cfg: Config, clouds) -> None:
    """VXCs first (Azure releases the circuit once they are gone), then the MCR if nothing else is on it."""
    routers, names = _configured(cfg, clouds)
    if not routers:
        return
    if not (cfg.megaportKey and cfg.megaportSecret):
        print(f"  {arm.WARN} no Megaport key: MCRs and VXCs left as they are (see leftovers)")
        return
    m = mp.client(c, cfg)
    for r in routers:
        x = mp.mcr(m, r.name)
        if not x:
            continue
        mine = [v for v in mp.vxcs(x) if v.get("productName") in names]
        arm.section(f"Megaport {r.name}: {len(mine)} lab VXC(s)")
        for v in mine:
            mp.cancel(m, v["productUid"], f"VXC {v['productName']}")
        others = [v.get("productName") for v in mp.vxcs(x) if v.get("productName") not in names]
        if c.dry_run:
            print(f"  {arm.DO} [dry-run] then: wait VXCs DECOMMISSIONED, cancel MCR {r.name}"
                  + (f" (no: others on it {others})" if others else ""))
            continue
        for v in mine:
            mp.wait(m, v["productUid"], f"VXC {v['productName']}", mp.GONE, 900)
        if others:
            print(f"  {arm.WARN} keeping {r.name}: other VXCs on it {others}")
            continue
        mp.cancel(m, x["productUid"], f"MCR {r.name}")
        mp.wait(m, x["productUid"], f"MCR {r.name}", mp.GONE, 900)


def show(c: arm.Client, cfg: Config) -> None:
    routers = config.routers(cfg)
    if not routers:
        return
    if not (cfg.megaportKey and cfg.megaportSecret):
        print("[link] no Megaport key in lab.local.yaml: Megaport state not shown")
        return
    m = mp.client(c, cfg)
    for r in routers:
        x = mp.mcr(m, r.name)
        if not x:
            print(f"[link] MCR {r.name}: not deployed")
            continue
        loc = (x.get("locationDetail") or {}).get("name") or x.get("locationId")
        print(f"[link] MCR {r.name} {x['productUid'][:8]} ASN {mp.asn(x)} {x.get('portSpeed')} Mbps {loc} "
              f"{x.get('provisioningStatus')}")
        for v in mp.vxcs(x):
            a, b = v.get("aEnd") or {}, v.get("bEnd") or {}
            print(f"  {v.get('productName')}: {v.get('rateLimit')} Mbps -> {b.get('productName')}, "
                  f"MCR vlan {a.get('vlan')}, {v.get('provisioningStatus')}")


def leftovers(c: arm.Client, cfg: Config) -> list[str]:
    routers, names = _configured(cfg)
    if not routers:
        return []
    if not (cfg.megaportKey and cfg.megaportSecret):
        print(f"  {arm.WARN} no Megaport key: MCRs / VXCs not checked")
        return []
    m = mp.client(c, cfg)
    found = []
    for x in mp.mcrs(m):
        if x.get("productName") in {r.name for r in routers}:
            found.append(f"Megaport MCR {x['productName']} {x['productUid'][:8]} (billed hourly)")
        found += [f"Megaport VXC {v['productName']} on {x.get('productName')} (billed hourly)"
                  for v in mp.vxcs(x) if v.get("productName") in names]
    return found
