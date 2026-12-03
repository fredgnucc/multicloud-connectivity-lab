# multicloud-connectivity-lab

A hands-on lab for **private connectivity between Azure and Google Cloud** through one
**Megaport Cloud Router (MCR)**. It covers:

1. **Azure ExpressRoute over Megaport.** An ExpressRoute circuit, a Megaport MCR and a VXC to the
   Microsoft edge, private peering and BGP to Microsoft, and a VNet behind an ExpressRoute gateway.
2. **Google Cloud Partner Interconnect on the same MCR.** A VPC, a Cloud Router, a Partner VLAN
   attachment, a second VXC to the Google edge, and BGP to Google.
3. **Azure and Google route to each other.** The MCR runs BGP with both clouds and re-advertises each
   side's prefixes to the other. No internet, no VPN.

Plain Python with raw ARM, Google Compute and Megaport REST: no Bicep, no Terraform, no `az`, no
SDK classes. `lab.yaml` is the single source of truth; resource names derive from its `namePrefix`
(`mcc` below).

| Part | What it shows | When |
|---|---|---|
| **Part 1: Azure** | ExpressRoute circuit, MCR, VXC, private peering, BGP to Microsoft (AS 12076), VNet behind a gateway | start here |
| **Part 2: Google Cloud** | VPC, Cloud Router (AS 16550), Partner attachment, VXC on the same MCR, BGP to Google | after Part 1, or alone |
| **Part 3: both clouds** | each cloud learns the other's prefixes through the MCR | after Parts 1 and 2 |

![Overview: Azure, Megaport MCR, Google Cloud](docs/images/multicloud-connectivity-overview.png)

## Portals

| Portal | URL | What you see there |
|---|---|---|
| Azure portal | https://portal.azure.com | `rg-mcc-er-zrh`: the circuit `erc-mcc-zrh` (provider status, peerings, ARP and route tables); `rg-mcc-vnet`: the VNet and the gateway `vgw-mcc` |
| Megaport portal | https://portal.megaport.com | the MCR `mcr-mcc-zrh` and its VXCs; Monitoring & Diagnostics → **MCR Looking Glass**: BGP neighbours and routes |
| Google Cloud console | https://console.cloud.google.com | **Network Connectivity → Interconnect → VLAN attachments**: `vlan-mcc-zrh`; **Cloud Routers**: `cr-mcc-zrh`, its BGP session and learned routes; **VPC networks**: `vpc-mcc` |

## Before you start

You need:
- an Azure subscription (ExpressRoute circuits and gateways are billed by Azure);
- a Megaport account with a billing market, and an API key (portal.megaport.com → **Tools → API Key
  Generator**);
- for Part 2, a Google Cloud project with `compute.googleapis.com` enabled.

Tenant, subscription and keys are not in git. Put them in `lab.local.yaml` (git-ignored); the
Megaport key can also come from `MEGAPORT_ACCESS_KEY` / `MEGAPORT_SECRET_KEY`:

```powershell
python -m venv .venv; .venv\Scripts\Activate.ps1
pip install -r requirements.txt
Copy-Item lab.local.example.yaml lab.local.yaml   # then fill in tenantId, subscriptionId, azureConfigDir, megaportKey, megaportSecret
# to find the Azure values, for example:
az account show --query "{tenantId:tenantId, subscriptionId:id}" -o yaml
az login --tenant <tenantId>                       # lab.py uses the az CLI login
gcloud auth application-default login              # Part 2 only: Google token (Application Default Credentials)
python lab.py status                               # prints the target, the ordered circuits, one line per layer, the next command
```

Then set `gcp.project` in `lab.yaml` to your project. Check the rest of `lab.yaml` too: regions,
address spaces, the Megaport location and ASN.

Every command first checks the target: the token's tenant must be `tenantId` and `subscriptionId`
must live there, else it stops before any change with the `az login` command that fixes it.

Check everything the lab talks to before the first paid step. `check` is read-only: Azure login,
permissions and resource providers, the Megaport API key, Google ADC, project and region. Each
failure comes with the command that fixes it:

```powershell
python lab.py check
```

A fresh subscription usually lacks some resource providers listed under `providers:` in
`lab.yaml`. Register them (free, once per subscription, up to a few minutes each); every `up` checks
them first and stops with this command if one is missing:

```powershell
python lab.py up providers
```

Check: `python lab.py check` ends with `✓ ready`.

How to run the steps below:
- One command per step; check the result before going to the next.
- Every step is idempotent: if it fails, fix the cause and run the same command again.
- Optional: add `--dry-run` to any `up` command to preview it first. It reads the current state and
  prints the requests and bodies it would send, without changing anything. It does not ask the
  providers whether they would accept the order.
- Billed steps and every `down` ask `Continue? [y/N]` first. The commands below carry `--yes`, which
  skips the question, so a pasted block runs straight through (a question would swallow the next
  pasted line as its answer). Drop `--yes` to be asked.
- `python lab.py status` tells you at any time what is deployed and which command comes next.
- `up` refuses a step whose prerequisites are missing and prints the command to run first.
- `circuit` and `link` take `--cloud azure`, `--cloud google` or `--cloud azure,google`. Without it,
  nothing is deployed.

**This lab costs money from step 1.** The ExpressRoute circuit bills from its creation, Megaport by
the hour from each buy, Google from the attachment's activation. The prices are in
[docs/reference/cost.md](docs/reference/cost.md). Clean up the same day: see [Clean up](#clean-up).

Times are from our runs in Zurich (Megaport Digital Realty ZUR1, Google `europe-west6`).

![Up, one step at a time: what each command builds and which bill it starts](docs/images/multicloud-connectivity-workflow.png)

## Part 1: Azure ExpressRoute (start here)

A circuit with provider Megaport at peering location Zurich, a 1 Gbps MCR (AS 65041), one 50 Mbps
VXC to the circuit's primary port, and a VNet behind an ExpressRoute gateway. Megaport configures the
private peering and BGP on both sides from the VXC order.

**1. Circuit** (< 1 min, **Azure bills from here**, even before Megaport connects it): `rg-mcc-er-zrh`
and the circuit `erc-mcc-zrh`, Standard, Metered, 50 Mbps.

```powershell
python lab.py up circuit --cloud azure
```

Check: `status` lists `azure zrh erc-mcc-zrh: carrier NotProvisioned, service key ...`; Azure
portal: the circuit shows Provider status **Not provisioned** and the same service key.

**2. MCR** (~2 min, **Megaport bills from here**): the Megaport Cloud Router `mcr-mcc-zrh`, AS 65041,
1 Gbps, at `cloudRouters[].location`. `--router-only` stops once it is LIVE, before any VXC.

```powershell
python lab.py up link --cloud azure --router-only --yes
```

Check: the run ends with `--router-only: MCR(s) ready`; Megaport portal: `mcr-mcc-zrh` is Live.

**3. VXC to Azure** (~4 min): one VXC `mcc-zrh-primary` from the MCR to the circuit's primary port.
Megaport builds the private peering (VLAN 100, `192.168.43.0/30`) and the BGP session to Microsoft.

```powershell
python lab.py up link --cloud azure --yes
```

Check: the run prints `private peering by Megaport: vlan 100, peerASN 65041`; Azure portal: the
circuit's Provider status is **Provisioned** and **Azure private** peering is configured.

**4. BGP to Microsoft** (read-only): ARP, BGP summary and routes, asked from the Microsoft edge,
then the MCR's side through the Megaport Looking Glass API (BGP table, routes received from and
advertised to each neighbour).

```powershell
python lab.py live
```

Check: `arpTables` resolves `192.168.43.1` (the MCR), and `routeTablesSummary` shows
`neighbor 192.168.43.1 AS 65041 up ...`. Once the gateway exists (step 5), run it again: the edge
learns `10.74.0.0/16` from AS 65515, and the MCR block shows `received from 192.168.43.2 10.74.0.0/16`.
Megaport portal: Monitoring & Diagnostics → **MCR Looking Glass** shows the same data.

**5. VNet and gateway** (30 to 45 min, the ExpressRoute gateway; **billed hourly**): `rg-mcc-vnet`,
VNet `vnet-mcc` `10.74.0.0/16` with `GatewaySubnet`, gateway `vgw-mcc` (ErGw1AZ), then the connection
`conn-mcc-zrh` (~5 min, free). The connection is only an Azure object that links the circuit to the
ER gateway; nothing new is built. It is made by whichever of `up link` and
`up gateway` finishes last, so the order doesn't matter (`python lab.py up connect` re-runs it alone).

```powershell
python lab.py up gateway
```

Check: `status` marks `gateway` and `connect` `deployed`; Azure portal: `vgw-mcc` → Connections →
`conn-mcc-zrh` is **Connected**.

`down` keeps the gateway (slow to rebuild) unless you add `--force`; it bills while kept.

## Part 2: Google Cloud on the same MCR

A custom VPC, a Cloud Router with AS 16550 (required for Partner Interconnect), and a Partner VLAN
attachment. Megaport is a Layer 2 Google partner: the attachment gives a **pairing key**, Megaport
builds a VXC on it, and you activate the attachment.

Google only? Skip Part 1. Step 7 then buys the MCR too (add `--router-only` first to check it, as in step 2).

![The two BGP sessions on the MCR](docs/images/multicloud-connectivity-bgp.png)

**6. Google network** (< 1 min, free): VPC `vpc-mcc` (custom mode, global routing, MTU 1500), subnet
`snet-mcc` `10.76.1.0/24`, Cloud Router `cr-mcc-zrh` (AS 16550), and the attachment `vlan-mcc-zrh`
(type PARTNER, edge availability domain 1, **disabled**).

```powershell
python lab.py up circuit --cloud google
```

Check: `status` lists `google zrh vlan-mcc-zrh: PENDING_PARTNER, pairing key ...`.

**7. VXC to Google** (~4 min, 5.5 min with a new MCR; **Megaport bills from here**): Megaport looks
up the Google ports behind the pairing key and buys the VXC `mcc-gcp-zrh`, 50 Mbps, from the MCR.

```powershell
python lab.py up link --cloud google --yes
```

Check in the dry-run first: the line `Google port ... metro Zurich, like the MCR` (Equinix ZH4 for an
MCR in Digital Realty ZUR1). If no Google port is in the MCR's metro, `link` stops before buying and
lists the metros on offer. After the run: `vlan-mcc-zrh PENDING_CUSTOMER: partner Megaport / ...`,
then `next: python lab.py up gcplink --yes`.

**8. Activate and BGP to Google** (~1 min, **Google bills from here**): `PATCH adminEnabled: true`,
peer ASN 65041 on the Cloud Router's BGP peer, then wait for the session.

```powershell
python lab.py up gcplink --yes
```

Check: `vlan-mcc-zrh ACTIVE: Google 169.254.x.x/29, MCR 169.254.x.x/29`, then `BGP UP (Established ...)`.
Google console: Cloud Routers → `cr-mcc-zrh` → BGP session up.

Measured: attachment `ACTIVE` in 39 s, BGP Established right after the peer ASN was set.

## Part 3: Azure and Google see each other

With both parts up, the MCR re-advertises each cloud's prefixes to the other. First check the
routes from each cloud's own view, then ping across with a small target on each side.

**9. Routes on both sides** (read-only):

```powershell
python lab.py live      # Azure: the Microsoft edge's route table, then the MCR's (Looking Glass)
python lab.py show      # everything, including the Google BGP state and learned routes
```

Check (measured live 2026-12-03):
- Azure (`live`, or Azure portal: circuit → Peerings → Azure private → route table): `10.76.1.0/24`
  via `192.168.43.1`, path `65041 16550`;
- MCR (`live`): `advertised to 192.168.43.2 10.76.1.0/24, ...` and `advertised to 169.254.55.17 10.74.0.0/16, ...`;
- Google (`show`): `[gcplink] vlan-mcc-zrh: BGP UP Established peer ASN 65041 learned 1: 10.74.0.0/16`;
  the AS path `65041 12076` is in the Google console: Cloud Routers → `cr-mcc-zrh` → learned routes;
- Megaport portal: Monitoring & Diagnostics → MCR Looking Glass shows both prefixes.

**10. Ping from Google to Azure** (~USD 0.05/h for both sides): nothing exposed to the internet.
Azure (`vm.azureTarget: aci`, default): `ci-mcc`, a [netshoot](https://github.com/nicolaka/netshoot)
container on Container Instances in `snet-aci` (`10.74.2.0/24`, delegated), private IP picked by
Azure, ready in ~1 min; it answers ping, and `curl` on port 80. `azureTarget: vm` builds a
`Standard_B2ts_v2` Ubuntu at `10.74.1.4` instead (NSG with the default rules; `VirtualNetwork`
includes what the gateway learns), when capacity allows.
Google: `vm-mcc`, `e2-micro` Debian in `snet-mcc`, no external IP, SSH through IAP (firewall: tcp/22
from `35.235.240.0/20`, ICMP from `10.74.0.0/16`).

```powershell
python lab.py up vm                                # prints the target IP and the test commands
gcloud compute ssh vm-mcc --project my-gcp-project --zone europe-west6-a --tunnel-through-iap   # up vm prints yours
```

Then on the Google VM: `ping -c 4 <IP>; curl -s http://<IP>` (`python lab.py show` prints them).
Check: replies, and `hello from azure`; the round trip is mostly the Zurich → Sweden Central
distance (the Microsoft edge is in Zurich, the VNet in Sweden Central).

Measured 2026-12-03: 20/20 replies, `hello from azure`, rtt avg **96.5 ms** (92.9 to 116.6), TTL 61.
That run's Google VXC had landed on Google's Stockholm port (the bug fixed since, see
[Known issues](#known-issues)), so each packet went Zurich → Stockholm (Google) → Zurich (MCR) →
Sweden Central (Microsoft), about three times the direct path. The Megaport portal shows each VXC's
B-end location.
`python lab.py down vm --yes` removes both sides (`down` does too); `snet-aci` stays with the VNet.

`up link --cloud azure,google` and `up circuit --cloud azure,google` do both clouds in one run.

## Clean up

Stop the bills first, delete the free parts last. Without `--yes`, each command asks before deleting.

![Down, per cloud, in 3 steps](docs/images/multicloud-connectivity-teardown.png)

Google, in 3 steps:

```powershell
python lab.py down vm --yes                       # the test VMs, if you made them (both sides)
python lab.py down gcplink --yes                  # attachment disabled: Google stops billing
python lab.py down link --cloud google --yes      # Google VXC cancelled (the MCR too if no Azure VXC is left)
python lab.py down circuit --cloud google --yes   # attachment, Cloud Router, subnet, VPC (free)
```

Azure, in 3 steps:

```powershell
python lab.py down link --cloud azure --yes       # connection, private peering, Azure VXC (the MCR too if no Google VXC is left)
python lab.py down circuit --cloud azure --yes    # waits for NotProvisioned (up to 30 min), then the circuit and its RG
python lab.py down gateway --yes --force          # the gateway, the VNet and their RG (kept unless --force)
```

Everything at once, then the audit:

```powershell
python lab.py down --yes --force
python lab.py leftovers                           # RGs, lab-tagged resources, MCRs and VXCs, Google resources: expect 0
```

After `down link --cloud google`, the attachment still shows `ACTIVE` for a few minutes, then
`DEFUNCT`: Google lags the cancelled VXC. `status` asks Megaport instead and suggests
`down circuit --cloud google --yes`. A DEFUNCT attachment can't be reused (its pairing key is single
use): delete it and create a new one with `up circuit --cloud google`.

## Reference

- [docs/results.md](docs/results.md): what we measured (time per step, routes, ping) and lessons
  learned
- [docs/reference/how-it-works.md](docs/reference/how-it-works.md): layers, what each one calls,
  addressing and VLANs, files, logs, the Virtual WAN scenario
- [docs/reference/cost.md](docs/reference/cost.md): prices and when each bill starts and stops

## Gotchas

- MCR minimum is 1 Gbps; a VXC to Azure or Google can be 50 Mbps.
- An ExpressRoute circuit's provider can't change: another provider means another circuit.
- Circuit, hub and vWAN locations are immutable: `status` / `up` report a region mismatch and stop.
- The circuit's ARM `location` is metadata; `peeringLocation` decides where the ports are.
- Partner Interconnect needs a Cloud Router with AS 16550; the VXC rate must be an attachment
  capacity (50 Mbps to 50 Gbps); the attachment and the VPC MTU must match (`gcp.mtu`).
- A pairing key is single use: once the attachment has left `PENDING_PARTNER`, a lost VXC needs
  `down circuit --cloud google --yes`, then `up circuit --cloud google` (new attachment, new key).

## Known issues

- Google port choice (fixed after the 2026-12-03 run): Megaport lists the Google ports for a pairing
  key in a dozen metros (Zurich run: Amsterdam, Brussels, Frankfurt x2, Helsinki, London, Madrid,
  Milan, Paris x2, Stockholm, Zurich). `link` used to take the first one when none had the MCR's exact
  building, and bought Stockholm: ~96 ms Google ↔ Azure. It now matches the MCR's metro (ZUR1 →
  Equinix ZH4) and stops if there is none. A VXC bought before the fix keeps its port: `down link
  --cloud google --yes`, `down circuit --cloud google --yes`, then Part 2 again (the pairing key is
  single use).
- `live` prints `AS None` for the circuit's peer ASN on some runs (cosmetic).

## Contributing

Issues and pull requests are welcome, especially measured results from other regions and metros.
See [CONTRIBUTING.md](CONTRIBUTING.md). Licensed under the [MIT License](LICENSE).
