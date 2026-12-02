# multicloud-connectivity-lab

Private, end-to-end connectivity between clouds through one **Megaport Cloud Router (MCR)**, built
with raw ARM, Google Compute and Megaport REST from one config file. Each layer is one command, idempotent,
printable with `--dry-run`, and removable in safe order with `down`.

**Azure ExpressRoute** over Megaport, into a VNet or a Virtual WAN, and **Google Cloud Partner
Interconnect** on the same MCR, so Azure and GCP route to each other privately, with no internet and
no VPN. Both sides were run live in Zurich (Megaport Digital Realty ZUR1, Google `europe-west6`).

![Overview: Azure, Megaport MCR, Google Cloud](docs/images/multicloud-connectivity-overview.png)

| Diagram | What it shows |
|---|---|
| [Overview](docs/images/multicloud-connectivity-overview.png) | every resource from the VNet to the VPC, who learns which prefix |
| [BGP and layer 2](docs/images/multicloud-connectivity-bgp.png) | the two eBGP sessions on the MCR: ASNs, addresses, VLANs, who configures what, when each comes up |
| [Workflow](docs/images/multicloud-connectivity-workflow.png) | `up`, one step at a time, and which step starts which bill |
| [Teardown](docs/images/multicloud-connectivity-teardown.png) | `down`, per cloud, in 3 steps |

```
 Azure VNet / vWAN ── ER gateway ══ circuit (MSEE, AS 12076) ══ VXC ══╗
                                                                     MCR (AS 65041, Megaport ZUR1)
 GCP VPC (europe-west6) ── Cloud Router (AS 16550) ══ VLAN attachment ══ VXC ══╝
```

| Azure | Google Cloud | Megaport |
|---|---|---|
| ExpressRoute circuit + service key | Partner Interconnect VLAN attachment + pairing key | VXC to the cloud port |
| MSEE, private peering, BGP AS 12076 | Cloud Router, BGP AS 16550 | MCR BGP sessions |
| ER gateway + connection to the VNet | nothing extra: the attachment lands on the VPC | – |
| circuit Provisioned by the provider | attachment `PENDING_CUSTOMER`, then activated by you (`adminEnabled`) | – |
| primary / secondary link | two attachments in two edge availability domains | one VXC each |

## Scenarios (Azure side)

`scenario:` in `lab.yaml`:

- **`bgp`** (default): circuit, MCR + VXC, private peering and BGP to Microsoft, and a VNet behind an
  ExpressRoute virtual network gateway. `live` shows the routes from the Microsoft edge.
- **`vwan`**: the same circuit and link, plus a Virtual WAN, hubs, spoke VNets, ER gateways, ER
  connections and optional route-maps.

Moving from `bgp` to `vwan` keeps the circuit and link: `down gateway --yes --force`, set
`scenario: vwan`, then `up vwan`, `up gateway`, `up connect`.

## Files

| File | What |
|---|---|
| `lab.yaml` | Single source of truth: VNet / vWAN, hubs, MCRs, circuits, Megaport settings, route-maps (referenced by name) |
| `lab.local.yaml` | Git-ignored: tenantId, subscriptionId, azureConfigDir, megaportKey/Secret (copy `lab.local.example.yaml`) |
| `lab.py` | The CLI (usage in its docstring: `python lab.py -h`) |
| `labkit/config.py` | `lab.yaml` → dataclasses, `check()` before any call, every resource name |
| `labkit/arm.py` | ARM client: retries 429/5xx, LRO polling, change journal |
| `labkit/megaport.py` | Megaport client: OAuth (key + secret), buy / CANCEL_NOW / wait; POST never retried |
| `labkit/circuit.py` | Layer `circuit` (`--cloud azure|google`), the ordered-circuit inventory, `live` (ARP / BGP / routes from the MSEE) |
| `labkit/link.py` | Layer `link`: MCR, one VXC per ordered Azure link / Google attachment (Megaport builds the peering + BGP) |
| `labkit/vnet.py` | Layers `gateway` and `connect` (scenario bgp) |
| `labkit/vwan.py` | Layers `vwan` and `gateway` (scenario vwan) |
| `labkit/connect.py` | Layer `connect` (scenario vwan): ER connections |
| `labkit/routemap.py` | Layer `routemap` (optional, vwan) |
| `labkit/gcp.py` | Google Compute REST (ADC token) and the Google half of `circuit`: VPC, subnet, Cloud Routers, Partner attachments |
| `labkit/gcplink.py` | Layer `gcplink`: attachment activation, BGP peer ASN, BGP status |
| `labkit/teardown.py` | `down` order and the `leftovers` audit |

## Setup

```powershell
python -m venv .venv; .venv\Scripts\Activate.ps1
pip install -r requirements.txt
Copy-Item lab.local.example.yaml lab.local.yaml   # then fill it in
az login --tenant <tenantId>                       # with AZURE_CONFIG_DIR = azureConfigDir if set
python lab.py status
```

Every command first checks that the token's tenant is `tenantId` and that `subscriptionId` lives
there, and stops otherwise.

Megaport: an account at portal.megaport.com with a billing market, then **Tools → API Key
Generator**; key and secret go in `lab.local.yaml` (`megaportKey`, `megaportSecret`) or
`MEGAPORT_ACCESS_KEY` / `MEGAPORT_SECRET_KEY`. `endpoint: https://api-staging.megaport.com` uses the
staging portal (own keys, nothing billed, no real cloud ports).

Google (`circuit --cloud google`, `gcplink`): an existing project (`gcp.project`) with
`compute.googleapis.com` enabled, and `gcloud auth application-default login` (Application
Default Credentials). No key in `lab.local.yaml`.

## Layers

| Layer | Scenario | Needs | Creates | Time (measured, Zurich) |
|---|---|---|---|---|
| `vwan` | vwan | – | RG, Standard vWAN, hubs (waits for `routingState Provisioned`), spoke VNet + hub connection | _tbd_ |
| `gateway` | vwan | vwan | ER gateway per hub (`gatewayScaleUnits`) | _tbd_ |
| `gateway` | bgp | – | RG, VNet (`default` + `GatewaySubnet`), public IP, ER virtual network gateway (`gatewaySku`) | _tbd_ |
| `circuit` | both | – | `--cloud azure`: RG + ER circuit (provider Megaport) per enabled circuit. `--cloud google`: VPC (custom, global routing, `mtu`), subnet, Cloud Router (ASN 16550), disabled PARTNER attachment + pairing key (free) | < 1 min |
| `link` | both | circuit | MCR + VXCs for the **ordered** circuits only; Megaport builds AzurePrivatePeering + BGP | MCR ~2 min, VXC ~4 min |
| `connect` | vwan | gateway, link | ER connection circuit → hub gateway | _tbd_ |
| `connect` | bgp | gateway, link | connection (`ExpressRoute`) circuit → VNet gateway | _tbd_ |
| `routemap` | vwan | vwan | route-maps on hub connections (first one on a hub ~30 min) | _tbd_ |
| `gcplink` | both | link | activation (`adminEnabled`, Google bills from here), BGP peer ASN, BGP UP | 1.0 min (ACTIVE in 39 s) |

Google only, measured: `up link --cloud google` 5.5 min (MCR LIVE + VXC CONFIGURED), `up gcplink` 1.0 min.

`circuit` and `link` both need `--cloud azure`, `--cloud google` or `--cloud azure,google`; without
it nothing is deployed. `link` first lists what is ordered (`status` shows the same block); a cloud
in `--cloud` that is not ordered stops it before any buy. A Google-only lab still gets its MCR (at
`cloudRouters[].location`).

`link` in detail:

1. look up the circuit's Azure ports from its service key (`GET /v2/secure/azure/{key}`), retried
   until Microsoft exposes the key to Megaport (do not recreate the circuit then: new key);
2. buy the MCR (`MCR2`, `capacity`, ASN) at `location` (default: where the Azure ports are), wait LIVE;
3. buy one VXC per link, MCR → Azure port, with `peers: [{type: private, vlan, subnets}]`. Megaport
   builds the peering and BGP itself; the layer waits for carrier `Provisioned` and the peering,
   and reports any drift from `lab.yaml`.

On the wire (QinQ): the outer S-tag is the circuit's, assigned by Microsoft; the inner C-tag is
`megaport.vlan` (100), the peering VLAN on both the MCR and Azure.

Google, across `circuit`, `link` and `gcplink` (Megaport is a Layer 2 Google partner):

1. `circuit --cloud google`: `POST .../interconnectAttachments` `{type: PARTNER, router, edgeAvailabilityDomain, adminEnabled:
   false}`: Google returns a **pairing key** (`<uuid>/europe-west6/1`); nothing billed while disabled;
2. `link`: `GET /v2/secure/google/{pairingKey}` at Megaport: the Google ports for that key, one in the MCR's metro;
3. buy the VXC MCR → Google port, `partnerConfig {connectType: GOOGLE, pairingKey}`, rate = the
   attachment bandwidth. Megaport sets the attachment's bandwidth and VLAN, and configures the MCR
   side with the 169.254.x.x/29 addresses Google picked;
4. `link` waits for the attachment `PENDING_CUSTOMER`; `gcplink` then sends `PATCH {adminEnabled: true}` → `ACTIVE`;
5. Google auto-creates the BGP peer on the Cloud Router without a peer ASN (Layer 2):
   `PATCH routers/{r}` sets it to the MCR's ASN; then `getRouterStatus` until the peer is `UP`, and
   the learned routes (the Azure prefixes, through the MCR) are printed.

## Workflow (scenario bgp)

Step by step, checking each stage (portal.megaport.com, Azure portal) before the next:

```powershell
python lab.py status                          # what is deployed + the next command
python lab.py up circuit --cloud azure,google --dry-run
python lab.py up circuit --cloud azure,google # Azure bills from here, even NotProvisioned; Google free
python lab.py up link --cloud azure,google --dry-run
python lab.py up link --cloud azure,google --router-only --yes   # MCR only: wait LIVE, stop
python lab.py up link --cloud azure,google --yes   # VXCs: Azure (carrier Provisioned, peering) + Google (PENDING_CUSTOMER)
python lab.py live                            # ARP + BGP summary + routes from the Microsoft edge
python lab.py up gateway connect              # VNet gateway (~30-45 min, kept by down) + connection
python lab.py up gcplink --dry-run
python lab.py up gcplink --yes                # activation (Google bills from here), BGP UP
python lab.py show                            # both sides: peering, attachment, BGP, learned routes
```

One cloud at a time: `--cloud azure` or `--cloud google` on `circuit` and `link`. `link` requires
`--cloud`, and every cloud named must be ordered, else nothing is bought (no MCR, no half-built side). `links: [primary]` is enough to test (no SLA): one VXC, the peering still carries both /30s. Add
`secondary` and re-run `up link --cloud azure --yes` to buy only the second VXC.

Each run writes `logs/<time>-<command>.log` (console) and appends every change, ARM and Megaport,
to `logs/changes.jsonl`. `--watch` repeats passes with backoff until one is clean. `--env <name>`
applies `lab.<name>.yaml` over `lab.yaml` (own `namePrefix`, so a separate instance).

## Cost (billing market Switzerland, CHF, month-to-month, hourly)

| Item | Price |
|---|---|
| MCR 1 Gbps (smallest) | CHF 558.62 / month |
| VXC 50 Mbps to Azure, Zurich | CHF 112.28 / month |
| VXC 50 Mbps to Google, Zurich | CHF 112.28 / month (pricebook, same as Azure) |
| ER circuit Standard Metered 50 Mbps | Azure pricing, from `up circuit` |
| Google Partner attachment 50 Mbps | USD 0.05417 / hour once active, plus egress |

With `megaport.term: 1` there is no minimum term: Megaport bills by the hour from the buy until
`CANCEL_NOW`. The free price check: `POST /v3/networkdesign/validate` with the buy body.

## Teardown

```powershell
python lab.py down gcplink --yes     # deactivate the Google attachment (Google stops billing)
python lab.py down link --yes        # peering, then CANCEL_NOW all lab VXCs (Azure + Google), then the MCR (< 1 min)
python lab.py down link --cloud google --yes   # one side only: gcplink + Google VXC; MCR kept while Azure uses it
python lab.py down circuit --cloud google --yes   # then Google's attachment, Cloud Router, subnet, VPC; Azure untouched
python lab.py down --yes             # routemap, connect, gcplink, link, circuit, then leftovers; gateways kept
python lab.py down --yes --force     # the same, plus gateways, VNet, vWAN and their RGs
python lab.py leftovers              # RGs, lab-tagged resources elsewhere, MCRs and VXCs
```

Order: a routeMap is detached before delete; ER connections go before peerings; the private
peering is deleted before the VXCs (BGP closed from the Azure side); Megaport is cancelled even if
the peering delete fails, so it never keeps billing; the circuit goes once Megaport has released it
(`down` waits up to 30 min for `NotProvisioned`); the MCR is cancelled only when no other VXC is on it.
Google: `gcplink` deactivates the attachment, `link` cancels its VXC, `circuit` deletes the
attachment, then the Cloud Routers, the subnet and the VPC.

ExpressRoute gateways take 30–45 min to build, so `down` keeps them (and their VNet / vWAN hubs)
unless `--force`; `leftovers` lists them as `kept`, still billing.

## Gotchas

- MCR minimum is 1 Gbps; a VXC to Azure can be 50 Mbps.
- An ER circuit's provider can't change: another provider means another circuit.
- Circuit, hub and vWAN locations are immutable: `status` / `up` report a region mismatch and stop.
- The circuit's ARM `location` is metadata; `peeringLocation` decides where the ports are.
- Partner Interconnect needs a Cloud Router with ASN 16550; the VXC rate must be an attachment
  capacity (50 Mbps … 50 Gbps); the attachment and VPC MTU must agree (`gcp.mtu`).
- A pairing key is single use: once the attachment left `PENDING_PARTNER`, a lost VXC needs
  `down circuit --cloud google --yes` then `up circuit --cloud google` (new attachment, new key).
- Google's attachment state lags a cancelled VXC (still `ACTIVE`, minutes later `DEFUNCT`): `status`
  asks Megaport for the VXC instead.

## Known issues

- Google port choice: Megaport lists the Google ports for a pairing key in many locations; when none
  has the MCR's exact `locationId`, `link` takes the first one, which can be in another metro
  (Stockholm in one Zurich run). Check the port printed by `up link --cloud google --dry-run` before
  buying; a fix that matches by metro is planned.
- `live` prints `AS None` for the circuit's peer ASN on some runs (cosmetic).
