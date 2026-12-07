"""
Sinh dữ liệu JSON cho dashboard (docs/data/) từ data/ — chạy sau mỗi lần crawl.

  docs/data/dashboard.json   hiện trạng, chuỗi 7 ngày, dự báo 24h, hồ sơ theo giờ, chất lượng thu thập
  docs/data/llm_log.json     nhật ký các lần gọi LLM (mới nhất trước)
  docs/data/llm/<id>.json    nội dung từng bản phân tích LLM
  docs/data/patterns.json    quy luật & chu kỳ theo khu vực

Xem cục bộ:  python build_dashboard.py && python -m http.server 8000 -d docs  ->  http://localhost:8000
"""
from __future__ import annotations

import glob
import json
import os
import shutil
from datetime import datetime

import numpy as np
import pandas as pd

import llm_client
from aqi_core import (
    DATA_DIR, LOG_DIR, ROOT, STATUS_FILE, VN_TZ, aqi_level, hourly_series, load_data, load_stations, rnd,
)
from aqi_forecast import forecast_station

SITE_DATA = os.environ.get("DASHBOARD_DATA_DIR") or os.path.join(ROOT, "docs", "data")
SERIES_DAYS = 7
MAX_LLM_REPORTS = 90


def _now_vn() -> pd.Timestamp:
    return pd.Timestamp(datetime.now(VN_TZ).replace(tzinfo=None))


def _vals(s: pd.Series) -> list:
    return [rnd(v) for v in s.to_numpy()]


def build_main() -> dict:
    now = _now_vn()
    stations = load_stations()
    status = json.load(open(STATUS_FILE, encoding="utf-8")) if os.path.exists(STATUS_FILE) else {}
    df = load_data(days=SERIES_DAYS + 1)
    end = now.floor("h")
    start = end - pd.Timedelta(days=SERIES_DAYS) + pd.Timedelta(hours=1)
    idx = pd.date_range(start, end, freq="h")

    st_rows, series, fc_out = [], {}, {}
    by_name = {n: g for n, g in df.groupby("Station Name")} if not df.empty else {}
    for st in stations:
        g = by_name.get(st["name"])
        info = status.get(str(st["uid"]), {})
        row = {"uid": st["uid"], "name": st["name"], "province": st["province"], "region": st["region"],
               "state": info.get("state", "offline"), "lag_hours": info.get("lag_hours"),
               "last_error": info.get("last_error") if info.get("consecutive_failures") else None}
        if g is None or g.empty:
            st_rows.append(row)
            continue
        last = g.iloc[-1]
        h = hourly_series(g, "AQI")
        series[str(st["uid"])] = _vals(h.reindex(idx))
        prev = h[h.index <= h.dropna().index[-1] - pd.Timedelta(hours=24)].dropna() if h.notna().any() else h
        aqi_now = last["AQI"] if pd.notna(last["AQI"]) else (h.dropna().iloc[-1] if h.notna().any() else None)
        row.update({
            "lat": rnd(last["Latitude"], 5), "lon": rnd(last["Longitude"], 5),
            "last_measured": last["Timestamp"].isoformat(), "aqi": rnd(aqi_now, 0), "level": aqi_level(aqi_now),
            "dominant": last.get("Dominant") if isinstance(last.get("Dominant"), str) else None,
            "pollutants": {p: rnd(last[p]) for p in ("PM2.5", "PM10", "O3", "NO2", "CO", "SO2")},
            "weather": {"temperature": rnd(last["Temperature"]), "humidity": rnd(last["Humidity"]),
                        "wind": rnd(last["Wind Speed"])},
            "change_24h": rnd(aqi_now - prev.iloc[-1]) if aqi_now is not None and len(prev) else None,
            "mean_24h": rnd(h[h.index > end - pd.Timedelta(hours=24)].mean()),
            "max_24h": rnd(h[h.index > end - pd.Timedelta(hours=24)].max()),
        })
        st_rows.append(row)
        fc = forecast_station(g, dataset_end=now) if g["AQI"].notna().sum() >= 72 else None
        if fc and not fc["is_stale"]:
            fc_out[str(st["uid"])] = {
                "t0": fc["_pred"].index[0].isoformat(), "values": _vals(fc["_pred"]),
                "lower": _vals(fc["_lower"]), "upper": _vals(fc["_upper"]),
                "mae_model": fc["backtest_mae_model"], "mae_naive": fc["backtest_mae_persistence"],
                "peak": fc["forecast_max"], "peak_time": fc["forecast_peak_time"],
            }

    # Chuỗi & hồ sơ giờ theo miền (TB các trạm)
    mat = pd.DataFrame({uid: v for uid, v in series.items()}, index=idx)
    region_of = {str(s["uid"]): s["region"] for s in stations}
    region_series, region_profile = {}, {}
    for region in json.load(open(os.path.join(ROOT, "stations.json"), encoding="utf-8"))["regions"]:
        cols = [c for c in mat.columns if region_of.get(c) == region]
        if not cols:
            continue
        m = mat[cols].astype(float).mean(axis=1)
        region_series[region] = _vals(m)
        region_profile[region] = _vals(m.groupby(m.index.hour).mean().reindex(range(24)))

    live = [r for r in st_rows if r["state"] == "live" and r.get("aqi") is not None]
    current = [r for r in st_rows if r.get("aqi") is not None and r["state"] != "offline"]
    worst = max(current, key=lambda r: r["aqi"], default=None)
    best = min(current, key=lambda r: r["aqi"], default=None)
    net = float(np.mean([r["aqi"] for r in current])) if current else None
    return {
        "generated_at": now.isoformat() + "+07:00",
        "data_last_measured": df["Timestamp"].max().isoformat() if not df.empty else None,
        "regions": list(region_series),
        "kpis": {
            "network_mean": rnd(net, 0), "network_level": aqi_level(net),
            "n_total": len(stations), "n_live": len(live),
            "n_delayed": sum(r["state"] == "delayed" for r in st_rows),
            "n_offline": sum(r["state"] == "offline" for r in st_rows),
            "n_gt100": sum(1 for r in current if r["aqi"] > 100),
            "worst": {"name": worst["name"], "aqi": worst["aqi"], "level": worst["level"]} if worst else None,
            "best": {"name": best["name"], "aqi": best["aqi"], "level": best["level"]} if best else None,
        },
        "stations": st_rows,
        "series": {"t0": idx[0].isoformat(), "hours": len(idx), "stations": series, "regions": region_series},
        "profiles": region_profile,
        "forecast": fc_out,
        "quality": build_quality(now, df),
    }


def build_quality(now: pd.Timestamp, df: pd.DataFrame) -> dict:
    files = sorted(glob.glob(os.path.join(LOG_DIR, "crawl_*.csv")))[-2:]
    if not files:
        return {}
    log = pd.concat([pd.read_csv(f) for f in files], ignore_index=True)
    log["t"] = pd.to_datetime(log["fetched_at_utc"], utc=True).dt.tz_convert(VN_TZ).dt.tz_localize(None)
    last24 = log[log["t"] > now - pd.Timedelta(hours=24)]
    counts = last24["status"].value_counts().to_dict()
    runs = last24.groupby("run_id").agg(t=("t", "min"), new=("status", lambda s: (s == "new").sum()),
                                        ok=("status", lambda s: s.isin(["new", "duplicate"]).sum()),
                                        n=("status", "size")).reset_index().sort_values("t")
    errs = last24[~last24["status"].isin(["new", "duplicate"])]
    return {
        "window_hours": 24,
        "n_runs": int(runs.shape[0]),
        "attempts": int(len(last24)),
        "status_counts": {k: int(v) for k, v in counts.items()},
        "success_rate_pct": rnd(last24["status"].isin(["new", "duplicate"]).mean() * 100) if len(last24) else None,
        "runs": [{"t": r.t.isoformat(), "new": int(r.new), "ok": int(r.ok), "n": int(r.n)} for r in runs.itertuples()],
        "issues": (errs.groupby("station_name")["status"].agg(lambda s: s.value_counts().to_dict())
                   .reset_index().rename(columns={"station_name": "station", "status": "counts"})
                   .to_dict("records")),
        "flagged_records_24h": int(df[df["Timestamp"] > now - pd.Timedelta(hours=24)]["qc_flags"].astype(bool).sum())
        if not df.empty else 0,
        "excluded_series": df.attrs.get("excluded_series", []),
    }


def build_llm() -> list[dict]:
    entries = sorted(llm_client.read_log(), key=lambda e: e.get("created_at", ""), reverse=True)
    out_dir = os.path.join(SITE_DATA, "llm")
    os.makedirs(out_dir, exist_ok=True)
    for e in entries[:MAX_LLM_REPORTS]:
        src = os.path.join(DATA_DIR, e["report_file"]) if e.get("report_file") else None
        if src and os.path.exists(src):
            shutil.copyfile(src, os.path.join(out_dir, os.path.basename(src)))
            e["report_url"] = f"data/llm/{os.path.basename(src)}"
    return entries


def main():
    os.makedirs(SITE_DATA, exist_ok=True)
    dash = build_main()
    log = build_llm()
    dash["llm_latest"] = {k: next((e for e in log if e.get("kind") == k and e.get("status") == "ok"), None)
                          for k in ("daily", "weekly_patterns")}
    pat_src = os.path.join(DATA_DIR, "patterns", "patterns.json")
    patterns = json.load(open(pat_src, encoding="utf-8")) if os.path.exists(pat_src) else {
        "status": "insufficient", "days_available": 0, "days_required": 7, "areas": {}}
    for name, obj in (("dashboard.json", dash), ("llm_log.json", log), ("patterns.json", patterns)):
        with open(os.path.join(SITE_DATA, name), "w", encoding="utf-8") as fh:
            json.dump(obj, fh, ensure_ascii=False, separators=(",", ":"))
    k = dash["kpis"]
    print(f"Dashboard: {len(dash['stations'])} trạm ({k['n_live']} live), {len(log)} bản ghi LLM, "
          f"quy luật: {patterns.get('status')} -> {SITE_DATA}")


if __name__ == "__main__":
    main()
