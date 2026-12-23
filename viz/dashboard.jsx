/**
 * Training-load dashboard.
 *
 * Reads the JSON that `unified/viz.py` inlines into the generated page as
 * `window.__GARMINVIZ__`, so the output file is self-contained and opens from
 * file:// with no server. Edit this file and re-run `python unified/viz.py`.
 *
 * Colours come from the dataviz reference palette, validated for the slots used
 * here (blue / orange / aqua, all-pairs, both modes: worst CVD Delta E 9.2 light
 * and 9.4 dark against an 8.0 target). Light-mode aqua sits at 2.74:1 on the
 * light surface, below 3:1, so the relief rule applies — every series carries a
 * direct label at its line end and the table view is one click away. Identity is
 * never colour alone.
 *
 * One y-axis per chart, always. The rolling windows share a unit (distance) so
 * they share an axis; daily distance is an order of magnitude smaller than the
 * 90-day sum, so it gets its own panel rather than a second scale.
 */

const { useState, useMemo, useRef, useCallback } = React;

const D = window.__GARMINVIZ__;

// ── Series definition ─────────────────────────────────────────────────────────
// Fixed slot order, never cycled.
const SERIES = [
  { key: "r7", label: "7-day", slot: 1 },
  { key: "r28", label: "28-day", slot: 2 },
  { key: "r90", label: "90-day", slot: 3 },
];

const RANGES = [
  { key: "90d", label: "90 days", days: 90 },
  { key: "1y", label: "1 year", days: 365 },
  { key: "all", label: "All", days: null },
];

const fmt = (n, d = 1) =>
  n === null || n === undefined || Number.isNaN(n)
    ? "—"
    : n.toLocaleString(undefined, {
        minimumFractionDigits: d,
        maximumFractionDigits: d,
      });

const shortDate = (iso) =>
  new Date(iso + "T00:00:00").toLocaleDateString(undefined, {
    month: "short",
    day: "numeric",
  });

const monthYear = (iso) =>
  new Date(iso + "T00:00:00").toLocaleDateString(undefined, {
    month: "short",
    year: "2-digit",
  });

// ── Scales ────────────────────────────────────────────────────────────────────

function linear(d0, d1, r0, r1) {
  const span = d1 - d0 || 1;
  const f = (v) => r0 + ((v - d0) / span) * (r1 - r0);
  f.invert = (p) => d0 + ((p - r0) / (r1 - r0 || 1)) * span;
  return f;
}

/**
 * Exactly `count` evenly spaced row indices, always including the first and
 * last. Picking indices directly rather than filtering on `i % step` is what
 * keeps the final label from landing on top of its neighbour — a modulo filter
 * has no idea how far the last index is from the previous multiple.
 */
function tickIndices(n, count = 6) {
  if (n <= 1) return [0];
  const k = Math.min(count, n);
  const out = [];
  for (let j = 0; j < k; j++) out.push(Math.round((j * (n - 1)) / (k - 1)));
  return [...new Set(out)];
}

/** Spread labels vertically so overlapping line-ends stay readable. */
function declutter(items, minGap = 12) {
  const sorted = [...items].sort((a, b) => a.cy - b.cy);
  for (let i = 1; i < sorted.length; i++) {
    const gap = sorted[i].cy - sorted[i - 1].cy;
    if (gap < minGap) sorted[i].cy = sorted[i - 1].cy + minGap;
  }
  return sorted;
}

/** Axis ticks at a round step, ~`count` of them. */
function ticks(max, count = 5) {
  if (max <= 0) return [0];
  const raw = max / count;
  const mag = 10 ** Math.floor(Math.log10(raw));
  const step = [1, 2, 2.5, 5, 10].map((m) => m * mag).find((s) => s >= raw) || mag * 10;
  const out = [];
  for (let v = 0; v <= max + step * 0.5; v += step) out.push(v);
  return out;
}

// ── Stat tile ─────────────────────────────────────────────────────────────────

function Stat({ label, value, unit, note, accent }) {
  return (
    <div className="stat">
      <span className="stat-label">{label}</span>
      <span className="stat-value" style={accent ? { color: accent } : undefined}>
        {value}
        {unit && <span className="stat-unit">{unit}</span>}
      </span>
      {note && <span className="stat-note">{note}</span>}
    </div>
  );
}

// ── Rolling-load line chart, with crosshair + tooltip ─────────────────────────

function RollingChart({ rows, active, unit }) {
  const [hover, setHover] = useState(null);
  const svgRef = useRef(null);

  const W = 960;
  const H = 340;
  const M = { top: 16, right: 64, bottom: 30, left: 48 };

  const shown = SERIES.filter((s) => active.includes(s.key));

  const { x, y, yMax, paths, ends } = useMemo(() => {
    const max =
      Math.max(
        ...rows.flatMap((r) => shown.map((s) => r[s.key] ?? 0)),
        0
      ) || 1;
    const x = linear(0, Math.max(rows.length - 1, 1), M.left, W - M.right);
    const y = linear(0, max * 1.08, H - M.bottom, M.top);
    const paths = shown.map((s) => ({
      ...s,
      d: rows
        .map((r, i) => `${i ? "L" : "M"}${x(i).toFixed(1)},${y(r[s.key] ?? 0).toFixed(1)}`)
        .join(" "),
    }));
    const last = rows[rows.length - 1];
    const ends = declutter(
      shown.map((s) => ({ ...s, cy: y(last?.[s.key] ?? 0), value: last?.[s.key] ?? 0 }))
    );
    return { x, y, yMax: max, paths, ends };
  }, [rows, active]);

  const onMove = useCallback(
    (e) => {
      const svg = svgRef.current;
      if (!svg || !rows.length) return;
      const box = svg.getBoundingClientRect();
      const px = ((e.clientX - box.left) / box.width) * W;
      const i = Math.round(x.invert(px));
      if (i >= 0 && i < rows.length) setHover(i);
    },
    [rows, x]
  );

  if (!rows.length) return <p className="empty">No activities in this range.</p>;

  const hv = hover === null ? null : rows[hover];

  return (
    <figure className="chart">
      <figcaption className="chart-head">
        <h3>Rolling distance</h3>
        <p>
          Sum of the trailing window, bucketed by local calendar day. One axis —
          all three series are {unit}.
        </p>
      </figcaption>

      <div className="legend">
        {SERIES.map((s) => (
          <span
            key={s.key}
            className={"legend-item" + (active.includes(s.key) ? "" : " off")}
          >
            <span className="swatch" style={{ background: `var(--series-${s.slot})` }} />
            {s.label}
          </span>
        ))}
      </div>

      <div className="svg-wrap">
        <svg
          ref={svgRef}
          viewBox={`0 0 ${W} ${H}`}
          role="img"
          aria-label={`Rolling ${shown.map((s) => s.label).join(", ")} distance in ${unit} from ${rows[0].date} to ${rows[rows.length - 1].date}`}
          onMouseMove={onMove}
          onMouseLeave={() => setHover(null)}
        >
          {/* gridlines — recessive, behind the marks */}
          {ticks(yMax).map((t) => (
            <g key={t}>
              <line
                x1={M.left}
                x2={W - M.right}
                y1={y(t)}
                y2={y(t)}
                className="grid"
              />
              <text x={M.left - 8} y={y(t)} className="tick" textAnchor="end" dy="0.32em">
                {fmt(t, 0)}
              </text>
            </g>
          ))}

          {/* x ticks: first, last, and a few between */}
          {tickIndices(rows.length).map((i, k, arr) => (
            <text
              key={i}
              x={x(i)}
              y={H - 10}
              className="tick"
              textAnchor={k === 0 ? "start" : k === arr.length - 1 ? "end" : "middle"}
            >
              {rows.length > 120 ? monthYear(rows[i].date) : shortDate(rows[i].date)}
            </text>
          ))}

          <line
            x1={M.left}
            x2={W - M.right}
            y1={H - M.bottom}
            y2={H - M.bottom}
            className="axis"
          />

          {/* crosshair under the lines so it never obscures them */}
          {hv && (
            <line
              x1={x(hover)}
              x2={x(hover)}
              y1={M.top}
              y2={H - M.bottom}
              className="crosshair"
            />
          )}

          {paths.map((p) => (
            <path
              key={p.key}
              d={p.d}
              fill="none"
              stroke={`var(--series-${p.slot})`}
              strokeWidth="2"
              strokeLinejoin="round"
              strokeLinecap="round"
            />
          ))}

          {/* hovered points get a 2px surface ring so overlapping marks stay legible */}
          {hv &&
            shown.map((s) => (
              <circle
                key={s.key}
                cx={x(hover)}
                cy={y(hv[s.key] ?? 0)}
                r="4.5"
                fill={`var(--series-${s.slot})`}
                stroke="var(--surface-1)"
                strokeWidth="2"
              />
            ))}

          {/* direct labels at the line ends — identity without relying on colour */}
          {ends.map((e) => (
            <text
              key={e.key}
              x={W - M.right + 8}
              y={e.cy}
              className="end-label"
              dy="0.32em"
            >
              {e.label}
            </text>
          ))}
        </svg>

        {hv && (
          <div
            className="tooltip"
            style={{
              left: `${(x(hover) / W) * 100}%`,
              transform:
                x(hover) > W * 0.6 ? "translate(-104%, 0)" : "translate(4%, 0)",
            }}
          >
            <div className="tt-date">{hv.date}</div>
            {shown.map((s) => (
              <div key={s.key} className="tt-row">
                <span
                  className="swatch"
                  style={{ background: `var(--series-${s.slot})` }}
                />
                <span className="tt-label">{s.label}</span>
                <span className="tt-val">
                  {fmt(hv[s.key])} {unit}
                </span>
              </div>
            ))}
            <div className="tt-row tt-sep">
              <span className="tt-label">that day</span>
              <span className="tt-val">
                {fmt(hv.daily)} {unit}
              </span>
            </div>
          </div>
        )}
      </div>
    </figure>
  );
}

// ── Daily distance — its own panel, because its scale is not the rolling scale ──

function DailyChart({ rows, unit }) {
  const [hover, setHover] = useState(null);
  const W = 960;
  const H = 150;
  const M = { top: 12, right: 64, bottom: 24, left: 48 };

  if (!rows.length) return null;

  const max = Math.max(...rows.map((r) => r.daily ?? 0), 1);
  const y = linear(0, max * 1.1, H - M.bottom, M.top);
  const inner = W - M.left - M.right;
  const step = inner / rows.length;
  // 2px surface gap between adjacent bars; never thinner than a hairline.
  const bw = Math.max(1, Math.min(14, step - 2));

  return (
    <figure className="chart">
      <figcaption className="chart-head">
        <h3>Distance per day</h3>
        <p>
          Separate panel on its own axis — a single day is an order of magnitude
          below the 90-day sum, and one chart never carries two scales.
        </p>
      </figcaption>
      <div className="svg-wrap">
        <svg
          viewBox={`0 0 ${W} ${H}`}
          role="img"
          aria-label={`Distance per day in ${unit}, peak ${fmt(max)}`}
          onMouseLeave={() => setHover(null)}
        >
          {ticks(max, 3).map((t) => (
            <g key={t}>
              <line x1={M.left} x2={W - M.right} y1={y(t)} y2={y(t)} className="grid" />
              <text x={M.left - 8} y={y(t)} className="tick" textAnchor="end" dy="0.32em">
                {fmt(t, 0)}
              </text>
            </g>
          ))}
          {rows.map((r, i) => {
            const h = Math.max(0, H - M.bottom - y(r.daily ?? 0));
            const cx = M.left + i * step + step / 2;
            return (
              <rect
                key={i}
                x={cx - bw / 2}
                y={y(r.daily ?? 0)}
                width={bw}
                height={h}
                rx={Math.min(4, bw / 2)}
                fill="var(--series-1)"
                opacity={hover === null || hover === i ? 1 : 0.45}
                onMouseEnter={() => setHover(i)}
              />
            );
          })}
          <line
            x1={M.left}
            x2={W - M.right}
            y1={H - M.bottom}
            y2={H - M.bottom}
            className="axis"
          />
          {/* Same tick positions as the rolling chart above, so the two panels
              read as one timeline. */}
          {tickIndices(rows.length).map((i, k, arr) => (
            <text
              key={i}
              x={M.left + i * step + step / 2}
              y={H - 8}
              className="tick"
              textAnchor={k === 0 ? "start" : k === arr.length - 1 ? "end" : "middle"}
            >
              {rows.length > 120 ? monthYear(rows[i].date) : shortDate(rows[i].date)}
            </text>
          ))}
          {hover !== null && (
            <text
              x={W - M.right + 8}
              y={y(rows[hover].daily ?? 0)}
              className="end-label"
              dy="0.32em"
            >
              {fmt(rows[hover].daily)} {unit}
            </text>
          )}
        </svg>
      </div>
      {hover !== null && (
        <p className="hover-note">
          {rows[hover].date} — {fmt(rows[hover].daily)} {unit}
        </p>
      )}
    </figure>
  );
}

// ── Coverage: what only the watch recorded ────────────────────────────────────

function CoverageChart({ coverage, unit }) {
  const [hover, setHover] = useState(null);
  if (!coverage.length) return null;

  const W = 960;
  const H = 260;
  const M = { top: 16, right: 24, bottom: 42, left: 48 };
  const max = Math.max(...coverage.map((c) => c.total), 1);
  const y = linear(0, max * 1.1, H - M.bottom, M.top);
  const step = (W - M.left - M.right) / coverage.length;
  const bw = Math.min(64, step - 12);
  const GAP = 2; // surface gap between stacked segments

  return (
    <figure className="chart">
      <figcaption className="chart-head">
        <h3>What only the watch recorded</h3>
        <p>
          Distance per year, split by whether Strava has it. The orange band is
          invisible to any Strava-only analysis.
        </p>
      </figcaption>

      <div className="legend">
        <span className="legend-item">
          <span className="swatch" style={{ background: "var(--series-1)" }} />
          On Strava
        </span>
        <span className="legend-item">
          <span className="swatch" style={{ background: "var(--series-2)" }} />
          Garmin only
        </span>
      </div>

      <div className="svg-wrap">
        <svg
          viewBox={`0 0 ${W} ${H}`}
          role="img"
          aria-label="Distance per year split between activities present on Strava and activities only on the watch"
          onMouseLeave={() => setHover(null)}
        >
          {ticks(max).map((t) => (
            <g key={t}>
              <line x1={M.left} x2={W - M.right} y1={y(t)} y2={y(t)} className="grid" />
              <text x={M.left - 8} y={y(t)} className="tick" textAnchor="end" dy="0.32em">
                {fmt(t, 0)}
              </text>
            </g>
          ))}

          {coverage.map((c, i) => {
            const cx = M.left + i * step + step / 2;
            const base = H - M.bottom;
            const hStrava = base - y(c.strava_visible);
            const hGarmin = Math.max(0, base - y(c.total) - (base - y(c.strava_visible)));
            const dim = hover !== null && hover !== i ? 0.45 : 1;
            return (
              <g key={c.year} onMouseEnter={() => setHover(i)} opacity={dim}>
                {/* lower segment: square top so the 2px gap reads as a gap */}
                <rect
                  x={cx - bw / 2}
                  y={y(c.strava_visible)}
                  width={bw}
                  height={Math.max(0, hStrava)}
                  rx="4"
                  fill="var(--series-1)"
                />
                {hGarmin > GAP && (
                  <rect
                    x={cx - bw / 2}
                    y={y(c.total)}
                    width={bw}
                    height={Math.max(0, hGarmin - GAP)}
                    rx="4"
                    fill="var(--series-2)"
                  />
                )}
                <text x={cx} y={H - 24} className="tick" textAnchor="middle">
                  {c.year}
                </text>
                {c.pct_unseen > 1 && (
                  <text x={cx} y={H - 10} className="tick accent" textAnchor="middle">
                    {fmt(c.pct_unseen, 0)}% unseen
                  </text>
                )}
              </g>
            );
          })}
          <line
            x1={M.left}
            x2={W - M.right}
            y1={H - M.bottom}
            y2={H - M.bottom}
            className="axis"
          />
        </svg>
      </div>

      {hover !== null && (
        <p className="hover-note">
          {coverage[hover].year} — {fmt(coverage[hover].total)} {unit} total,{" "}
          {fmt(coverage[hover].garmin_only)} {unit} Garmin-only (
          {fmt(coverage[hover].pct_unseen, 1)}%), {coverage[hover].activities}{" "}
          activities
        </p>
      )}
    </figure>
  );
}

// ── Last run ──────────────────────────────────────────────────────────────────

const pace = (m) =>
  m === null || m === undefined ? "—" : `${Math.floor(m)}:${String(Math.round((m % 1) * 60)).padStart(2, "0")}`;

function LastRun({ run, unit, limit }) {
  if (!run) return null;
  const cells = [
    ["Distance", fmt(run.distance, 2), unit],
    ["Pace", pace(run.pace_min), `/${unit}`],
    ["Moving", fmt(run.moving_min, 0), "min"],
    ["Avg / max HR", `${fmt(run.avg_hr, 0)} / ${fmt(run.max_hr, 0)}`, "bpm"],
    ["Load", fmt(run.trimp, 0), "TRIMP"],
    ["Efficiency", fmt(run.ef, 3), "EF"],
    [
      "Decoupling",
      run.dec === null ? "—" : `${fmt(run.dec, 1)}%`,
      run.dec === null ? "" : run.dec <= limit ? "coupled" : "drifted",
    ],
    ["Form going in", fmt(run.tsb, 1), "TSB"],
  ];
  return (
    <section className="chart">
      <div className="chart-head">
        <h3>
          Last run · {run.name}
        </h3>
        <p>
          {run.date} · source <code>{run.source}</code>
          {run.te !== null && <> · training effect {fmt(run.te, 1)}</>}
          {run.steady === false && <> · unsteady pacing, so decoupling is not a clean drift reading</>}
        </p>
      </div>
      <div className="mini-grid">
        {cells.map(([label, value, u]) => (
          <div key={label} className="mini">
            <span className="stat-label">{label}</span>
            <span className="mini-value">
              {value}
              {u && <span className="stat-unit">{u}</span>}
            </span>
          </div>
        ))}
      </div>
    </section>
  );
}

// ── Fitness / fatigue / form ──────────────────────────────────────────────────
// CTL and ATL share a unit (TRIMP per day) so they share an axis. Form (TSB) is
// a difference that goes negative, so it gets its own panel with a zero line —
// same x positions, one crosshair across both.

const FF_SERIES = [
  { key: "ctl", label: "Fitness (CTL)", short: "Fitness", slot: 1 },
  { key: "atl", label: "Fatigue (ATL)", short: "Fatigue", slot: 2 },
];

function FitnessChart({ rows, model }) {
  const [hover, setHover] = useState(null);
  const svgRef = useRef(null);
  const W = 960;
  const H1 = 260;
  const H2 = 140;
  const M = { top: 14, right: 72, bottom: 26, left: 48 };

  const geo = useMemo(() => {
    const max = Math.max(...rows.flatMap((r) => [r.ctl ?? 0, r.atl ?? 0]), 1);
    const tsbs = rows.map((r) => r.tsb ?? 0);
    const tAbs = Math.ceil(Math.max(10, ...tsbs.map(Math.abs)) / 10) * 10;
    const x = linear(0, Math.max(rows.length - 1, 1), M.left, W - M.right);
    const y = linear(0, max * 1.08, H1 - M.bottom, M.top);
    const y2 = linear(-tAbs * 1.1, tAbs * 1.1, H2 - M.bottom, M.top);
    const line = (key, yy) =>
      rows.map((r, i) => `${i ? "L" : "M"}${x(i).toFixed(1)},${yy(r[key] ?? 0).toFixed(1)}`).join(" ");
    const last = rows[rows.length - 1] || {};
    const ends = declutter(FF_SERIES.map((s) => ({ ...s, cy: y(last[s.key] ?? 0) })));
    return { x, y, y2, max, tAbs, line, ends };
  }, [rows]);

  const onMove = useCallback(
    (e) => {
      const svg = svgRef.current;
      if (!svg || !rows.length) return;
      const box = svg.getBoundingClientRect();
      const i = Math.round(geo.x.invert(((e.clientX - box.left) / box.width) * W));
      if (i >= 0 && i < rows.length) setHover(i);
    },
    [rows, geo]
  );

  if (!rows.length) return null;
  const { x, y, y2, max, tAbs, line, ends } = geo;
  const hv = hover === null ? null : rows[hover];
  const xTicks = tickIndices(rows.length).map((i, k, arr) => (
    <text
      key={i}
      x={x(i)}
      y={H2 - 8}
      className="tick"
      textAnchor={k === 0 ? "start" : k === arr.length - 1 ? "end" : "middle"}
    >
      {rows.length > 120 ? monthYear(rows[i].date) : shortDate(rows[i].date)}
    </text>
  ));
  const noHr = Object.values(model.no_hr).reduce((a, b) => a + b, 0);

  return (
    <figure className="chart">
      <figcaption className="chart-head">
        <h3>Fitness, fatigue and form</h3>
        <p>
          Daily load is Banister TRIMP from duration and average HR, every sport
          including lifting (one row per session). Fitness is its 42-day
          weighted average, fatigue its 7-day; form is yesterday's fitness minus
          fatigue. Rest days count as zero, so fitness decays through a layoff.
        </p>
      </figcaption>

      <div className="legend">
        {FF_SERIES.map((s) => (
          <span key={s.key} className="legend-item">
            <span className="swatch" style={{ background: `var(--series-${s.slot})` }} />
            {s.label}
          </span>
        ))}
        <span className="legend-item">
          <span className="swatch" style={{ background: "var(--series-3)" }} />
          Form (TSB) — lower panel
        </span>
      </div>

      <div className="svg-wrap" onMouseMove={onMove} onMouseLeave={() => setHover(null)}>
        <svg
          ref={svgRef}
          viewBox={`0 0 ${W} ${H1}`}
          role="img"
          aria-label={`Fitness and fatigue from ${rows[0].date} to ${rows[rows.length - 1].date}`}
        >
          {ticks(max, 4).map((t) => (
            <g key={t}>
              <line x1={M.left} x2={W - M.right} y1={y(t)} y2={y(t)} className="grid" />
              <text x={M.left - 8} y={y(t)} className="tick" textAnchor="end" dy="0.32em">
                {fmt(t, 0)}
              </text>
            </g>
          ))}
          <line x1={M.left} x2={W - M.right} y1={H1 - M.bottom} y2={H1 - M.bottom} className="axis" />
          {hv && <line x1={x(hover)} x2={x(hover)} y1={M.top} y2={H1 - M.bottom} className="crosshair" />}
          {FF_SERIES.map((s) => (
            <path
              key={s.key}
              d={line(s.key, y)}
              fill="none"
              stroke={`var(--series-${s.slot})`}
              strokeWidth="2"
              strokeLinejoin="round"
            />
          ))}
          {hv &&
            FF_SERIES.map((s) => (
              <circle
                key={s.key}
                cx={x(hover)}
                cy={y(hv[s.key] ?? 0)}
                r="4.5"
                fill={`var(--series-${s.slot})`}
                stroke="var(--surface-1)"
                strokeWidth="2"
              />
            ))}
          {ends.map((e) => (
            <text key={e.key} x={W - M.right + 8} y={e.cy} className="end-label" dy="0.32em">
              {e.short}
            </text>
          ))}
        </svg>

        <svg viewBox={`0 0 ${W} ${H2}`} role="img" aria-label="Form (TSB) over the same period">
          {[-tAbs, 0, tAbs].map((t) => (
            <g key={t}>
              <line
                x1={M.left}
                x2={W - M.right}
                y1={y2(t)}
                y2={y2(t)}
                className={t === 0 ? "axis" : "grid"}
              />
              <text x={M.left - 8} y={y2(t)} className="tick" textAnchor="end" dy="0.32em">
                {t > 0 ? "+" : ""}
                {fmt(t, 0)}
              </text>
            </g>
          ))}
          <text x={W - M.right + 8} y={y2(tAbs * 0.6)} className="tick" dy="0.32em">
            fresher
          </text>
          <text x={W - M.right + 8} y={y2(-tAbs * 0.6)} className="tick" dy="0.32em">
            more tired
          </text>
          {hv && <line x1={x(hover)} x2={x(hover)} y1={M.top} y2={H2 - M.bottom} className="crosshair" />}
          <path
            d={line("tsb", y2)}
            fill="none"
            stroke="var(--series-3)"
            strokeWidth="2"
            strokeLinejoin="round"
          />
          {hv && (
            <circle
              cx={x(hover)}
              cy={y2(hv.tsb ?? 0)}
              r="4.5"
              fill="var(--series-3)"
              stroke="var(--surface-1)"
              strokeWidth="2"
            />
          )}
          {xTicks}
        </svg>

        {hv && (
          <div
            className="tooltip"
            style={{
              left: `${(x(hover) / W) * 100}%`,
              transform: x(hover) > W * 0.6 ? "translate(-104%, 0)" : "translate(4%, 0)",
            }}
          >
            <div className="tt-date">{hv.date}</div>
            {FF_SERIES.map((s) => (
              <div key={s.key} className="tt-row">
                <span className="swatch" style={{ background: `var(--series-${s.slot})` }} />
                <span className="tt-label">{s.short}</span>
                <span className="tt-val">{fmt(hv[s.key])}</span>
              </div>
            ))}
            <div className="tt-row">
              <span className="swatch" style={{ background: "var(--series-3)" }} />
              <span className="tt-label">Form</span>
              <span className="tt-val">{fmt(hv.tsb)}</span>
            </div>
            <div className="tt-row tt-sep">
              <span className="tt-label">load that day</span>
              <span className="tt-val">{fmt(hv.load, 0)}</span>
            </div>
          </div>
        )}
      </div>
      <p className="hover-note">
        Resting HR {fmt(model.hr_rest, 0)} is assumed (not in the data; override
        with <code>--hr-rest</code>), max HR {fmt(model.hr_max, 0)} is the 99th
        percentile observed. {noHr} activities have no heart rate and carry no
        load — mostly manual lifting entries.
      </p>
    </figure>
  );
}

// ── Aerobic decoupling + efficiency factor ────────────────────────────────────
// Runs are irregular in time, so x is a true date scale rather than a row index.
// Steady outdoor runs are filled; unsteady or indoor runs are hollow rings —
// shape carries the distinction, not a second colour.

const DEC_CLAMP = [-15, 25];

function median(a) {
  if (!a.length) return null;
  const s = [...a].sort((p, q) => p - q);
  const m = s.length >> 1;
  return s.length % 2 ? s[m] : (s[m - 1] + s[m]) / 2;
}

function DecouplingChart({ runs, limit, warmup }) {
  const [hover, setHover] = useState(null);
  const svgRef = useRef(null);
  const W = 960;
  const H1 = 220;
  const H2 = 200;
  const M = { top: 14, right: 72, bottom: 26, left: 48 };

  const geo = useMemo(() => {
    const t = runs.map((r) => new Date(r.date + "T00:00:00").getTime());
    const t0 = Math.min(...t);
    const t1 = Math.max(...t);
    const pad = (t1 - t0) * 0.01 || 86400000;
    const x = linear(t0 - pad, t1 + pad, M.left, W - M.right);
    const efs = runs.map((r) => r.ef);
    const lo = Math.min(...efs);
    const hi = Math.max(...efs);
    const yEf = linear(lo - 0.05, hi + 0.05, H1 - M.bottom, M.top);
    const yDec = linear(DEC_CLAMP[0], DEC_CLAMP[1], H2 - M.bottom, M.top);
    // Trailing median of the last 9 steady outdoor runs — the trend line.
    const clean = runs.map((r, i) => ({ r, i, t: t[i] })).filter((p) => p.r.steady && !p.r.indoor);
    const trend = clean.map((p, k) => ({
      t: p.t,
      v: median(clean.slice(Math.max(0, k - 8), k + 1).map((q) => q.r.ef)),
    }));
    const trendD = trend
      .map((p, k) => `${k ? "L" : "M"}${x(p.t).toFixed(1)},${yEf(p.v).toFixed(1)}`)
      .join(" ");
    const xt = tickIndices(6, 6).map((j) => t0 + ((t1 - t0) * j) / 5);
    const trendLast = trend.length ? trend[trend.length - 1].v : null;
    return { t, x, yEf, yDec, lo, hi, trendD, trendLast, xt, cleanN: clean.length };
  }, [runs]);

  const onMove = useCallback(
    (e) => {
      const svg = svgRef.current;
      if (!svg || !runs.length) return;
      const box = svg.getBoundingClientRect();
      const px = ((e.clientX - box.left) / box.width) * W;
      let best = null;
      let bd = Infinity;
      geo.t.forEach((tt, i) => {
        const d = Math.abs(geo.x(tt) - px);
        if (d < bd) {
          bd = d;
          best = i;
        }
      });
      setHover(bd < 24 ? best : null);
    },
    [runs, geo]
  );

  if (!runs.length) return <p className="empty">No runs of 30+ minutes with heart rate in this range.</p>;
  const { t, x, yEf, yDec, lo, hi, trendD, trendLast, xt, cleanN } = geo;
  const hv = hover === null ? null : runs[hover];
  const clamp = (v) => Math.max(DEC_CLAMP[0], Math.min(DEC_CLAMP[1], v));
  const dot = (r, cx, cy, i) => {
    const solid = r.steady && !r.indoor;
    return (
      <circle
        key={i}
        cx={cx}
        cy={cy}
        r={hover === i ? 5.5 : 4}
        fill={solid ? "var(--series-1)" : "var(--surface-1)"}
        stroke={solid ? "var(--surface-1)" : "var(--series-1)"}
        strokeWidth="1.5"
        opacity={hover === null || hover === i ? 1 : 0.55}
      />
    );
  };
  const xLabels = (H) =>
    xt.map((tt, k) => (
      <text
        key={k}
        x={x(tt)}
        y={H - 8}
        className="tick"
        textAnchor={k === 0 ? "start" : k === xt.length - 1 ? "end" : "middle"}
      >
        {monthYear(new Date(tt).toISOString().slice(0, 10))}
      </text>
    ));
  const efTicks = [lo, (lo + hi) / 2, hi].map((v) => Math.round(v * 20) / 20);

  return (
    <figure className="chart">
      <figcaption className="chart-head">
        <h3>Aerobic efficiency and decoupling</h3>
        <p>
          Every run of 30+ minutes with HR streams, first {warmup} minutes dropped
          as warm-up. Efficiency factor is speed (m/min) per heartbeat — higher is
          fitter at the same effort. Decoupling compares the two halves: above{" "}
          {limit}% means heart rate drifted up against pace. Filled dots are steady
          outdoor runs and drive the trend; hollow ones are interval, progression
          or treadmill runs, where the ratio reflects the workout, not the engine.
        </p>
      </figcaption>

      <div className="legend">
        <span className="legend-item">
          <svg className="glyph" width="12" height="12" aria-hidden="true">
            <circle cx="6" cy="6" r="4" fill="var(--series-1)" />
          </svg>
          Steady outdoor ({cleanN})
        </span>
        <span className="legend-item">
          <svg className="glyph" width="12" height="12" aria-hidden="true">
            <circle cx="6" cy="6" r="4" fill="none" stroke="var(--series-1)" strokeWidth="1.5" />
          </svg>
          Unsteady or indoor ({runs.length - cleanN})
        </span>
        <span className="legend-item">
          <span className="swatch" style={{ background: "var(--series-2)", height: 3 }} />
          Trend (median of last 9 steady)
        </span>
      </div>

      <div className="svg-wrap" onMouseMove={onMove} onMouseLeave={() => setHover(null)}>
        <svg ref={svgRef} viewBox={`0 0 ${W} ${H1}`} role="img" aria-label="Efficiency factor per run over time">
          {efTicks.map((v) => (
            <g key={v}>
              <line x1={M.left} x2={W - M.right} y1={yEf(v)} y2={yEf(v)} className="grid" />
              <text x={M.left - 8} y={yEf(v)} className="tick" textAnchor="end" dy="0.32em">
                {fmt(v, 2)}
              </text>
            </g>
          ))}
          <text x={M.left - 8} y={M.top - 4} className="tick" textAnchor="end">
            EF
          </text>
          {runs.map((r, i) => dot(r, x(t[i]), yEf(r.ef), i))}
          <path d={trendD} fill="none" stroke="var(--series-2)" strokeWidth="2" strokeLinejoin="round" />
          {trendLast !== null && (
            <text x={W - M.right + 8} y={yEf(trendLast)} className="end-label" dy="0.32em">
              Trend {fmt(trendLast, 2)}
            </text>
          )}
        </svg>

        <svg viewBox={`0 0 ${W} ${H2}`} role="img" aria-label="Aerobic decoupling percent per run over time">
          {[-10, 0, 10, 20].map((v) => (
            <g key={v}>
              <line
                x1={M.left}
                x2={W - M.right}
                y1={yDec(v)}
                y2={yDec(v)}
                className={v === 0 ? "axis" : "grid"}
              />
              <text x={M.left - 8} y={yDec(v)} className="tick" textAnchor="end" dy="0.32em">
                {v}%
              </text>
            </g>
          ))}
          <line
            x1={M.left}
            x2={W - M.right}
            y1={yDec(limit)}
            y2={yDec(limit)}
            className="crosshair"
          />
          <text x={W - M.right + 8} y={yDec(limit)} className="end-label" dy="0.32em">
            {limit}% line
          </text>
          {runs.map((r, i) => dot(r, x(t[i]), yDec(clamp(r.dec)), i))}
          {xLabels(H2)}
        </svg>

        {hv && (
          <div
            className="tooltip"
            style={{
              left: `${(x(t[hover]) / W) * 100}%`,
              transform: x(t[hover]) > W * 0.6 ? "translate(-104%, 0)" : "translate(4%, 0)",
            }}
          >
            <div className="tt-date">
              {hv.date} · {fmt(hv.min, 0)} min
            </div>
            <div className="tt-row">
              <span className="tt-label">{hv.name}</span>
            </div>
            <div className="tt-row">
              <span className="tt-label">Efficiency</span>
              <span className="tt-val">{fmt(hv.ef, 3)}</span>
            </div>
            <div className="tt-row">
              <span className="tt-label">Decoupling</span>
              <span className="tt-val">{fmt(hv.dec, 1)}%</span>
            </div>
            <div className="tt-row tt-sep">
              <span className="tt-label">2nd-half speed</span>
              <span className="tt-val">
                {hv.dspeed > 0 ? "+" : ""}
                {fmt(hv.dspeed, 1)}%
              </span>
            </div>
            {(!hv.steady || hv.indoor) && (
              <div className="tt-row">
                <span className="tt-label">{hv.indoor ? "indoor" : "unsteady pacing"} — not in trend</span>
              </div>
            )}
          </div>
        )}
      </div>
      <p className="hover-note">
        Decoupling values beyond {DEC_CLAMP[0]}% / +{DEC_CLAMP[1]}% are pinned to
        the panel edge; the tooltip shows the true figure.
      </p>
    </figure>
  );
}

// ── Table view — the relief for sub-3:1 series and the a11y fallback ──────────

function TableView({ rows, unit }) {
  return (
    <div className="table-wrap">
      <table>
        <caption>
          Rolling distance in {unit}, most recent first. The numbers behind the
          chart above.
        </caption>
        <thead>
          <tr>
            <th>Date</th>
            <th className="num">That day</th>
            {SERIES.map((s) => (
              <th key={s.key} className="num">
                {s.label}
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {[...rows]
            .reverse()
            .slice(0, 120)
            .map((r) => (
              <tr key={r.date}>
                <td>{r.date}</td>
                <td className="num">{fmt(r.daily, 2)}</td>
                {SERIES.map((s) => (
                  <td key={s.key} className="num">
                    {fmt(r[s.key], 2)}
                  </td>
                ))}
              </tr>
            ))}
        </tbody>
      </table>
      {rows.length > 120 && (
        <p className="hover-note">Showing the most recent 120 of {rows.length} days.</p>
      )}
    </div>
  );
}

// ── App ───────────────────────────────────────────────────────────────────────

function App() {
  const [range, setRange] = useState("1y");
  const [active, setActive] = useState(["r7", "r28", "r90"]);
  const [showTable, setShowTable] = useState(false);

  // One cutoff for every chart, anchored on the last activity so "90 days"
  // means the same window in each panel.
  const cutoff = useMemo(() => {
    const r = RANGES.find((x) => x.key === range);
    if (!r.days) return null;
    const c = new Date(D.rolling[D.rolling.length - 1]?.date + "T00:00:00");
    c.setDate(c.getDate() - r.days);
    return c;
  }, [range]);
  const since = (list) =>
    cutoff ? list.filter((x) => new Date(x.date + "T00:00:00") >= cutoff) : list;

  const rows = useMemo(() => since(D.rolling), [cutoff]);
  const fitness = useMemo(() => since(D.fitness), [cutoff]);
  const runs = useMemo(() => since(D.decoupling), [cutoff]);

  const latest = rows[rows.length - 1] || {};
  const windowTotal = rows.reduce((a, r) => a + (r.daily ?? 0), 0);

  const toggle = (key) =>
    setActive((a) => (a.includes(key) ? a.filter((k) => k !== key) : [...a, key]));

  return (
    <div className="viz-root">
      <header>
        <p className="eyebrow">GarminViz · unified training store</p>
        <h1>Training load</h1>
        <p className="sub">
          {D.meta.activities.toLocaleString()} activities across{" "}
          {D.meta.days.toLocaleString()} days ·{" "}
          {D.meta.first} → {D.meta.last} · generated {D.generated}
        </p>
      </header>

      {/* filters in one row, above the charts */}
      <div className="controls">
        <div className="seg" role="group" aria-label="Date range">
          {RANGES.map((r) => (
            <button
              key={r.key}
              className={range === r.key ? "on" : ""}
              aria-pressed={range === r.key}
              onClick={() => setRange(r.key)}
            >
              {r.label}
            </button>
          ))}
        </div>
        <div className="seg" role="group" aria-label="Rolling windows">
          {SERIES.map((s) => (
            <button
              key={s.key}
              className={active.includes(s.key) ? "on" : ""}
              aria-pressed={active.includes(s.key)}
              onClick={() => toggle(s.key)}
            >
              <span
                className="swatch"
                style={{ background: `var(--series-${s.slot})` }}
              />
              {s.label}
            </button>
          ))}
        </div>
        <button className="ghost" onClick={() => setShowTable((v) => !v)}>
          {showTable ? "Hide table" : "Show table"}
        </button>
      </div>

      <section className="stats">
        <Stat
          label={`Latest 7-day`}
          value={fmt(latest.r7)}
          unit={D.unit}
          note="trailing week"
        />
        <Stat
          label={`Latest 28-day`}
          value={fmt(latest.r28)}
          unit={D.unit}
          note="trailing four weeks"
        />
        <Stat
          label="Range total"
          value={fmt(windowTotal, 0)}
          unit={D.unit}
          note={`${rows.length} active days`}
        />
        <Stat
          label="Garmin-only"
          value={fmt(D.meta.garmin_only_distance, 0)}
          unit={D.unit}
          note={`${D.meta.garmin_only_activities} activities Strava cannot see`}
          accent="var(--series-2)"
        />
      </section>

      <LastRun run={D.last_run} unit={D.unit} limit={D.load_model.decoupling_limit} />
      <FitnessChart rows={fitness} model={D.load_model} />
      <RollingChart rows={rows} active={active} unit={D.unit} />
      <DailyChart rows={rows} unit={D.unit} />
      {showTable && <TableView rows={rows} unit={D.unit} />}
      <DecouplingChart
        runs={runs}
        limit={D.load_model.decoupling_limit}
        warmup={D.load_model.warmup_min}
      />
      <CoverageChart coverage={D.coverage} unit={D.unit} />

      <section className="sports">
        <h3>By sport</h3>
        <div className="table-wrap">
          <table>
            <caption>
              All activities, canonical sport (Garmin's vocabulary). Lifting rows
              flagged <code>dedupe_pending</code> are excluded from distance
              work — both sources record them separately.
            </caption>
            <thead>
              <tr>
                <th>Sport</th>
                <th className="num">Activities</th>
                <th className="num">Both</th>
                <th className="num">Strava only</th>
                <th className="num">Garmin only</th>
                <th className="num">Distance ({D.unit})</th>
                <th className="num">Hours</th>
              </tr>
            </thead>
            <tbody>
              {D.sports.map((s) => (
                <tr key={s.sport}>
                  <td>{s.sport}</td>
                  <td className="num">{s.activities}</td>
                  <td className="num">{s.in_both}</td>
                  <td className="num">{s.strava_only}</td>
                  <td className="num">{s.garmin_only}</td>
                  <td className="num">{fmt(s.distance)}</td>
                  <td className="num">{fmt(s.hours)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </section>

      <footer>
        <p>
          Lifting excluded from all distance figures ({D.meta.dedupe_pending} rows
          flagged <code>dedupe_pending</code>). Distances bucketed by local
          calendar day. Regenerate with <code>python unified/viz.py</code>.
        </p>
      </footer>
    </div>
  );
}

ReactDOM.createRoot(document.getElementById("root")).render(<App />);
