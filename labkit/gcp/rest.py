"""Google Cloud REST (Compute Engine API v1): plain functions that take the run context (core.Client).

Same rules as azure/arm.py: every call printed as `GCP METHOD path -> status`, changes journaled (plane
"gcp"), --dry-run prints the bodies, POST never retried. The token comes from Application Default
Credentials (gcloud auth application-default login)."""

from __future__ import annotations

import time

import requests

from labkit import core
from labkit.config import Config

COMPUTE = "https://compute.googleapis.com/compute/v1"
SCOPE = "https://www.googleapis.com/auth/cloud-platform"
_cred = {}


class GcpError(core.LabError):
    pass


def _token() -> str:
    import google.auth
    import google.auth.exceptions
    import google.auth.transport.requests

    try:
        if "c" not in _cred:
            _cred["c"], _ = google.auth.default(scopes=[SCOPE])
        if not _cred["c"].valid:
            _cred["c"].refresh(google.auth.transport.requests.Request())
    except google.auth.exceptions.GoogleAuthError as e:
        raise GcpError(f"no Google token ({type(e).__name__}): gcloud auth application-default login") from e
    return _cred["c"].token


def base(cfg: Config) -> str:
    return f"projects/{cfg.gcp.project}"


def regional(cfg: Config, kind: str, name: str = "") -> str:
    return f"{base(cfg)}/regions/{cfg.gcp.region}/{kind}" + (f"/{name}" if name else "")


def call(c: core.Client, method: str, path: str, body: dict | None = None, ok404: bool = False,
         quiet: bool = False) -> dict | None:
    """path is relative to compute/v1 (or a full selfLink). Writes return the Operation (None in
    dry-run); 404 returns None with ok404; raises GcpError on >= 400."""
    url = path if path.startswith("https://") else f"{COMPUTE}/{path}"
    short = url.removeprefix(COMPUTE + "/")
    if c.dry_run and method != "GET":
        print(f"  {core.DO} [dry-run] GCP {method} {short}")
        if body is not None:
            print(core.dump(body))
        return None
    for attempt in range(core.RETRIES):
        last = attempt == core.RETRIES - 1 or method == "POST"
        try:
            r = requests.request(method, url, json=body, timeout=(10, 120),
                                 headers={"Authorization": f"Bearer {_token()}"})
        except (requests.ConnectionError, requests.Timeout) as e:
            if last:
                raise GcpError(f"GCP {method} {short}: {type(e).__name__}; re-run, every step is idempotent") from e
            time.sleep(2 ** attempt)
            continue
        if r.status_code in core.RETRY_STATUS and not last:
            print(f"  {core.WARN} GCP {method} {r.status_code}, retrying")
            time.sleep(min(2 ** (attempt + 2), 60))
            continue
        break
    core.record(c, "gcp", method, short, r.status_code)
    if not quiet:
        print(f"  {core.FAIL if r.status_code >= 400 else core.DO} GCP {method} {short} -> {r.status_code}")
    if r.status_code == 404 and ok404:
        return None
    if r.status_code >= 400:
        hint = ""
        if "SERVICE_DISABLED" in r.text or "has not been used in project" in r.text:
            hint = f"\n  -> gcloud services enable compute.googleapis.com --project {cfg_project(url)}"
        raise GcpError(f"GCP {method} {short} -> {r.status_code}\n{r.text[:1500]}{hint}")
    return r.json() if r.text.strip() else {}


def cfg_project(url: str) -> str:
    parts = url.split("/projects/")
    return parts[1].split("/")[0] if len(parts) > 1 else "the project"


def get(c: core.Client, path: str) -> dict | None:
    return call(c, "GET", path, ok404=True, quiet=True)


def wait(c: core.Client, op: dict | None, timeout: int = 600) -> None:
    """Compute Operation: poll its selfLink until DONE, raise on error."""
    if not op:
        return
    start = time.time()
    while op.get("status") != "DONE":
        if time.time() - start > timeout:
            raise GcpError(f"{op['name']} not done after {timeout}s")
        time.sleep(2)
        op = call(c, "GET", op["selfLink"], quiet=True)
    target = op.get("targetLink", "").rsplit("/", 1)[-1]
    if "error" in op:
        errs = "; ".join(f"{e.get('code')} {e.get('message')}" for e in op["error"].get("errors", []))
        raise GcpError(f"{op.get('operationType')} {target} failed: {errs}")
    print(f"  {core.OK} {op.get('operationType')} {target} done in {time.time() - start:.0f}s")


def ensure(c: core.Client, collection: str, name: str, body: dict) -> dict | None:
    """GET, else POST {collection} and wait. Google resources are mostly immutable: an existing one is
    reused as is (differences are reported by the caller, not patched)."""
    cur = get(c, f"{collection}/{name}")
    if cur:
        print(f"  {core.OK} exists {name}")
        return cur
    wait(c, call(c, "POST", collection, {"name": name, **body}))
    return get(c, f"{collection}/{name}") if not c.dry_run else None


def delete(c: core.Client, path: str) -> None:
    if not get(c, path):
        print(f"  {core.OK} absent {path.rsplit('/', 1)[-1]}")
        return
    wait(c, call(c, "DELETE", path))
