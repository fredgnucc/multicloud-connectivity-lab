"""Layer vm, Azure side: the far end of the ping from Google. No public IP, nobody logs in.
vm.azureTarget picks it:
  aci (default)  netshoot container on Container Instances, ~1 min, no VM capacity to find
    subnet  PUT .../virtualNetworks/<vnet>/subnets/snet-aci  delegated to Container Instances (also
            in the VNet body of up gateway, see vnet.subnets)
    group   PUT Microsoft.ContainerInstance/containerGroups  private IP in that subnet (Azure picks
            it), netshoot sleeping, plus socat answering HTTP on :80 for a curl test
  vm             Ubuntu VM in vnet.subnet
    nsg   PUT Microsoft.Network/networkSecurityGroups  no rules of our own: the defaults allow
          VirtualNetwork inbound, and that tag includes the prefixes the ER gateway learns (Google's)
    nic   PUT .../networkInterfaces                     static IP (config.azure_vm_ip), the NSG
    vm    PUT Microsoft.Compute/virtualMachines         created once (ensure), the NIC and OS disk go with it
down removes both kinds whatever the setting (a switch leaves nothing behind); snet-aci stays with
the VNet (free; Azure releases the delegation minutes after the container goes)."""

from __future__ import annotations

from labkit import config, core
from labkit.azure import arm, vnet
from labkit.azure.arm import API_NET, NET
from labkit.config import Config

API_VM = "2024-07-01"
API_ACI = "2023-05-01"
COMPUTE = "Microsoft.Compute"
IMAGE = {"publisher": "Canonical", "offer": "ubuntu-24_04-lts", "sku": "server", "version": "latest"}
HTTP = "socat TCP-LISTEN:80,fork,reuseaddr SYSTEM:'echo HTTP/1.1 200 OK; echo; echo hello from azure'"


def aci_name(cfg: Config) -> str:
    return f"ci-{config.vm_name(cfg).removeprefix('vm-')}"


def aci_id(c: core.Client, cfg: Config) -> str:
    return arm.res_id(c, cfg.vnet.resourceGroup, "Microsoft.ContainerInstance/containerGroups", aci_name(cfg))


def vm_id(c: core.Client, cfg: Config) -> str:
    return arm.res_id(c, cfg.vnet.resourceGroup, f"{COMPUTE}/virtualMachines", config.vm_name(cfg))


def nic_id(c: core.Client, cfg: Config) -> str:
    return arm.res_id(c, cfg.vnet.resourceGroup, f"{NET}/networkInterfaces", f"nic-{config.vm_name(cfg)}")


def nsg_id(c: core.Client, cfg: Config) -> str:
    return arm.res_id(c, cfg.vnet.resourceGroup, f"{NET}/networkSecurityGroups", f"nsg-{config.vm_name(cfg)}")


def _throwaway_key() -> str:
    """Azure wants a login for a Linux VM; this one gets a key whose private half is never kept."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    pub = rsa.generate_private_key(public_exponent=65537, key_size=2048).public_key()
    return pub.public_bytes(serialization.Encoding.OpenSSH, serialization.PublicFormat.OpenSSH).decode()


def up(c: core.Client, cfg: Config) -> None:
    if cfg.vm.azureTarget == "aci":
        return _aci_up(c, cfg)
    v, name, ip = cfg.vnet, config.vm_name(cfg), config.azure_vm_ip(cfg)
    core.section(f"Azure VM {name} {cfg.vm.azureSize}, {ip} in {config.vnet_name(cfg)}/default, no public IP")
    arm.put(c, nsg_id(c, cfg), API_NET, {"location": v.location, "tags": cfg.tags, "properties": {}})
    arm.put(c, nic_id(c, cfg), API_NET, {
        "location": v.location, "tags": cfg.tags,
        "properties": {"networkSecurityGroup": {"id": nsg_id(c, cfg)},
                       "ipConfigurations": [{"name": "default", "properties": {
                           "privateIPAllocationMethod": "Static", "privateIPAddress": ip,
                           "subnet": {"id": f"{vnet.vnet_id(c, cfg)}/subnets/default"}}}]}})
    # ensure, not put: a re-PUT would carry a new key, and the SSH keys of a VM are immutable.
    arm.ensure(c, vm_id(c, cfg), API_VM, {
        "location": v.location, "tags": cfg.tags,
        "properties": {
            "hardwareProfile": {"vmSize": cfg.vm.azureSize},
            "storageProfile": {"imageReference": IMAGE, "osDisk": {
                "createOption": "FromImage", "deleteOption": "Delete",
                "managedDisk": {"storageAccountType": "Standard_LRS"}}},
            "osProfile": {"computerName": name, "adminUsername": "azureuser", "linuxConfiguration": {
                "disablePasswordAuthentication": True,
                "ssh": {"publicKeys": [{"path": "/home/azureuser/.ssh/authorized_keys",
                                        "keyData": _throwaway_key()}]}}},
            "networkProfile": {"networkInterfaces": [{"id": nic_id(c, cfg), "properties": {"deleteOption": "Delete"}}]},
            "securityProfile": {"securityType": "TrustedLaunch",
                                "uefiSettings": {"secureBootEnabled": True, "vTpmEnabled": True}},
            "diagnosticsProfile": {"bootDiagnostics": {"enabled": True}}}})


def _aci_up(c: core.Client, cfg: Config) -> None:
    v, sub = cfg.vnet, vnet.aci_subnet_body(cfg)
    core.section(f"Azure container {aci_name(cfg)} ({cfg.vm.aciImage}) in {config.vnet_name(cfg)}/"
                 f"{vnet.ACI_SUBNET} {config.aci_subnet(cfg)}, no public IP")
    arm.put(c, f"{vnet.vnet_id(c, cfg)}/subnets/{vnet.ACI_SUBNET}", API_NET, {"properties": sub["properties"]})
    arm.ensure(c, aci_id(c, cfg), API_ACI, {
        "location": v.location, "tags": cfg.tags,
        "properties": {
            "osType": "Linux", "sku": "Standard", "restartPolicy": "Always",
            "containers": [{"name": "netshoot", "properties": {
                "image": cfg.vm.aciImage,
                # sleep keeps the container (and its IP) alive even if socat is missing from the image
                "command": ["sh", "-c", f"{HTTP} & sleep infinity"],
                "ports": [{"port": 80, "protocol": "TCP"}],
                "resources": {"requests": {"cpu": 1, "memoryInGB": 1}}}}],
            "ipAddress": {"type": "Private", "ports": [{"port": 80, "protocol": "TCP"}]},
            "subnetIds": [{"id": f"{vnet.vnet_id(c, cfg)}/subnets/{vnet.ACI_SUBNET}"}]}})


def _aci(c: core.Client, cfg: Config) -> tuple[dict | None, str]:
    r = arm.get(c, aci_id(c, cfg), API_ACI)
    return r, ((r or {}).get("properties", {}).get("instanceView") or {}).get("state", "unknown")


def target_ip(c: core.Client, cfg: Config) -> str:
    """What Google pings: the container's IP (Azure picks it) or the VM's static one."""
    if cfg.vm.azureTarget == "aci":
        r, _ = _aci(c, cfg)
        return ((r or {}).get("properties", {}).get("ipAddress") or {}).get("ip") or "<container IP once up>"
    return config.azure_vm_ip(cfg)


def _power(c: core.Client, cfg: Config) -> tuple[dict | None, str]:
    r = arm.get(c, vm_id(c, cfg), f"{API_VM}&$expand=instanceView")
    codes = [s.get("code", "") for s in ((r or {}).get("properties", {}).get("instanceView") or {}).get("statuses", [])]
    return r, next((x.split("/", 1)[1] for x in codes if x.startswith("PowerState/")), "unknown")


def probe(c: core.Client, cfg: Config) -> str | None:
    if cfg.vm.azureTarget == "aci":
        r, st = _aci(c, cfg)
        if not r:
            return f"Azure {aci_name(cfg)} not found"
        return None if arm.state(r) == "Succeeded" and st == "Running" else f"Azure {aci_name(cfg)} {arm.state(r)} {st}"
    r, power = _power(c, cfg)
    if not r:
        return f"Azure {config.vm_name(cfg)} not found"
    if arm.state(r) != "Succeeded" or power != "running":
        return f"Azure {config.vm_name(cfg)} {arm.state(r)} {power}"
    return None


def down(c: core.Client, cfg: Config) -> None:
    core.section(f"Azure container {aci_name(cfg)}, VM {config.vm_name(cfg)}, its NIC and NSG")
    arm.delete(c, aci_id(c, cfg), API_ACI)
    arm.delete(c, vm_id(c, cfg), API_VM)
    arm.delete(c, nic_id(c, cfg), API_NET)
    arm.delete(c, nsg_id(c, cfg), API_NET)


def show(c: core.Client, cfg: Config) -> None:
    if cfg.vm.azureTarget == "aci":
        r, st = _aci(c, cfg)
        print(f"  azure  {aci_name(cfg)}: " + (f"{cfg.vm.aciImage} {st}, {target_ip(c, cfg)}" if r else "not deployed"))
        return
    r, power = _power(c, cfg)
    print(f"  azure  {config.vm_name(cfg)}: " + (
        f"{r['properties']['hardwareProfile']['vmSize']} {power}, {config.azure_vm_ip(cfg)}" if r else "not deployed"))


def leftovers(c: core.Client, cfg: Config) -> list[str]:
    """Listed by name: they live in the VNet RG, which `down` keeps with the gateway."""
    return [f"Azure {what} {rid.rsplit('/', 1)[-1]} ({cfg.vnet.resourceGroup})"
            for what, rid, api in (("container group", aci_id(c, cfg), API_ACI), ("VM", vm_id(c, cfg), API_VM),
                                   ("NIC", nic_id(c, cfg), API_NET), ("NSG", nsg_id(c, cfg), API_NET))
            if arm.get(c, rid, api)]
