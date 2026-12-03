"""python lab.py check: is everything the lab talks to reachable and ready, before the first paid step?
Read-only (GETs and token requests only), every cloud checked to the end, each failure with its fix.
  Azure     token tenant + subscription, permissions on the subscription, resource providers
  Megaport  API key (OAuth token), product list
  Google    ADC token, project (Compute API enabled), region, gcloud on PATH (vm SSH through IAP)"""

from __future__ import annotations

import fnmatch
import shutil

from labkit import core
from labkit.azure import arm, providers
from labkit.config import Config
from labkit.gcp import rest
from labkit.megaport import api as mp

# What the lab writes: one action per resource type (the rest come with the same roles).
AZURE_ACTIONS = {
    "Microsoft.Resources/subscriptions/resourceGroups/write": "resource groups",
    "Microsoft.Network/expressRouteCircuits/write": "ExpressRoute circuit",
    "Microsoft.Network/virtualNetworkGateways/write": "ER gateway",
    "Microsoft.Network/connections/write": "connection",
    "Microsoft.Network/virtualWans/write": "vWAN (scenario vwan)",
    "Microsoft.ContainerInstance/containerGroups/write": "ping container (vm aci)",
    "Microsoft.Compute/virtualMachines/write": "ping VM (vm vm)",
    "Microsoft.Network/register/action": "provider registration",
}


def _line(ok: bool, what: str, detail: str) -> bool:
    print(f"  {core.OK if ok else core.FAIL} {what:<12} {detail}")
    return ok


def _allowed(perms: list[dict], action: str) -> bool:
    a = action.lower()
    hit = lambda pats: any(fnmatch.fnmatchcase(a, p.lower()) for p in pats or [])
    return any(hit(p.get("actions")) and not hit(p.get("notActions")) for p in perms)


def azure(c: core.Client, cfg: Config, fixes: list[str]) -> None:
    core.section("Azure")
    try:
        arm.preflight(c)
    except core.LabError as e:
        _line(False, "login", str(e))
        fixes.append(f"az login --tenant {c.tenant}   (AZURE_CONFIG_DIR={arm.profile()})")
        return
    perms = (arm.get(c, f"/subscriptions/{c.subscription}/providers/Microsoft.Authorization/permissions",
                     "2022-04-01") or {}).get("value", [])
    denied = [f"{what} ({a})" for a, what in AZURE_ACTIONS.items() if not _allowed(perms, a)]
    if not _line(not denied, "permissions", "can write " + ", ".join(AZURE_ACTIONS.values()) if not denied
                 else "missing: " + "; ".join(denied)):
        fixes.append("ask for Contributor (or Owner) on subscription " + c.subscription)
    if not cfg.providers:
        _line(True, "providers", "none listed in lab.yaml")
        return
    if missing := providers.missing(c, cfg):
        _line(False, "providers", ", ".join(missing))
        fixes.append("python lab.py up providers")
    else:
        _line(True, "providers", ", ".join(cfg.providers) + " Registered")


def megaport(c: core.Client, cfg: Config, fixes: list[str]) -> None:
    core.section("Megaport")
    try:
        m = mp.client(c, cfg)
        mp._token(m)
    except core.LabError as e:
        _line(False, "API key", str(e).splitlines()[0])
        fixes.append("set megaportKey / megaportSecret in lab.local.yaml (portal: Tools > API Key Generator)")
        return
    _line(True, "API key", f"token OK for {m.endpoint}")
    try:
        live = [x for x in mp.products(m) if mp.alive(x)]
        _line(True, "products", f"{len(live)} live in the account")
    except core.LabError as e:
        _line(False, "products", str(e).splitlines()[0])
        fixes.append("check the API key's role in the Megaport portal (it must be allowed to read and order)")


def google(c: core.Client, cfg: Config, fixes: list[str]) -> None:
    core.section("Google")
    try:
        rest._token()
    except core.LabError as e:
        _line(False, "ADC", str(e))
        fixes.append("gcloud auth application-default login")
        return
    _line(True, "ADC", "token OK")
    try:
        p = rest.get(c, rest.base(cfg))
        if not _line(bool(p), "project", f"{cfg.gcp.project}" + (", Compute API enabled" if p else " not found")):
            fixes.append(f"set gcp.project in lab.yaml to an existing project (now {cfg.gcp.project})")
            return
        r = rest.get(c, f"{rest.base(cfg)}/regions/{cfg.gcp.region}")
        if not _line(bool(r), "region", cfg.gcp.region + (f" {r.get('status')}" if r else " not found")):
            fixes.append(f"set gcp.region in lab.yaml to a valid region (now {cfg.gcp.region})")
    except core.LabError as e:
        _line(False, "project", str(e).splitlines()[0])
        fixes.append(f"gcloud services enable compute.googleapis.com --project {cfg.gcp.project}"
                     if "compute.googleapis.com" in str(e) else
                     f"grant your account Compute Network Admin on project {cfg.gcp.project}")
    if cfg.vm:
        found = shutil.which("gcloud")
        print(f"  {core.OK if found else core.WARN} {'gcloud':<12} "
              + ("on PATH (vm: SSH through IAP)" if found else
                 "not on PATH: only the SSH into the Google VM needs it (install the gcloud CLI)"))


def run(c: core.Client, cfg: Config) -> int:
    fixes: list[str] = []
    azure(c, cfg, fixes)
    megaport(c, cfg, fixes)
    if cfg.gcp:
        google(c, cfg, fixes)
    print(core.RULE)
    if not fixes:
        print(f"  {core.OK} ready: python lab.py status")
        return 0
    print(f"  {core.FAIL} fix, then check again:")
    for f in fixes:
        print(f"    {f}")
    return 1
