---
name: add-new-msid
description: Add a new MSID (site) to the VTP calculator, end to end. Use when asked to "add <MSID>, <BMU>, <site>, <MW>, effective from <date>, aws ID <n>, <n> EVs", to onboard a new depot or site onto a BMU, or to build the MSID SEV and BMU SEV for a new site. Covers the config rows (msid.csv, bmu.csv, S3 msid_buses.csv), downloading the CSO parquet, building and checking the MSID and BMU SEV files, the before/after plots, the SEV version registries, and the dev and prod deploy.
---

# Add a new MSID to the VTP calculator

A typical request gives: MSID, BMU, site label, grid capacity (MW), effective
date, metering source and site id (e.g. "aws ID 65"), and bus count.
`<skill>` below is this skill's folder; `build_sev.py` lives there.

## The model, in short

- **Two kinds of baseline.** Each MSID has an MSID SEV (its own representative
  week). Each BMU has a BMU SEV, the sum of its live MSIDs. The engine uses the
  BMU SEV for the BMU baseline and the MSID SEVs to split it across MSIDs.
- **SEV format.** 336 half-hour rows, Monday-to-Sunday from midnight. Header is
  exactly `Datetime,power kW,weekday`, Datetime `dd/mm/yyyy HH:MM`, 7 dp with
  trailing zeros stripped, CRLF, no BOM. Only weekday and time of day matter; the
  calendar dates are arbitrary, so files built from different weeks still line up.
- **Adding MSIDs together** is always slot by slot on (weekday, HH:MM). Times are
  UK local; the CSO parquets have no timezone and are assumed to be UK local, as
  for every existing SEV.
- **Versioning.** The engine picks the SEV file by registry row, never by name:
  `msid_sev_versions.csv` (per MSID) and `sev_versions.csv` (per BMU), each row
  `id,sev_file,effective_start_date,unopt_simulation_date`, ISO dates only (the
  version pick is a string compare). A new BMU SEV version starts on the new
  MSID's effective date.
- **Where the files live.** Config CSVs ship in the engine repo. The SEV CSVs do
  not: they must be on the calculator engine's EFS disk (`/mnt/calc/data/sev`),
  and the only way to put them there is the calculator page's "Drop SEV baseline
  files" uploader. See "Things that do not work".

## Steps

### 1. Gather and check the inputs

Confirm from the request, or ask: MSID (13 digits), BMU id, label, buses, grid
capacity MW, effective date, metering source (`aws_gold`, `aws_silver` or
`ftp`), AWS site id or FTP path, sort order (next number within the BMU). Look
at the BMU's current rows in `msid.csv` and `bmu.csv` first.

Repos: engine `C:\Code\vtp_automation` (GitHub `ZenobeEnergy/vtp-engine`),
deploy `C:\Code\vtp-streamlit`. Config dir:
`C:\Code\vtp_automation\src\vtp_engine\calculator\config\`. Start from the latest
`origin/main`: `git fetch` and branch from it, e.g. `config-<site>`.

### 2. Config rows (engine repo)

- **`msid.csv`**: append one row. Columns (check the header, it grows):
  `msid_id,bmu_id,label,nb_buses,grid_capacity_mw,forecast_margin,metering_scaler,sort_order,effective_start_date,metering_source,aws_site_id,ftp_path,effective_end_date,fallback_source`
  (14 columns since #235; count the fields of the new rows against the header).
  Defaults: `forecast_margin` 1.1, `metering_scaler` 1; `ftp_path` empty for AWS
  sites (FTP sites use `Transport UK London Bus Ltd` and an empty `aws_site_id`);
  `effective_end_date` empty; `fallback_source` empty for AWS sites (FTP/Stark
  sites with an AWS meter use `aws_gold` there). The label is what the SEV
  file names use. A site's AWS id given as "Site ID" in a table is `aws_site_id`.
- **`bmu.csv`**: set `nb_buses` to the sum over the BMU's MSIDs and add the
  site's abbreviation to `name` (`Gui` -> `Gui_TH`, `Cam` -> `Cam_Edg`). The row
  is not versioned, so leave `effective_start_date` alone. For a new BMU, add a
  row.

### 3. Pipeline registry in S3

Append the site to `config/msid_buses.csv` in **both** state buckets:
`s3://vtp-streamlit-state-979471311012-eu-west-1/` (prod) and
`s3://vtp-streamlit-state-dev-979471311012-eu-west-1/` (dev). Header
`msid,bmu,msid_num,site,buses,start_date,max_mw,end_date` (8 columns since
2026-12-08); dates `dd/mm/yyyy`; `msid_num` = sort order; CRLF. A new site has
an empty `end_date`, so its row ends with a trailing comma, e.g.
`2600003677080,V__JZENO002,2,Thornton Heath,83,09/12/2026,4.275,` + CRLF.
Count the fields (8) on the appended line and the header before uploading; if
the header has changed again, follow it, not this note. `end_date` is filled only
when a site is retired (Hunslet Park 1: `02/12/2026`), mirroring
`effective_end_date` in `msid.csv`. Download, confirm both copies are identical,
append with CRLF (`[IO.File]::AppendAllText` or `printf '...\r\n'`), upload to
both, download again and compare hashes. The copy in the repo
(`data/config/msid_buses.csv`) is stale; S3 is the live one.

### 4. Get the CSO parquet

Source: `s3://zenobe-commercial-data/cso_outputs/seasonal_cso/<site_folder>/<season>_2026/grid_power*_unopt_avg_*.parquet`.
List the folder first (`aws s3 ls`); folder names are prefixed by operator
(`ar_thorntonheath`, `rb_greatknollys`, `rt_thelimes`, `bbt_summerstown`,
`td_harrogatebusdepot`). Multi-feeder sites have `grid_power_1`, `_2`, ...

Save to `C:\Code\VTP-trial\site_data_analytics\2026 <Season>\` as
`<Label>_<sim date> <season>_grid_power[_N]_unopt_avg.parquet`. The `<sim date>`
is the season's unopt simulation date (winter 2026: `20261026`) and goes in the
registries' `unopt_simulation_date`.

Add the new MSID to the update-baselines skill's
`~/.claude/skills/update-baselines/sites.csv`
(`msid_id,label,s3_folder,feeders,note`; feeders empty for the site total file,
`1+2` to sum feeders) so later seasonal updates include it.

If AWS says the SSO token has expired, ask the user to run
`! aws sso login --profile aws_ca`.

### 5. Build, check and plot the SEVs

Find the BMU's live BMU SEV before the change: the last row for the BMU in
`sev_versions.csv` gives the file name; the local copy is under
`2026 <Season>\bmu sev aggregation\bmu sev generated\` or a
`2026 <Season>\sev update <date>\` folder. Then:

```
uv run --no-project --with pandas --with pyarrow --with matplotlib python -I "<skill>/build_sev.py" \
  --label "<Label>" --bmu <BMU> --bmu-name <new bmu.csv name> --effective <YYYY-MM-DD> \
  --parquet "<parquet>" [--parquet "<feeder 2 parquet>"] \
  --prev-bmu-sev "<previous BMU SEV csv>" \
  --out-dir "C:\Code\VTP-trial\site_data_analytics\2026 <Season>\sev update <YYYYMMDD>"
```

It writes `msid_sev_<Label>_<YYYYMMDD>.csv` per site, `sev_<BMU>_<name>_<YYYY-MM-DD>.csv`,
a `_manifest_<BMU>_<YYYYMMDD>.json` (sites, previous BMU SEV path), and redraws two
summary plots from every manifest in the folder for that date:
`sev_all_msids_<YYYYMMDD>.png` (one panel per new MSID SEV, with its BMU, peak and
MWh/week) and `sev_all_bmus_<YYYYMMDD>.png` (one panel per affected BMU: before in
grey, after in black, each new site stacked in its own colour). Each BMU run adds
to both plots, so after the last run they cover the whole batch. Redraw them only
with `--summary-only --effective <date> --out-dir <dir>`. Keep the manifests: they
are what the summary plots are drawn from. Leave out `--prev-bmu-sev` for a new BMU. Several
`--parquet` are summed (an MSID fed by several feeders).

**Several sites on one BMU with the same effective date: one run per BMU**, not
one per site, using `--site "<Label>" "<parquet>" [...]` once per site instead of
`--label/--parquet`. It writes one BMU SEV (previous + all new sites), one
BMU panel in the summary plot with each new site stacked, and one MSID SEV per
site. Running per site would overwrite the BMU file and manifest with the same
name and lose the true "before". Sites on the same BMU with different dates:
one run per date, each using the previous run's BMU SEV as `--prev-bmu-sev`.
Output folder: always `sev update <effective YYYYMMDD>` (named by effective date,
not build date). A later refresh of SEVs for the same effective date (re-run CSO)
goes in the same folder: the run overwrites the changed MSID/BMU SEVs and their
manifest, so the folder always holds the one current set to upload, and the
summary plots are redrawn over all of it.

Before building, confirm the local previous BMU SEV is the one prod loaded: its
`sha256[:12]` should match an object in the prod state bucket's
`bronze_cal_sev/<sha12>_<name>`.

What it does: resamples to 30-min means; summer exports are trimmed to the first
whole midnight week, winter exports (exactly 7 days from 10:00) have their
pre-midnight head moved forward 7 days; the BMU SEV is the previous BMU SEV plus
the new MSID, keyed on (weekday, HH:MM), on the previous file's date grid. It
asserts 336 slots, no NaN or negatives, energy conserved, BMU = previous + MSID,
and the file format.

Then review the result and report it to the user:
- peak vs grid capacity (should be under it) and MWh per bus per week against
  similar sites (winter 2026: roughly 0.9 to 1.9);
- daily MWh steady across the week, no odd spike at the Monday 10:00 join;
- open the two summary plots (`sev_all_msids_*.png`, `sev_all_bmus_*.png`).

### 6. SEV version registries (engine repo)

Append one row to each, effective date = the MSID's start date, simulation date
from step 4:
- `msid_sev_versions.csv`: `<msid>,msid_sev_<Label>_<YYYYMMDD>.csv,<YYYY-MM-DD>,<sim date ISO>`
- `sev_versions.csv`: `<BMU>,sev_<BMU>_<name>_<YYYY-MM-DD>.csv,<YYYY-MM-DD>,<sim date ISO>`

### 7. Test, commit, deploy to dev

1. In the engine repo: `uv run poe all` (needs the AWS login for the e2e checks;
   about 6 minutes). Commit only the config CSVs, push the branch.
2. In `vtp-streamlit`, branch `deploy-config-<site>` from `origin/main`: set
   `pyproject.toml` `[tool.uv.sources] vtp-engine.rev` to the engine branch (Edit
   tool, not PowerShell Set-Content), `uv lock --upgrade-package vtp-engine`,
   check the lock moved only to the new commit, commit, push.
3. `gh workflow run 02-deploy-to-dev.yaml --ref deploy-config-<site> -f vtp_ui_ref=main`.
   `vtp_ui_ref` is the vtp-ui branch: always `main` for a config change.
4. Check `gh run list --workflow 02-deploy-to-dev.yaml --branch <branch> --json headSha`
   equals the pushed SHA, wait (`gh run watch <id> --exit-status`, about 8 min),
   and confirm "Built vtp-engine @ ...<engine sha>" in `gh run view <id> --log`.
5. Tell the user to upload the two SEV CSVs on the dev calculator page.

### 8. Merge and deploy to prod (when the user asks)

1. Open the engine PR (branch -> main), then
   `gh pr checks <n> --watch && gh pr merge <n> --squash` - chained with `&&` so a
   red check never merges. If checks fail, stop and tell the user (live-data e2e
   tests can fail on unmodified main: confirm that before proposing to go on).
2. In `vtp-streamlit`, branch from `origin/main` with `rev = "main"`,
   `uv lock --upgrade-package vtp-engine`, PR titled
   `Bump vtp-engine to <sha> (<what>, engine #<n>)`, wait for checks,
   squash-merge. That auto-deploys dev. Do not merge the `deploy-config-*` pin
   branch.
3. Before dispatching prod, check what else it would ship: the last
   `03-deploy-to-prod.yaml` run's `headSha` against `origin/main`
   (`git log <sha>..origin/main`), engine commits between the old and new pins,
   and vtp-ui commits since that run. If anything unrelated is queued, tell the
   user before going on.
4. `gh workflow run 03-deploy-to-prod.yaml --ref main -f vtp_ui_ref=main`. It
   waits for approval: leave that to the user, then confirm the result and the
   built engine SHA.
5. Tell the user to upload the two SEV CSVs on the prod calculator page; without
   them, runs from the effective date report the baseline as missing.

## Things that do not work (checked 2026-12-04)

- **Pushing SEV CSVs from the laptop.** The analyst SSO role is denied
  `ecs:ExecuteCommand` and `ecs:RunTask`. Files put in S3
  `calculator_inbox/sev/` reach the disk only through `sync_inbox`, which the
  dashboard's normal Run (the always-on engine service) never calls. Use the
  dashboard uploader.
- **The local `vtp.db`** (`C:\Users\MengSong\.vtp_calculator`) is months old. To
  see what prod has loaded, read the engine's Parquet copy in the prod bucket:
  `silver_cal_msid_baseline/msid_baseline.parquet` and
  `silver_cal_bmu_sev/` (bucket versioned, so earlier copies are there).
  Uploaded files are archived in `bronze_cal_sev/<sha256[:12]>_<name>`: two
  uploads with the same prefix had identical content.

## Watch out for

- An existing winter aggregation script (`2026 Winter\bmu sev aggregation\`)
  only knows the season start dates; don't edit it for a mid-season addition,
  use `build_sev.py`.
- Copied or mislabelled source files have happened before (summer Harrogate was
  Keighley's file; summer Walworth 1 and 2 were byte-identical). If a new file's
  hash matches another site's, stop and tell the user.
- Write the SEV CSVs with pandas via `build_sev.py`, never by hand in Excel.
- Use PowerShell here-strings or Bash heredocs for commit messages; end commits
  and PR bodies with the attribution lines the session asks for.
