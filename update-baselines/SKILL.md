---
name: update-baselines
description: Update the SEV baselines of MSIDs already live in the VTP calculator, for a new CSO season (all sites) or a CSO re-run of one or a few sites. Use when asked to "update the baselines", "refresh the SEVs for summer 2027", "roll the baselines to the new season", or "update <site>'s baseline from the new CSO run". Downloads the season's CSO parquets from S3, reads the previous baselines from the calculator database (prod Parquet copy), builds the new MSID and BMU SEVs, plots MSID and BMU before/after, writes a summary, appends the SEV version registry rows, and covers the dev and prod deploy and upload. For a brand-new MSID use add-new-msid instead.
---

# Update existing SEV baselines

`<skill>` below is this skill's folder: `update_sev.py` and `sites.csv` live there.

## How it works

- **Previous baseline = the database.** The script reads what the calculator
  has loaded from prod's Parquet copy of the database:
  `s3://vtp-streamlit-state-979471311012-eu-west-1/silver_cal_msid_baseline/msid_baseline.parquet`
  and `silver_cal_bmu_sev/bmu_sev.parquet` (`--db dev` for the dev bucket). These
  hold one profile per MSID / BMU: the versions active on the last day loaded
  (the script prints that timestamp). `weekday` 0 = Monday and the
  `1900-01-01Thh:mm` timestamp is UK-local time of day.
- **Cross-check.** For each MSID and BMU it finds the registry file active the
  day before the effective date and compares the db profile with that file's
  archived copy in `bronze_cal_sev/`. A mismatch stops the run (a version was
  loaded that the registry does not expect on that date, e.g. a newer row
  starts between the db snapshot and the effective date). `--allow-db-mismatch`
  goes on with the db profile; only use it once you understand why.
- **New MSID SEV** from the season's parquet(s): newest
  `grid_power[_N]_unopt_avg_*.parquet` in
  `s3://zenobe-commercial-data/cso_outputs/seasonal_cso/<s3_folder>/<season>/`,
  feeders summed, 30-minute means, 336 slots Monday to Sunday (same `week()` as
  add-new-msid's `build_sev.py`).
- **New BMU SEV = db BMU SEV + sum of (new - db) for the updated MSIDs**, slot by
  slot on (weekday, HH:MM). MSIDs not updated keep their current baseline, and
  the result reconciles exactly (asserted).
- **Scope**: every MSID live on its BMU's effective date (`msid.csv`
  `effective_start_date` <= date, `effective_end_date` empty or >= date), or
  only `--sites`. A site with no parquet for the season is reported
  `[MISSING]` and keeps its baseline.
- **`sites.csv`** maps each MSID to its S3 folder and feeders (`1+2` = sum of
  feeders 1 and 2, empty = the site total file). Coventry 1 = feeder 3 and
  Coventry 2 = feeders 1+2 (that is what has been live since the 1 Dec 2026
  swap). Every MSID needs a row; add-new-msid adds one for new sites.

## Steps

### 1. Inputs

Confirm or ask:
- **Season folder** in S3, e.g. `summer_2027` (`aws s3 ls .../seasonal_cso/<folder>/`
  shows which seasons exist for a site).
- **Effective date** (future, not yet run), plus any per-BMU overrides
  (`--effective-bmu V__MZENO001=2027-04-05`).
- **Scope**: all live MSIDs, or named sites.
- **Output folder**: the season folder under
  `C:\Users\MengSong\OneDrive - Zenobe\Commercial - General\08. Fleet\22. EV Flexibility\VTP\Baseline\`,
  e.g. `...\Baseline\2027 Summer`. Outputs go to `<out>\sev update <YYYYMMDD>\`,
  parquets to `<out>\cso parquet\<season>\`.
- **Simulation date** for the registries' `unopt_simulation_date`: by default
  each row gets its source parquet's S3 upload date; pass `--sim-date` to set one
  date for every row (e.g. the date the CSO run was done).

If AWS says the SSO token has expired, ask the user to run
`! aws sso login --profile aws_ca`.

### 2. Engine branch

Engine repo `C:\Code\vtp_automation` (GitHub `ZenobeEnergy/vtp-engine`):
`git fetch`, then branch from `origin/main`, e.g. `sev-<season>` or
`sev-update-<site>`. Config dir:
`C:\Code\vtp_automation\src\vtp_engine\calculator\config`.

### 3. Dry run and review

```
uv run --no-project --with pandas --with pyarrow --with matplotlib python -I "<skill>/update_sev.py" \
  --season summer_2027 --effective 2027-04-01 [--effective-bmu BMU=YYYY-MM-DD ...] \
  [--sites "Thornton Heath" "Croydon"] \
  --config-dir "C:\Code\vtp_automation\src\vtp_engine\calculator\config" \
  --out-dir "C:\Users\MengSong\OneDrive - Zenobe\Commercial - General\08. Fleet\22. EV Flexibility\VTP\Baseline\2027 Summer"
```

It writes to `<out>\sev update <YYYYMMDD>\`:
- `msid_sev_<Label>_<YYYYMMDD>.csv` per updated MSID, `sev_<BMU>_<name>_<YYYY-MM-DD>.csv` per affected BMU;
- `msid_before_after_<YYYYMMDD>.png` (one panel per MSID: db before in grey, after in blue, grid capacity dashed red);
- `bmu_before_after_<YYYYMMDD>.png` (one panel per BMU, same layout);
- `sev_update_summary_<YYYYMMDD>.csv` (before/after MWh per week, change %, peaks, peak vs capacity, MWh per bus per week, previous and new file, sources);
- `_manifest_<YYYYMMDD>.json` (the registry rows) and `_db\` (the db snapshot used).

Read the console and report to the user:
- `[FLAG]` lines: peak above grid capacity, or change over 50%;
- `[MISSING]` (no parquet for the season), `[WARN]` (byte-identical parquets,
  registry file not archived), `[note]` (several files for one feeder: the newest
  is used; check it is the right run);
- MWh per bus per week against similar sites (winter 2026 roughly 0.9 to 2.4);
- open both PNGs.

Re-running with the same arguments overwrites the same files, so fix and re-run
freely before the files are uploaded.

### 4. Write the config

Re-run the same command with `--write-config`. It appends one row per updated
MSID to `msid_sev_versions.csv` and one per affected BMU to `sev_versions.csv`
(`id,sev_file,effective_start_date,unopt_simulation_date`, keeping the files'
LF line endings), and skips a row whose id and date already exist. Old rows stay.
Check `git diff` shows only appended rows. Review `msid.csv` grid capacities and
bus counts at the same time if the user says they changed; `bmu.csv` is not
touched (the BMU name in the file names comes from it).

### 5. Test, deploy, upload

As in the add-new-msid skill, steps 7 and 8
(`~/.claude/skills/add-new-msid/SKILL.md`): `uv run poe all`, commit only the
config CSVs, push, pin `vtp-streamlit` on a `deploy-<branch>` branch, dispatch
`02-deploy-to-dev.yaml` with `vtp_ui_ref=main`, then merge and
`03-deploy-to-prod.yaml` when the user asks. Never merge the pin branch.

After each deploy the user uploads every CSV in `sev update <YYYYMMDD>\` on the
calculator page: BMU SEVs in "Drop SEV baseline files", MSID SEVs in "Drop
per-MSID baseline files" (both save to the same folder; both take multiple
files). Then select a date on or after the effective date and press
"↻ Re-sync config": the message should list the BMUs and MSIDs with no skipped
or failed files. Upload on prod before the effective date is run.

## Watch out for

- **Same file name, new content.** The engine treats a version as loaded by file
  name. If files for this effective date were already uploaded and you re-run,
  re-upload them and press Re-sync for each affected date.
- **The db is a snapshot.** It reflects the last day the calculator loaded
  baselines. If the registry has versions starting between that day and the
  effective date, the cross-check stops the run: either wait until they are
  loaded, or choose the effective date accordingly.
- **S3 files can be replaced.** Nottingham's winter 2026 parquet was re-uploaded
  on 29 Oct 2026, after the winter SEVs were built, and gives 3.5% less energy
  than the live baseline. A `[note]` about several files, or a small unexpected
  change, usually means a re-run in S3: confirm with whoever runs the CSO.
- **Known capacity flag.** Coventry 2 (feeders 1+2) peaks at 3,000 kW against a
  2.5 MW `grid_capacity_mw`, and Coventry 1 (feeder 3) at 2,500 kW against
  3 MW: the capacities in `msid.csv` look swapped like the SEVs were. Raise it,
  do not change it silently.
- Hunslet Park 1 is retired (end 2026-12-02) and drops out of scope; Hunslet
  Park 2 takes the whole site file.
- Write SEV CSVs only through the script (CRLF, no BOM, 7 dp); never edit them in Excel.
- For a brand-new MSID use the add-new-msid skill: this one only replaces
  baselines that are already in the db.
