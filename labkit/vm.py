"""Layer vm (scenario bgp): a target on each side, to prove the path end to end.
  Azure   ci-<prefix> netshoot container (vm.azureTarget aci, default) or vm-<prefix> Ubuntu VM
          (vm.azureTarget vm), private IP in the VNet, no public IP: the ping target (azure/vm.py)
  Google  vm-<prefix> Debian in the lab subnet, no external IP, SSH through IAP (gcp/vm.py)
Then from your machine: SSH to the Google VM, ping the Azure one. The packets ride the Partner
attachment, the MCR and the ExpressRoute circuit; nothing is exposed to the internet on either side.
Needs connect and gcplink (both BGP paths up). Billed while they run (~USD 0.05/h together)."""

from __future__ import annotations

from labkit import core
from labkit.azure import vm as azure_vm
from labkit.config import Config
from labkit.gcp import vm as google_vm
from labkit.megaport.vxc import CLOUDS


def _need(cfg: Config) -> None:
    if not cfg.vm:
        raise core.LabError("lab.yaml has no vm: section (the test VMs): add one, see the README")


def _test(c: core.Client, cfg: Config) -> str:
    ip = azure_vm.target_ip(c, cfg)
    return f"ping -c 4 {ip}" + (f"; curl -s http://{ip}" if cfg.vm.azureTarget == "aci" else "")


def up(c: core.Client, cfg: Config) -> None:
    _need(cfg)
    azure_vm.up(c, cfg)
    google_vm.up(c, cfg)
    if not c.dry_run:
        print(f"\n  from your machine (gcloud, logged in as the project owner):\n"
              f"    {google_vm.ssh_command(cfg)}\n"
              f"  then on the VM:\n    {_test(c, cfg)}")


def probe(c: core.Client, cfg: Config) -> str | None:
    return azure_vm.probe(c, cfg) or google_vm.probe(c, cfg)


def down(c: core.Client, cfg: Config) -> None:
    """Before gateway (the VNet) and circuit (the VPC): neither can go while a VM is in it. With
    --cloud (down link|circuit --cloud X), only that side."""
    if not cfg.vm:
        return
    clouds = c.clouds or CLOUDS
    if "azure" in clouds:
        azure_vm.down(c, cfg)
    if "google" in clouds:
        google_vm.down(c, cfg)


def show(c: core.Client, cfg: Config) -> None:
    if not cfg.vm:
        return
    print("[vm] ping targets")
    azure_vm.show(c, cfg)
    google_vm.show(c, cfg)
    print(f"  ssh: {google_vm.ssh_command(cfg)}\n  then: {_test(c, cfg)}")


def leftovers(c: core.Client, cfg: Config) -> list[str]:
    return (azure_vm.leftovers(c, cfg) + google_vm.leftovers(c, cfg)) if cfg.vm else []
