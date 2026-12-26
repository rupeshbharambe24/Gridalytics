"use client";

import { useState } from "react";
import { motion, AnimatePresence } from "framer-motion";
import {
  TrendingUp, Calendar, Loader2, ArrowUpRight, ArrowDownRight, Download,
  Clock, Zap, BarChart3, ChevronDown,
} from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Input } from "@/components/ui/input";
import { DemandChart } from "@/components/charts/demand-chart";
import { getForecast, getForecastRange, getForecastPeak, getForecastWithModel, getAvailableModels, getHistorical } from "@/lib/api";
import { useFetch } from "@/lib/hooks";
import { PageHeader } from "@/components/layout/page-header";

type Mode = "single" | "range";
type Resolution = "daily" | "hourly" | "5min";
type RangePreset = "7d" | "14d" | "30d" | "90d" | "custom";

const RANGE_PRESETS: { label: string; value: RangePreset; days: number }[] = [
  { label: "7 Days", value: "7d", days: 7 },
  { label: "14 Days", value: "14d", days: 14 },
  { label: "30 Days", value: "30d", days: 30 },
  { label: "90 Days", value: "90d", days: 90 },
  { label: "Custom", value: "custom", days: 0 },
];

function addDays(dateStr: string, days: number) {
  const d = new Date(dateStr);
  d.setDate(d.getDate() + days);
  return d.toISOString().split("T")[0];
}

function exportCSV(result: any) {
  if (!result) return;
  const rows = [["Timestamp", "Predicted (MW)", "Lower Bound", "Upper Bound"]];
  result.timestamps.forEach((t: string, i: number) => {
    rows.push([t, result.predicted_mw[i].toFixed(1), result.lower_bound_mw[i].toFixed(1), result.upper_bound_mw[i].toFixed(1)]);
  });
  const csv = rows.map((r) => r.join(",")).join("\n");
  const blob = new Blob([csv], { type: "text/csv" });
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = `gridalytics_forecast_${result.resolution}_${result.metadata?.date || "range"}.csv`;
  a.click();
}

function exportPDF(result: any) {
  if (!result) return;
  import("jspdf").then(({ jsPDF }) => {
    import("jspdf-autotable").then((autoTable) => {
      const doc = new jsPDF();
      doc.setFontSize(16);
      doc.text("Gridalytics - Demand Forecast", 14, 20);
      doc.setFontSize(10);
      doc.text(`Resolution: ${result.resolution} | Model: ${result.model_name}`, 14, 28);
      doc.text(`Date: ${result.metadata?.date || result.metadata?.start || ""}`, 14, 34);
      doc.text(`Generated: ${new Date().toLocaleString()}`, 14, 40);

      const rows = result.timestamps.map((t: string, i: number) => [
        new Date(t).toLocaleString("en-IN"),
        result.predicted_mw[i].toFixed(1),
        result.lower_bound_mw[i].toFixed(1),
        result.upper_bound_mw[i].toFixed(1),
      ]);

      (autoTable as any).default(doc, {
        startY: 48,
        head: [["Timestamp", "Predicted (MW)", "Lower Bound", "Upper Bound"]],
        body: rows,
        styles: { fontSize: 8 },
        headStyles: { fillColor: [59, 130, 246] },
      });

      doc.save(`gridalytics_forecast_${result.resolution}_${result.metadata?.date || "range"}.pdf`);
    });
  });
}

export default function ForecastPage() {
  const [mode, setMode] = useState<Mode>("single");
  const [resolution, setResolution] = useState<Resolution>("hourly");
  const [date, setDate] = useState(new Date().toISOString().split("T")[0]);
  const [rangePreset, setRangePreset] = useState<RangePreset>("7d");
  const [startDate, setStartDate] = useState(new Date().toISOString().split("T")[0]);
  const [endDate, setEndDate] = useState(addDays(new Date().toISOString().split("T")[0], 7));
  const [selectedModel, setSelectedModel] = useState<string>("auto");
  const [loading, setLoading] = useState(false);
  const [result, setResult] = useState<any>(null);
  const [actualData, setActualData] = useState<any>(null);
  const [peakData, setPeakData] = useState<any>(null);
  const [error, setError] = useState<string | null>(null);

  const { data: availableModels } = useFetch(getAvailableModels);

  const handlePredict = async () => {
    // Input validation
    const { toast } = await import("sonner");
    if (mode === "single" && !date) { toast.error("Please select a date"); return; }
    if (mode === "range") {
      if (!startDate || !endDate) { toast.error("Please select both start and end dates"); return; }
      const s = new Date(startDate), e = new Date(endDate);
      if (e <= s) { toast.error("End date must be after start date"); return; }
      if ((e.getTime() - s.getTime()) / 86400000 > 90) { toast.error("Date range cannot exceed 90 days"); return; }
    }

    setLoading(true);
    setError(null);
    setResult(null);
    setActualData(null);
    setPeakData(null);

    try {
      if (mode === "single") {
        const fetchFn = selectedModel === "auto"
          ? getForecast(resolution, date)
          : getForecastWithModel(resolution, date, selectedModel);
        const [forecast, peak] = await Promise.all([
          fetchFn,
          getForecastPeak(resolution, date).catch(() => null),
        ]);
        setResult(forecast);
        setPeakData(peak);
      } else {
        const start = startDate;
        const end = rangePreset === "custom" ? endDate : addDays(startDate, RANGE_PRESETS.find((p) => p.value === rangePreset)!.days);
        const forecast = await getForecastRange(resolution, start, end, selectedModel === "auto" ? undefined : selectedModel);
        setResult(forecast);

        // Get peak for first day
        const peak = await getForecastPeak(resolution, start).catch(() => null);
        setPeakData(peak);
      }
      // For past dates, fetch actual data for overlay
      const targetDate = mode === "single" ? date : startDate;
      if (new Date(targetDate) < new Date()) {
        try {
          const days = mode === "single" ? 1 : Math.min((new Date(endDate).getTime() - new Date(startDate).getTime()) / 86400000, 30);
          const actual = await getHistorical(Math.max(1, Math.ceil(days)), resolution);
          setActualData(actual);
        } catch { /* no actual data available */ }
      }
    } catch (e: any) {
      setError(e.message);
    } finally {
      setLoading(false);
    }
  };

  const chartData = result
    ? result.timestamps.map((t: string, i: number) => ({
        time:
          resolution === "daily"
            ? new Date(t).toLocaleDateString("en-IN", { month: "short", day: "numeric" })
            : result.timestamps.length > 48
              ? new Date(t).toLocaleDateString("en-IN", { month: "short", day: "numeric", hour: "2-digit" })
              : new Date(t).toLocaleTimeString("en-IN", { hour: "2-digit", minute: "2-digit" }),
        demand: (() => {
          // Try to match actual data by timestamp for past date overlay
          if (!actualData?.timestamps) return null;
          const matchIdx = actualData.timestamps.findIndex((at: string) => {
            const aDate = new Date(at);
            const fDate = new Date(t);
            return Math.abs(aDate.getTime() - fDate.getTime()) < 3600000; // within 1 hour
          });
          return matchIdx >= 0 ? actualData.demand_mw[matchIdx] : null;
        })(),
      }))
    : [];

  const forecastData = result
    ? result.timestamps.map((t: string, i: number) => ({
        time: chartData[i]?.time,
        predicted: result.predicted_mw[i],
        lower: result.lower_bound_mw[i],
        upper: result.upper_bound_mw[i],
      }))
    : [];

  const peak = result ? Math.max(...result.predicted_mw) : null;
  const trough = result ? Math.min(...result.predicted_mw) : null;
  const avg = result ? result.predicted_mw.reduce((a: number, b: number) => a + b, 0) / result.predicted_mw.length : null;
  // Energy calculation: MW * hours per interval
  // Hourly: each point = 1 hour, so sum of MW = MWh. 5min: each point = 5/60 hours.
  // Daily points are peaks, which say nothing about energy.
  const hoursPerPoint = result?.resolution === "5min" ? 5 / 60 : 1;
  const totalMWh = result && result.resolution !== "daily" ? result.predicted_mw.reduce((a: number, b: number) => a + b, 0) * hoursPerPoint : null;
  const totalMU = totalMWh ? totalMWh / 1000 : null;
  const peakIdx = result ? result.predicted_mw.indexOf(Math.max(...result.predicted_mw)) : -1;
  const peakTime = result && peakIdx >= 0 ? result.timestamps[peakIdx] : null;

  return (
    <div className="space-y-6">
      <PageHeader
        eyebrow="Prediction"
        title="Forecast"
        icon={TrendingUp}
        subtitle="Predict electricity demand for any date — backtest a past day or look up to 90 days ahead, at 5-minute, hourly or daily resolution."
      />

      {/* Controls */}
      <motion.div
        initial={{ opacity: 0, y: 10 }}
        animate={{ opacity: 1, y: 0 }}
        transition={{ delay: 0.1 }}
        className="rounded-xl border border-border bg-card p-5 space-y-4"
      >
        {/* Top Row: Mode + Resolution */}
        <div className="flex flex-wrap items-end gap-4">
          {/* Mode Toggle */}
          <div className="space-y-1.5">
            <label className="text-xs font-medium text-muted-foreground">Mode</label>
            <div className="flex rounded-lg border border-border overflow-hidden">
              {(["single", "range"] as const).map((m) => (
                <button
                  key={m}
                  onClick={() => setMode(m)}
                  className={`px-4 py-2 text-sm font-medium transition-colors ${
                    mode === m ? "bg-brand text-brand-foreground" : "bg-card text-muted-foreground hover:text-foreground"
                  }`}
                >
                  {m === "single" ? "Single Day" : "Date Range"}
                </button>
              ))}
            </div>
          </div>

          {/* Resolution */}
          <div className="space-y-1.5">
            <label className="text-xs font-medium text-muted-foreground">Resolution</label>
            <div className="flex rounded-lg border border-border overflow-hidden">
              {(["5min", "hourly", "daily"] as const).map((r) => (
                <button
                  key={r}
                  onClick={() => { setResolution(r); setSelectedModel("auto"); }}
                  className={`px-4 py-2 text-sm font-medium transition-colors ${
                    resolution === r ? "bg-brand text-brand-foreground" : "bg-card text-muted-foreground hover:text-foreground"
                  }`}
                >
                  {r === "5min" ? "5-Minute" : r.charAt(0).toUpperCase() + r.slice(1)}
                </button>
              ))}
            </div>
          </div>

          {/* Model Selector */}
          <div className="space-y-1.5">
            <label className="text-xs font-medium text-muted-foreground">Model</label>
            <select
              value={selectedModel}
              onChange={(e) => setSelectedModel(e.target.value)}
              className="h-10 px-3 rounded-lg border border-border bg-background text-sm text-foreground"
            >
              <option value="auto">Day-ahead (best)</option>
              {/* keys are "<resolution>_<model>", and the model's name may contain "_" */}
              {availableModels && Object.keys(availableModels)
                .filter((key) => key.startsWith(`${resolution}_`) && !key.endsWith("_day_ahead"))
                .map((key) => (
                  <option key={key} value={key.slice(resolution.length + 1)}>
                    {key.slice(resolution.length + 1)}
                  </option>
                ))}
            </select>
          </div>

          {/* Date Controls */}
          {mode === "single" ? (
            <div className="space-y-1.5">
              <label className="text-xs font-medium text-muted-foreground">Date</label>
              <div className="relative">
                <Calendar className="absolute left-3 top-1/2 -translate-y-1/2 w-4 h-4 text-muted-foreground" />
                <Input type="date" value={date} onChange={(e) => setDate(e.target.value)} className="pl-10 w-48 bg-background" />
              </div>
            </div>
          ) : (
            <>
              <div className="space-y-1.5">
                <label className="text-xs font-medium text-muted-foreground">Range</label>
                <div className="flex rounded-lg border border-border overflow-hidden">
                  {RANGE_PRESETS.map((p) => (
                    <button
                      key={p.value}
                      onClick={() => {
                        setRangePreset(p.value);
                        if (p.days > 0) setEndDate(addDays(startDate, p.days));
                      }}
                      className={`px-3 py-2 text-xs font-medium transition-colors ${
                        rangePreset === p.value ? "bg-brand text-brand-foreground" : "bg-card text-muted-foreground hover:text-foreground"
                      }`}
                    >
                      {p.label}
                    </button>
                  ))}
                </div>
              </div>

              <div className="space-y-1.5">
                <label className="text-xs font-medium text-muted-foreground">Start</label>
                <Input
                  type="date"
                  value={startDate}
                  onChange={(e) => {
                    setStartDate(e.target.value);
                    const preset = RANGE_PRESETS.find((p) => p.value === rangePreset);
                    if (preset && preset.days > 0) setEndDate(addDays(e.target.value, preset.days));
                  }}
                  className="w-44 bg-background"
                />
              </div>

              {rangePreset === "custom" && (
                <div className="space-y-1.5">
                  <label className="text-xs font-medium text-muted-foreground">End</label>
                  <Input type="date" value={endDate} onChange={(e) => setEndDate(e.target.value)} className="w-44 bg-background" />
                </div>
              )}
            </>
          )}

          {/* Predict */}
          <motion.button
            whileHover={{ scale: 1.02 }}
            whileTap={{ scale: 0.98 }}
            onClick={handlePredict}
            disabled={loading}
            className="flex items-center gap-2 px-6 py-2 rounded-lg bg-brand text-brand-foreground font-medium text-sm hover:bg-brand/90 disabled:opacity-50 transition-colors h-10"
          >
            {loading ? <Loader2 className="w-4 h-4 animate-spin" /> : <TrendingUp className="w-4 h-4" />}
            {loading ? "Predicting..." : "Predict"}
          </motion.button>
        </div>
      </motion.div>

      {/* Error */}
      <AnimatePresence>
        {error && (
          <motion.div
            initial={{ opacity: 0, height: 0 }}
            animate={{ opacity: 1, height: "auto" }}
            exit={{ opacity: 0, height: 0 }}
            className="rounded-lg border border-rose-500/30 bg-rose-500/10 p-4 text-sm text-rose-400"
          >
            {error}
          </motion.div>
        )}
      </AnimatePresence>

      {/* Results */}
      <AnimatePresence>
        {result && (
          <motion.div initial={{ opacity: 0, y: 20 }} animate={{ opacity: 1, y: 0 }} className="space-y-6">
            {/* Summary Cards */}
            <div className="grid grid-cols-2 md:grid-cols-5 gap-4">
              <motion.div initial={{ opacity: 0, y: 10 }} animate={{ opacity: 1, y: 0 }} transition={{ delay: 0 }}
                className="rounded-xl border border-amber-500/20 bg-amber-500/5 p-4">
                <p className="text-[10px] text-muted-foreground uppercase tracking-wider">Peak Demand</p>
                <div className="flex items-center gap-1.5 mt-1">
                  <ArrowUpRight className="w-4 h-4 text-amber-400" />
                  <span className="text-2xl font-bold font-mono text-amber-400">{peak?.toFixed(0)}</span>
                  <span className="text-xs text-muted-foreground">MW</span>
                </div>
                {peakTime && (
                  <p className="text-[10px] text-muted-foreground mt-1 flex items-center gap-1">
                    <Clock className="w-3 h-3" />
                    {new Date(peakTime).toLocaleTimeString("en-IN", { hour: "2-digit", minute: "2-digit" })}
                  </p>
                )}
              </motion.div>

              <motion.div initial={{ opacity: 0, y: 10 }} animate={{ opacity: 1, y: 0 }} transition={{ delay: 0.05 }}
                className="rounded-xl border border-blue-500/20 bg-blue-500/5 p-4">
                <p className="text-[10px] text-muted-foreground uppercase tracking-wider">Minimum</p>
                <div className="flex items-center gap-1.5 mt-1">
                  <ArrowDownRight className="w-4 h-4 text-blue-400" />
                  <span className="text-2xl font-bold font-mono text-blue-400">{trough?.toFixed(0)}</span>
                  <span className="text-xs text-muted-foreground">MW</span>
                </div>
              </motion.div>

              <motion.div initial={{ opacity: 0, y: 10 }} animate={{ opacity: 1, y: 0 }} transition={{ delay: 0.1 }}
                className="rounded-xl border border-border bg-card p-4">
                <p className="text-[10px] text-muted-foreground uppercase tracking-wider">Average</p>
                <span className="text-2xl font-bold font-mono mt-1 block">{avg?.toFixed(0)}</span>
                <span className="text-xs text-muted-foreground">MW</span>
              </motion.div>

              <motion.div initial={{ opacity: 0, y: 10 }} animate={{ opacity: 1, y: 0 }} transition={{ delay: 0.15 }}
                className="rounded-xl border border-border bg-card p-4">
                <p className="text-[10px] text-muted-foreground uppercase tracking-wider">Total Energy</p>
                <span className="text-2xl font-bold font-mono mt-1 block">
                  {totalMU ? totalMU.toFixed(1) : totalMWh ? (totalMWh / 1000).toFixed(2) : "---"}
                </span>
                <span className="text-xs text-muted-foreground">
                  {totalMU && totalMU >= 1 ? "MU" : "GWh"} ({totalMWh ? totalMWh.toFixed(0) : "---"} MWh)
                </span>
              </motion.div>

              <motion.div initial={{ opacity: 0, y: 10 }} animate={{ opacity: 1, y: 0 }} transition={{ delay: 0.2 }}
                className="rounded-xl border border-border bg-card p-4">
                <p className="text-[10px] text-muted-foreground uppercase tracking-wider">Model</p>
                <div className="flex items-center gap-2 mt-2">
                  <Badge variant="outline" className="text-xs bg-brand/10 text-brand border-brand/20">
                    {result.model_name}
                  </Badge>
                </div>
                <p className="text-[10px] text-muted-foreground mt-1">
                  {result.predicted_mw.length} data points
                  {result.metadata?.mode && ` | ${result.metadata.mode}`}
                </p>
              </motion.div>
            </div>

            {/* Chart */}
            <DemandChart
              data={chartData}
              forecast={forecastData}
              title={
                mode === "single"
                  ? `${resolution === "5min" ? "5-Minute" : resolution === "hourly" ? "Hourly" : "Daily"} Forecast - ${date}`
                  : `${resolution === "5min" ? "5-Minute" : resolution === "hourly" ? "Hourly" : "Daily"} Forecast - ${result.metadata?.start || startDate} to ${result.metadata?.end || endDate}`
              }
              height={420}
            />

            {/* Data Table with Export */}
            <div className="rounded-xl border border-border bg-card overflow-hidden">
              <div className="flex items-center justify-between p-4 border-b border-border">
                <h3 className="text-sm font-semibold">Prediction Data ({result.predicted_mw.length} points)</h3>
                <div className="flex gap-2">
                  <motion.button
                    whileHover={{ scale: 1.05 }}
                    whileTap={{ scale: 0.95 }}
                    onClick={() => exportCSV(result)}
                    className="flex items-center gap-1.5 px-3 py-1.5 text-xs font-medium rounded-lg border border-border text-muted-foreground hover:text-foreground hover:bg-accent transition-colors"
                  >
                    <Download className="w-3.5 h-3.5" />
                    CSV
                  </motion.button>
                  <motion.button
                    whileHover={{ scale: 1.05 }}
                    whileTap={{ scale: 0.95 }}
                    onClick={() => exportPDF(result)}
                    className="flex items-center gap-1.5 px-3 py-1.5 text-xs font-medium rounded-lg border border-border text-muted-foreground hover:text-foreground hover:bg-accent transition-colors"
                  >
                    <Download className="w-3.5 h-3.5" />
                    PDF
                  </motion.button>
                </div>
              </div>
              <div className="max-h-96 overflow-y-auto">
                <table className="w-full text-sm">
                  <thead className="sticky top-0 bg-card border-b border-border">
                    <tr className="text-xs text-muted-foreground">
                      <th className="text-left p-3 font-medium">Timestamp</th>
                      <th className="text-right p-3 font-medium">Predicted (MW)</th>
                      <th className="text-right p-3 font-medium">Lower Bound</th>
                      <th className="text-right p-3 font-medium">Upper Bound</th>
                      <th className="text-right p-3 font-medium">Spread</th>
                    </tr>
                  </thead>
                  <tbody>
                    {result.timestamps.map((t: string, i: number) => {
                      const isPeak = result.predicted_mw[i] === peak;
                      const isTrough = result.predicted_mw[i] === trough;
                      return (
                        <tr
                          key={i}
                          className={`border-b border-border/50 transition-colors ${
                            isPeak ? "bg-amber-500/5" : isTrough ? "bg-blue-500/5" : "hover:bg-accent/30"
                          }`}
                        >
                          <td className="p-3 font-mono text-xs">
                            {new Date(t).toLocaleString("en-IN")}
                            {isPeak && <Badge className="ml-2 text-[9px] bg-amber-500/20 text-amber-400 border-0">PEAK</Badge>}
                            {isTrough && <Badge className="ml-2 text-[9px] bg-blue-500/20 text-blue-400 border-0">MIN</Badge>}
                          </td>
                          <td className={`p-3 text-right font-mono font-medium ${isPeak ? "text-amber-400" : isTrough ? "text-blue-400" : ""}`}>
                            {result.predicted_mw[i].toFixed(1)}
                          </td>
                          <td className="p-3 text-right font-mono text-muted-foreground">{result.lower_bound_mw[i].toFixed(1)}</td>
                          <td className="p-3 text-right font-mono text-muted-foreground">{result.upper_bound_mw[i].toFixed(1)}</td>
                          <td className="p-3 text-right font-mono text-xs text-muted-foreground">
                            {(result.upper_bound_mw[i] - result.lower_bound_mw[i]).toFixed(0)}
                          </td>
                        </tr>
                      );
                    })}
                  </tbody>
                </table>
              </div>
            </div>
          </motion.div>
        )}
      </AnimatePresence>

      {/* Empty State */}
      {!result && !loading && !error && (
        <motion.div
          initial={{ opacity: 0 }}
          animate={{ opacity: 1 }}
          className="flex items-center justify-center h-[300px] rounded-xl border border-dashed border-border"
        >
          <div className="text-center space-y-3">
            <Zap className="w-12 h-12 text-muted-foreground/20 mx-auto" />
            <div>
              <p className="text-sm text-muted-foreground">Select a date and resolution to generate a forecast</p>
              <p className="text-xs text-muted-foreground/60 mt-1">
                Supports past dates (backtesting) and up to 90 days into the future
              </p>
            </div>
          </div>
        </motion.div>
      )}
    </div>
  );
}
