"""Layer circuit: order the circuits of the clouds named on the command line, nothing else:
  python lab.py up circuit --cloud azure          one ExpressRoute circuit per enabled circuit entry
                                                  (azure/expressroute.py), provider Megaport: its service
                                                  key is what `up link` hands to Megaport. Billed from
                                                  here (MeteredData, even while NotProvisioned).
  python lab.py up circuit --cloud google         VPC, subnet, Cloud Router (gcp/network.py) and one
                                                  disabled Partner attachment per enabled gcp attachment
                                                  (gcp/attachment.py): its pairing key is the Google side.
                                                  Free until activated.
  python lab.py up circuit --cloud azure,google   both.
`up link` then builds the MCR and VXCs only for what ordered() finds here, so a cloud not ordered
never gets a half-built link."""

from __future__ import annotations

from labkit import config, core
from labkit.azure import expressroute
from labkit.config import Circuit, Config, GcpAttachment
from labkit.gcp import attachment, network
from labkit.gcp.rest import GcpError
from labkit.megaport.vxc import CLOUDS


def up(c: core.Client, cfg: Config) -> None:
    if not c.clouds:
        raise core.LabError("which circuits? python lab.py up circuit --cloud azure|google|azure,google")
    if "azure" in c.clouds:
        expressroute.up(c, cfg)
    if "google" in c.clouds:
        if not cfg.gcp or not config.gcp_attachments(cfg):
            raise GcpError("--cloud google: no gcp: section with an enabled attachment in lab.yaml")
        network.up(c, cfg)
        attachment.order(c, cfg)


def ordered(c: core.Client, cfg: Config) -> tuple[list[tuple[Circuit, dict]], list[tuple[GcpAttachment, dict]]]:
    """What exists now, per cloud: (Azure circuit, its resource) and (Google attachment, its resource).
    The lab builds links only for these. Google unreadable (no ADC token) counts as nothing ordered, with
    a warning: a link skipped now is built by the next run, a guessed one could be left pending."""
    az = [(ci, r) for ci in config.circuits(cfg) if (r := expressroute.get(c, cfg, ci))]
    try:
        gg = [(a, x) for a in config.gcp_attachments(cfg) if (x := attachment.get(c, cfg, a))]
    except GcpError as e:
        print(f"  {core.WARN} Google not readable, its circuits count as not ordered: {str(e).splitlines()[0]}")
        gg = []
    return az, gg


def report(cfg: Config, az: list, gg: list) -> None:
    """One line per configured circuit: ordered (and how far) or not."""
    have = {ci.name for ci, _ in az}
    for ci, r in az:
        print(f"  {core.OK} azure  {ci.name:<8} {expressroute.report(cfg, ci, r)}")
    for ci in config.circuits(cfg):
        if ci.name not in have:
            print(f"  -  azure  {ci.name:<8} not ordered (python lab.py up circuit --cloud azure)")
    have = {a.name for a, _ in gg}
    for a, x in gg:
        print(f"  {core.OK} google {a.name:<8} {attachment.report(x)}")
    for a in config.gcp_attachments(cfg):
        if a.name not in have:
            print(f"  -  google {a.name:<8} not ordered (python lab.py up circuit --cloud google)")


def down(c: core.Client, cfg: Config) -> None:
    """Azure circuits, then the Google side (attachments, routers, subnet, VPC: Google refuses to delete
    a router with an attachment, or a network that still has any), even if Azure fails. With --cloud,
    only those clouds."""
    clouds = c.clouds or CLOUDS
    try:
        if "azure" in clouds:
            expressroute.down(c, cfg)
    finally:
        if "google" in clouds and cfg.gcp:
            core.section(f"Google project {cfg.gcp.project}: attachments, Cloud Routers, subnet, VPC")
            attachment.delete(c, cfg)
            network.down(c, cfg)


def show(c: core.Client, cfg: Config) -> None:
    expressroute.show(c, cfg)
    if cfg.gcp and network.show(c, cfg):
        attachment.show(c, cfg)


def leftovers(c: core.Client, cfg: Config) -> list[str]:
    """Google only: the Azure circuits are found through their resource groups (teardown.leftovers)."""
    return (attachment.leftovers(c, cfg) + network.leftovers(c, cfg)) if cfg.gcp else []
