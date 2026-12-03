"""Layer providers: register the Azure resource providers lab.yaml lists, before any other layer.
Every `up` checks them first (lab.py probes): a missing one stops the run before any change,
instead of a 409 MissingSubscriptionRegistration halfway through a layer.
  GET  /subscriptions/{id}/providers/{ns}           registrationState
  POST /subscriptions/{id}/providers/{ns}/register  then poll until Registered (~1-5 min)
Registration is a free subscription setting shared with other workloads, so `down` leaves it alone."""

from __future__ import annotations

import time

from labkit import core
from labkit.azure import arm
from labkit.config import Config

API = "2021-04-01"


def _state(c: core.Client, ns: str) -> str:
    return (arm.get(c, f"/subscriptions/{c.subscription}/providers/{ns}", API) or {}).get("registrationState", "NotFound")


def missing(c: core.Client, cfg: Config) -> list[str]:
    return [f"{ns} {st}" for ns in cfg.providers if (st := _state(c, ns)) != "Registered"]


def probe(c: core.Client, cfg: Config) -> str | None:
    return ", ".join(m) if (m := missing(c, cfg)) else None


def up(c: core.Client, cfg: Config, timeout: int = 900) -> None:
    core.section(f"resource providers: {', '.join(cfg.providers)}")
    pending = [ns for ns in cfg.providers if _state(c, ns) != "Registered"]
    if not pending:
        print(f"  {core.OK} all {len(cfg.providers)} registered")
        return
    for ns in pending:
        arm.call(c, "POST", f"/subscriptions/{c.subscription}/providers/{ns}/register", API)
    if c.dry_run:
        return
    end = time.time() + timeout
    while pending:
        if time.time() > end:
            raise core.LabError(f"providers still registering after {timeout}s: {', '.join(pending)}; "
                                "re-run python lab.py up providers")
        time.sleep(10)
        pending = [ns for ns in pending if _state(c, ns) != "Registered"]
        print(f"  {core.WAIT} registering: {', '.join(pending) or 'done'}")


def show(c: core.Client, cfg: Config) -> None:
    print("[providers] " + ", ".join(f"{ns} {_state(c, ns)}" for ns in cfg.providers))
