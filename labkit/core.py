"""What every cloud package shares: the run context (Client), the change journal, console markers,
concurrency helpers and the base error. Go style: one struct and plain functions that take it.

labkit/azure, labkit/gcp and labkit/megaport each print their calls as `[PLANE] METHOD path -> status`,
honour Client.dry_run, journal their changes through record(), and raise a LabError subclass."""

from __future__ import annotations

import json
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Callable, Iterable

RETRY_STATUS = {429, 500, 502, 503, 504}
RETRIES = 6

# Console markers: done/exists, change on the wire, waiting, warning, failed.
OK, DO, WAIT, WARN, FAIL = "✓", "⚡", "·", "!", "✗"
RULE = "─" * 64

# POSTs that read rather than change: kept out of the change journal
_READ_POST = re.compile(r"/(list\w*|get\w*|arpTables/\w+|routeTables\w*/\w+|effectiveRoutes)$", re.I)


class LabError(Exception):
    """Any failure lab.py reports as ERROR (ArmError, MpError, GcpError are subclasses)."""


@dataclass
class Client:
    """One run. Safe to share across threads: one HTTP session per thread, token cache under a lock."""
    subscription: str
    tenant: str | None = None   # ARM tokens are requested for this tenant, whatever the az default is
    dry_run: bool = False
    router_only: bool = False     # up link: stop once the MCR is ready (no VXC)
    clouds: tuple = ()            # --cloud: which clouds' circuits / links (azure, google)
    credential: object = None     # azure-identity credential (azure/arm.py)
    tokens: dict = field(default_factory=dict)
    lock: threading.Lock = field(default_factory=threading.Lock)
    local: threading.local = field(default_factory=threading.local)
    journal: str | None = None    # JSONL file: one line per change (PUT/PATCH/DELETE/changing POST)
    run: str = ""                 # run id written on every journal line


def section(title: str) -> None:
    """── title ─────── : one per step, so a long run reads as a list of steps."""
    print(f"\n── {title} {'─' * max(4, 60 - len(title))}")


def banner(text: str) -> None:
    print(f"\n{RULE}\n  {text}\n{RULE}")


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


def dump(body) -> str:
    """A request body as printed by --dry-run."""
    return "    " + json.dumps(body, indent=2).replace("\n", "\n    ")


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
