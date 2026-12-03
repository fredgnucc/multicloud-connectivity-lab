# Cost

Prices from our runs (Megaport billing market Switzerland, CHF, month-to-month). Check your own
market: `up link --dry-run` bodies can be priced for free with `POST /v3/networkdesign/validate`.

| Item | Price | Bills from | Stops at |
|---|---|---|---|
| ExpressRoute circuit, Standard Metered 50 Mbps | Azure ExpressRoute pricing | `up circuit --cloud azure`, even while Not provisioned | `down circuit --cloud azure` |
| ExpressRoute gateway ErGw1AZ | Azure VPN / ExpressRoute gateway pricing, hourly | `up gateway` | `down gateway --force` (kept by `down` otherwise) |
| MCR 1 Gbps (smallest) | CHF 558.62 / month | `up link` (the buy) | `down link` (CANCEL_NOW, when its last VXC is gone) |
| VXC 50 Mbps to Azure, Zurich | CHF 112.28 / month | `up link --cloud azure` | `down link --cloud azure` |
| VXC 50 Mbps to Google, Zurich | CHF 112.28 / month | `up link --cloud google` | `down link --cloud google` |
| Google Partner attachment 50 Mbps | USD 0.05417 / hour, plus egress | `up gcplink` (activation) | `down gcplink` |
| VPC, subnet, Cloud Router, disabled attachment | free | | |
| Ping targets: Azure netshoot container (1 vCPU, 1 GB) + Google e2-micro (Zurich, no free tier) | ~USD 0.05 / hour together, plus the Google disk | `up vm` | `down vm` (and `down`) |

With `megaport.term: 1` there is no minimum term: Megaport bills by the hour from the buy until
`CANCEL_NOW`. A one-hour test of the Megaport part is about CHF 1.1 (MCR + two VXCs: CHF 782.18 / 730 h).

ExpressRoute gateways take 30 to 45 minutes to build, so `down` keeps them unless `--force`; they
keep billing while kept. `python lab.py leftovers` lists everything still billing.
