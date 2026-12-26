"use client";

import { useState } from "react";
import { motion } from "framer-motion";
import { Calendar, Layers, ChevronDown, ChevronRight, Cpu } from "lucide-react";
import { StateModelInfo } from "@/lib/api";

const RES_LABEL: Record<string, string> = {
  hourly: "Hour by hour", daily: "Daily peak", multi: "All resolutions",
};

const fmtDate = (s?: string) => {
  if (!s) return "—";
  const d = new Date(s);
  return isNaN(d.getTime()) ? s : d.toLocaleDateString("en-IN", { day: "2-digit", month: "short", year: "numeric" });
};

export function ModelCard({ m, delay = 0 }: { m: StateModelInfo; delay?: number }) {
  const [showFeats, setShowFeats] = useState(false);
  const t = m.tested;

  if (!t) {
    return (
      <div className="rounded-xl border border-border bg-card p-4">
        <div className="flex items-center gap-2">
          <Cpu className="w-4 h-4 text-blue-400" />
          <span className="font-semibold">{RES_LABEL[m.resolution] ?? m.resolution}</span>
        </div>
        {m.note && <p className="text-xs text-muted-foreground mt-2">{m.note}</p>}
      </div>
    );
  }

  return (
    <motion.div
      initial={{ opacity: 0, y: 12 }}
      animate={{ opacity: 1, y: 0 }}
      transition={{ duration: 0.3, delay }}
      className="rounded-xl border border-border bg-card overflow-hidden"
    >
      <div className="px-4 pt-4 text-sm font-semibold">{RES_LABEL[m.resolution] ?? m.resolution}</div>

      <div className="px-4 py-3">
        <div className="text-[10px] uppercase tracking-wide text-muted-foreground">Average error for tomorrow</div>
        <div className="flex items-end gap-3 mt-1">
          <span className="text-3xl font-bold tabular-nums leading-none">{t.mape.toFixed(2)}%</span>
          <span className="text-xs text-muted-foreground mb-0.5">
            {t.mape_copy_latest_day.toFixed(2)}% when copying the latest day
          </span>
        </div>
      </div>

      <div className="grid grid-cols-2 gap-px bg-border">
        {([
          ["Better than copying", `${t.days_better_than_copy_latest_day} of ${t.days} days`],
          ["90% range held", `${t.interval_90_coverage_pct.toFixed(0)}% of the time`],
        ] as const).map(([l, v]) => (
          <div key={l} className="bg-card px-3 py-2">
            <div className="text-[10px] uppercase tracking-wide text-muted-foreground">{l}</div>
            <div className="text-sm font-semibold tabular-nums">{v}</div>
          </div>
        ))}
      </div>

      <dl className="px-4 py-3 grid grid-cols-[auto_1fr] gap-x-3 gap-y-1.5 text-xs">
        <dt className="text-muted-foreground flex items-center gap-1"><Calendar className="w-3 h-3" /> Tested on</dt>
        <dd className="self-center">{fmtDate(t.from)} → {fmtDate(t.to)}</dd>
        <dt className="text-muted-foreground flex items-center gap-1"><Layers className="w-3 h-3" /> Learned from</dt>
        <dd className="self-center">{fmtDate(m.data_period_start)} → {fmtDate(m.data_period_end)}</dd>
      </dl>

      {m.feature_list?.length ? (
        <div className="border-t border-border">
          <button
            onClick={() => setShowFeats((v) => !v)}
            className="w-full px-4 py-2 flex items-center gap-1.5 text-xs text-muted-foreground hover:text-foreground transition-colors"
          >
            {showFeats ? <ChevronDown className="w-3.5 h-3.5" /> : <ChevronRight className="w-3.5 h-3.5" />}
            {m.feature_list.length} features
          </button>
          {showFeats && (
            <div className="px-4 pb-3 flex flex-wrap gap-1">
              {m.feature_list.map((f) => (
                <span key={f} className="text-[10px] font-mono px-1.5 py-0.5 rounded bg-muted/50 text-muted-foreground">{f}</span>
              ))}
            </div>
          )}
        </div>
      ) : null}
    </motion.div>
  );
}
