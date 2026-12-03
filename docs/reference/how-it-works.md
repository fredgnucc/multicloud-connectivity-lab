# How it works

What each layer calls, the addressing, the files and the logs. The step-by-step guide is the
[README](../../README.md).

## Azure and Google, side by side

| Azure | Google Cloud | Megaport |
|---|---|---|
| ExpressRoute circuit + service key | Partner Interconnect VLAN attachment + pairing key | VXC to the cloud port |
| Microsoft edge (MSEE), private peering, BGP AS 12076 | Cloud Router, BGP AS 16550 | MCR BGP sessions |
| ExpressRoute gateway + connection to the VNet | nothing extra: the attachment lands on the VPC | – |
| circuit Provisioned by the provider | attachment `PENDING_CUSTOMER`, then activated by you (`adminEnabled`) | – |
| `up gateway` (+ `connect`, automatic) | `up gcplink` | – |
| primary / secondary link | two attachments in two edge availability domains | one VXC each |

## Layers

| Layer | Scenario | Needs | Creates | Time (Zurich) |
|---|---|---|---|---|
| `providers` | both | – | registers the Azure resource providers in `providers:` (POST register, polled until `Registered`); free, never undone by `down` | < 1 min to a few min |
| `circuit` | both | providers | `--cloud azure`: RG + ExpressRoute circuit (provider Megaport) per enabled circuit. `--cloud google`: VPC (custom, global routing, `mtu`), subnet, Cloud Router (AS 16550), disabled PARTNER attachment + pairing key | < 1 min |
| `link` | both | circuit | MCR + one VXC per **ordered** Azure link / Google attachment; Megaport builds the Azure private peering + BGP | MCR ~2 min, VXC ~4 min |
| `gateway` | bgp | providers | RG, VNet (`default` + `GatewaySubnet`), ExpressRoute virtual network gateway (`gatewaySku`) | 24 to 45 min |
| `connect` | bgp | gateway, link | connection object (`ExpressRoute`): links the circuit to the VNet ER gateway, nothing new is built; also run at the end of `up link` / `up gateway` when the other one is already there | 4.5 min |
| `gcplink` | both | link | attachment activation (`adminEnabled`), BGP peer ASN, wait BGP UP | 1.0 min |
| `vm` | bgp | connect, gcplink | ping targets (`vm:`): Azure netshoot container in the delegated `aciSubnet` (`azureTarget: aci`) or Ubuntu VM at `subnet` .4 (`azureTarget: vm`, NSG), no public IP;, Google Debian in the lab subnet (no external IP, firewall: tcp/22 from IAP, ICMP from the VNet) | |
| `vwan` | vwan | providers | RG, Standard vWAN, hubs (waits for `routingState Provisioned`), spoke VNet + hub connection | |
| `gateway` | vwan | vwan | ExpressRoute gateway per hub (`gatewayScaleUnits`) | |
| `connect` | vwan | gateway, link | ExpressRoute connection circuit → hub gateway; automatic like in bgp | |
| `routemap` | vwan | vwan | route-maps on hub connections (the first one on a hub ~30 min) | |

`circuit` and `link` need `--cloud`. `link` first lists what is ordered (`status` shows the same
block); a cloud in `--cloud` that is not ordered stops it before any buy, so there is never an MCR
without a VXC, or one side half built. A Google-only lab still gets its MCR, at
`cloudRouters[].location`.

## Azure side, in `link`

1. Look up the circuit's Azure ports from its service key (`GET /v2/secure/azure/{key}`), retried
   until Microsoft exposes the key to Megaport. Don't recreate the circuit meanwhile: that is a new key.
2. Buy the MCR (`MCR2`, `capacity`, ASN) at `location` (default: where the Azure ports are), wait LIVE.
3. Buy one VXC per link, MCR → Azure port, with `peers: [{type: private, vlan, subnets}]`. Megaport
   builds the private peering and BGP itself; the layer waits for carrier `Provisioned` and the
   peering, and reports any drift from `lab.yaml`.

On the wire (QinQ): the outer S-tag is the circuit's, assigned by Microsoft; the inner C-tag is
`megaport.vlan` (100), the peering VLAN on both the MCR and Azure. Microsoft takes `.2` of each /30
(`primarySubnet`, `secondarySubnet`), the MCR `.1`.

## Google side, across `circuit`, `link` and `gcplink`

1. `circuit --cloud google`: `POST .../interconnectAttachments` with `{type: PARTNER, router,
   edgeAvailabilityDomain, adminEnabled: false}`. Google returns a **pairing key**
   (`<uuid>/europe-west6/1`). Nothing is billed while the attachment is disabled.
2. `link`: `GET /v2/secure/google/{pairingKey}` at Megaport lists the Google ports for that key.
3. `link` buys the VXC MCR → Google port with `partnerConfig {connectType: GOOGLE, pairingKey}`, rate =
   the attachment bandwidth. Megaport sets the attachment's bandwidth and VLAN, and configures the
   MCR side with the 169.254.x.x/29 addresses Google picked. `link` waits for `PENDING_CUSTOMER`.
4. `gcplink`: `PATCH {adminEnabled: true}` → `ACTIVE`.
5. Google created the BGP peer on the Cloud Router without a peer ASN (Layer 2 partner). `gcplink`
   sets it to the MCR's ASN with `PATCH routers/{r}`, then polls `getRouterStatus` until the peer is
   `UP` and prints the learned routes.

Single 802.1Q VLAN, chosen by Google on its port; nothing to set in `lab.yaml`. The /29 and the VLAN
change with every new attachment.

## Teardown order

- A route-map is detached before it is deleted.
- ExpressRoute connections go before peerings; the private peering goes before the VXCs (BGP closed
  from the Azure side).
- Megaport is cancelled (`CANCEL_NOW`) even if the peering delete fails, so it never keeps billing.
- The circuit goes once Megaport has released it (`down` waits up to 30 min for `NotProvisioned`).
- The MCR is cancelled only when no other VXC is on it.
- Google: `gcplink` disables the attachment, `link` cancels its VXC, `circuit` deletes the
  attachment, then the Cloud Router, the subnet and the VPC.
- ExpressRoute gateways are kept unless `--force`; `leftovers` lists them as `kept`, still billing.
- Resource provider registrations stay (free, shared with the rest of the subscription).

`down <layer>` also removes every layer built on it. `--cloud` on `down link` / `down circuit` limits
it to one cloud.

## Scenarios (Azure side)

`scenario:` in `lab.yaml`:

- **`bgp`** (default): circuit, MCR + VXC, private peering and BGP to Microsoft, and a VNet behind an
  ExpressRoute virtual network gateway.
- **`vwan`**: the same circuit and link, plus a Virtual WAN, hubs, spoke VNets, hub ExpressRoute
  gateways, connections and optional route-maps.

From `bgp` to `vwan`, keeping the circuit and link: `down gateway --yes --force`, set
`scenario: vwan`, then `up vwan`, `up gateway`, `up connect`.

## Files

| File | What |
|---|---|
| `lab.yaml` | Single source of truth: VNet / vWAN, hubs, MCRs, circuits, Megaport settings, Google, route-maps (referenced by name) |
| `lab.local.yaml` | Git-ignored: tenantId, subscriptionId, azureConfigDir, megaportKey / megaportSecret (copy `lab.local.example.yaml`) |
| `lab.py` | The CLI (usage in its docstring: `python lab.py -h`) |
| `labkit/check.py` | `check`: read-only readiness of every cloud (logins, permissions, providers, keys, project), with the fixes |
| `labkit/config.py` | `lab.yaml` → dataclasses, `check()` before any call, every resource name |
| `labkit/core.py` | Shared by every cloud: run context (`Client`), output markers, change journal, `each` / `parallel` |
| `labkit/circuit.py` | Layer `circuit` across clouds: the ordered-circuit inventory that `link` builds from |
| `labkit/link.py` | Layer `link` across clouds: MCR, then the VXCs of the ordered circuits |
| `labkit/teardown.py` | `down` order and the `leftovers` audit |
| `labkit/azure/arm.py` | ARM client: retries on 429 / 5xx, long-running operation polling |
| `labkit/azure/providers.py` | Layer `providers`: resource provider registration check and register |
| `labkit/azure/expressroute.py` | ExpressRoute circuit, service key, private peering, `live` (ARP / BGP / routes from the Microsoft edge) |
| `labkit/azure/vnet.py` | Layers `gateway` and `connect` (scenario bgp) |
| `labkit/azure/vwan.py` | Layers `vwan` and `gateway` (scenario vwan) |
| `labkit/azure/connect.py` | Layer `connect` (scenario vwan) |
| `labkit/azure/routemap.py` | Layer `routemap` (optional, vwan) |
| `labkit/gcp/rest.py` | Google Compute REST (ADC token), operation polling |
| `labkit/gcp/network.py` | VPC, subnet, Cloud Router (Google half of `circuit`) |
| `labkit/gcp/attachment.py` | Partner attachment: order, pairing key, layer `gcplink` (activation, BGP peer ASN, BGP status) |
| `labkit/vm.py`, `labkit/azure/vm.py`, `labkit/gcp/vm.py` | Layer `vm`: the test VM on each side, the IAP SSH command |
| `labkit/megaport/api.py` | Megaport client: OAuth (key + secret), buy / CANCEL_NOW / wait; POST never retried |
| `labkit/megaport/mcr.py` | Megaport Cloud Router, `live` Looking Glass (BGP table, routes per neighbour) |
| `labkit/megaport/vxc.py` | VXCs to Azure (service key) and Google (pairing key), port lookup |

## Logs and options

- Each run writes `logs/<time>-<command>.log` (the console) and appends every change, ARM, Google
  and Megaport, to `logs/changes.jsonl`.
- `--watch` repeats passes with backoff until one is clean.
- `--env <name>` applies `lab.<name>.yaml` over `lab.yaml` (its own `namePrefix`: a separate instance).
- `megaport.endpoint: https://api-staging.megaport.com` uses the Megaport staging portal: its own
  keys, nothing billed, no real cloud ports.
