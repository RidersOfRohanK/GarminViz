"""
Render the training-load dashboard to a single self-contained HTML file.

    python unified/viz.py                  # -> viz/training_load.html
    python unified/viz.py --unit km
    python unified/viz.py --open           # also open it in the browser

Why one file
------------
The repo has no node toolchain and no dev server, so the page has to work from
`file://`. A `fetch()` of a sibling JSON is blocked there by CORS, so the data
is **inlined** as `window.__GARMINVIZ__` alongside the React component read from
`viz/dashboard.jsx`. React and Babel load from a CDN, which is the one thing
that needs the network; everything else is in the file.

The React lives in `viz/dashboard.jsx` as real JSX rather than a string in here,
so it stays editable and diffable. Re-run this script after changing it.

The output carries personal training data and is gitignored, like
`claude_export/`.
"""

from __future__ import annotations

import argparse
import json
import sys
import webbrowser
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import analytics  # noqa: E402
from db import conn  # noqa: E402
from paths import PROJECT_ROOT  # noqa: E402

VIZ_DIR = PROJECT_ROOT / "viz"
JSX_PATH = VIZ_DIR / "dashboard.jsx"
OUT_PATH = VIZ_DIR / "training_load.html"


# ── Data ───────────────────────────────────────────────────────────────────────


def collect(
    unit: str = "mi",
    sports: list[str] | None = None,
    hr_rest: float = analytics.DEFAULT_HR_REST,
) -> dict:
    """Everything the page needs, in one JSON-serialisable dict."""
    roll = analytics.rolling_load(sports=sports, unit=unit)
    rolling = [
        {
            "date": str(r["date"])[:10],
            "daily": _num(r["daily"]),
            "r7": _num(r["rolling_7d"]),
            "r28": _num(r["rolling_28d"]),
            "r90": _num(r["rolling_90d"]),
        }
        for _, r in roll.iterrows()
    ]

    cov = analytics.training_load_summary(sports=sports, unit=unit)
    coverage = [
        {
            "year": int(r["year"]),
            "activities": int(r["activities"]),
            "garmin_only_activities": int(r["garmin_only_activities"]),
            "total": _num(r["total_distance"]),
            "garmin_only": _num(r["garmin_only_distance"]),
            "strava_visible": _num(r["total_distance"] - r["garmin_only_distance"]),
            "pct_unseen": _num(r["pct_unseen_by_strava"]),
        }
        for _, r in cov.iterrows()
    ]

    divisor = analytics._UNITS[unit]
    sport_rows = conn.execute(f"""
        SELECT sport_canonical                                   AS sport,
               COUNT(*)                                          AS activities,
               SUM(CASE WHEN source = 'both'        THEN 1 ELSE 0 END) AS in_both,
               SUM(CASE WHEN source = 'strava_only' THEN 1 ELSE 0 END) AS strava_only,
               SUM(CASE WHEN source = 'garmin_only' THEN 1 ELSE 0 END) AS garmin_only,
               SUM(CASE WHEN NOT dedupe_pending
                        THEN distance_m / {divisor} ELSE 0 END)  AS distance,
               SUM(moving_sec) / 3600.0                          AS hours
        FROM   activities_unified
        GROUP BY sport_canonical
        ORDER BY distance DESC, activities DESC
    """).fetchall()
    sports_out = [
        {
            "sport": s,
            "activities": int(a),
            "in_both": int(b),
            "strava_only": int(so),
            "garmin_only": int(go),
            "distance": _num(d),
            "hours": _num(h),
        }
        for s, a, b, so, go, d, h in sport_rows
    ]

    meta_row = conn.execute("""
        SELECT COUNT(*),
               MIN(COALESCE(start_local, start_utc))::DATE,
               MAX(COALESCE(start_local, start_utc))::DATE,
               SUM(CASE WHEN dedupe_pending THEN 1 ELSE 0 END)
        FROM activities_unified
    """).fetchone()

    garmin_only_dist = sum(c["garmin_only"] for c in coverage)
    garmin_only_acts = sum(c["garmin_only_activities"] for c in coverage)

    hr_max = analytics.observed_hr_max()
    ff = analytics.fitness_fatigue(hr_rest, hr_max)
    fitness = [
        {
            "date": str(r["date"])[:10],
            "load": _num(r["load"]),
            "ctl": _num(r["ctl"]),
            "atl": _num(r["atl"]),
            "tsb": _num(r["tsb"]),
        }
        for _, r in ff.iterrows()
    ]

    dec = analytics.aerobic_decoupling()
    decoupling = [
        {
            "date": str(r["activity_date"])[:10],
            "name": r["name"],
            "min": _num(r["moving_sec"] / 60),
            "ef": _num(r["ef"]),
            "dec": _num(r["decoupling_pct"]),
            "dspeed": _num(r["speed_diff_pct"]),
            "steady": bool(r["steady"]),
            "indoor": bool(r["indoor"]),
        }
        for _, r in dec.iterrows()
    ]

    weather, heat, wx_by_uid = _weather(unit)
    wind, wind_by_uid = _wind(unit)

    lr = analytics.last_run(unit, hr_rest)
    last = None
    if lr is not None:
        last = {
            "date": str(lr["activity_date"])[:10],
            "name": lr["name"],
            "source": lr["source"],
            "distance": _num(lr["distance"]),
            "moving_min": _num(lr["moving_sec"] / 60),
            "pace_min": _num(lr["pace_min"]),
            "avg_hr": _num(lr["avg_hr"]),
            "max_hr": _num(lr["max_hr"]),
            "te": _num(lr["total_training_effect"]),
            "trimp": _num(lr["trimp"]),
            "ef": _num(lr["ef"]),
            "dec": _num(lr["decoupling_pct"]),
            "steady": lr["steady"],
            "ctl": _num(lr["ctl"]),
            "atl": _num(lr["atl"]),
            "tsb": _num(lr["tsb"]),
            "weather": wx_by_uid.get(int(lr["activity_uid"])),
            "wind": wind_by_uid.get(int(lr["activity_uid"])),
        }

    return {
        "generated": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
        "unit": unit,
        "rolling": rolling,
        "coverage": coverage,
        "sports": sports_out,
        "fitness": fitness,
        "decoupling": decoupling,
        "weather": weather,
        "heat": heat,
        "wind": wind,
        "last_run": last,
        "load_model": {
            "hr_rest": hr_rest,
            "hr_max": _num(hr_max),
            "no_hr": analytics.stress_coverage(),
            "decoupling_limit": analytics._DECOUPLING_LIMIT_PCT,
            "warmup_min": analytics._WARMUP_SEC // 60,
        },
        "meta": {
            "activities": int(meta_row[0]),
            "first": str(meta_row[1]),
            "last": str(meta_row[2]),
            "dedupe_pending": int(meta_row[3]),
            "days": len(rolling),
            "garmin_only_distance": garmin_only_dist,
            "garmin_only_activities": garmin_only_acts,
        },
    }


def _weather(unit: str) -> tuple[list[dict], dict | None, dict[int, dict]]:
    """
    Per-run weather in display units, the heat summary, and the same rows keyed
    by activity_uid for the last-run card.

    Miles means °F and mph, km means °C and km/h. Dew-point bands and the
    temperature + dew point sum stay in °F whatever the unit: that is the scale
    the guidance is published on, and converting the thresholds would only
    produce odd-looking numbers.
    """
    df = analytics.run_weather()
    if df.empty:
        return [], None, {}
    imperial = unit == "mi"

    def temp(c):
        return analytics._c_to_f(c) if imperial else c

    def wind(ms):
        return ms * (2.23694 if imperial else 3.6)

    rows = []
    for _, r in df.iterrows():
        rows.append(
            {
                "uid": int(r["activity_uid"]),
                "date": str(r["activity_date"])[:10],
                "name": r["name"],
                "temp": _num(temp(r["temperature_c"])),
                "dew": _num(temp(r["dew_point_c"])),
                "wet_bulb": _num(temp(r["wet_bulb_c"])),
                "feels": _num(temp(r["apparent_temperature_c"])),
                "rh": _num(r["relative_humidity_pct"]),
                "wind": _num(wind(r["wind_speed_ms"])),
                "rain": _num(r["rain_max_mm"]),
                "snow": bool((r["snow_depth_m"] or 0) > 0),
                "dew_f": _num(r["dew_point_f"]),
                "heat_sum_f": _num(r["heat_sum_f"]),
                "ef": _num(r["ef"]),
                "rel": _num(r["ef_vs_baseline_pct"]),
            }
        )
    h = analytics.heat_effect(df)
    heat = {
        "slope": _num(h["slope_pct_per_10f"]),
        "n": h["n"],
        # Band edges stay °F (the published scale); the median temperature is
        # converted here so the page never has to guess the unit.
        "bands": [
            {
                **{k: (_num(v) if isinstance(v, float) else v) for k, v in b.items()},
                "temp": None
                if b["temperature_f"] is None
                else _num(
                    b["temperature_f"]
                    if imperial
                    else (b["temperature_f"] - 32) * 5 / 9
                ),
            }
            for b in h["bands"]
        ],
        "temp_unit": "°F" if imperial else "°C",
        "wind_unit": "mph" if imperial else "km/h",
    }
    return rows, heat, {r["uid"]: r for r in rows}


def _wind(unit: str) -> tuple[dict | None, dict[int, dict]]:
    """
    The per-run wind-cost estimate and the data check behind it, plus the same
    rows keyed by activity_uid for the last-run card. Wind speeds are at runner
    height, in mph for miles and km/h for km; costs are seconds per unit.
    """
    secs = analytics._wind_seconds()
    if secs.empty:
        return None, {}
    rw = analytics.run_wind(secs)
    rw["cost"] = analytics.wind_cost_sec(rw, unit)
    ws = 2.23694 if unit == "mi" else 3.6
    rows = [
        {
            "uid": int(r["activity_uid"]),
            "date": str(r["activity_date"])[:10],
            "name": r["name"] or "(unnamed)",
            "wind": _num(r["wind_speed_ms"] * ws),
            "head": _num(r["headwind_ms"] * ws),
            "cross": _num(r["crosswind_ms"] * ws),
            "into": _num(r["into_wind_share"]),
            "with": _num(r["with_wind_share"]),
            "pace": _num(analytics._pace(r["speed_ms"], unit)),
            "still_pace": _num(analytics._pace(r["still_air_speed_ms"], unit)),
            "cost": _num(r["cost"]),
        }
        for _, r in rw.iterrows()
    ]
    ch = analytics.wind_check(secs)
    out = {
        "runs": rows,
        "check": {
            k: (
                [_num(x) for x in v]
                if isinstance(v, list)
                else _num(v)
                if isinstance(v, float)
                else v
            )
            for k, v in ch.items()
            if k != "run_level"
        },
        "run_level": None
        if not ch.get("run_level")
        else {
            "runs": ch["run_level"]["runs"],
            "pct_per_ms": _num(ch["run_level"]["pct_per_ms"]),
            "ci": [_num(x) for x in ch["run_level"]["ci"]],
        },
        "verdict": analytics.wind_verdict(ch),
        "median_cost": _num(rw["cost"].median()),
        "wind_unit": "mph" if unit == "mi" else "km/h",
    }
    return out, {r["uid"]: r for r in rows}


def _num(v):
    """None for anything not finite, so JSON stays valid."""
    if v is None:
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return None if f != f or f in (float("inf"), float("-inf")) else round(f, 4)


# ── Page shell ─────────────────────────────────────────────────────────────────
#
# Palette values come straight from the dataviz reference instance. The series
# slots used here (blue / orange / aqua) validate all-pairs in both modes —
# worst CVD Delta E 9.2 light, 9.4 dark against an 8.0 target. Light-mode aqua is
# 2.74:1 on the light surface, so the relief rule applies: direct line-end
# labels plus the table view, never colour alone.

_CSS = """
:root {
  --page: #f9f9f7;  --surface-1: #fcfcfb;
  --text-primary: #0b0b0b; --text-secondary: #52514e; --text-muted: #898781;
  --grid: #e1e0d9;  --axis: #c3c2b7;  --border: rgba(11,11,11,0.10);
  --selected: #eceae4;
  --series-1: #2a78d6; --series-2: #eb6834; --series-3: #1baf7a;
  --radius: 6px;
  --sans: system-ui, -apple-system, "Segoe UI", sans-serif;
}
@media (prefers-color-scheme: dark) {
  :root:not([data-theme="light"]) {
    --page: #0d0d0d; --surface-1: #1a1a19;
    --text-primary: #ffffff; --text-secondary: #c3c2b7; --text-muted: #898781;
    --grid: #2c2c2a; --axis: #383835; --border: rgba(255,255,255,0.10);
    --selected: #2e2e2b;
    --series-1: #3987e5; --series-2: #d95926; --series-3: #199e70;
  }
}
:root[data-theme="dark"] {
  --page: #0d0d0d; --surface-1: #1a1a19;
  --text-primary: #ffffff; --text-secondary: #c3c2b7; --text-muted: #898781;
  --grid: #2c2c2a; --axis: #383835; --border: rgba(255,255,255,0.10);
  --selected: #2e2e2b;
  --series-1: #3987e5; --series-2: #d95926; --series-3: #199e70;
}

* { box-sizing: border-box; }
body {
  margin: 0; background: var(--page); color: var(--text-primary);
  font-family: var(--sans); font-size: 15px; line-height: 1.5;
  -webkit-font-smoothing: antialiased;
}
.viz-root { max-width: 1080px; margin: 0 auto; padding: 40px 24px 80px; }

header { margin-bottom: 28px; }
.eyebrow {
  margin: 0 0 8px; font-size: 11px; letter-spacing: .12em; text-transform: uppercase;
  color: var(--text-muted);
}
h1 { margin: 0 0 8px; font-size: 2rem; font-weight: 650; letter-spacing: -.02em; }
.sub { margin: 0; color: var(--text-secondary); font-size: .9rem; }

/* ── controls: one row above the charts ── */
.controls { display: flex; flex-wrap: wrap; gap: 10px; margin-bottom: 24px; align-items: center; }
.seg { display: inline-flex; border: 1px solid var(--border); border-radius: var(--radius); overflow: hidden; }
.seg button, .ghost {
  font: inherit; font-size: .83rem; padding: 7px 13px; border: 0; cursor: pointer;
  background: var(--surface-1); color: var(--text-secondary);
  display: inline-flex; align-items: center; gap: 6px;
}
.seg button + button { border-left: 1px solid var(--border); }
.seg button:hover, .ghost:hover { color: var(--text-primary); }
.seg button.on { background: var(--selected); color: var(--text-primary); font-weight: 600; }
.seg button:not(.on) { opacity: .62; }
.ghost { border: 1px solid var(--border); border-radius: var(--radius); }
.seg button:focus-visible, .ghost:focus-visible { outline: 2px solid var(--series-1); outline-offset: 2px; }
.swatch { width: 10px; height: 10px; border-radius: 2px; display: inline-block; flex: none; }

/* ── stat tiles ── */
.stats { display: grid; gap: 1px; background: var(--border);
  border: 1px solid var(--border); border-radius: var(--radius); margin-bottom: 28px; }
@media (min-width: 720px) { .stats { grid-template-columns: repeat(4, 1fr); } }
.stat { background: var(--surface-1); padding: 16px 18px; display: flex; flex-direction: column; gap: 4px; }
.stat-label { font-size: 11px; letter-spacing: .1em; text-transform: uppercase; color: var(--text-muted); }
.stat-value { font-size: 1.7rem; font-weight: 600; letter-spacing: -.02em; line-height: 1.1; }
.stat-unit { font-size: .85rem; font-weight: 500; color: var(--text-secondary); margin-left: 4px; }
.stat-note { font-size: .78rem; color: var(--text-secondary); }
.mini-grid { display: grid; grid-template-columns: repeat(2, 1fr); gap: 14px 18px; padding-bottom: 6px; }
@media (min-width: 720px) { .mini-grid { grid-template-columns: repeat(4, 1fr); } }
.mini { display: flex; flex-direction: column; gap: 2px; }
.mini-value { font-size: 1.25rem; font-weight: 600; letter-spacing: -.01em; font-variant-numeric: tabular-nums; }

/* ── charts ── */
.chart { margin: 0 0 28px; background: var(--surface-1);
  border: 1px solid var(--border); border-radius: var(--radius); padding: 18px 20px 12px; }
.chart-head h3 { margin: 0 0 4px; font-size: 1rem; font-weight: 600; }
.chart-head p { margin: 0 0 14px; font-size: .82rem; color: var(--text-secondary); max-width: 68ch; }
.legend { display: flex; flex-wrap: wrap; gap: 14px; margin-bottom: 10px; }
.legend-item { display: inline-flex; align-items: center; gap: 6px;
  font-size: .8rem; color: var(--text-secondary); }
.legend-item.off { opacity: .4; text-decoration: line-through; }
.svg-wrap { position: relative; overflow-x: auto; }
svg { width: 100%; height: auto; display: block; overflow: visible; }
svg.glyph { width: 12px; height: 12px; flex: none; }
.grid { stroke: var(--grid); stroke-width: 1; }
.axis { stroke: var(--axis); stroke-width: 1; }
.crosshair { stroke: var(--axis); stroke-width: 1; stroke-dasharray: 3 3; }
.tick { fill: var(--text-muted); font-size: 10.5px; font-variant-numeric: tabular-nums; }
.tick.accent { fill: var(--series-2); font-size: 9.5px; }
.end-label { fill: var(--text-secondary); font-size: 10.5px; }
.hover-note { margin: 8px 0 4px; font-size: .8rem; color: var(--text-secondary);
  font-variant-numeric: tabular-nums; }
.empty { color: var(--text-secondary); font-size: .9rem; }

.tooltip {
  position: absolute; top: 8px; pointer-events: none;
  background: var(--surface-1); border: 1px solid var(--border);
  border-radius: var(--radius); padding: 9px 11px; min-width: 150px;
  box-shadow: 0 4px 14px rgba(0,0,0,.12); font-size: .8rem;
}
.tt-date { color: var(--text-muted); font-size: 11px; margin-bottom: 6px;
  font-variant-numeric: tabular-nums; }
.tt-row { display: flex; align-items: center; gap: 7px; padding: 1.5px 0; }
.tt-label { color: var(--text-secondary); flex: 1; }
.tt-val { font-variant-numeric: tabular-nums; color: var(--text-primary); }
.tt-sep { border-top: 1px solid var(--border); margin-top: 5px; padding-top: 5px; }

/* ── tables ── */
.table-wrap { overflow-x: auto; background: var(--surface-1);
  border: 1px solid var(--border); border-radius: var(--radius); margin-bottom: 28px; }
table { border-collapse: collapse; width: 100%; font-size: .84rem; }
caption { text-align: left; padding: 14px 16px 10px; font-size: .8rem;
  color: var(--text-secondary); border-bottom: 1px solid var(--border); max-width: 70ch; }
th, td { padding: 7px 16px; text-align: left; border-bottom: 1px solid var(--border); }
thead th { font-size: 10.5px; letter-spacing: .07em; text-transform: uppercase;
  color: var(--text-muted); font-weight: 600; white-space: nowrap; }
td.num, th.num { text-align: right; font-variant-numeric: tabular-nums; }
tbody tr:last-child td { border-bottom: 0; }
.sports h3 { margin: 0 0 12px; font-size: 1rem; font-weight: 600; }
code { font-family: ui-monospace, Consolas, monospace; font-size: .92em; }
footer { margin-top: 28px; padding-top: 18px; border-top: 1px solid var(--border); }
footer p { margin: 0; font-size: .8rem; color: var(--text-muted); max-width: 72ch; }
"""

_HTML = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Training load · GarminViz</title>
<style>{css}</style>
</head>
<body>
<div id="root"></div>
<script>window.__GARMINVIZ__ = {data};</script>
<script src="https://unpkg.com/react@18/umd/react.production.min.js" crossorigin></script>
<script src="https://unpkg.com/react-dom@18/umd/react-dom.production.min.js" crossorigin></script>
<script src="https://unpkg.com/@babel/standalone@7/babel.min.js" crossorigin></script>
<script type="text/babel" data-presets="react">
{jsx}
</script>
<noscript>This page needs JavaScript. The same numbers are in
claude_export/activities.csv.</noscript>
</body>
</html>
"""


def render(data: dict) -> str:
    if not JSX_PATH.exists():
        raise FileNotFoundError(f"missing React component: {JSX_PATH}")
    jsx = JSX_PATH.read_text(encoding="utf-8")
    payload = json.dumps(data, allow_nan=False, separators=(",", ":"))
    # `</script>` inside a JSON string would close the tag early.
    payload = payload.replace("</", "<\\/")
    return _HTML.format(css=_CSS, data=payload, jsx=jsx)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[1])
    ap.add_argument("--unit", choices=["mi", "km"], default="mi")
    ap.add_argument(
        "--sport",
        nargs="*",
        metavar="SPORT",
        help="Canonical sports, e.g. --sport running (Garmin vocabulary)",
    )
    ap.add_argument(
        "--hr-rest",
        type=float,
        default=analytics.DEFAULT_HR_REST,
        metavar="BPM",
        help="Resting HR for the fitness/fatigue model (not in the data)",
    )
    ap.add_argument("--out", type=Path, default=OUT_PATH)
    ap.add_argument("--open", action="store_true", help="Open in the browser")
    args = ap.parse_args()

    data = collect(unit=args.unit, sports=args.sport, hr_rest=args.hr_rest)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(render(data), encoding="utf-8")

    kb = args.out.stat().st_size / 1024
    print(f"  Dashboard → {args.out}  ({kb:,.0f} KB)")
    print(
        f"  {data['meta']['activities']:,} activities · "
        f"{data['meta']['days']:,} active days · "
        f"{data['meta']['first']} → {data['meta']['last']}"
    )
    print(
        f"  Garmin-only: {data['meta']['garmin_only_distance']:,.0f} {args.unit} "
        f"across {data['meta']['garmin_only_activities']} activities"
    )
    if args.open:
        webbrowser.open(args.out.resolve().as_uri())


if __name__ == "__main__":
    main()
