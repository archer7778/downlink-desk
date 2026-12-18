# Archive analysis: SatNOGS radio evidence against the catalogue

Downlink Desk watches one satellite's telemetry live. This folder asks a wider question of the SatNOGS
Network archive: **for a group of satellites, does what volunteer stations actually hear agree with
the status the official catalogue gives them?**

```bash
pip install -e ".[analysis]"
python -m analysis.archive_vs_catalogue --country AU
python -m analysis.archive_vs_catalogue --norad 60527 60469 --days 90
```

It pulls each satellite's recent observations from SatNOGS Network (at most 300 each, 1.5 s apart, cached
in `analysis/cache/`), turns them into a pandas table, and works out per satellite:

- **heard / vetted:** observations vetted good, with a signal marked on the waterfall, or with decoded
  data, out of all that were vetted either way (failed and unvetted observations are left out)
- **last heard**, how many **stations** heard it, and how many observations carried **decoded** frames
- a plain **verdict:** heard regularly, heard rarely, silent lately, or not enough evidence
- whether the verdict **disagrees** with the catalogue (listed operational but rarely or never heard)

It also scores **stations** by how often they hear satellites known to be transmitting, with a Beta
prior so a station with two lucky passes doesn't top the table, and counts heard passes per week.

The catalogue status comes from CelesTrak's SATCAT, or from a CSV with `--status-csv` (CelesTrak
rate-limits and is sometimes unreachable).

## First results: Australian satellites, December 2026

[results/report.md](results/report.md) has the full table. Of the 11 Australian satellites SatNOGS
lists as in orbit, CelesTrak listed 9 as operational on 8 December. Only two, **CUAVA-2** and **Waratah
Seed-1**, are heard regularly (about 90% of vetted passes, with decoded frames from 17 to 23 stations).
Six others listed as operational are heard on fewer than 1 in 10 vetted passes.
SKYKRAFT-1A and 1C have no SatNOGS observations scheduled at all.

**This is a question, not a verdict.** Silence on SatNOGS doesn't prove a satellite is dead: it may only
transmit over its own ground station, on S-band, or when commanded. The next step is to check each one
against its operator.

## Files

| File | What it is |
|---|---|
| `archive_vs_catalogue.py` | The analysis: fetching, pandas/NumPy functions, report, command line |
| `inputs/celestrak_status_2026-12-08.csv` | Catalogue status used for the December run |
| `results/` | Output of the last run: report, per-satellite table, heard per week, stations |
| `../tests/test_analysis.py` | Tests on made-up observations (no network) |

SatNOGS data is © the SatNOGS contributors, CC BY-SA 4.0. Please ask the Libre Space Foundation before
pulling the archive in bulk.
