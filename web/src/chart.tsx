// SPDX-License-Identifier: GPL-2.0-only
// Lightweight SVG time-series chart (no external chart library).
import { useEffect, useMemo, useRef, useState } from "react";

/** Width of an element in CSS pixels, kept current with a ResizeObserver. */
function useWidth<T extends HTMLElement>(fallback = 600): [React.RefObject<T>, number] {
  const ref = useRef<T>(null);
  const [w, setW] = useState(fallback);
  useEffect(() => {
    const el = ref.current;
    if (!el) return;
    const update = () => { const cw = Math.floor(el.clientWidth); if (cw > 0) setW(cw); };
    update();
    const ro = new ResizeObserver(update);
    ro.observe(el);
    return () => ro.disconnect();
  }, []);
  return [ref, w];
}

function axisTime(t: number, span: number): string {
  return new Date(t * 1000).toLocaleTimeString(undefined, span < 600
    ? { hour: "2-digit", minute: "2-digit", second: "2-digit" } : { hour: "2-digit", minute: "2-digit" });
}

export interface Series {
  label: string;
  color: string;
  values: number[];
  /** a thin detail line (e.g. one CPU thread): no fill, not in the legend, compact in the tooltip */
  thin?: boolean;
}

export function TimeChart({ times, series, height = 150, max, fmt, title, now, stacked }: {
  times: number[]; series: Series[]; height?: number; max?: number; fmt: (n: number) => string; title?: string; now?: string;
  /** draw the series on top of each other (parts of a whole, e.g. memory used + cache + free) */
  stacked?: boolean;
}) {
  const [box, W] = useWidth<HTMLDivElement>();
  const H = height;
  const padL = 46, padR = 8, padT = 8, padB = 18;
  const ref = useRef<SVGSVGElement>(null);
  const [hover, setHover] = useState<number | null>(null);
  // stacked: every series is drawn from the sum of the ones before it up to that sum plus its own value
  const cum = useMemo(() => {
    if (!stacked) return series.map((s) => s.values);
    const acc: number[][] = [];
    series.forEach((s, k) => acc.push(s.values.map((v, i) => (v || 0) + (k ? acc[k - 1][i] ?? 0 : 0))));
    return acc;
  }, [series, stacked]);
  const top = useMemo(() => {
    if (max !== undefined && max > 0 && isFinite(max)) return max;
    const m = Math.max(1, ...cum.flatMap((v) => v));
    const mag = Math.pow(10, Math.floor(Math.log10(m)));
    return Math.ceil(m / mag) * mag;
  }, [cum, max]);
  const n = times.length;
  const hasThin = series.some((s) => s.thin);
  const x = (i: number) => padL + (n <= 1 ? 0 : (i / (n - 1)) * (W - padL - padR));
  const y = (v: number) => padT + (1 - Math.min(v || 0, top) / top) * (H - padT - padB);
  const ticks = [0, 0.25, 0.5, 0.75, 1].map((f) => f * top);
  const span = n > 1 ? times[n - 1] - times[0] : 0;
  const nTicks = Math.max(2, Math.min(8, Math.floor((W - padL - padR) / 110) + 1));
  const xticks = n > 1 ? Array.from(new Set(Array.from({ length: nTicks }, (_, k) => Math.round((k * (n - 1)) / (nTicks - 1))))) : [];
  const onMove = (e: React.MouseEvent) => {
    const r = ref.current?.getBoundingClientRect();
    if (!r || n < 2) return;
    const px = e.clientX - r.left;
    const i = Math.round(((px - padL) / (W - padL - padR)) * (n - 1));
    setHover(Math.max(0, Math.min(n - 1, i)));
  };
  return (
    <div className="chart" ref={box}>
      <div className="legend">
        {title && <span style={{ color: "var(--text)", fontWeight: 600, marginRight: "auto" }}>{title}</span>}
        {series.filter((s) => !s.thin).map((s) => (
          <span key={s.label}><i style={{ background: s.color }} />{s.label}</span>
        ))}
        {now && <span className="mono" style={{ color: "var(--text)" }}>{now}</span>}
      </div>
      <svg ref={ref} width={W} height={H} viewBox={`0 0 ${W} ${H}`} onMouseMove={onMove} onMouseLeave={() => setHover(null)}>
        {ticks.map((t, i) => (
          <g key={i}>
            <line x1={padL} x2={W - padR} y1={y(t)} y2={y(t)} stroke="#1d2a40" strokeWidth={1} vectorEffect="non-scaling-stroke" />
            <text x={padL - 6} y={y(t) + 3} textAnchor="end" fontSize={9.5} fill="#7d8fa9">{fmt(t)}</text>
          </g>
        ))}
        {xticks.map((i) => (
          <text key={i} x={x(i)} y={H - 4} textAnchor={i === 0 ? "start" : i === n - 1 ? "end" : "middle"} fontSize={9.5} fill="#7d8fa9">{axisTime(times[i], span)}</text>
        ))}
        {n > 1 && series.map((s, k) => [s, k] as const).sort((a, b) => Number(!a[0].thin) - Number(!b[0].thin)).map(([s, k]) => {
          const vals = cum[k];
          const pts = vals.map((v, i) => `${x(i).toFixed(1)},${y(v).toFixed(1)}`).join(" ");
          const base = stacked && k > 0
            ? cum[k - 1].map((v, i) => `${x(i).toFixed(1)},${y(v).toFixed(1)}`).reverse().join(" ")
            : `${x(n - 1)},${y(0)} ${x(0)},${y(0)}`;
          if (s.thin) return (
            <polyline key={s.label} points={pts} fill="none" stroke={s.color} strokeWidth={1} opacity={0.55}
              vectorEffect="non-scaling-stroke" strokeLinejoin="round" />
          );
          return (
            <g key={s.label}>
              <polygon points={`${pts} ${base}`} fill={s.color} opacity={stacked ? 0.35 : 0.12} />
              <polyline points={pts} fill="none" stroke={s.color} strokeWidth={hasThin ? 2.4 : 1.6} vectorEffect="non-scaling-stroke" strokeLinejoin="round" />
            </g>
          );
        })}
        {hover !== null && n > 1 && <line x1={x(hover)} x2={x(hover)} y1={padT} y2={H - padB} stroke="#5d7395" strokeDasharray="3 3" vectorEffect="non-scaling-stroke" />}
        {n <= 1 && <text x={W / 2} y={H / 2} textAnchor="middle" fill="#7d8fa9" fontSize={11}>Collecting data…</text>}
      </svg>
      {hover !== null && n > 1 && (
        <div className="tip" style={x(hover) > W * 0.6 ? { right: W - x(hover) + 8, top: 24 } : { left: x(hover) + 8, top: 24 }}>
          <div className="muted">{new Date(times[hover] * 1000).toLocaleTimeString()}</div>
          {series.filter((s) => !s.thin).map((s) => (
            <div key={s.label}><span style={{ color: s.color }}>■</span> {s.label}: {fmt(s.values[hover] ?? 0)}</div>
          ))}
          {series.some((s) => s.thin) && (
            <div className="tip-grid">
              {series.filter((s) => s.thin).map((s) => (
                <span key={s.label}><span style={{ color: s.color }}>■</span> {s.label} {fmt(s.values[hover] ?? 0)}</span>
              ))}
            </div>
          )}
        </div>
      )}
    </div>
  );
}

export function Spark({ values, color = "var(--chart-1)", max = 100, width = 90, height = 22 }: { values: number[]; color?: string; max?: number; width?: number; height?: number }) {
  if (values.length < 2) return <svg width={width} height={height} />;
  const pts = values.map((v, i) => `${(i / (values.length - 1)) * width},${height - (Math.min(v, max) / max) * (height - 2) - 1}`).join(" ");
  return (
    <svg width={width} height={height} viewBox={`0 0 ${width} ${height}`} preserveAspectRatio="none" style={{ display: "block" }}>
      <polyline points={pts} fill="none" stroke={color} strokeWidth={1.4} vectorEffect="non-scaling-stroke" />
    </svg>
  );
}
