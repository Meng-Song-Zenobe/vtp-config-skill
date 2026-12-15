"""Update the SEV baselines of MSIDs that are already live in the VTP calculator.

For each MSID in scope:
  1. download its unoptimised-average CSO parquet(s) for the season from
     s3://zenobe-commercial-data/cso_outputs/seasonal_cso/<s3_folder>/<season>/
     (folder and feeders from sites.csv next to this script);
  2. build the new MSID SEV (336 half-hours, Monday to Sunday, UK local);
  3. read the PREVIOUS baseline from the calculator database: prod's Parquet copy
     of the loaded baselines, silver_cal_msid_baseline / silver_cal_bmu_sev in the
     state bucket. Each previous profile is cross-checked against the archived CSV
     (bronze_cal_sev/) of the file the registry says is active the day before the
     effective date;
  4. new BMU SEV = previous BMU SEV (db) + sum over updated MSIDs of (new - previous),
     slot by slot on (weekday, HH:MM), so MSIDs not updated keep their baseline;
  5. checks, before/after plots for MSIDs and BMUs, a summary CSV, a manifest;
  6. with --write-config, append the version rows to msid_sev_versions.csv and
     sev_versions.csv in --config-dir.

Outputs go to  <out-dir>/sev update <YYYYMMDD>/  (SEV CSVs, plots, summary) and the
downloaded parquets to  <out-dir>/cso parquet/<season>/.

Example (seasonal refresh of every live MSID):
  uv run --no-project --with pandas --with pyarrow --with matplotlib python -I update_sev.py \
    --season summer_2027 --effective 2027-04-01 \
    --config-dir "C:/Code/vtp_automation/src/vtp_engine/calculator/config" \
    --out-dir "C:/Users/<you>/OneDrive - Zenobe/Commercial - General/08. Fleet/22. EV Flexibility/VTP/Baseline/2027 Summer"

One or a few sites:  add  --sites "Thornton Heath" "Croydon"  (labels or MSID ids).
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import math
import re
import subprocess
import sys
from datetime import timedelta
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import pandas as pd

HERE = Path(__file__).resolve().parent
DT_FMT = "%d/%m/%Y %H:%M"
DAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
FULL_DAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
CSO_BUCKET = "zenobe-commercial-data"
CSO_PREFIX = "cso_outputs/seasonal_cso"
STATE = {"prod": "vtp-streamlit-state-979471311012-eu-west-1",
         "dev": "vtp-streamlit-state-dev-979471311012-eu-west-1"}
TOL_KW = 1e-3


# ---- AWS ------------------------------------------------------------------------
def aws(args: list[str], profile: str) -> bytes:
    r = subprocess.run(["aws", *args, "--profile", profile], capture_output=True)
    if r.returncode != 0:
        err = r.stderr.decode(errors="replace").strip()
        if "Token has expired" in err or "sso" in err.lower() and "login" in err.lower():
            sys.exit(f"AWS SSO session expired: run  aws sso login --profile {profile}")
        raise RuntimeError(f"aws {' '.join(args)}: {err}")
    return r.stdout


def s3_list(bucket: str, prefix: str, profile: str) -> list[dict]:
    out, token = [], None
    while True:
        args = ["s3api", "list-objects-v2", "--bucket", bucket, "--prefix", prefix, "--output", "json"]
        if token:
            args += ["--continuation-token", token]
        page = json.loads(aws(args, profile) or b"{}")
        out += page.get("Contents", [])
        token = page.get("NextContinuationToken")
        if not token:
            return out


def s3_get(bucket: str, key: str, dest: Path, profile: str) -> Path:
    dest.parent.mkdir(parents=True, exist_ok=True)
    aws(["s3", "cp", f"s3://{bucket}/{key}", str(dest), "--only-show-errors"], profile)
    return dest


# ---- SEV helpers ----------------------------------------------------------------
def fmt(x: float) -> str:
    """7 dp with trailing zeros stripped: the format of the existing SEV CSVs."""
    s = f"{x:.7f}".rstrip("0").rstrip(".")
    return s if s not in ("", "-0") else "0"


def week(src: Path) -> pd.Series:
    """Parquet (1-min or 30-min) -> 336-slot half-hourly week, midnight to midnight.

    Exports longer than 7 days are trimmed to the first whole midnight week.
    Exports of exactly 7 days from e.g. 10:00 have the slots before the first
    midnight moved forward 7 days (same weekday and time of day).
    """
    raw = pd.read_parquet(src)
    col = "power" if "power" in raw.columns else raw.columns[0]
    assert raw.index.tz is None, f"{src.name}: tz-aware index, check the UK-local assumption"
    s = raw[col].resample("30min").mean()
    start = s.index[0].normalize()
    if s.index[0] != start:
        start += pd.Timedelta(days=1)
    whole = s.loc[(s.index >= start) & (s.index < start + pd.Timedelta(days=7))]
    if len(whole) < 336:
        assert len(s) == 336, f"{src.name}: {len(s)} half-hours, cannot form one week"
        s.index = s.index.where(s.index >= start, s.index + pd.Timedelta(days=7))
        whole = s.sort_index()
    assert len(whole) == 336 and whole.index.is_unique, f"{src.name}: {len(whole)} slots"
    assert not whole.isna().any(), f"{src.name}: NaN in the 7-day window"
    assert (whole >= -1e-6).all(), f"{src.name}: negative power"
    return whole


def keys_of(index: pd.DatetimeIndex) -> list[str]:
    return list(index.day_name() + " " + index.strftime("%H:%M"))


def file_keys(df: pd.DataFrame) -> list[str]:
    dt = pd.to_datetime(df["Datetime"], format=DT_FMT)
    return list(df["weekday"].str.strip() + " " + dt.dt.strftime("%H:%M"))


def slot_of(key: str) -> int:
    day, hm = key.split(" ")
    return FULL_DAYS.index(day) * 48 + int(hm[:2]) * 2 + int(hm[3:]) // 30


def write_sev(grid: pd.DatetimeIndex, values: pd.Series, path: Path) -> pd.DataFrame:
    """Write a SEV CSV on `grid` with values looked up by (weekday, HH:MM) key."""
    k = keys_of(grid)
    df = pd.DataFrame({"Datetime": grid.strftime(DT_FMT), "power kW": values.reindex(k).to_numpy(),
                       "weekday": grid.day_name()})
    assert not df["power kW"].isna().any(), f"{path.name}: missing slots"
    out = df.copy()
    out["power kW"] = [fmt(v) for v in out["power kW"]]
    out.to_csv(path, index=False)  # pandas writes CRLF on Windows, like the live files
    back = pd.read_csv(path)
    b = path.read_bytes()
    dt = pd.to_datetime(back["Datetime"], format=DT_FMT)
    assert b.splitlines()[0] == b"Datetime,power kW,weekday", f"{path.name}: header"
    assert b[:3] != b"\xef\xbb\xbf", f"{path.name}: BOM"
    assert b"\r\n" in b, f"{path.name}: not CRLF"
    assert len(back) == 336 and (dt.dt.day_name() == back["weekday"]).all(), f"{path.name}: weekday"
    assert (dt.diff().dropna() == pd.Timedelta("30min")).all(), f"{path.name}: not 30-min steps"
    assert dt.iloc[0].hour == 0 and dt.iloc[0].minute == 0, f"{path.name}: not a midnight start"
    assert (back["power kW"] >= -1e-6).all(), f"{path.name}: negative power"
    return back


def profile_from_db(df: pd.DataFrame, id_col: str, ident: str) -> pd.Series | None:
    """silver_cal_* rows -> Series keyed 'Monday HH:MM'. weekday 0 = Monday; the
    1900-01-01 utc_timestamp carries the UK-local time of day (no tz conversion)."""
    d = df[df[id_col] == ident]
    if d.empty:
        return None
    k = [f"{FULL_DAYS[w]} {t[11:16]}" for w, t in zip(d["weekday"], d["utc_timestamp"])]
    s = pd.Series(d["power_kw"].to_numpy(), index=k)
    assert s.index.is_unique and len(s) == 336, f"db profile {ident}: {len(s)} slots"
    return s


def profile_from_csv(data: bytes) -> pd.Series:
    df = pd.read_csv(io.BytesIO(data), encoding="utf-8-sig")
    df.columns = [c.strip() for c in df.columns]
    pw = next(c for c in df.columns if c.lower() in ("power kw", "power", "power_kw"))
    s = pd.Series(df[pw].to_numpy(dtype=float), index=file_keys(df.rename(columns={pw: "power kW"})))
    return s[~s.index.duplicated(keep="first")]


# ---- registries -----------------------------------------------------------------
def active(reg: pd.DataFrame, id_col: str, ident: str, day: str) -> dict | None:
    r = reg[(reg[id_col] == ident) & (reg["effective_start_date"] <= day)]
    return None if r.empty else r.sort_values("effective_start_date", kind="stable").iloc[-1].to_dict()


def append_rows(path: Path, rows: list[list[str]], id_col: str) -> int:
    text = path.read_bytes().decode("utf-8")
    nl = "\r\n" if "\r\n" in text else "\n"
    reg = pd.read_csv(path, dtype=str)
    have = set(zip(reg[id_col], reg["effective_start_date"]))
    new = [r for r in rows if (r[0], r[2]) not in have]
    for r in rows:
        if (r[0], r[2]) in have:
            print(f"[skip] {path.name}: {r[0]} already has a row from {r[2]}")
    if new:
        if not text.endswith(("\n", "\r")):
            text += nl
        text += "".join(",".join(r) + nl for r in new)
        path.write_bytes(text.encode("utf-8"))
    return len(new)


# ---- plots ----------------------------------------------------------------------
def _axes(ax, title: str) -> None:
    ax.set_xticks([i * 48 + 24 for i in range(7)])
    ax.set_xticklabels(DAYS)
    for i in range(1, 7):
        ax.axvline(i * 48, color="#dddcd8", lw=0.8)
    ax.set_xlim(0, 335)
    ax.set_ylim(bottom=0)
    ax.set_ylabel("kW")
    ax.set_title(title, fontsize=9.5, loc="left")
    ax.grid(axis="y", color="#e8e7e3", lw=0.8)
    for sp in ("top", "right"):
        ax.spines[sp].set_visible(False)


def _panel(ax, title: str, before: pd.Series, after: pd.Series, cap_kw: float | None, colour: str) -> None:
    xs = sorted(after.index, key=slot_of)
    x = [slot_of(k) for k in xs]
    ax.plot(x, before.reindex(xs).to_numpy(), color="#8a8985", lw=1.2, label="Before (db)")
    ax.plot(x, after.reindex(xs).to_numpy(), color=colour, lw=1.4, label="After")
    if cap_kw:
        ax.axhline(cap_kw, color="#d93025", lw=0.9, ls="--", label=f"Grid capacity {cap_kw:,.0f} kW")
    _axes(ax, title)
    ax.legend(frameon=False, fontsize=7, loc="upper right")


def _title(name: str, before: pd.Series, after: pd.Series) -> str:
    b, a = before.sum() / 2000, after.sum() / 2000
    pct = f"{(a / b - 1) * 100:+.0f}%" if b else "new"
    return (f"{name}: {b:,.1f} -> {a:,.1f} MWh/wk ({pct}), "
            f"peak {before.max():,.0f} -> {after.max():,.0f} kW")


def plot_grid(path: Path, title: str, panels: list[tuple], colour: str, ncol: int) -> None:
    ncol = 1 if len(panels) == 1 else ncol
    nrow = math.ceil(len(panels) / ncol)
    w = 8 if ncol > 1 else 14
    fig, axes = plt.subplots(nrow, ncol, figsize=(w * ncol, 2.8 * nrow), dpi=110, squeeze=False)
    for ax, (name, before, after, cap) in zip(axes.flat, panels):
        _panel(ax, _title(name, before, after), before, after, cap, colour)
    for ax in list(axes.flat)[len(panels):]:
        ax.set_visible(False)
    fig.suptitle(title, fontsize=13)
    fig.tight_layout(rect=(0, 0, 1, 1 - 0.35 / (2.8 * nrow)))
    fig.savefig(path)
    plt.close(fig)


# ---- main -----------------------------------------------------------------------
def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--season", required=True, help="CSO season folder, e.g. summer_2027")
    ap.add_argument("--effective", required=True, help="Effective start date YYYY-MM-DD")
    ap.add_argument("--effective-bmu", nargs="*", default=[], metavar="BMU=YYYY-MM-DD",
                    help="Per-BMU effective date overrides")
    ap.add_argument("--sites", nargs="*", help="MSID labels or ids to update (default: every live MSID)")
    ap.add_argument("--config-dir", required=True, type=Path, help="Engine calculator config dir")
    ap.add_argument("--out-dir", required=True, type=Path, help="Season folder, e.g. .../Baseline/2027 Summer")
    ap.add_argument("--db", choices=["prod", "dev"], default="prod", help="State bucket the previous baseline is read from")
    ap.add_argument("--sim-date", help="unopt_simulation_date for every row (default: per source, its S3 upload date)")
    ap.add_argument("--profile", default="aws_ca")
    ap.add_argument("--write-config", action="store_true", help="Append the registry rows to --config-dir")
    ap.add_argument("--allow-db-mismatch", action="store_true",
                    help="Go on when the db profile does not match the registry's active file")
    a = ap.parse_args()

    eff_default = pd.Timestamp(a.effective).strftime("%Y-%m-%d")
    eff_bmu = dict(x.split("=", 1) for x in a.effective_bmu)
    cfg = a.config_dir
    msid_cfg = pd.read_csv(cfg / "msid.csv", dtype=str).fillna("")
    bmu_cfg = pd.read_csv(cfg / "bmu.csv", dtype=str).fillna("")
    msid_reg = pd.read_csv(cfg / "msid_sev_versions.csv", dtype=str).fillna("")
    bmu_reg = pd.read_csv(cfg / "sev_versions.csv", dtype=str).fillna("")
    sites = pd.read_csv(HERE / "sites.csv", dtype=str).fillna("")
    bmu_name = dict(zip(bmu_cfg["bmu_id"], bmu_cfg["name"]))

    def eff_of(bmu: str) -> str:
        return pd.Timestamp(eff_bmu.get(bmu, eff_default)).strftime("%Y-%m-%d")

    # ---- scope: MSIDs live on their BMU's effective date ---------------------------
    live = msid_cfg[msid_cfg.apply(lambda r: r["effective_start_date"] <= eff_of(r["bmu_id"])
                                   and (not r["effective_end_date"] or r["effective_end_date"] >= eff_of(r["bmu_id"])),
                                   axis=1)]
    if a.sites:
        want = set(a.sites)
        scope = live[live["label"].isin(want) | live["msid_id"].isin(want)]
        unknown = want - set(scope["label"]) - set(scope["msid_id"])
        if unknown:
            sys.exit(f"Not live on the effective date (or unknown): {sorted(unknown)}")
    else:
        scope = live
    missing_map = set(scope["msid_id"]) - set(sites["msid_id"])
    if missing_map:
        sys.exit(f"No sites.csv row for MSID(s) {sorted(missing_map)}: add their S3 folder and feeders")

    out = a.out_dir / f"sev update {pd.Timestamp(a.effective):%Y%m%d}"
    pq_dir = a.out_dir / "cso parquet" / a.season
    out.mkdir(parents=True, exist_ok=True)

    # ---- previous baselines from the db (Parquet copy) -----------------------------
    state = STATE[a.db]
    db_dir = out / "_db"
    s3_get(state, "silver_cal_msid_baseline/msid_baseline.parquet", db_dir / "msid_baseline.parquet", a.profile)
    s3_get(state, "silver_cal_bmu_sev/bmu_sev.parquet", db_dir / "bmu_sev.parquet", a.profile)
    db_msid = pd.read_parquet(db_dir / "msid_baseline.parquet")
    db_bmu = pd.read_parquet(db_dir / "bmu_sev.parquet")
    meta = s3_list(state, "silver_cal_msid_baseline/msid_baseline.parquet", a.profile)
    print(f"[db] {a.db} baselines as of {meta[0]['LastModified'][:16] if meta else '?'} UTC "
          f"({db_msid['msid_id'].nunique()} MSIDs, {db_bmu['bmu_id'].nunique()} BMUs)")
    bronze = {}
    for o in s3_list(state, "bronze_cal_sev/", a.profile):
        name = o["Key"].split("/", 1)[1]
        m = re.match(r"^[0-9a-f]{12}_(.+)$", name)
        if m:
            bronze.setdefault(m.group(1), []).append(o)

    def check_db(kind: str, ident: str, reg: pd.DataFrame, id_col: str, db: pd.Series, day: str) -> str:
        act = active(reg, id_col, ident, day)
        if not act:
            print(f"[WARN] {kind} {ident}: no registry version active on {day}")
            return ""
        fname = act["sev_file"]
        objs = sorted(bronze.get(fname, []), key=lambda o: o["LastModified"])
        if not objs:
            msg = f"{kind} {ident}: registry file {fname} not in bronze_cal_sev, db not cross-checked"
            print(f"[WARN] {msg}")
            return fname
        data = aws(["s3", "cp", f"s3://{state}/{objs[-1]['Key']}", "-"], a.profile)
        ref = profile_from_csv(data)
        diff = (ref.reindex(db.index) - db).abs().max()
        if not diff <= 1e-4:
            msg = f"{kind} {ident}: db baseline differs from registry file {fname} (max {diff:.3g} kW)"
            if not a.allow_db_mismatch:
                sys.exit(f"[ERROR] {msg}. Was a version loaded after/before the effective date? "
                         "Re-run with --allow-db-mismatch to use the db profile anyway.")
            print(f"[WARN] {msg}")
        return fname

    # ---- download sources + build MSID SEVs ----------------------------------------
    hashes: dict[str, str] = {}
    msids = []  # dicts
    for _, r in scope.sort_values(["bmu_id", "sort_order"]).iterrows():
        mid, label, bmu = r["msid_id"], r["label"], r["bmu_id"]
        eff = eff_of(bmu)
        site = sites[sites["msid_id"] == mid].iloc[0]
        objs = s3_list(CSO_BUCKET, f"{CSO_PREFIX}/{site['s3_folder']}/{a.season}/", a.profile)
        feeders = [f for f in site["feeders"].split("+") if f] or [""]
        srcs = []
        for f in feeders:
            pat = re.compile(rf"/grid_power{'_' + f if f else ''}_unopt_avg_[^/]*\.parquet$")
            hits = sorted((o for o in objs if pat.search(o["Key"])), key=lambda o: o["LastModified"])
            if not hits:
                srcs = None
                break
            if len(hits) > 1:
                print(f"[note] {label}: {len(hits)} files for feeder '{f or 'total'}', using the newest "
                      f"{hits[-1]['Key'].rsplit('/', 1)[1]}")
            srcs.append(hits[-1])
        if srcs is None:
            print(f"[MISSING] {label}: no {a.season} parquet in {site['s3_folder']} - keeps its current baseline")
            continue
        paths = []
        for o in srcs:
            p = s3_get(CSO_BUCKET, o["Key"], pq_dir / site["s3_folder"] / o["Key"].rsplit("/", 1)[1], a.profile)
            h = hashlib.sha256(p.read_bytes()).hexdigest()
            if h in hashes and hashes[h] != o["Key"]:
                print(f"[WARN] {o['Key']} is byte-identical to {hashes[h]} - check the source")
            hashes[h] = o["Key"]
            paths.append(p)
        parts = [week(p) for p in paths]
        grid = parts[0].index
        new = pd.Series(parts[0].to_numpy(), index=keys_of(grid))
        for p in parts[1:]:
            new = new + pd.Series(p.to_numpy(), index=keys_of(p.index)).reindex(new.index)
        prev = profile_from_db(db_msid, "msid_id", mid)
        if prev is None:
            sys.exit(f"[ERROR] {label}: no MSID baseline in the db, cannot replace it")
        day_before = (pd.Timestamp(eff) - timedelta(days=1)).strftime("%Y-%m-%d")
        prev_file = check_db("MSID", mid, msid_reg, "msid_id", prev, day_before)
        fname = f"msid_sev_{label}_{pd.Timestamp(eff):%Y%m%d}.csv"
        write_sev(grid, new, out / fname)
        sim = a.sim_date or max(o["LastModified"][:10] for o in srcs)
        msids.append(dict(msid_id=mid, label=label, bmu=bmu, eff=eff, grid=grid, new=new, prev=prev,
                          file=fname, prev_file=prev_file, sim=sim, buses=float(r["nb_buses"] or 0),
                          cap_kw=float(r["grid_capacity_mw"] or 0) * 1000,
                          sources=[o["Key"] for o in srcs]))
        b, n = prev.sum() / 2000, new.sum() / 2000
        print(f"[ok] {fname}: {b:,.1f} -> {n:,.1f} MWh/wk, peak {new.max():,.0f} kW"
              f" (capacity {float(r['grid_capacity_mw'] or 0) * 1000:,.0f} kW)")

    if not msids:
        sys.exit("Nothing to update.")

    # ---- BMU SEVs: previous (db) + sum of (new - previous) --------------------------
    bmus = []
    for bmu in sorted({m["bmu"] for m in msids}):
        mm = [m for m in msids if m["bmu"] == bmu]
        eff = eff_of(bmu)
        prev = profile_from_db(db_bmu, "bmu_id", bmu)
        if prev is None:
            sys.exit(f"[ERROR] {bmu}: no BMU SEV in the db")
        day_before = (pd.Timestamp(eff) - timedelta(days=1)).strftime("%Y-%m-%d")
        prev_file = check_db("BMU", bmu, bmu_reg, "bmu_id", prev, day_before)
        delta = sum((m["new"] - m["prev"].reindex(m["new"].index)) for m in mm)
        after = prev + delta.reindex(prev.index)
        after[(after < 0) & (after > -TOL_KW)] = 0.0
        assert (after >= 0).all(), f"{bmu}: negative BMU SEV - db BMU SEV smaller than its MSIDs?"
        members = live[live["bmu_id"] == bmu]["msid_id"]
        db_sum = sum(p for p in (profile_from_db(db_msid, "msid_id", x) for x in members) if p is not None)
        resid = (prev - db_sum.reindex(prev.index)).abs().max() if not isinstance(db_sum, int) else float("nan")
        if resid > 0.01:
            print(f"[note] {bmu}: db BMU SEV differs from the sum of its db MSID baselines by up to "
                  f"{resid:,.2f} kW; that difference is carried over unchanged")
        fname = f"sev_{bmu}_{bmu_name[bmu]}_{eff}.csv"
        back = write_sev(mm[0]["grid"], after, out / fname)
        got = pd.Series(back["power kW"].to_numpy(), index=file_keys(back))
        assert (got - after.reindex(got.index)).abs().max() < 1e-5, f"{fname}: write check"
        recon = (got.sum() - prev.sum() - delta.sum()) / 2000
        assert abs(recon) < 1e-3, f"{bmu}: BMU change does not equal the sum of MSID changes"
        cap = live[live["bmu_id"] == bmu]["grid_capacity_mw"].astype(float).sum() * 1000
        buses = live[live["bmu_id"] == bmu]["nb_buses"].astype(float).sum()
        sim = a.sim_date or max(m["sim"] for m in mm)
        bmus.append(dict(bmu=bmu, eff=eff, prev=prev, new=after, file=fname, prev_file=prev_file,
                         sim=sim, cap_kw=cap, buses=buses, msids=[m["label"] for m in mm]))
        print(f"[ok] {fname}: {prev.sum() / 2000:,.1f} -> {after.sum() / 2000:,.1f} MWh/wk "
              f"({len(mm)} MSID(s) updated, reconciliation {recon:.1g} MWh)")

    # ---- summary, plots, manifest --------------------------------------------------
    rows = []
    for level, items, idk in (("MSID", msids, "msid_id"), ("BMU", bmus, "bmu")):
        for it in items:
            b, n = it["prev"].sum() / 2000, it["new"].sum() / 2000
            rows.append(dict(level=level, id=it[idk], label=it.get("label", bmu_name.get(it.get("bmu"), "")),
                             bmu=it["bmu"], effective=it["eff"], buses=it["buses"], capacity_kw=it["cap_kw"],
                             before_mwh_wk=round(b, 2), after_mwh_wk=round(n, 2),
                             change_pct=round((n / b - 1) * 100, 1) if b else None,
                             before_peak_kw=round(it["prev"].max(), 1), after_peak_kw=round(it["new"].max(), 1),
                             after_peak_vs_capacity_pct=round(it["new"].max() / it["cap_kw"] * 100, 1) if it["cap_kw"] else None,
                             after_mwh_per_bus_wk=round(n / it["buses"], 3) if it["buses"] else None,
                             new_file=it["file"], previous_file=it["prev_file"], sim_date=it["sim"],
                             sources=";".join(it.get("sources", []))))
    summ = pd.DataFrame(rows)
    tag = pd.Timestamp(a.effective).strftime("%Y%m%d")
    summ.to_csv(out / f"sev_update_summary_{tag}.csv", index=False)
    plot_grid(out / f"msid_before_after_{tag}.png", f"MSID SEVs before (db) and after, {a.season}, effective {eff_default}",
              [(f"{m['label']} ({m['bmu']})", m["prev"], m["new"], m["cap_kw"]) for m in msids], "#1f6feb", 2)
    plot_grid(out / f"bmu_before_after_{tag}.png", f"BMU SEVs before (db) and after, {a.season}, effective {eff_default}",
              [(f"{b['bmu']} {bmu_name[b['bmu']]}", b["prev"], b["new"], b["cap_kw"]) for b in bmus], "#202124", 1)

    flags = summ[(summ["after_peak_vs_capacity_pct"] > 100) | (summ["change_pct"].abs() > 50)]
    pd.set_option("display.width", 200)
    print("\n" + summ[["level", "id", "label", "before_mwh_wk", "after_mwh_wk", "change_pct", "after_peak_kw",
                       "capacity_kw", "after_mwh_per_bus_wk"]].to_string(index=False))
    for _, f in flags.iterrows():
        why = "peak above grid capacity" if (f["after_peak_vs_capacity_pct"] or 0) > 100 else "change over 50%"
        print(f"[FLAG] {f['level']} {f['label']}: {why}")

    msid_rows = [[m["msid_id"], m["file"], m["eff"], a.sim_date or m["sim"]] for m in msids]
    bmu_rows = [[b["bmu"], b["file"], b["eff"], b["sim"]] for b in bmus]
    (out / f"_manifest_{tag}.json").write_text(json.dumps(dict(
        season=a.season, effective=eff_default, effective_bmu=eff_bmu, db=a.db,
        msid_sev_versions=msid_rows, sev_versions=bmu_rows), indent=2))
    print(f"\n[out] {out}")
    print("msid_sev_versions.csv rows:\n  " + "\n  ".join(",".join(r) for r in msid_rows))
    print("sev_versions.csv rows:\n  " + "\n  ".join(",".join(r) for r in bmu_rows))
    if a.write_config:
        n1 = append_rows(cfg / "msid_sev_versions.csv", msid_rows, "msid_id")
        n2 = append_rows(cfg / "sev_versions.csv", bmu_rows, "bmu_id")
        print(f"[config] appended {n1} row(s) to msid_sev_versions.csv, {n2} to sev_versions.csv")
    else:
        print("[config] not written (add --write-config)")


if __name__ == "__main__":
    main()
