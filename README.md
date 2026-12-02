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
| Megaport portal | https://portal.megaport.com | the MCR `mcr-mcc-zrh` and its VXCs; MCR → **Looking Glass**: BGP neighbours and routes |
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

How to run the steps below:
- One command per step; check the result before going to the next.
- Every step is idempotent: if it fails, fix the cause and run the same command again.
- `--dry-run` on any `up` prints the requests and bodies without changing anything. Do it first on
  every billed step.
- Billed steps need `--yes`.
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
python lab.py up circuit --cloud azure --dry-run
python lab.py up circuit --cloud azure
```

Check: `status` lists `azure zrh erc-mcc-zrh: carrier NotProvisioned, service key ...`; Azure
portal: the circuit shows Provider status **Not provisioned** and the same service key.

**2. MCR** (~2 min, **Megaport bills from here**): the Megaport Cloud Router `mcr-mcc-zrh`, AS 65041,
1 Gbps, at `cloudRouters[].location`. `--router-only` stops once it is LIVE, before any VXC.

```powershell
python lab.py up link --cloud azure --router-only --dry-run
python lab.py up link --cloud azure --router-only --yes
```

Check: the run ends with `--router-only: MCR(s) ready`; Megaport portal: `mcr-mcc-zrh` is Live.

**3. VXC to Azure** (~4 min): one VXC `mcc-zrh-primary` from the MCR to the circuit's primary port.
Megaport builds the private peering (VLAN 100, `192.168.43.0/30`) and the BGP session to Microsoft.

```powershell
python lab.py up link --cloud azure --dry-run
python lab.py up link --cloud azure --yes
```

Check: the run prints `private peering by Megaport: vlan 100, peerASN 65041`; Azure portal: the
circuit's Provider status is **Provisioned** and **Azure private** peering is configured.

**4. BGP to Microsoft** (read-only): ARP, BGP summary and routes, asked from the Microsoft edge.

```powershell
python lab.py live
```

Check: `arpTables` resolves `192.168.43.1` (the MCR), and `routeTablesSummary` shows
`neighbor 192.168.43.1 AS 65041 up ...`.

**5. VNet and gateway** (30 to 45 min, the ExpressRoute gateway; **billed hourly**): `rg-mcc-vnet`,
VNet `vnet-mcc` `10.74.0.0/16` with `GatewaySubnet`, gateway `vgw-mcc` (ErGw1AZ), then the connection
`conn-mcc-zrh` from the circuit to it.

```powershell
python lab.py up gateway connect --dry-run
python lab.py up gateway connect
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
python lab.py up circuit --cloud google --dry-run
python lab.py up circuit --cloud google
```

Check: `status` lists `google zrh vlan-mcc-zrh: PENDING_PARTNER, pairing key ...`.

**7. VXC to Google** (~4 min, 5.5 min with a new MCR; **Megaport bills from here**): Megaport looks
up the Google ports behind the pairing key and buys the VXC `mcc-gcp-zrh`, 50 Mbps, from the MCR.

```powershell
python lab.py up link --cloud google --dry-run
python lab.py up link --cloud google --yes
```

Check in the dry-run first: the line `Google port ...` should be in the MCR's metro (see
[Known issues](#known-issues)). After the run: `vlan-mcc-zrh PENDING_CUSTOMER: partner Megaport / ...`,
then `next: python lab.py up gcplink --yes`.

**8. Activate and BGP to Google** (~1 min, **Google bills from here**): `PATCH adminEnabled: true`,
peer ASN 65041 on the Cloud Router's BGP peer, then wait for the session.

```powershell
python lab.py up gcplink --dry-run
python lab.py up gcplink --yes
```

Check: `vlan-mcc-zrh ACTIVE: Google 169.254.x.x/29, MCR 169.254.x.x/29`, then `BGP UP (Established ...)`.
Google console: Cloud Routers → `cr-mcc-zrh` → BGP session up.

Measured: attachment `ACTIVE` in 39 s, BGP Established right after the peer ASN was set.

## Part 3: Azure and Google see each other

With both parts up, the MCR re-advertises each cloud's prefixes to the other. There is no test VM in
the lab: the check is at the routing level, from each cloud's own view.

**9. Routes on both sides** (read-only):

```powershell
python lab.py live      # Azure: the Microsoft edge's route table
python lab.py show      # everything, including the Google BGP state and learned routes
```

Check (expected values: Parts 1 and 2 were each run live, the two together not yet):
- Azure (`live`, or Azure portal: circuit → Peerings → Azure private → route table): `10.76.1.0/24`
  via `192.168.43.1`, path `65041 16550`;
- Google (`show`): `[gcplink] vlan-mcc-zrh: BGP UP Established peer ASN 65041 learned 1: 10.74.0.0/16`;
  the AS path `65041 12076` is in the Google console: Cloud Routers → `cr-mcc-zrh` → learned routes;
- Megaport portal: MCR → Looking Glass shows both prefixes.

`up link --cloud azure,google` and `up circuit --cloud azure,google` do both clouds in one run.

## Clean up

Stop the bills first, delete the free parts last. Each command is a dry-run without `--yes`.

![Down, per cloud, in 3 steps](docs/images/multicloud-connectivity-teardown.png)

Google, in 3 steps:

```powershell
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

- Google port choice: Megaport lists the Google ports for a pairing key in many locations. When none
  has the MCR's exact `locationId`, `link` takes the first one, which can be in another metro
  (Stockholm in one Zurich run). Check the `Google port` line of `up link --cloud google --dry-run`
  before buying. A fix that matches by metro is planned.
- `live` prints `AS None` for the circuit's peer ASN on some runs (cosmetic).
