# vtp-config-skill

Claude Code skills for VTP calculator configuration.

Install: copy a skill folder to `~/.claude/skills/` (on Windows `C:\Users\<you>\.claude\skills\`)
and restart Claude Code; the skill then appears as a `/` command. Both skills need `uv`, the AWS
CLI (`aws sso login --profile aws_ca`), an authenticated GitHub CLI (`gh`) and local clones of
`vtp-engine` and `vtp-streamlit`. Paths in the `SKILL.md` files are the author's; edit them if
yours differ.

## add-new-msid

Adds a new MSID (site) to the VTP calculator end to end: config rows, S3 `msid_buses.csv`,
MSID and BMU SEV build and checks (`build_sev.py`), SEV version registries, and the dev and
prod deploy. See `add-new-msid/SKILL.md`.

    /add-new-msid add <MSID>, <BMU>, <site>, <MW> MW, effective from <YYYY-MM-DD>, aws ID <n>, <n> EVs

## update-baselines

Updates the SEV baselines of MSIDs already live in the calculator, for a new CSO season (all
sites) or a CSO re-run of one or a few sites. `update_sev.py` downloads the season's CSO
parquets from S3 (`sites.csv` maps each MSID to its S3 folder and feeders), reads the previous
baselines from the calculator database's Parquet copy in the prod state bucket, builds the new
MSID and BMU SEVs, plots MSID and BMU before/after, writes a summary CSV, and with
`--write-config` appends the SEV version registry rows. See `update-baselines/SKILL.md`.

    /update-baselines update all baselines to summer_2027 from 2027-04-01
    /update-baselines update Thornton Heath and Croydon from the new winter_2026 CSO run, effective 2027-01-05

When a site is onboarded with add-new-msid, add its row to `update-baselines/sites.csv`.
