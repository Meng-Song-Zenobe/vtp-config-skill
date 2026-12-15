"""Build the SEV files for one or more new MSIDs on one BMU, check them, and plot them.

Turns each site's unoptimised-average CSO parquet(s) into its MSID SEV, adds them
all to the BMU's previous live BMU SEV to make one new BMU SEV, runs the checks,
writes a small manifest per BMU run, and then redraws two summary plots from
every manifest in --out-dir for that effective date:
  sev_all_msids_<YYYYMMDD>.png  one panel per new MSID SEV
  sev_all_bmus_<YYYYMMDD>.png   one panel per affected BMU, before vs after, new
                                sites stacked in their own colours
Run once per BMU (same --out-dir); the summary plots grow to cover every BMU run.
Redraw them alone with: --summary-only --out-dir <dir> --effective <date>.

One site:
  uv run --no-project --with pandas --with pyarrow --with matplotlib python -I build_sev.py \
    --label "Thornton Heath" --bmu V__JZENO002 --bmu-name Gui_TH --effective 2026-12-09 \
    --parquet "<...>/Thornton Heath_20261026 winter_grid_power_unopt_avg.parquet" \
    --prev-bmu-sev "<...>/sev_V__JZENO002_Gui_2026-11-01.csv" \
    --out-dir "<...>/sev update 20261209"

Several sites on the same BMU and date (run once per BMU, not once per site):
    --site "Enfield" "<...>/Enfield_....parquet" \
    --site "Palmers Green" "<...>/Palmers Green_....parquet" ...

--parquet may be given more than once, and --site may list several parquets
after the label: the profiles are summed (an MSID fed by several feeders, e.g.
Coventry 1 = feeders 1 + 2). Omit --prev-bmu-sev for a brand-new BMU: its BMU
SEV is then the sum of the MSID SEVs.
"""

from __future__ import annotations

import argparse
import json
import math
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import pandas as pd

DT_FMT = "%d/%m/%Y %H:%M"
DAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
FULL_DAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]


def fmt(x: float) -> str:
    """7 dp with trailing zeros stripped: the format of the existing SEV CSVs."""
    s = f"{x:.7f}".rstrip("0").rstrip(".")
    return s if s not in ("", "-0") else "0"


def week(src: Path) -> pd.Series:
    """Parquet (1-min or 30-min) -> 336-slot half-hourly week, midnight-to-midnight.

    Summer exports span more than 7 days: trim to the first whole midnight week.
    Winter exports are exactly 7 days from 10:00: move the slots before the first
    midnight forward 7 days (same weekday and time of day). Only weekday and
    time of day matter to the engine, so the calendar date is cosmetic.
    """
    raw = pd.read_parquet(src)
    col = "power" if "power" in raw.columns else raw.columns[0]
    assert raw.index.tz is None, f"{src.name}: tz-aware index, check UK-local assumption"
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


def key(df: pd.DataFrame) -> pd.Series:
    """(weekday, HH:MM) key: how the engine and the aggregator match slots."""
    dt = pd.to_datetime(df["Datetime"], format=DT_FMT)
    return df["weekday"].str.strip() + " " + dt.dt.strftime("%H:%M")


def slot_index(df: pd.DataFrame) -> pd.Series:
    """0..335 = Mon 00:00 .. Sun 23:30, for plotting files on different calendar weeks."""
    dt = pd.to_datetime(df["Datetime"], format=DT_FMT)
    return df["weekday"].map(FULL_DAYS.index) * 48 + dt.dt.hour * 2 + dt.dt.minute // 30


def write(df: pd.DataFrame, path: Path) -> None:
    out = df[["Datetime", "power kW", "weekday"]].copy()
    out["power kW"] = [fmt(v) for v in out["power kW"]]
    out.to_csv(path, index=False)  # pandas writes CRLF on Windows, like the live files


SITE_COLOURS = ["#1f6feb", "#e8710a", "#12a150", "#a142f4", "#d93025", "#00897b", "#f9ab00", "#e52592", "#795548", "#0097a7"]


def _sorted(df: pd.DataFrame) -> pd.DataFrame:
    return df.assign(slot=slot_index(df)).sort_values("slot").reset_index(drop=True)


def _axes_style(ax, title: str) -> None:
    ax.set_xticks([i * 48 + 24 for i in range(7)])
    ax.set_xticklabels(DAYS)
    for i in range(1, 7):
        ax.axvline(i * 48, color="#dddcd8", lw=0.8)
    ax.set_xlim(0, 335)
    ax.set_ylim(bottom=0)
    ax.set_ylabel("kW")
    ax.set_title(title, fontsize=10, loc="left")
    ax.grid(axis="y", color="#e8e7e3", lw=0.8)
    for sp in ("top", "right"):
        ax.spines[sp].set_visible(False)


def panel_msid(ax, label: str, msid: pd.DataFrame, colour: str, bmu: str) -> None:
    d = _sorted(msid)
    ax.plot(d["slot"], d["power kW"], color=colour, lw=1.4)
    ax.fill_between(d["slot"], d["power kW"], color=colour, alpha=0.15, lw=0)
    _axes_style(ax, f"{label} ({bmu}): peak {d['power kW'].max():,.0f} kW, "
                    f"{d['power kW'].sum() / 2000:,.1f} MWh/wk")


def panel_bmu(ax, bmu_id: str, prev: pd.DataFrame | None, after: pd.DataFrame,
              layers: list[tuple[str, pd.DataFrame, str]]) -> None:
    a = _sorted(after)
    base = _sorted(prev) if prev is not None else None
    slots = a["slot"].to_numpy()
    lvl = base["power kW"].to_numpy() if base is not None else 0 * slots
    akey = key(a).to_numpy()
    for label, df, colour in layers:
        add = pd.Series(df["power kW"].to_numpy(), index=key(df)).reindex(akey).to_numpy()
        ax.fill_between(slots, lvl, lvl + add, color=colour, alpha=0.3, lw=0,
                        label=f"+ {label}: {df['power kW'].sum() / 2000:,.1f} MWh/wk")
        lvl = lvl + add
    prev_mwh = base["power kW"].sum() / 2000 if base is not None else 0.0
    if base is not None:
        ax.plot(slots, base["power kW"], color="#8a8985", lw=1.3,
                label=f"Before: peak {base['power kW'].max():,.0f} kW, {prev_mwh:,.1f} MWh/wk")
    ax.plot(slots, a["power kW"], color="#202124", lw=1.4,
            label=f"After: peak {a['power kW'].max():,.0f} kW, {a['power kW'].sum() / 2000:,.1f} MWh/wk")
    _axes_style(ax, f"{bmu_id} BMU SEV: {prev_mwh:,.1f} to {a['power kW'].sum() / 2000:,.1f} MWh/week")
    ax.legend(frameon=False, loc="upper left", bbox_to_anchor=(1.01, 1), fontsize=8)


def summary_plots(out_dir: Path, eff: pd.Timestamp) -> None:
    """Redraw the two summary PNGs from every manifest in out_dir for this date."""
    mans = sorted((json.loads(m.read_text()) for m in out_dir.glob(f"_manifest_*_{eff:%Y%m%d}.json")),
                  key=lambda m: m["bmu"])
    if not mans:
        print(f"[warn] no manifests for {eff:%Y-%m-%d} in {out_dir}")
        return
    sites = [(s["label"], m["bmu"], pd.read_csv(out_dir / s["msid_sev"])) for m in mans for s in m["sites"]]
    colours = {lab: SITE_COLOURS[i % len(SITE_COLOURS)] for i, (lab, _, _) in enumerate(sites)}

    ncol = 1 if len(sites) == 1 else 2
    nrow = math.ceil(len(sites) / ncol)
    fig, axes = plt.subplots(nrow, ncol, figsize=(8 * ncol, 2.9 * nrow), dpi=120, squeeze=False)
    for ax, (lab, bmu, df) in zip(axes.flat, sites):
        panel_msid(ax, lab, df, colours[lab], bmu)
    for ax in list(axes.flat)[len(sites):]:
        ax.set_visible(False)
    fig.suptitle(f"New MSID SEVs, effective {eff:%Y-%m-%d}", fontsize=13)
    fig.tight_layout(rect=(0, 0, 1, 0.97))
    p1 = out_dir / f"sev_all_msids_{eff:%Y%m%d}.png"
    fig.savefig(p1)
    plt.close(fig)

    fig, axes = plt.subplots(len(mans), 1, figsize=(15, 3.6 * len(mans)), dpi=120, squeeze=False)
    for ax, m in zip(axes[:, 0], mans):
        prev = pd.read_csv(m["prev_bmu_sev"]) if m["prev_bmu_sev"] else None
        layers = [(s["label"], pd.read_csv(out_dir / s["msid_sev"]), colours[s["label"]]) for s in m["sites"]]
        panel_bmu(ax, m["bmu"], prev, pd.read_csv(out_dir / m["bmu_sev"]), layers)
    fig.suptitle(f"BMU SEVs before and after, effective {eff:%Y-%m-%d}", fontsize=13)
    fig.tight_layout(rect=(0, 0, 1, 0.985))
    p2 = out_dir / f"sev_all_bmus_{eff:%Y%m%d}.png"
    fig.savefig(p2)
    plt.close(fig)
    print(f"[ok] {p1.name} ({len(sites)} MSIDs), {p2.name} ({len(mans)} BMUs)")


def build_msid(label: str, parquets: list[Path], eff: pd.Timestamp, out_dir: Path) -> tuple[Path, pd.DataFrame]:
    for p in parquets:  # a copied parquet has happened before (Harrogate/Keighley)
        same = [o.name for o in p.parent.glob("*.parquet")
                if o != p and o.stat().st_size == p.stat().st_size and o.read_bytes() == p.read_bytes()]
        if same:
            print(f"[WARN] {p.name} is byte-identical to {', '.join(same)} - check the source folder")
    parts = [week(p) for p in parquets]
    s = parts[0]
    for p in parts[1:]:
        by = pd.Series(p.to_numpy(), index=p.index.day_name() + " " + p.index.strftime("%H:%M"))
        s = s + by.reindex(s.index.day_name() + " " + s.index.strftime("%H:%M")).to_numpy()
    raw_mwh = sum(pd.read_parquet(p).iloc[:, 0].sum() / 60 / 1000 for p in parquets
                  if pd.read_parquet(p).index.to_series().diff().median() == pd.Timedelta("1min"))
    path = out_dir / f"msid_sev_{label}_{eff:%Y%m%d}.csv"
    write(pd.DataFrame({"Datetime": s.index.strftime(DT_FMT), "power kW": s.to_numpy(),
                        "weekday": s.index.day_name()}), path)
    msid = pd.read_csv(path)  # re-read: check what the engine will actually load
    mwh = msid["power kW"].sum() / 2000
    print(f"[ok] {path.name}: peak {msid['power kW'].max():,.1f} kW, {mwh:,.2f} MWh/week"
          + (f" (1-min source {raw_mwh:,.2f} MWh)" if raw_mwh else ""))
    daily = msid.groupby("weekday", sort=False)["power kW"].sum().div(2000).round(2)
    print("     MWh/day:", daily.to_dict())
    return path, msid


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--label", help="One site: MSID label exactly as in msid.csv (with --parquet)")
    ap.add_argument("--parquet", action="append", type=Path, help="One site: its parquet(s)")
    ap.add_argument("--site", action="append", nargs="+", metavar=("LABEL", "PARQUET"),
                    help="Several sites: label then its parquet(s); repeat per site")
    ap.add_argument("--bmu", help="BMU id, e.g. V__JZENO002")
    ap.add_argument("--bmu-name", help="New BMU name from bmu.csv, e.g. Gui_TH")
    ap.add_argument("--summary-only", action="store_true",
                    help="Only redraw the two summary PNGs from the manifests in --out-dir")
    ap.add_argument("--effective", required=True, help="Effective start date YYYY-MM-DD")
    ap.add_argument("--prev-bmu-sev", type=Path, help="BMU SEV live before the change")
    ap.add_argument("--out-dir", required=True, type=Path)
    a = ap.parse_args()
    eff = pd.Timestamp(a.effective)
    if a.summary_only:
        summary_plots(a.out_dir, eff)
        return
    assert a.bmu and a.bmu_name, "--bmu and --bmu-name are required"

    sites: list[tuple[str, list[Path]]] = []
    if a.label:
        assert a.parquet, "--label needs --parquet"
        sites.append((a.label, a.parquet))
    for s in a.site or []:
        assert len(s) >= 2, f"--site {s}: give a label and at least one parquet"
        sites.append((s[0], [Path(x) for x in s[1:]]))
    assert sites, "give --label/--parquet or --site"
    assert len({l for l, _ in sites}) == len(sites), "duplicate site label"

    a.out_dir.mkdir(parents=True, exist_ok=True)
    bmu_path = a.out_dir / f"sev_{a.bmu}_{a.bmu_name}_{eff:%Y-%m-%d}.csv"

    # ---- MSID SEVs -------------------------------------------------------------
    msids = [(label, *build_msid(label, pq, eff, a.out_dir)) for label, pq in sites]

    # ---- BMU SEV = previous BMU SEV + every new MSID, on (weekday, HH:MM) -------
    if a.prev_bmu_sev:
        prev = pd.read_csv(a.prev_bmu_sev)
        grid = prev
    else:
        prev = None
        grid = msids[0][2]
    gk = key(grid)
    assert len(grid) == 336 and gk.is_unique
    total = prev["power kW"].to_numpy().copy() if prev is not None else 0.0
    for label, _, msid in msids:
        mk = key(msid)
        assert mk.is_unique and len(mk) == 336 and set(mk) == set(gk), f"{label}: slot sets differ"
        total = total + gk.map(msid.set_index(mk)["power kW"]).to_numpy()
    bmu = pd.DataFrame({"Datetime": grid["Datetime"], "power kW": total, "weekday": grid["weekday"]})
    write(bmu, bmu_path)
    bmu = pd.read_csv(bmu_path)
    prev_mwh = prev["power kW"].sum() / 2000 if prev is not None else 0.0
    new_mwh = sum(m["power kW"].sum() / 2000 for _, _, m in msids)
    bmu_mwh = bmu["power kW"].sum() / 2000
    recon = bmu_mwh - prev_mwh - new_mwh
    print(f"[ok] {bmu_path.name}: peak {bmu['power kW'].max():,.1f} kW, "
          f"{prev_mwh:,.1f} -> {bmu_mwh:,.1f} MWh/week, reconciliation diff {recon:.2g} MWh")
    assert abs(recon) < 1e-3, "BMU SEV does not equal previous BMU SEV + new MSIDs"

    # ---- checks on the written files ------------------------------------------
    for f, df in [(p, m) for _, p, m in msids] + [(bmu_path, bmu)]:
        b = f.read_bytes()
        dt = pd.to_datetime(df["Datetime"], format=DT_FMT)
        assert b.splitlines()[0] == b"Datetime,power kW,weekday", f"{f.name}: header"
        assert b[:3] != b"\xef\xbb\xbf", f"{f.name}: BOM"
        assert (dt.dt.day_name() == df["weekday"]).all(), f"{f.name}: weekday column wrong"
        assert (dt.diff().dropna() == pd.Timedelta("30min")).all(), f"{f.name}: not 30-min steps"
        assert dt.iloc[0].hour == 0 and dt.iloc[0].minute == 0, f"{f.name}: does not start at midnight"
    print("[check] files: header, no BOM, weekday labels, 30-min steps, midnight start - all ok")

    # ---- manifest + summary plots ---------------------------------------------
    man = a.out_dir / f"_manifest_{a.bmu}_{eff:%Y%m%d}.json"
    man.write_text(json.dumps({
        "bmu": a.bmu, "bmu_name": a.bmu_name, "effective": f"{eff:%Y-%m-%d}",
        "prev_bmu_sev": str(a.prev_bmu_sev.resolve()) if a.prev_bmu_sev else None,
        "bmu_sev": bmu_path.name,
        "sites": [{"label": label, "msid_sev": p.name} for label, p, _ in msids],
    }, indent=2))
    summary_plots(a.out_dir, eff)


if __name__ == "__main__":
    main()
