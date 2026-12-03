# Results: what we measured and learned

Live runs on 2026-12-02 and 2026-12-03:
- Azure region: Sweden Central.
- ExpressRoute peering location: Zurich (Megaport ZUR1).
- Google region: europe-west6 (Zurich).
- Megaport billing market: Switzerland.

All numbers come from the lab's own logs (`logs/*.log`, each layer prints `done in`).

## Time per step

| Step | Command | Measured | Notes |
|---|---|---|---|
| Providers | `up providers` | 1.3 min | only Microsoft.ContainerInstance was missing |
| Azure circuit | `up circuit --cloud azure` | 0.8 to 1.5 min | Azure bills from here, even while Not provisioned |
| MCR + VXC to Azure | `up link --cloud azure --yes` | 5.7 min | MCR buy to LIVE, VXC to CONFIGURED, Megaport builds the peering and BGP |
| MCR + VXCs to Azure and Google | `up link --cloud azure,google --yes` | 3.7 to 4.3 min | |
| ExpressRoute gateway | `up gateway` | 24.3 min | ErGw1AZ; documentation says 30 to 45 min |
| Connection circuit → gateway | `up connect` | 4.5 min | free |
| Google VPC, subnet, Cloud Router, attachment | `up circuit --cloud google` | < 1.5 min | free until activated |
| Activate attachment + BGP to Google | `up gcplink --yes` | 1.1 to 1.5 min | attachment ACTIVE in 22 to 39 s, BGP Established right after the peer ASN |
| Ping targets | `up vm` | 1 to 2 min | Azure netshoot container + Google e2-micro |
| Remove one cloud's link | `down link --cloud azure --yes` | 1.9 to 4.4 min | the MCR goes when its last VXC goes |
| Remove the Google circuit | `down circuit --cloud google --yes` | 1.4 min | |

From an empty subscription to a ping between the clouds: about **45 minutes**, mostly the gateway.
With the gateway kept from an earlier run: about **15 minutes**.

## Routes: both clouds learn each other

`python lab.py live`, Part 3 (both clouds), Azure VNet 10.74.0.0/16, Google subnet 10.76.1.0/24:

```
── Azure ER gateway vgw-mcc AS 65515 (swedencentral) ──
  ✓ learned: 4 route(s)
    10.74.0.0/16         Network  (local)
    192.168.43.0/30      EBgp     via 10.74.255.4     path 12076 65041
    169.254.55.16/29     EBgp     via 10.74.255.4     path 12076 65041
    10.76.1.0/24         EBgp     via 10.74.255.4     path 12076 65041 16550

── MCR mcr-mcc-zrh AS 65041 (Megaport Looking Glass) ──
  ✓ BGP table: 4 prefix(es)
    10.74.0.0/16         from 192.168.43.2    path 12076      vxc mcc-zrh-primary  best
    10.76.1.0/24         from 169.254.55.17   path 16550      vxc mcc-gcp-zrh  best

── Google Cloud Router cr-mcc-zrh AS 16550 (europe-west6) ──
  ✓ learned: 3 route(s)
    10.74.0.0/16         via 169.254.55.18   path 65041 12076 ACTIVE

── end to end ──
  ✓ Azure gateway learns 10.76.1.0/24 (Google subnet), path 12076 65041 16550
  ✓ Google router learns 10.74.0.0/16 (Azure VNet), path 65041 12076
```

AS paths: 65515 Azure gateway, 12076 Microsoft edge, 65041 the MCR, 16550 Google Partner
Interconnect.

## Ping Google → Azure

From the Google VM to the private Azure netshoot container, over the MCR, no internet:
- 20/20 replies, `curl` returned `hello from azure`.
- RTT avg **96.5 ms** (92.9 to 116.6), TTL 61.

This high RTT came from the Google port in Stockholm (see below). With the Zurich port, the path
is Zurich ↔ Sweden Central only. That RTT is not measured yet; contributions welcome.

## Lessons learned

- **A pairing key offers Google ports in many metros.** In our run Megaport listed 12 Google ports
  across Europe. The first version of `link` took the first one and bought Stockholm, which gave
  96 ms. `link` now picks the port in the MCR's metro (`/v2/locations` → `metro`) and stops if
  there is none.
- **A pairing key is single use.** To move a VXC, delete the attachment and create a new one.
- **Deleting an attachment right after deactivating it** can return 400 "resource is not ready".
  Wait a minute and run the command again.
- **ExpressRoute gateway ErGw1AZ ignores the public IP you pass it.** It assigns its own IP and
  leaves yours orphaned. The lab no longer creates one.
- **Missing resource providers** fail late: the container PUT returned
  `MissingSubscriptionRegistration` for Microsoft.ContainerInstance. `check` and `up providers` now
  catch this before any change.
- **Small VMs can be out of capacity** (`AllocationFailed` in Sweden Central). A netshoot container
  in a delegated subnet is faster to start, cheaper, and answers ping and `curl`.
- **ARM DELETE returns 204 for a resource that doesn't exist.** The lab prints that as "already
  absent", so a second `down` shows that nothing was left.
- **The MCR has no delete of its own.** Megaport cancels it with its last VXC (`CANCEL_NOW`).
- **The ExpressRoute circuit bills while Not provisioned.** Run `up link` soon after
  `up circuit --cloud azure`, and `down circuit` when done.
