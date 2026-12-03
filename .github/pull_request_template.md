## What and why

## Tested

- [ ] `python -m compileall -q lab.py labkit` and `python lab.py -h`
- [ ] `--dry-run` for each `up` / `down` layer touched
- [ ] live run (which layers, time measured, `leftovers` clean afterwards)

## Checklist

- [ ] new settings in `lab.yaml` (commented) + `labkit/config.py`
- [ ] new resources have a `down` and appear in `leftovers`
- [ ] README / docs updated; measured results added to `docs/results.md`
- [ ] no IDs, keys, emails or logs in the diff
