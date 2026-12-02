"""multicloud-connectivity lab CLI: Azure ExpressRoute over a Megaport Cloud Router (MCR), into a
VNet or into Azure Virtual WAN. Raw ARM and Megaport REST, no Bicep, no az, no SDK.
Goal: the same MCR as the private hub between clouds (Google Cloud Partner Interconnect: circuit
--cloud google, link, gcplink).

Two scenarios (lab.yaml `scenario:`), same layer names:
  bgp    circuit -> link -> gateway -> connect: one ExpressRoute circuit, a Megaport MCR + VXCs,
         private peering, BGP to Microsoft, and a VNet behind it.
  vwan   vwan -> gateway -> circuit -> link -> connect -> routemap: the circuits land in vWAN hubs.
Google Cloud in both: circuit --cloud google -> link -> gcplink.

  python lab.py up vwan               # [vwan] RG, Virtual WAN, hubs (+ router up), spoke VNets + hub connections
  python lab.py up circuit --cloud azure
                                      # ExpressRoute circuits, provider Megaport (Azure bills from here)
  python lab.py up circuit --cloud google
                                      # Google VPC, subnet, Cloud Router (ASN 16550), disabled Partner
                                      #   attachment -> pairing key (free until activated)
                                      # --cloud azure,google: both; no --cloud: nothing is ordered
  python lab.py up link --cloud azure --yes
                                      # the MCR + VXCs for the clouds in --cloud (required), each of which
                                      #   must be ordered, else nothing is bought (Azure: Megaport builds
                                      #   the peering and BGP); billed hourly from the buy: --yes required
  python lab.py up link --cloud azure,google --router-only --yes
                                      # only the MCR, then stop: check it, then up link --cloud ... --yes
  python lab.py up gateway            # bgp: VNet + ExpressRoute virtual network gateway (~30-45 min)
                                      # vwan: ExpressRoute gateway in each hub (~20-30 min); billed hourly
  python lab.py up connect            # circuit -> gateway (bgp: VNet gateway, vwan: hub gateway)
  python lab.py up routemap           # [vwan] optional: route-maps on hub connections (first one ~30 min)
  python lab.py up gcplink --yes      # Google: activate the attachments up link connected, BGP peer ASN,
                                      #   wait BGP UP (Google bills from the activation: --yes required)
  One layer at a time (no `up all`): check each one before the next; `status` shows what comes next.
  python lab.py up <layer> --dry-run  # print each PUT / Megaport buy and its body, change nothing
  python lab.py up <layer> --watch    # repeat passes (with backoff) until one is clean
  python lab.py status                # one line per layer (deployed or not) + the next command
  python lab.py show                  # read back what exists (Azure, Megaport)
  python lab.py live                  # ARP, BGP summary and routes per link, from the Microsoft edge
  python lab.py down --yes            # connections, link, circuits (both scenarios, both clouds), then a
                                      #   leftovers audit; the ER gateways (and their VNet / vWAN) are kept
  python lab.py down --yes --force    # everything, gateways included
  python lab.py down link --yes       # one layer and every layer built on it (here: connect, gcplink, link)
  python lab.py down link --cloud google --yes
                                      # one cloud's side only (google: gcplink + its VXC; azure: connect,
                                      #   peerings + VXCs); the MCR stays while the other side uses it
  python lab.py down circuit --cloud google --yes
                                      # the same, then that cloud's circuits (google: attachment, Cloud
                                      #   Router, subnet, VPC); the other cloud's circuit is untouched
  python lab.py down gateway --yes    # only the circuit -> gateway relation; add --force to delete the gateway
  python lab.py leftovers             # what still exists (and bills) in Azure and at Megaport
"""

from __future__ import annotations

import argparse
import os
import sys
import time
from pathlib import Path

import requests

from labkit import arm, circuit, config, connect, gcp, gcplink, link, routemap, teardown, vnet, vwan
from labkit import megaport as mp
from labkit.config import Config, load

# Per scenario: layer -> up function, in deployment order. gateway / connect exist in both, and so
# does gcplink (Google Cloud over the same MCR; its circuit is `up circuit --cloud google`).
UP = {"vwan": {"vwan": vwan.up, "gateway": vwan.gateway_up, "circuit": circuit.up, "link": link.up,
               "connect": connect.up, "routemap": routemap.up, "gcplink": gcplink.up},
      "bgp": {"circuit": circuit.up, "link": link.up, "gateway": vnet.gateway_up, "connect": vnet.connect_up,
              "gcplink": gcplink.up}}
NEEDS = {"vwan": {"gateway": ["vwan"], "link": ["circuit"], "connect": ["gateway", "link"], "routemap": ["vwan"],
                  "gcplink": ["link"]},
         "bgp": {"link": ["circuit"], "connect": ["gateway", "link"], "gcplink": ["link"]}}
LAYERS = list(UP["vwan"])   # every layer name
PAID = {"link", "gcplink"}   # buy Megaport resources (billed hourly) / activate Google billing
KEEP = {"gateway", "vwan"}   # slow to rebuild: `down` keeps them (and their VNet / hubs) unless --force
CLOUD_OF = {"connect": "azure", "routemap": "azure", "gcplink": "google"}   # for down link|circuit --cloud
CIRCUIT_TITLE = "circuits of the clouds in --cloud: Azure ExpressRoute (Megaport), Google Partner attachment"
GCP_TITLES = {"gcplink": "Google attachments: activate, BGP peer ASN, BGP UP"}
TITLES = {"vwan": {"vwan": "Virtual WAN, hubs, spokes", "gateway": "ExpressRoute gateways in the hubs",
                   "circuit": CIRCUIT_TITLE,
                   "link": "Megaport MCR + VXCs for the ordered circuits, private peering, BGP",
                   "connect": "circuits -> hub gateways", "routemap": "route-maps on hub connections", **GCP_TITLES},
          "bgp": {"circuit": CIRCUIT_TITLE,
                  "link": "Megaport MCR + VXCs for the ordered circuits, private peering, BGP",
                  "gateway": "VNet + ExpressRoute virtual network gateway",
                  "connect": "circuits -> VNet gateway", **GCP_TITLES}}


def banner(text: str) -> None:
    print(f"\n{arm.RULE}\n  {text}\n{arm.RULE}")


def layer_table() -> str:
    out = []
    for scenario, layers in UP.items():
        out.append(f"scenario {scenario}, in deployment order:")
        out += [f"  {name:<10} {'needs ' + ', '.join(NEEDS[scenario][name]) if name in NEEDS[scenario] else ''}"
                for name in layers]
    return "\n".join(out) + "\n\nwhere am I / what's next: python lab.py status"


Probe = tuple[str, str, dict | None]   # resource id, api version, properties that must match
# or a callable returning None (deployed) or what's missing: the Google layers


def probes(c: arm.Client, cfg: Config, inv: tuple | None = None) -> dict[str, list]:
    """GETs that prove a layer is deployed, for the circuits ordered now (inv = circuit.ordered).
    An empty list (e.g. no route-maps, no Azure circuit ordered) means nothing to do."""
    az, gg = inv or circuit.ordered(c, cfg)
    hubs, circuits = config.hubs(cfg), [ci for ci, _ in az]
    atts = [a for a, _ in gg]

    def google_linked() -> str | None:
        for a, att in gg:
            vxc = link.google_vxc(c, cfg, a)
            if vxc is None or vxc.upper() not in mp.READY:
                return f"VXC {config.gcp_vxc_name(cfg, a)} {vxc or 'not found'} at Megaport"
            if att.get("state") not in ("PENDING_CUSTOMER", "ACTIVE"):
                return f"{config.gcp_attachment_name(cfg, a)} {att.get('state')}"
        return None

    out: dict[str, list] = {
        "vwan": [(vwan.vwan_id(c, cfg), vwan.API_NET, None)],
        "gateway": [(vwan.ergw_id(c, cfg, h), vwan.API_ERGW, None) for h in hubs if h.erGateway],
        "circuit": [lambda: None if az or gg else "nothing ordered"],
        "link": [google_linked] if gg else [],
        "connect": [(connect.erconn_id(c, cfg, ci), connect.API_ERCONN, None) for ci in circuits if ci.hub],
        "routemap": [(routemap.rm_id(c, cfg, m), routemap.API_RM, None) for m in config.route_maps(cfg)],
        "gcplink": [lambda: gcplink.probe(c, cfg, atts)] if atts else []}
    if cfg.scenario == "bgp":
        out["gateway"] = [(vnet.vnet_id(c, cfg), vwan.API_NET, None), (vnet.vgw_id(c, cfg), vwan.API_NET, None)] \
            if circuits else []
        out["connect"] = [(vnet.conn_id(c, cfg, ci), vwan.API_NET, None) for ci in circuits]
    for h in hubs:
        out["vwan"].append((vwan.hub_id(c, cfg, h), vwan.API_NET, {"routingState": "Provisioned"}))
        if h.spoke:
            out["vwan"].append((vwan.hvconn_id(c, cfg, h), vwan.API_NET, None))
    for ci in circuits:
        out["link"] += [(circuit.peering_id(c, cfg, ci), vwan.API_NET, None),
                        (circuit.circuit_id(c, cfg, ci), vwan.API_NET, {"serviceProviderProvisioningState": "Provisioned"})]
    return out


def probe_state(c: arm.Client, targets: list) -> str | None:
    """None when every probed resource exists, Succeeded and matches, else '<name> <state>'."""
    for t in targets:
        if callable(t):
            try:
                if bad := t():
                    return bad
            except arm.ArmError as e:
                return f"unreadable ({str(e).splitlines()[0][:120]})"
            continue
        rid, api, want = t
        r = arm.get(c, rid, api)
        name = rid.rsplit("/", 1)[-1]
        if not r:
            return f"{name} not found"
        if (s := arm.state(r) or "Succeeded").lower() != "succeeded":
            return f"{name} {s}"
        for k, v in (want or {}).items():
            if arm.state(r, k) != v:
                return f"{name} {k} {arm.state(r, k) or '-'}"
    return None


def region_drift(c: arm.Client, cfg: Config) -> list[str]:
    """Deployed resources whose region differs from lab.yaml: location is immutable, so the PUT
    would fail; the only way is down, then up in the new region."""
    norm = lambda s: s.replace(" ", "").lower()
    found = [("vwan", cfg.vwan.location, arm.get(c, vwan.vwan_id(c, cfg), vwan.API_NET))] if cfg.scenario == "vwan" else []
    found += [(f"hub {h.name}", h.location, arm.get(c, vwan.hub_id(c, cfg, h), vwan.API_NET)) for h in config.hubs(cfg)]
    found += [(f"circuit {ci.name}", circuit.location(cfg, ci), arm.get(c, circuit.circuit_id(c, cfg, ci), vwan.API_NET))
              for ci in config.circuits(cfg)]
    if cfg.scenario == "bgp":
        found.append(("vnet", cfg.vnet.location, arm.get(c, vnet.vnet_id(c, cfg), vwan.API_NET)))
    return [f"  {what} is deployed in {r['location']} but lab.yaml says {want}"
            for what, want, r in found if r and norm(r["location"]) != norm(want)]


def status(c: arm.Client, cfg: Config) -> None:
    inv = circuit.ordered(c, cfg)
    probe, done, nxt = probes(c, cfg, inv), {}, None
    hubs = f"hubs {', '.join(f'{h.name} {h.location}' for h in config.hubs(cfg))}" if cfg.scenario == "vwan" else ""
    banner(f"lab {cfg.namePrefix}, scenario {cfg.scenario}{': ' + hubs if hubs else ''}")
    print("  circuits:")
    circuit.report(cfg, *inv)
    print("  layers:")
    needs = NEEDS[cfg.scenario]
    for layer in UP[cfg.scenario]:
        if waits := [d for d in needs.get(layer, []) if not done.get(d)]:
            done[layer] = False
            print(f"  {arm.WAIT} {layer:<10} waits for {', '.join(waits)}")
            continue
        bad = probe_state(c, probe[layer])
        done[layer] = bad is None
        line = ("nothing to do" if not probe[layer] else "deployed") if bad is None else bad
        print(f"  {arm.OK if done[layer] else arm.WAIT} {layer:<10} {line}")
        if not done[layer] and nxt is None:
            nxt = layer
    cmd = "python lab.py" + (f" --env {cfg.env}" if cfg.env else "")
    print(arm.RULE)
    if nxt == "circuit":
        print(f"  next: {cmd} up circuit --cloud azure|google|azure,google --dry-run")
    elif any(x.get("state") == "DEFUNCT" for _, x in inv[1]):
        print(f"  next: {cmd} down circuit --cloud google --yes   # a Google attachment is DEFUNCT (pairing key used)")
    elif nxt == "link":
        have = ",".join(x for x, got in zip(circuit.CLOUDS, inv) if got)
        print(f"  next: {cmd} up link --cloud {have} --dry-run")
    else:
        print(f"  next: {cmd} up {nxt} --dry-run" if nxt else "  next: every layer is deployed (python lab.py live)")
    if drift := region_drift(c, cfg):
        print(f"  {arm.WARN} REGION MISMATCH:\n" + "\n".join(drift) + f"\n  -> {cmd} down --yes, then up again")


def check_needs(c: arm.Client, cfg: Config, layers: list[str]) -> None:
    """Stop before any change when a prerequisite layer is neither deployed nor part of this run."""
    probe, verdict, missing, needs = probes(c, cfg), {}, [], NEEDS[cfg.scenario]
    for layer in layers:
        todo, seen = list(needs.get(layer, [])), set()
        while todo:
            dep = todo.pop(0)
            if dep in seen or dep in layers:
                continue
            seen.add(dep)
            todo += needs.get(dep, [])
            if dep not in verdict:
                verdict[dep] = probe_state(c, probe[dep])
            if verdict[dep]:
                how = {"circuit": "circuit --cloud azure|google", "link": "link --cloud azure|google --yes"}.get(dep, dep)
                missing.append(f"  {layer} needs {dep} ({verdict[dep]}) -> python lab.py up {how}")
    if missing:
        raise arm.ArmError("prerequisites missing, nothing was changed:\n" + "\n".join(dict.fromkeys(missing)))


def dependents(layer: str) -> list[str]:
    """The layer plus every layer built on it, directly or not (vwan NEEDS: a superset of bgp's)."""
    out = {layer}
    while True:
        more = {x for x, deps in NEEDS["vwan"].items() if out & set(deps)} - out
        if not more:
            return [x for x in LAYERS if x in out]
        out |= more


def show(c: arm.Client, cfg: Config) -> None:
    if cfg.scenario == "vwan":
        vwan.show(c, cfg)
    circuit.show(c, cfg)
    gcp.show(c, cfg)
    link.show(c, cfg)
    if cfg.scenario == "vwan":
        connect.show(c, cfg)
        routemap.show(c, cfg)
    else:
        vnet.show(c, cfg)
    gcplink.show(c, cfg)


def reconcile(c: arm.Client, cfg: Config, layers: list[str], watch: bool, attempts: int) -> None:
    """One pass = every layer in order; every step is idempotent, so a pass after a failure
    resumes where the last one stopped. --watch repeats passes with backoff until one is clean."""
    for attempt in range(1, (attempts if watch else 1) + 1):
        try:
            for layer in layers:
                started = time.time()
                banner(f"up {layer}{' (dry-run)' if c.dry_run else ''}: {TITLES[cfg.scenario][layer]}")
                UP[cfg.scenario][layer](c, cfg)
                print(f"\n  {arm.OK} {layer} done in {(time.time() - started) / 60:.1f} min")
            if watch:
                print(f"  {arm.OK} converged on pass {attempt}")
            return
        except (arm.ArmError, requests.RequestException) as e:
            if not watch or attempt == attempts:
                raise
            pause = min(30 * 2 ** (attempt - 1), 300)
            print(f"  {arm.WARN} pass {attempt} failed: {str(e).splitlines()[0]}\n  {arm.WAIT} retrying in {pause}s",
                  file=sys.stderr)
            time.sleep(pause)


class _Tee:
    """Console output also goes to the run log."""
    def __init__(self, stream, log):
        self.stream, self.log = stream, log

    def write(self, s):
        self.stream.write(s)
        self.log.write(s)
        self.log.flush()
        return len(s)

    def flush(self):
        self.stream.flush()

    def __getattr__(self, name):
        return getattr(self.stream, name)


def start_logs(c: arm.Client, args: argparse.Namespace) -> Path:
    """logs/<time>-<command>.log = this run's console; logs/changes.jsonl = every change (ARM and
    Megaport), all runs. With --env, the same under logs/<env>/."""
    logs = Path(__file__).with_name("logs") / (args.env or "")
    logs.mkdir(parents=True, exist_ok=True)
    extra = getattr(args, "layers", None) or ([args.layer] if getattr(args, "layer", None) else [])
    c.run = time.strftime("%Y%m%d-%H%M%S") + "-" + "-".join([args.cmd, *extra])
    c.run += "-dry-run" if c.dry_run else ""
    c.journal = str(logs / "changes.jsonl")
    log = open(logs / f"{c.run}.log", "a", encoding="utf-8")
    log.write(f"# {time.strftime('%Y-%m-%d %H:%M:%S %z')}  python lab.py {' '.join(sys.argv[1:])}\n")
    sys.stdout, sys.stderr = _Tee(sys.stdout, log), _Tee(sys.stderr, log)
    return logs / f"{c.run}.log"


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", default=str(Path(__file__).with_name("lab.yaml")))
    ap.add_argument("--env", default="", help="apply lab.<env>.yaml over the config: a second, separate instance")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p_up = sub.add_parser("up", epilog=layer_table(), formatter_class=argparse.RawDescriptionHelpFormatter)
    p_up.add_argument("layers", nargs="*", metavar="layer", help="one or more layers (see below)")
    p_up.add_argument("--dry-run", action="store_true")
    p_up.add_argument("--watch", action="store_true", help="re-run passes until one succeeds")
    p_up.add_argument("--attempts", type=int, default=8, help="max passes with --watch")
    p_up.add_argument("--yes", action="store_true", help="confirm layers that buy provider resources (link)")
    p_up.add_argument("--router-only", action="store_true",
                      help="link: build the MCR and stop (no VXCs)")
    p_up.add_argument("--cloud", default="", help="circuit / link (required for both): azure, google or "
                                                  "azure,google")
    sub.add_parser("show")
    sub.add_parser("status")
    sub.add_parser("live")
    p_down = sub.add_parser("down")
    p_down.add_argument("layer", nargs="?", choices=list(LAYERS), help="this layer and those built on it "
                                                                         "(default: the whole lab)")
    p_down.add_argument("--yes", action="store_true", required=True)
    p_down.add_argument("--force", action="store_true",
                        help="also delete the ExpressRoute gateways and what holds them (VNet / vWAN hubs): "
                             "kept by default, they take 30-45 min to rebuild")
    p_down.add_argument("--dry-run", action="store_true")
    p_down.add_argument("--cloud", default="", help="down link / circuit: tear down one cloud's side (azure or google)")
    sub.add_parser("leftovers")
    args = ap.parse_args()
    args.clouds = tuple(dict.fromkeys(x for x in getattr(args, "cloud", "").lower().replace(" ", "").split(",") if x))
    if bad := [x for x in args.clouds if x not in circuit.CLOUDS]:
        print(f"lab.py --cloud: unknown {', '.join(bad)}; one or more of {', '.join(circuit.CLOUDS)}", file=sys.stderr)
        return 2
    if args.cmd == "up":
        if "all" in args.layers:
            print("lab.py up all is disabled: deploy one layer at a time and check it before the next.\n"
                  "  python lab.py status   # what is deployed and the next command\n\n" + layer_table(),
                  file=sys.stderr)
            return 2
        bad = [x for x in args.layers if x not in LAYERS]
        if bad or not args.layers:
            p_up.print_usage(sys.stderr)
            print(f"lab.py up: {'unknown layer ' + ', '.join(bad) if bad else 'which layer?'}\n\n{layer_table()}",
                  file=sys.stderr)
            return 2
        if (paid := PAID & set(args.layers)) and not (args.yes or args.dry_run):
            print(f"lab.py up {', '.join(paid)} buys Megaport resources or activates Google billing (billed hourly "
                  "until down). Check the plan first, then confirm:\n"
                  f"  python lab.py up {' '.join(args.layers)} --dry-run\n"
                  f"  python lab.py up {' '.join(args.layers)} --yes", file=sys.stderr)
            return 2
        if "circuit" in args.layers and not args.clouds:
            print("lab.py up circuit: nothing ordered, name the cloud(s):\n"
                  "  python lab.py up circuit --cloud azure          # ExpressRoute circuit (Azure bills from here)\n"
                  "  python lab.py up circuit --cloud google         # VPC, Cloud Router, disabled attachment (free)\n"
                  "  python lab.py up circuit --cloud azure,google", file=sys.stderr)
            return 2
        if "link" in args.layers and not args.clouds:
            print("lab.py up link: which cloud? Each one must be ordered (python lab.py status):\n"
                  "  python lab.py up link --cloud azure --yes          # MCR + VXCs to the ExpressRoute circuits\n"
                  "  python lab.py up link --cloud google --yes         # MCR + VXCs to the Google attachments\n"
                  "  python lab.py up link --cloud azure,google --yes", file=sys.stderr)
            return 2
        if args.clouds and not {"circuit", "link"} & set(args.layers):
            print("lab.py up --cloud applies to circuit and link only", file=sys.stderr)
            return 2
    if args.cmd == "down" and args.clouds and args.layer not in ("link", "circuit"):
        print("lab.py down --cloud applies to down link and down circuit only (one cloud's side; the MCR "
              "stays while the other side uses it)", file=sys.stderr)
        return 2

    try:
        cfg = load(args.config, args.env)
    except (KeyError, ValueError, FileNotFoundError) as e:
        print(f"{arm.FAIL} CONFIG {e}", file=sys.stderr)
        return 2
    if args.cmd == "up" and (other := [x for x in args.layers if x not in UP[cfg.scenario]]):
        print(f"{arm.FAIL} lab.yaml has scenario: {cfg.scenario}, whose layers are "
              f"{' -> '.join(UP[cfg.scenario])}; {', '.join(other)} belong(s) to scenario vwan.\n"
              "  set scenario: vwan in lab.yaml to build the Virtual WAN integration", file=sys.stderr)
        return 2
    clouds = args.clouds
    if args.cmd == "up" and "azure" in clouds and not config.circuits(cfg):
        print(f"{arm.FAIL} CONFIG --cloud azure: no enabled circuit in lab.yaml", file=sys.stderr)
        return 2
    if args.cmd == "up" and "google" in clouds and not config.gcp_attachments(cfg):
        print(f"{arm.FAIL} CONFIG --cloud google: no gcp: section with an enabled attachment in lab.yaml",
              file=sys.stderr)
        return 2
    if cfg.azureConfigDir:
        # az (and azure-identity, which runs az) read their login from this folder
        os.environ["AZURE_CONFIG_DIR"] = os.path.normpath(os.path.expanduser(cfg.azureConfigDir))
    c = arm.Client(subscription=cfg.subscriptionId, tenant=cfg.tenantId, dry_run=getattr(args, "dry_run", False),
                   router_only=getattr(args, "router_only", False), clouds=clouds)
    log = start_logs(c, args)
    if cfg.env:
        print(f"env: {cfg.env} (lab.yaml + lab.{cfg.env}.yaml), prefix {cfg.namePrefix}")
    try:
        return run(c, cfg, args)
    finally:
        print(f"log: {log.relative_to(Path(__file__).parent)} | changes: "
              f"{log.parent.relative_to(Path(__file__).parent).as_posix()}/changes.jsonl")


def run(c: arm.Client, cfg: Config, args: argparse.Namespace) -> int:
    try:
        arm.preflight(c)
        if args.cmd == "up":
            layers = [x for x in UP[cfg.scenario] if x in args.layers]
            if drift := region_drift(c, cfg):
                raise arm.ArmError("region mismatch, nothing was changed:\n" + "\n".join(drift)
                                   + "\n  -> python lab.py down --yes, then up again")
            check_needs(c, cfg, layers)
            reconcile(c, cfg, layers, args.watch and not c.dry_run, args.attempts)
        elif args.cmd == "show":
            show(c, cfg)
        elif args.cmd == "status":
            status(c, cfg)
        elif args.cmd == "live":
            circuit.live(c, cfg)
        elif args.cmd == "leftovers":
            return 1 if teardown.leftovers(c, cfg) else 0
        else:
            layers = dependents(args.layer) if args.layer else list(LAYERS)
            kept = [] if args.force else [x for x in layers if x in KEEP]
            layers = [x for x in layers if x not in kept]
            if c.clouds:   # down link|circuit --cloud X: drop the other cloud's layers built on it
                layers = [x for x in layers if CLOUD_OF.get(x, x) in c.clouds or x in ("link", "circuit")]
            banner(f"down{' (dry-run)' if c.dry_run else ''}: {', '.join(reversed(layers)) or 'nothing'}"
                   + (f"; kept: {', '.join(kept)} (--force to delete)" if kept else ""))
            teardown.down(c, cfg, layers)
            if not c.dry_run and not args.layer:
                arm.section("leftovers")
                keep_rgs = set() if args.force else {cfg.vwan.resourceGroup} | ({cfg.vnet.resourceGroup} if cfg.vnet else set())
                return 1 if teardown.leftovers(c, cfg, keep_rgs) else 0
    except arm.ArmError as e:
        print(f"\n{arm.FAIL} ERROR {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
