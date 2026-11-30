// SPDX-License-Identifier: GPL-2.0-only
// Host performance panels shared by Host (summary) and Monitor > Performance: memory split into
// used / buffers / cache / free, total CPU with one line and one bar per logical CPU, swap. Samples without the newer fields
// (older hosts, samples taken before an update) fall back to the plain charts.
import { TimeChart } from "../chart";
import type { HostSample } from "../live";
import { Panel } from "../ui";
import { bytes, pct } from "../util";

const level = (v: number) => (v >= 90 ? "var(--err)" : v >= 70 ? "var(--chart-3)" : "var(--chart-1)");

export function MemoryPanel({ data, height = 180, title = "Memory" }: { data: HostSample[]; height?: number; title?: string }) {
  const last = data[data.length - 1];
  const t = data.map((x) => x.ts);
  return (
    <Panel title={title} icon="memory" right={<span className="mono">{last ? `${bytes(last.mem_used)} / ${bytes(last.mem_total)} (${pct(last.mem, 0)})` : ""}</span>}>
      {last?.memory ? (
        <>
          <TimeChart times={t} stacked max={last.mem_total} fmt={(n) => bytes(n, 0)} height={height} series={[
            { label: "Used", color: "var(--chart-1)", values: data.map((x) => x.memory?.used ?? 0) },
            { label: "Buffers", color: "var(--chart-4)", values: data.map((x) => x.memory?.buffers ?? 0) },
            { label: "Cache", color: "var(--chart-3)", values: data.map((x) => x.memory?.cache ?? 0) },
            { label: "Free", color: "var(--chart-2)", values: data.map((x) => x.memory?.free ?? 0) }]} />
          <div className="mem-break">
            {([["Total", last.mem_total, ""], ["Used by programs", last.memory.used, "var(--chart-1)"],
               ["Buffers", last.memory.buffers, "var(--chart-4)"], ["Cache", last.memory.cache, "var(--chart-3)"],
               ["Free", last.memory.free, "var(--chart-2)"], ["Available", last.memory.available, ""],
               ["Shared", last.memory.shared, ""],
               ...(last.swap_total ? [["Swap used", last.swap_used ?? 0, ""] as [string, number, string]] : [])] as [string, number, string][]).map(([k, v, c]) => (
              <div key={k}><span>{c && <i style={{ background: c }} />}{k}</span>
                <b className="mono">{bytes(v, 1)}</b>
                <span className="muted small">{k === "Swap used" ? (last.swap_total ? `of ${bytes(last.swap_total, 1)}` : "")
                  : last.mem_total ? pct((100 * v) / last.mem_total, 0) : ""}</span></div>
            ))}
          </div>
        </>
      ) : (
        <TimeChart times={t} series={[{ label: "Consumed", color: "var(--chart-2)", values: data.map((x) => x.mem_used) }]}
          max={last?.mem_total} fmt={(n) => bytes(n, 0)} height={height} />
      )}
    </Panel>
  );
}

/** Host CPU: total usage as the main line, every logical CPU (thread) as a thin line in the same chart,
 *  and below it one small bar per thread with its current usage (like a task manager). */
export function CpuPanel({ data, height = 180, title = "CPU utilization", label = "Usage" }: {
  data: HostSample[]; height?: number; title?: string; label?: string;
}) {
  const last = data[data.length - 1];
  const n = last?.cpus?.length ?? 0;
  const color = (i: number) => `hsl(${Math.round(190 + (i * 300) / Math.max(1, n)) % 360} 70% 64%)`;
  return (
    <Panel title={title} icon="cpu" right={<span className="mono">{pct(last?.cpu, 1)}{n ? <span className="muted small" title={`${n} logical CPUs (threads); the busiest one is at ${pct(Math.max(...last!.cpus!), 0)}`}> · max {pct(Math.max(...last!.cpus!), 0)}</span> : null}</span>}>
      <TimeChart times={data.map((x) => x.ts)} max={100} fmt={(v) => `${v.toFixed(0)}%`} height={height} series={[
        { label, color: "var(--chart-1)", values: data.map((x) => x.cpu) },
        ...Array.from({ length: n }, (_, i) => ({ label: `CPU ${i}`, color: color(i), thin: true, values: data.map((x) => x.cpus?.[i] ?? 0) }))]} />
      {n > 0 && (
        <div className="cpu-threads">
          {last!.cpus!.map((v, i) => (
            <div key={i} className="cpu-thread" title={`CPU ${i}: ${v.toFixed(1)}%`}>
              <div className="cpu-thread-bar"><i style={{ height: `${Math.min(100, v)}%`, background: level(v) }} /></div>
              <span style={{ color: color(i) }}>{i}</span>
            </div>
          ))}
        </div>
      )}
    </Panel>
  );
}

export function SwapPanel({ data, height = 140, className }: { data: HostSample[]; height?: number; className?: string }) {
  const last = data[data.length - 1];
  if (!last || last.swap_total === undefined) return null;
  const t = data.map((x) => x.ts);
  return (
    <Panel title="Swap" icon="disk" className={className}
      right={<span className="mono">{last.swap_total ? `${bytes(last.swap_used ?? 0, 1)} of ${bytes(last.swap_total, 1)}` : "no swap"}</span>}>
      {last.swap_total ? (
        <>
          <TimeChart times={t} stacked max={last.swap_total} fmt={(n) => bytes(n, 0)} height={height} series={[
            { label: "Used", color: "var(--chart-3)", values: data.map((x) => x.swap_used ?? 0) },
            { label: "Free", color: "var(--chart-2)", values: data.map((x) => Math.max(0, (x.swap_total ?? 0) - (x.swap_used ?? 0))) }]} />
          <div className="muted small" style={{ marginTop: 6 }}>Swap cache: {bytes(last.swap_cached ?? 0, 1)} · heavy swap use slows virtual machines down; add memory or reduce VM memory</div>
        </>
      ) : <div className="muted small">This host has no swap space.</div>}
    </Panel>
  );
}
