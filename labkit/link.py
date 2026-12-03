"""Layer link: a Megaport Cloud Router (MCR) and one VXC per ordered circuit, Azure and Google.

`up link --cloud azure|google|azure,google`: the cloud is required, like for `circuit`. First the
inventory (circuit.ordered): which circuits exist now. Every cloud in --cloud must be ordered
(`up circuit --cloud ...`), else nothing is bought: no MCR, no half-built side. Clouds left out of
--cloud are listed and skipped. Then:
  1. The provider ports: behind each Azure service key, one per link; behind each Google pairing key
     still PENDING_PARTNER (megaport/vxc.py). Retried until Megaport sees a fresh key.
  2. The MCR (megaport/mcr.py), found by name or bought in the metro of those ports.
  3. Azure: one VXC per link; Megaport builds the private peering and BGP to Microsoft. Then carrier
     Provisioned and the peering (azure/expressroute.py).
  4. Google: one VXC per attachment; then the attachment PENDING_CUSTOMER (gcp/attachment.py):
     `up gcplink` activates it.
`up link --router-only` stops after step 2 (MCR ready, no VXC) and lists the VXCs the next run buys.
`down link --cloud X` cancels only X's VXCs (and, for azure, the private peerings first); the MCR goes
only once no VXC is left on it."""

from __future__ import annotations

from labkit import circuit, config, core
from labkit.azure import expressroute
from labkit.config import Circuit, Config, GcpAttachment
from labkit.gcp import attachment
from labkit.megaport import api, mcr, vxc


def up(c: core.Client, cfg: Config) -> None:
    core.section("ordered circuits: links are built for these only")
    az, gg = circuit.ordered(c, cfg)
    circuit.report(cfg, az, gg)
    if not c.clouds:
        raise core.LabError("which cloud? python lab.py up link --cloud azure|google|azure,google")
    if missing := [x for x, got in (("azure", az), ("google", gg)) if x in c.clouds and not got]:
        raise core.LabError(f"--cloud {','.join(missing)}: not ordered, so nothing bought (no MCR, no VXC): "
                            f"python lab.py up circuit --cloud {','.join(missing)}")
    for x, got in (("azure", az), ("google", gg)):
        if got and x not in c.clouds:
            print(f"  -  {x}: ordered, skipped (not in --cloud)")
    az, gg = (az if "azure" in c.clouds else []), (gg if "google" in c.clouds else [])
    m = api.client(c, cfg)
    keys = {ci.name: expressroute.service_key(cfg, ci, er) for ci, er in az}
    ports = {ci.name: vxc.azure_ports(m, cfg, ci, keys[ci.name]) for ci, _ in az}
    # a pairing key is single use: once past PENDING_PARTNER its VXC exists, no lookup
    gports = {a.name: vxc.google_ports(m, cfg, a, att["pairingKey"]) for a, att in gg
              if att.get("state") == "PENDING_PARTNER"}
    mcrs = {}
    for r in cfg.cloudRouters:
        if r.name in {x.cloudRouter for x, _ in az + gg}:
            mcrs[r.name] = mcr.ensure(m, cfg, r,
                                      [p for ci, _ in az if ci.cloudRouter == r.name for p in ports[ci.name].values()],
                                      [p for a, _ in gg if a.cloudRouter == r.name for p in gports.get(a.name, [])])
    if c.router_only:
        plan = [f"{config.link_name(cfg, ci, s)} (azure {ci.name} {s})" for ci, _ in az for s in ci.links]
        plan += [f"{config.gcp_vxc_name(cfg, a)} (google {a.name})" for a, _ in gg]
        print(f"  {core.OK} --router-only: MCR(s) ready, no VXC bought; check portal.megaport.com, then\n"
              f"    python lab.py up link --cloud {','.join(c.clouds)} --yes   # buys or checks: {', '.join(plan)}")
        return
    jobs = [lambda ci=ci: _azure(c, m, cfg, ci, mcrs[ci.cloudRouter], keys[ci.name], ports[ci.name])
            for ci, _ in az]
    jobs += [lambda a=a, att=att: _google(c, m, cfg, a, att, mcrs[a.cloudRouter], gports.get(a.name, []))
             for a, att in gg]
    core.parallel(*jobs)


def _azure(c: core.Client, m: api.Client, cfg: Config, ci: Circuit, router: dict, key: str,
           ports: dict[str, dict]) -> None:
    core.section(f"{config.circuit_name(cfg, ci)}: {len(ci.links)} Megaport VXC(s) at {ci.bandwidthMbps} Mbps "
                 f"on {ci.cloudRouter}")
    if vxc.azure(m, cfg, ci, router, key, ports):
        expressroute.wait_carrier(c, cfg, ci, "Provisioned")
        expressroute.wait_peering(c, cfg, ci, config.cloud_router(cfg, ci.cloudRouter).asn)


def _google(c: core.Client, m: api.Client, cfg: Config, a: GcpAttachment, att: dict, router: dict,
            ports: list[dict]) -> None:
    core.section(f"{config.gcp_attachment_name(cfg, a)}: Megaport VXC {config.gcp_vxc_name(cfg, a)} "
                 f"{a.bandwidthMbps} Mbps on {a.cloudRouter}")
    if vxc.google(m, cfg, a, att, router, ports):
        attachment.linked(c, cfg, a)


def down(c: core.Client, cfg: Config) -> None:
    """Private peerings first (BGP closed from the Azure side while the VXCs still carry it), then
    the VXCs and MCRs. Megaport is cancelled even if a peering DELETE fails: it must not keep billing.
    With --cloud, only that cloud's side; the MCR stays while the other cloud's VXCs are on it."""
    clouds = c.clouds or vxc.CLOUDS
    try:
        if "azure" in clouds:
            expressroute.peerings_down(c, cfg)
    finally:
        mcr.down(c, cfg, clouds)
