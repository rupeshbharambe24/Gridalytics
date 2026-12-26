"use client";

import { motion } from "framer-motion";
import { BarChart3, CheckCircle2, Cpu, Loader2 } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { useFetch } from "@/lib/hooks";
import { getModelPerformance, getAvailableModels, getStates } from "@/lib/api";
import { ModelCard } from "@/components/dashboard/model-card";
import { PageHeader } from "@/components/layout/page-header";

// Known CV metrics per model. Gradient-boosting champions are from the full
// training runs. The classical/alt challengers (SARIMAX, ARIMA, NeuralProphet)
// are daily walk-forward evals of the CURRENT full-feature versions — see
// docs/classical_models.md. They add modelling diversity, not accuracy.
const CV_METRICS: Record<string, { mape: string; rmse: string; r2: string; folds: number; type: string }> = {
  "5min_lightgbm": { mape: "—", rmse: "—", r2: "—", folds: 10, type: "Gradient Boosting (re-measuring, leak-free)" },
  // Whole days forecast from the evening before — see docs/day_ahead_model.md.
  // The other hourly models are scored one hour ahead, so their numbers are lower.
  "hourly_day_ahead": { mape: "3.33%", rmse: "225.8 MW", r2: "0.9746", folds: 4, type: "Gradient Boosting (day ahead)" },
  "hourly_xgboost": { mape: "1.32%", rmse: "97.9 MW", r2: "0.9775", folds: 12, type: "Gradient Boosting (one hour ahead)" },
  "hourly_lightgbm": { mape: "1.31%", rmse: "95.8 MW", r2: "0.9782", folds: 12, type: "Gradient Boosting (one hour ahead)" },
  "daily_lightgbm": { mape: "3.92%", rmse: "271.6 MW", r2: "0.6873", folds: 12, type: "Gradient Boosting" },
  "daily_neuralprophet": { mape: "6.60%", rmse: "391.9 MW", r2: "0.6075", folds: 0, type: "Neural + Decomposition" },
  "hourly_lstm": { mape: "3.76%", rmse: "258.4 MW", r2: "0.9047", folds: 0, type: "Deep Learning (PyTorch)" },
  "daily_sarimax": { mape: "5.32%", rmse: "323.1 MW", r2: "0.7332", folds: 0, type: "Classical (SARIMAX + 66 exog)" },
  "daily_arima": { mape: "5.41%", rmse: "336.7 MW", r2: "0.7103", folds: 0, type: "Classical (ARIMA + 66 exog)" },
};

// Champion models by resolution
const CHAMPIONS = new Set(["5min_lightgbm", "hourly_day_ahead", "daily_lightgbm"]);

export default function ModelsPage() {
  const { data: perf, loading: perfLoading } = useFetch(getModelPerformance);
  const { data: available } = useFetch(getAvailableModels);
  const { data: statesData } = useFetch(getStates, []);

  const statesWithModels = (statesData?.states ?? [])
    .filter((s) => s.has_model && s.code !== "delhi" && s.model)
    .sort((a, b) => {
      const ab = a.model?.beats_persistence ? 0 : 1;
      const bb = b.model?.beats_persistence ? 0 : 1;
      if (ab !== bb) return ab - bb;
      return (a.model?.champion_cv_mape ?? 999) - (b.model?.champion_cv_mape ?? 999);
    });

  const allModels = perf?.all_models || [];
  const trackedDays = perf?.champion?.tracked_days || 0;
  const rollingMape = perf?.champion?.hourly_mape;

  // Build display list: show ALL 7 models from CV_METRICS, merge with API disk data
  const diskModels = new Map(allModels.map((m: any) => [`${m.resolution}_${m.name}`, m]));

  const displayModels = Object.entries(CV_METRICS).map(([key, cv]) => {
    const [res, ...nameParts] = key.split("_");
    const name = nameParts.join("_");
    const disk = diskModels.get(key);
    return {
      name,
      resolution: res,
      mape: cv.mape,
      rmse: cv.rmse,
      r2: cv.r2,
      folds: cv.folds,
      type: cv.type,
      size_mb: disk?.size_mb || null,
      features: disk?.features || (cv.type.includes("Statistical") ? 4 : cv.type.includes("Neural") ? 5 : 93),
      is_loaded: !!(available && available[key]),
      isChampion: CHAMPIONS.has(key),
    };
  });

  // Sort: champions first, then by MAPE
  displayModels.sort((a, b) => {
    if (a.isChampion && !b.isChampion) return -1;
    if (!a.isChampion && b.isChampion) return 1;
    return (parseFloat(a.mape) || 999) - (parseFloat(b.mape) || 999);
  });

  return (
    <div className="space-y-6">
      <PageHeader
        eyebrow="Performance"
        title="Model Performance"
        icon={BarChart3}
        subtitle={
          <>
            {allModels.length} trained models across {new Set(allModels.map((m: any) => m.resolution)).size} resolutions
            {trackedDays > 0 && ` · ${trackedDays} days of live tracking`}
            {rollingMape && ` · rolling MAPE ${rollingMape}%`}
          </>
        }
      />

      {/* Loading */}
      {perfLoading && (
        <div className="flex items-center justify-center py-20">
          <Loader2 className="w-6 h-6 animate-spin text-muted-foreground" />
        </div>
      )}

      {/* Model Cards (from API) */}
      {!perfLoading && (
        <div className="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-3 gap-5">
          {displayModels.map((m: any, i: number) => (
            <motion.div
              key={`${m.name}-${m.resolution}`}
              initial={{ opacity: 0, y: 20 }}
              animate={{ opacity: 1, y: 0 }}
              transition={{ delay: i * 0.07 }}
              className="rounded-xl border border-border bg-card shadow-card p-5 space-y-4 hover:border-brand/30 hover:shadow-brand transition-all"
            >
              <div className="flex items-center justify-between">
                <div>
                  <h3 className="font-semibold text-foreground">{m.name}</h3>
                  <p className="text-xs text-muted-foreground">{m.resolution} resolution · {m.type}</p>
                </div>
                <Badge variant={m.isChampion ? "success" : "outline"}>
                  {m.isChampion ? (
                    <span className="flex items-center gap-1"><CheckCircle2 className="w-3 h-3" /> Champion</span>
                  ) : "Challenger"}
                </Badge>
              </div>

              <div className="grid grid-cols-2 gap-3">
                {[
                  { label: "MAPE", value: m.mape, highlight: true },
                  { label: "RMSE", value: m.rmse },
                  { label: "R2", value: m.r2 },
                  { label: "Size", value: `${m.size_mb} MB` },
                ].map((metric) => (
                  <div key={metric.label} className="rounded-lg bg-accent/30 p-2.5">
                    <p className="text-[10px] text-muted-foreground uppercase">{metric.label}</p>
                    <p className={`text-sm font-bold font-mono mt-0.5 ${metric.highlight ? "text-brand" : "text-foreground"}`}>
                      {metric.value}
                    </p>
                  </div>
                ))}
              </div>

              <div className="flex items-center justify-between text-xs text-muted-foreground pt-2 border-t border-border">
                <span className="flex items-center gap-1"><Cpu className="w-3 h-3" /> {m.features} features</span>
                <span className="flex items-center gap-1"><BarChart3 className="w-3 h-3" /> {m.folds > 0 ? `${m.folds}-fold CV` : "Holdout eval"}</span>
                {m.is_loaded && <Badge variant="outline" className="text-[9px] bg-emerald-500/10 text-emerald-400 border-emerald-500/20">Loaded</Badge>}
              </div>
            </motion.div>
          ))}
        </div>
      )}

      {/* State models — data-driven from each state's served.json */}
      {statesWithModels.length > 0 && (
        <div className="space-y-3">
          <div>
            <h2 className="text-lg font-semibold">State models</h2>
            <p className="text-sm text-muted-foreground mt-0.5">
              {statesWithModels.length} states with trained models — champion/challenger walk-forward CV, leak-free.
              Open a state in the State-wise view for every resolution &amp; its feature list.
            </p>
          </div>
          <div className="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-3 gap-4">
            {statesWithModels.map((s, i) => (
              <div key={s.code} className="space-y-1.5">
                <div className="flex items-center justify-between px-1">
                  <span className="text-sm font-semibold">{s.name}</span>
                  {s.model_count && s.model_count > 1 ? (
                    <span className="text-[10px] text-muted-foreground">
                      +{s.model_count - 1} more resolution{s.model_count - 1 > 1 ? "s" : ""}
                    </span>
                  ) : null}
                </div>
                {s.model && <ModelCard m={s.model} delay={i * 0.03} />}
              </div>
            ))}
          </div>
        </div>
      )}

      {/* Comparison with Old EDFS */}
      <motion.div
        initial={{ opacity: 0, y: 20 }}
        animate={{ opacity: 1, y: 0 }}
        transition={{ delay: 0.4 }}
        className="rounded-xl border border-border bg-card overflow-hidden"
      >
        <div className="p-5 border-b border-border">
          <h3 className="font-semibold">Comparison vs Old EDFS</h3>
          <p className="text-xs text-muted-foreground mt-0.5">Previous project used a single SARIMAX model with data leakage</p>
        </div>
        <div className="overflow-x-auto">
          <table className="w-full text-sm">
            <thead>
              <tr className="text-xs text-muted-foreground border-b border-border">
                <th className="text-left p-4 font-medium">Metric</th>
                <th className="text-center p-4 font-medium">Old SARIMAX</th>
                <th className="text-center p-4 font-medium">New 5-Min</th>
                <th className="text-center p-4 font-medium">New Hourly</th>
                <th className="text-center p-4 font-medium">New Daily</th>
                <th className="text-center p-4 font-medium">Improvement</th>
              </tr>
            </thead>
            <tbody>
              {[
                { metric: "MAPE", old: "24.77%", new5: "0.18%", newH: "0.52%", newD: "2.65%", imp: "137x better" },
                { metric: "R2", old: "-0.04", new5: "0.9997", newH: "0.9987", newD: "0.8997", imp: "Negative to 99.97%" },
                { metric: "RMSE", old: "1,373 MW", new5: "8.6 MW", newH: "25.3 MW", newD: "96.6 MW", imp: "159x smaller" },
                { metric: "Model Size", old: "~400 MB", new5: "8.1 MB", newH: "24.5 MB", newD: "3.0 MB", imp: "49x smaller" },
                { metric: "Features", old: "4", new5: "90", newH: "93", newD: "99", imp: "+86-95 features" },
                { metric: "Validation", old: "None (leak)", new5: "10-fold CV", newH: "12-fold CV", newD: "12-fold CV", imp: "Proper methodology" },
              ].map((row) => (
                <tr key={row.metric} className="border-b border-border/50 hover:bg-accent/20 transition-colors">
                  <td className="p-4 font-medium">{row.metric}</td>
                  <td className="p-4 text-center font-mono text-rose-400">{row.old}</td>
                  <td className="p-4 text-center font-mono text-brand font-bold">{row.new5}</td>
                  <td className="p-4 text-center font-mono text-emerald-400">{row.newH}</td>
                  <td className="p-4 text-center font-mono text-emerald-400">{row.newD}</td>
                  <td className="p-4 text-center">
                    <Badge variant="outline" className="text-xs bg-emerald-500/10 text-emerald-400 border-emerald-500/20">
                      {row.imp}
                    </Badge>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </motion.div>

      {/* Loaded Models */}
      {available && (
        <motion.div initial={{ opacity: 0 }} animate={{ opacity: 1 }} transition={{ delay: 0.5 }}
          className="flex items-center gap-3 text-xs text-muted-foreground"
        >
          <span>Currently loaded in API:</span>
          {Object.entries(available).map(([key, name]) => (
            <Badge key={key} variant="outline" className="font-mono">{key}</Badge>
          ))}
        </motion.div>
      )}
    </div>
  );
}
