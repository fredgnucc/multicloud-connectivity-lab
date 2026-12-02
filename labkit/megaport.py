"""Megaport REST, same rules as arm.py: every call printed as `MP METHOD path -> status`, changes
journaled (plane "megaport"), --dry-run prints POST bodies, POST never retried (a retried buy can
order a second MCR or VXC).

Auth is OAuth2 client credentials: the API key + secret from portal.megaport.com (Tools > API Key
Generator) buy a bearer token, cached until it expires. Staging (api-staging.megaport.com) takes
its own keys and bills nothing, which is where to try an order first."""

from __future__ import annotations

import json
import os
import threading
import time
from dataclasses import dataclass, field
from urllib.parse import urlparse

import requests

from labkit import arm
from labkit.config import Config

AUTH = {"api.megaport.com": "https://auth-m2m.megaport.com/oauth2/token",
        "api-staging.megaport.com": "https://auth-m2m-staging.megaport.com/oauth2/token"}
READY = ("CONFIGURED", "LIVE")
GONE = ("DECOMMISSIONED", "CANCELLED")


class MpError(arm.ArmError):
    pass


@dataclass
class Client:
    arm: arm.Client               # dry-run flag and change journal are shared with ARM
    key: str
    secret: str
    endpoint: str
    token: str = ""
    expiry: float = 0.0
    lock: threading.Lock = field(default_factory=threading.Lock)
    local: threading.local = field(default_factory=threading.local)


def client(c: arm.Client, cfg: Config) -> Client:
    if not (cfg.megaportKey and cfg.megaportSecret):
        raise MpError("no Megaport API key: set megaportKey and megaportSecret in lab.local.yaml "
                      "(see lab.local.example.yaml) or MEGAPORT_ACCESS_KEY / MEGAPORT_SECRET_KEY")
    endpoint = cfg.megaport.endpoint.rstrip("/")
    if urlparse(endpoint).hostname not in AUTH:
        raise MpError(f"lab.yaml: megaport.endpoint {endpoint}: use one of "
                      f"{', '.join('https://' + h for h in AUTH)}")
    return Client(c, cfg.megaportKey, cfg.megaportSecret, endpoint)


def _session(m: Client, fresh: bool = False) -> requests.Session:
    if fresh or not hasattr(m.local, "session"):
        m.local.session = requests.Session()
    return m.local.session


def _token(m: Client) -> str:
    with m.lock:
        if m.token and time.time() < m.expiry - 60:
            return m.token
        url = AUTH[urlparse(m.endpoint).hostname]
        # form-encoded grant_type, client ID:secret as Basic auth (Megaport API docs, "Generate Access Token")
        r = requests.post(url, data={"grant_type": "client_credentials"}, auth=(m.key, m.secret), timeout=(10, 60))
        if r.status_code >= 400:
            src = "MEGAPORT_ACCESS_KEY env var" if os.environ.get("MEGAPORT_ACCESS_KEY") else \
                "megaportKey in lab.local.yaml"
            raise MpError(f"MP token -> {r.status_code}: Megaport rejects the API key ({src}, "
                          f"{m.key[:4]}...{len(m.key)} chars) for {m.endpoint}. Staging and production keys "
                          "differ; create one in the portal (Tools > API Key Generator).\n" + r.text[:300])
        j = r.json()
        m.token, m.expiry = j["access_token"], time.time() + int(j.get("expires_in") or 3600)
        return m.token


def call(m: Client, method: str, path: str, body=None, ok404: bool = False, quiet: bool = False):
    """One request. Returns the response's `data` ({} when empty), None in dry-run for writes and
    on 404 with ok404; raises MpError on >= 400."""
    if m.arm.dry_run and method != "GET":
        print(f"  {arm.DO} [dry-run] MP {method} {path}")
        if body is not None:
            print("    " + json.dumps(body, indent=2).replace("\n", "\n    "))
        return None
    for attempt in range(arm.RETRIES):
        last = attempt == arm.RETRIES - 1 or method == "POST"
        try:
            r = _session(m).request(method, m.endpoint + path, json=body, timeout=(10, 120), headers={
                "Authorization": f"Bearer {_token(m)}", "Accept": "application/json"})
        except (requests.ConnectionError, requests.Timeout) as e:
            if last:
                raise MpError(f"MP {method} {path}: {type(e).__name__}; re-run, every step is idempotent") from e
            _session(m, fresh=True)
            time.sleep(2 ** attempt)
            continue
        if r.status_code in arm.RETRY_STATUS and not last:
            print(f"  {arm.WARN} MP {method} {r.status_code}, retrying")
            time.sleep(int(r.headers.get("Retry-After", min(2 ** (attempt + 2), 60))))
            continue
        break
    arm.record(m.arm, "megaport", method, path, r.status_code)
    if not quiet:
        print(f"  {arm.FAIL if r.status_code >= 400 else arm.DO} MP {method} {path} -> {r.status_code}")
    if r.status_code == 401:
        m.token = ""
    if r.status_code == 404 and ok404:
        return None
    if r.status_code >= 400:
        raise MpError(f"MP {method} {path} -> {r.status_code}\n{r.text[:1500]}")
    j = r.json() if r.text.strip() else {}
    return j.get("data", j) if isinstance(j, dict) else j


def get(m: Client, path: str, ok404: bool = False):
    return call(m, "GET", path, ok404=ok404, quiet=True)


def buy(m: Client, design: list[dict]) -> list[dict] | None:
    """One order (MCR, or VXCs on an MCR): billing starts here."""
    return call(m, "POST", "/v4/networkdesign/buy", {"networkDesign": design, "discountCodes": []})


def cancel(m: Client, uid: str, label: str) -> None:
    """CANCEL_NOW: billing stops now (MCRs only take this one); 202 = an approval was requested instead."""
    if m.arm.dry_run:
        print(f"  {arm.DO} [dry-run] MP POST /v3/product/{uid}/action/CANCEL_NOW ({label})")
        return
    r = call(m, "POST", f"/v3/product/{uid}/action/CANCEL_NOW", ok404=True)
    if r is None:
        print(f"  {arm.OK} {label} already gone")


def alive(x: dict) -> bool:
    return str(x.get("provisioningStatus") or "").upper() not in GONE


def products(m: Client) -> list[dict]:
    return [x for x in get(m, "/v2/products") or [] if alive(x)]


def mcrs(m: Client) -> list[dict]:
    return [x for x in products(m) if str(x.get("productType")).upper() == "MCR2"]


def mcr(m: Client, name: str) -> dict | None:
    return next((x for x in mcrs(m) if x.get("productName") == name), None)


def vxcs(x: dict) -> list[dict]:
    return [v for v in x.get("associatedVxcs") or [] if alive(v)]


def product(m: Client, uid: str) -> dict | None:
    return get(m, f"/v2/product/{uid}", ok404=True)


def asn(x: dict) -> int:
    return int(((x.get("resources") or {}).get("virtual_router") or {}).get("mcrAsn") or 0)


def azure_ports(m: Client, service_key: str) -> dict:
    """The Azure ports behind a service key: {megaports: [{productUid, type, vxc, locationId, ...}], ...}."""
    return get(m, f"/v2/secure/azure/{service_key}") or {}


def locations(m: Client) -> list[dict]:
    return get(m, "/v3/locations") or []


def wait(m: Client, uid: str, label: str, want: tuple[str, ...], timeout: int) -> dict:
    """Poll a product until its provisioningStatus is in want (a 404 counts as GONE)."""
    deadline, last = time.time() + timeout, ""
    while True:
        x = product(m, uid)
        s = str((x or {}).get("provisioningStatus") or "DECOMMISSIONED").upper()
        if s in want:
            print(f"  {arm.OK} {label}: {s}")
            return x or {}
        if time.time() > deadline:
            raise MpError(f"{label} still {s} after {timeout}s; check it in portal.megaport.com, then re-run "
                          "(existing products are reused)")
        if s != last:
            print(f"  {arm.WAIT} {label}: {s}")
            last = s
        time.sleep(15)
