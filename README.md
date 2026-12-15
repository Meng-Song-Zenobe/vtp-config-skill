# vtp-config-skill

Claude Code skills for VTP calculator configuration.

## add-new-msid

Adds a new MSID (site) to the VTP calculator end to end: config rows, S3 `msid_buses.csv`,
MSID and BMU SEV build and checks (`build_sev.py`), SEV version registries, and the dev and
prod deploy. See `add-new-msid/SKILL.md`.

Install: copy the `add-new-msid` folder to `~/.claude/skills/`, then run `/add-new-msid` in
Claude Code, e.g.

    /add-new-msid add <MSID>, <BMU>, <site>, <MW> MW, effective from <YYYY-MM-DD>, aws ID <n>, <n> EVs
