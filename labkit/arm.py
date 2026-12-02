"""ARM REST, Go style: one struct (Client) and plain functions that take it.

Every call is printed as METHOD path -> status, so the output reads like the wire.
Long-running operations are waited on in one place, the way azure-core does it:
poll Azure-AsyncOperation for status, then GET the resource for its final state.
"""

from __future__ import annotations

import base64
import json
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Callable, Iterable

import requests

ARM = "https://management.azure.com"
_OK = {"succeeded"}
_FAILED = {"failed", "canceled", "cancelled"}
RETRY_STATUS = {429, 500, 502, 503, 504}
RETRIES = 6

# Console markers, same as the original scripts: done/exists, change on the wire, waiting, warning, failed.
OK, DO, WAIT, WARN, FAIL = "✓", "⚡", "·", "!", "✗"
RULE = "─" * 64


def section(title: str) -> None:
    """── title ─────── : one per step, so a long run reads as a list of steps."""
    print(f"\n── {title} {'─' * max(4, 60 - len(title))}")
# POSTs that read rather than change: kept out of the change journal
_READ_POST = re.compile(r"/(list\w*|get\w*|arpTables/\w+|routeTables\w*/\w+|effectiveRoutes)$", re.I)


class ArmError(Exception):
    pass


@dataclass
class Client:
    """Safe to share across threads: one HTTP session per thread, token cache under a lock."""
    subscription: str
    tenant: str | None = None   # tokens are requested for this tenant, whatever the az default is
    dry_run: bool = False
    router_only: bool = False     # up link: stop once the Cloud Router / MCR is ready (no links)
    clouds: tuple = ()            # up circuit --cloud: which circuits to order (azure, google)
    credential: object = None
    tokens: dict = field(default_factory=dict)
    lock: threading.Lock = field(default_factory=threading.Lock)
    local: threading.local = field(default_factory=threading.local)
    journal: str | None = None    # JSONL file: one line per change (PUT/PATCH/DELETE/changing POST)
    run: str = ""                 # run id written on every journal line


def record(c: Client, plane: str, method: str, target: str, status: int, api: str = "") -> None:
    """Append one change to c.journal; reads, read-only POSTs and dry-runs are skipped."""
    if not c.journal or c.dry_run or method == "GET" or (method == "POST" and _READ_POST.search(target)):
        return
    result = ("absent" if method == "DELETE" and status == 404 else "failed" if status >= 400
              else "deleted" if method == "DELETE" else "created" if status == 201 else "accepted" if status == 202
              else "updated" if method in ("PUT", "PATCH") else "done")
    line = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "run": c.run, "tenant": c.tenant,
            "subscription": c.subscription, "plane": plane, "method": method, "target": target,
            **({"api": api} if api else {}), "status": status, "result": result}
    with c.lock, open(c.journal, "a", encoding="utf-8") as f:
        f.write(json.dumps(line) + "\n")


def _session(c: Client, fresh: bool = False) -> requests.Session:
    if fresh or not hasattr(c.local, "session"):
        if hasattr(c.local, "session"):
            c.local.session.close()
        c.local.session = requests.Session()
    return c.local.session


def token(c: Client, scope: str = f"{ARM}/.default") -> str:
    with c.lock:
        cached = c.tokens.get(scope)
        if cached and cached[1] - 120 > time.time():
            return cached[0]
        if c.credential is None:
            if c.tenant and not _profile_has_tenant(c.tenant):
                raise ArmError(f"az profile {profile()} has no login for tenant {c.tenant}. Fix azureConfigDir "
                               f"in lab.local.yaml or run az login --tenant {c.tenant}")
            from azure.identity import DefaultAzureCredential

            c.credential = DefaultAzureCredential(exclude_interactive_browser_credential=True,
                                                  additionally_allowed_tenants=["*"])
        try:
            t = c.credential.get_token(scope, tenant_id=c.tenant) if c.tenant else c.credential.get_token(scope)
        except Exception as e:
            raise ArmError(f"no token for tenant {c.tenant} ({type(e).__name__}). Sign in to it in this az "
                           f"profile ({profile()}): az login --tenant {c.tenant}") from e
        c.tokens[scope] = (t.token, t.expires_on)
        return t.token


def each(fn: Callable, items: Iterable, workers: int = 8) -> None:
    """fn(item) for every item, concurrently: a goroutine per item plus a WaitGroup.
    Every item runs to the end; then the first error is raised and the others printed."""
    items = list(items)
    if len(items) < 2:
        for i in items:
            fn(i)
        return
    with ThreadPoolExecutor(min(workers, len(items))) as ex:
        futures = [ex.submit(fn, i) for i in items]
    errors = [f.exception() for f in futures if f.exception()]
    for e in errors[1:]:
        print(f"  {WARN} also failed: {str(e).splitlines()[0]}")
    if errors:
        raise errors[0]


def parallel(*jobs: Callable[[], object]) -> None:
    """Run independent no-argument functions concurrently; same error rules as each()."""
    each(lambda job: job(), jobs)


def rg_id(c: Client, rg: str) -> str:
    return f"/subscriptions/{c.subscription}/resourceGroups/{rg}"


def res_id(c: Client, rg: str, rtype: str, name: str) -> str:
    """rtype like 'Microsoft.Network/virtualHubs'; name may be 'parent/child/grandchild'."""
    return f"{rg_id(c, rg)}/providers/{rtype}/{name}"


def _short(c: Client, path: str) -> str:
    return path.replace(f"/subscriptions/{c.subscription}", "")


def call(c: Client, method: str, path: str, api: str, body: dict | None = None,
         ok404: bool = False, quiet: bool = False) -> requests.Response | None:
    """One HTTP request. Returns None in dry-run for writes; raises ArmError on >= 400."""
    if c.dry_run and method != "GET":
        print(f"  {DO} [dry-run] {method} {_short(c, path)}?api-version={api}")
        if body is not None:
            print("    " + json.dumps(body, indent=2).replace("\n", "\n    "))
        return None
    r = _send(c, method, f"{ARM}{path}?api-version={api}",
              None if body is None else json.dumps(body))
    record(c, "arm", method, path, r.status_code, api)
    if not quiet:
        mark = OK if method == "DELETE" and r.status_code == 404 else FAIL if r.status_code >= 400 else DO
        print(f"  {mark} {method} {_short(c, path)} -> {r.status_code}"
              + (" (already absent)" if mark == OK else ""))
    if r.status_code == 404 and ok404:
        return r
    if r.status_code >= 400:
        raise ArmError(f"{method} {_short(c, path)} -> {r.status_code}\n{r.text[:1500]}")
    return r


def _send(c: Client, method: str, url: str, data: str | None = None) -> requests.Response:
    """Idle pooled connections get reset (WinError 10054) during long waits, and ARM
    returns transient 429/5xx. PUT, GET and DELETE are idempotent in ARM, so retry them;
    POST is not retried."""
    for attempt in range(RETRIES):
        last = attempt == RETRIES - 1 or method == "POST"
        try:
            r = _session(c).request(method, url, data=data, timeout=120, headers={
                "Authorization": f"Bearer {token(c)}", "Content-Type": "application/json"})
        except (requests.ConnectionError, requests.Timeout):
            if last:
                raise
            _session(c, fresh=True)
            time.sleep(2 ** attempt)
            continue
        if r.status_code not in RETRY_STATUS or last:
            return r
        print(f"  {WARN} {method} {r.status_code}, retrying")
        time.sleep(int(r.headers.get("Retry-After", min(2 ** (attempt + 2), 60))))
    raise AssertionError("unreachable")


def decode(r: requests.Response) -> dict:
    if not r.content:
        return {}
    return json.loads(r.content.decode("utf-8-sig"))


def get(c: Client, path: str, api: str) -> dict | None:
    r = call(c, "GET", path, api, ok404=True, quiet=True)
    return None if r.status_code == 404 else decode(r)


def put(c: Client, path: str, api: str, body: dict, timeout: int = 1800) -> dict:
    """Create or update, then block until provisioningState is terminal."""
    r = call(c, "PUT", path, api, body)
    if r is None:
        return {}
    op = r.headers.get("Azure-AsyncOperation")
    if op:
        _poll(c, op, path, timeout)
    return wait(c, path, api, timeout)


def ensure(c: Client, path: str, api: str, body: dict, timeout: int = 1800) -> dict:
    """PUT only if missing or not Succeeded. For resources where a re-PUT is a slow no-op
    (hubs, gateways) or would reset state set elsewhere (connections carrying a route-map)."""
    cur = get(c, path, api)
    if cur and cur.get("properties", {}).get("provisioningState", "").lower() == "succeeded":
        print(f"  {OK} exists {path.rsplit('/', 1)[-1]}")
        return cur
    return put(c, path, api, body, timeout)


def ensure_rg(c: Client, rg: str, location: str, tags: dict, api: str = "2022-09-01") -> dict:
    """Create the RG only if missing. An RG's location is immutable (re-PUT elsewhere -> 409
    InvalidResourceGroupLocation) but only holds its metadata: resources inside may live in any
    region, so an existing RG is reused wherever it is, never deleted to be moved."""
    path = rg_id(c, rg)
    cur = get(c, path, api)
    if cur:
        where = cur.get("location", "")
        note = f" (RG metadata in {where}, resources go to {location})" if where != location else ""
        print(f"  {OK} exists {rg}{note}")
        return cur
    return put(c, path, api, {"location": location, "tags": tags})


def post(c: Client, path: str, api: str, body: dict | None = None) -> dict:
    r = call(c, "POST", path, api, body if body is not None else {})
    return {} if r is None else decode(r)


def post_async(c: Client, path: str, api: str, timeout: int = 300) -> dict:
    """POST that answers 202 + Location (circuit ARP / route tables); the Location GET
    returns 202 until the result is ready, then 200 with it."""
    r = call(c, "POST", path, api, {}, quiet=True)
    if r is None:
        return {}
    loc = r.headers.get("Location")
    if r.status_code == 200 or not loc:
        return decode(r)
    deadline = time.time() + timeout
    while time.time() < deadline:
        time.sleep(min(max(int(r.headers.get("Retry-After", 5)), 2), 15))
        r = _send(c, "GET", loc)
        if r.status_code >= 400:
            raise ArmError(f"poll POST {_short(c, path)} -> {r.status_code}\n{r.text[:1500]}")
        if r.status_code == 200:
            return decode(r)
    raise ArmError(f"POST {_short(c, path)}: no result after {timeout}s")


def delete(c: Client, path: str, api: str, timeout: int = 3600) -> None:
    """DELETE, follow the async status URL, then GET until 404."""
    r = call(c, "DELETE", path, api, ok404=True)
    if r is None or r.status_code == 404:
        return
    op = r.headers.get("Azure-AsyncOperation") or r.headers.get("Location")
    if op and r.status_code not in (200, 204):
        _poll(c, op, f"DELETE {path}", timeout)
    deadline = time.time() + timeout
    while get(c, path, api) is not None:
        if time.time() > deadline:
            raise ArmError(f"{_short(c, path)} still exists {timeout}s after DELETE")
        time.sleep(10)


def state(res: dict | None, prop: str = "provisioningState") -> str:
    return str(((res or {}).get("properties") or {}).get(prop) or "")


def wait(c: Client, path: str, api: str, timeout: int = 1800, prop: str = "provisioningState",
         want: str = "Succeeded") -> dict:
    """GET until properties[prop] is want (provisioningState: resources without one count as done)."""
    deadline, last = time.time() + timeout, ""
    while True:
        res = get(c, path, api) or {}
        default = ("Succeeded" if res else "Missing") if prop == "provisioningState" else ("" if res else "Missing")
        s = str(res.get("properties", {}).get(prop) or default)
        if s.lower() == want.lower():
            return res
        if s.lower() in _FAILED:
            raise ArmError(f"{_short(c, path)} {prop}={s}\n{json.dumps(res)[:1500]}")
        if time.time() > deadline:
            raise ArmError(f"{_short(c, path)} {prop} still {s} after {timeout}s")
        if s != last:
            print(f"  {WAIT} {path.rsplit('/', 1)[-1]}: {prop} {s}")
            last = s
        time.sleep(15)


def _poll(c: Client, url: str, label: str, timeout: int) -> None:
    deadline, last = time.time() + timeout, ""
    while time.time() < deadline:
        r = _send(c, "GET", url)
        if r.status_code >= 400:
            raise ArmError(f"poll {label} -> {r.status_code}\n{r.text[:1500]}")
        status = decode(r).get("status") or ("InProgress" if r.status_code == 202 else "Succeeded")
        if status.lower() in _FAILED:
            raise ArmError(f"{label} {status}: {r.text[:1500]}")
        if status.lower() in _OK:
            return
        if status != last:
            print(f"  {WAIT} {label.rsplit('/', 1)[-1]}: {status}")
            last = status
        time.sleep(min(max(int(r.headers.get("Retry-After", 10)), 5), 30))
    raise ArmError(f"{label} not finished after {timeout}s")


def claims(c: Client) -> dict:
    """Claims of the signed-in caller's ARM token: oid (object ID), tid (tenant)."""
    payload = token(c).split(".")[1]
    return json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))


def profile() -> str:
    """The az CLI config folder in use: AZURE_CONFIG_DIR switches between tenants' logins."""
    return os.environ.get("AZURE_CONFIG_DIR") or os.path.join("~", ".azure")


def _profile_has_tenant(tenant: str) -> bool:
    """Local read of azureProfile.json. Asking az for a token in a tenant this profile never
    signed in to opens an interactive Windows sign-in (WAM) instead of failing."""
    f = os.path.join(os.path.expanduser(profile()), "azureProfile.json")
    try:
        with open(f, encoding="utf-8-sig") as fh:
            subs = json.load(fh).get("subscriptions", [])
    except (OSError, ValueError):
        return True
    return any(s.get("tenantId") == tenant for s in subs)


def preflight(c: Client) -> None:
    """Stop before any change unless the token is for c.tenant and c.subscription lives there."""
    tid = claims(c).get("tid")
    if tid != c.tenant:
        raise ArmError(f"token is for tenant {tid}, the lab expects {c.tenant}. In profile {profile()}: "
                       f"az login --tenant {c.tenant}")
    try:
        s = get(c, f"/subscriptions/{c.subscription}", "2022-12-01")
    except ArmError:
        s = None
    if not s or s.get("tenantId") != c.tenant:
        raise ArmError(f"subscription {c.subscription} not visible in tenant {c.tenant} "
                       f"(profile {profile()}); check lab.local.yaml / AZURE_SUBSCRIPTION_ID")
    print(RULE)
    print(f"  {OK} tenant       {c.tenant}\n  {OK} subscription {s.get('displayName')} ({c.subscription})\n"
          f"  {OK} az profile   {profile()}")
    print(RULE)
