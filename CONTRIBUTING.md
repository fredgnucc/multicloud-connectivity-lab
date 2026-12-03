# Contributing

Issues and pull requests are welcome: bug reports from live runs, measured results (timings, RTT)
from other regions, new metros, new clouds or providers.

## This lab costs money

Most `up` layers buy real things: the ExpressRoute circuit, the MCR, VXCs, the gateway, the
Google attachment. See [docs/reference/cost.md](docs/reference/cost.md).
- Use `--dry-run` to see each PUT and Megaport buy, with its body, without changing anything.
- Run `python lab.py leftovers` after every test.

## Before you open an issue

1. Run `python lab.py check` and `python lab.py status`, and include their output.
2. Attach the log of the failing run from `logs/` (one file per command), and the lines from
   `logs/changes.jsonl` for that run.
3. **Scrub first:** remove subscription and tenant IDs, Google project IDs, Megaport product UIDs,
   service and pairing keys, and email addresses. Never paste `lab.local.yaml` or an API key.

## Pull requests

Keep the style of the code you change:
- **`lab.yaml` is the single source of truth.** New settings go there, commented, with a dataclass
  in `labkit/config.py` and a check in `check()` for references by name.
- **Names are derived, not stored.** There is no state file; a re-run finds the same resources.
- **Raw REST.** No SDK classes, Bicep, Terraform or CLI calls; every call prints
  `METHOD path -> status`. PUTs are idempotent, and long-running operations are polled in one place.
- **One module per layer.** Each exposes `up(c, cfg, n)` and declares its prerequisites in
  `NEEDS` (`lab.py`).
- **Teardown is part of the feature.** A new resource needs its `down` and its line in `leftovers`.
- **Comments say why**, not what: API traps, ordering constraints.
- **Errors say what is wrong** and give the exact command to fix it.

Before you push:

```powershell
python -m compileall -q lab.py labkit
python lab.py -h
python lab.py up <layer> --dry-run     # for each layer you touched
python lab.py down <layer> --dry-run
```

If you ran it live, add the measured time or RTT to [docs/results.md](docs/results.md).

## License

By contributing, you agree that your contributions are licensed under the [MIT License](LICENSE).
