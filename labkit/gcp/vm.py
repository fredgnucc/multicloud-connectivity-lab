"""Layer vm, Google side: a small Debian VM in the lab subnet, with no external IP, reached over SSH
through IAP (Identity-Aware Proxy): `gcloud compute ssh --tunnel-through-iap` opens a WebSocket (HTTPS)
to Google with your identity, IAP checks IAM and connects from 35.235.240.0/20 to port 22. No Bastion
to build. OS Login: the SSH key is tied to your Google account, not copied into the VM.
  firewall  POST global/firewalls   tcp/22 from the IAP range, ICMP from the Azure VNet (to this VM's tag)
  instance  POST zones/{zone}/instances   no service account: the VM calls no Google API"""

from __future__ import annotations

from labkit import config, core
from labkit.config import Config
from labkit.gcp import network, rest
from labkit.gcp.rest import base

IAP_RANGE = "35.235.240.0/20"   # Google-documented source of IAP TCP forwarding, not the internet
IMAGE = "projects/debian-cloud/global/images/family/debian-12"


def instance_path(cfg: Config) -> str:
    return f"{base(cfg)}/zones/{config.google_vm_zone(cfg)}/instances/{config.vm_name(cfg)}"


def _firewalls(cfg: Config) -> dict[str, dict]:
    tag, rule = config.vm_name(cfg), lambda src, allowed: {
        "network": network.network_link(cfg), "direction": "INGRESS", "sourceRanges": [src],
        "allowed": allowed, "targetTags": [config.vm_name(cfg)]}
    return {f"fw-{tag}-iap-ssh": rule(IAP_RANGE, [{"IPProtocol": "tcp", "ports": ["22"]}]),
            f"fw-{tag}-from-azure": rule(cfg.vnet.addressSpace, [{"IPProtocol": "icmp"}])}


def up(c: core.Client, cfg: Config) -> None:
    g, name, zone = cfg.gcp, config.vm_name(cfg), config.google_vm_zone(cfg)
    core.section(f"Google VM {name} {cfg.vm.googleMachineType} in {zone}, {config.gcp_subnet_name(cfg)}, "
                 "no external IP, SSH through IAP")
    for fw, body in _firewalls(cfg).items():
        rest.ensure(c, f"{base(cfg)}/global/firewalls", fw, body)
    cur = rest.ensure(c, f"{base(cfg)}/zones/{zone}/instances", name, {
        "machineType": f"zones/{zone}/machineTypes/{cfg.vm.googleMachineType}",
        "tags": {"items": [name]},
        "labels": {k: str(v).lower() for k, v in cfg.tags.items()},
        "disks": [{"boot": True, "autoDelete": True, "initializeParams": {
            "sourceImage": IMAGE, "diskSizeGb": "10", "diskType": f"zones/{zone}/diskTypes/pd-balanced"}}],
        # No accessConfigs: no external IP.
        "networkInterfaces": [{"subnetwork": f"regions/{g.region}/subnetworks/{config.gcp_subnet_name(cfg)}",
                               "stackType": "IPV4_ONLY"}],
        "metadata": {"items": [{"key": "enable-oslogin", "value": "TRUE"}]},
        "shieldedInstanceConfig": {"enableSecureBoot": True, "enableVtpm": True, "enableIntegrityMonitoring": True}})
    if cur and cur.get("status") == "TERMINATED":
        rest.wait(c, rest.call(c, "POST", instance_path(cfg) + "/start"))


def ssh_command(cfg: Config) -> str:
    return (f"gcloud compute ssh {config.vm_name(cfg)} --project {cfg.gcp.project} "
            f"--zone {config.google_vm_zone(cfg)} --tunnel-through-iap")


def probe(c: core.Client, cfg: Config) -> str | None:
    i = rest.get(c, instance_path(cfg))
    missing = [fw for fw in _firewalls(cfg) if not rest.get(c, f"{base(cfg)}/global/firewalls/{fw}")]
    if not i or i.get("status") != "RUNNING":
        return f"Google {config.vm_name(cfg)} {(i or {}).get('status', 'not found')}"
    return f"Google firewall {', '.join(missing)} not found" if missing else None


def down(c: core.Client, cfg: Config) -> None:
    core.section(f"Google VM {config.vm_name(cfg)} (its disk goes too) and its firewall rules")
    rest.delete(c, instance_path(cfg))
    for fw in _firewalls(cfg):
        rest.delete(c, f"{base(cfg)}/global/firewalls/{fw}")


def show(c: core.Client, cfg: Config) -> None:
    i = rest.get(c, instance_path(cfg))
    if not i:
        print(f"  google {config.vm_name(cfg)}: not deployed")
        return
    print(f"  google {i['name']}: {i['machineType'].rsplit('/', 1)[-1]} {i['status']}, "
          f"{i['networkInterfaces'][0]['networkIP']} ({config.google_vm_zone(cfg)})")


def leftovers(c: core.Client, cfg: Config) -> list[str]:
    found = [f"Google VM {config.vm_name(cfg)} ({cfg.gcp.project})"] if rest.get(c, instance_path(cfg)) else []
    return found + [f"Google firewall {fw} (free)" for fw in _firewalls(cfg)
                    if rest.get(c, f"{base(cfg)}/global/firewalls/{fw}")]
