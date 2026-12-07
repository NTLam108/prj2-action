"""
Tổng hợp theo ngày + tìm QUY LUẬT / CHU KỲ ô nhiễm trong ngày cho từng khu vực (tỉnh, miền, toàn mạng).

Chỉ phân tích khi có ≥ MIN_DAYS ngày đủ dữ liệu (≥ MIN_HOURS_PER_DAY giờ/ngày). Đầu ra:
  data/patterns/daily_summary.csv   — bảng tổng hợp theo ngày × trạm/khu vực
  data/patterns/patterns.json       — chỉ số chu kỳ từng khu vực (+ nhận định LLM nếu chạy --llm)

Chỉ số cho mỗi khu vực:
  profile (TB/trung vị/P90 theo giờ 0-23h), các đỉnh trong ngày (cực đại cục bộ có ý nghĩa),
  giờ sạch nhất, biên độ ngày, TB theo khung giờ (rạng sáng/sáng/trưa/chiều tối/đêm),
  độ ổn định giờ đỉnh (% ngày có đỉnh trong ±2h quanh giờ đỉnh điển hình),
  độ mạnh chu kỳ 24h (tự tương quan trễ 24h), chu kỳ trội (phổ tần số), hiệu ứng cuối tuần,
  xu hướng theo ngày, xác suất vượt 100 theo giờ, phân loại kiểu chu kỳ.

Cách dùng:
  python aqi_patterns.py              # tính chỉ số
  python aqi_patterns.py --llm        # tính + nhờ Gemini diễn giải (ghi vào nhật ký LLM)
  python aqi_patterns.py --days 28    # cửa sổ phân tích (mặc định 28 ngày gần nhất)
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime

import numpy as np
import pandas as pd
from pydantic import BaseModel, Field

from aqi_core import DATA_DIR, VN_TZ, aqi_level, hourly_series, load_data, rnd

PATTERN_DIR = os.path.join(DATA_DIR, "patterns")
MIN_DAYS = 7
MIN_HOURS_PER_DAY = 12
NATIONAL = "Toàn mạng lưới"
PERIODS = {"Rạng sáng (0–5h)": range(0, 6), "Sáng (6–10h)": range(6, 11), "Trưa (11–15h)": range(11, 16),
           "Chiều tối (16–20h)": range(16, 21), "Đêm (21–23h)": range(21, 24)}


def _peak_label(h: int) -> str:
    return ("đêm khuya/rạng sáng" if h <= 4 or h >= 23 else "sáng" if h <= 10
            else "trưa" if h <= 15 else "chiều tối" if h <= 20 else "tối muộn")


def _circ_dist(a: int, b: int) -> int:
    d = abs(a - b) % 24
    return min(d, 24 - d)


def station_hourly(df: pd.DataFrame) -> pd.DataFrame:
    """Ma trận giờ × trạm (AQI) — chuẩn hóa về mốc giờ tròn, kể cả trạm cảm biến báo phút lẻ."""
    cols = {st: hourly_series(g, "AQI") for st, g in df.groupby("Station Name") if g["AQI"].notna().sum() >= 2}
    return pd.DataFrame(cols)


def daily_summary(hourly: pd.DataFrame, area_of: dict[str, str] | None = None) -> pd.DataFrame:
    rows = []
    for name in hourly.columns:
        s = hourly[name].dropna()
        for d, g in s.groupby(s.index.date):
            rows.append({
                "date": str(d), "name": name, "area_type": (area_of or {}).get(name, "station"),
                "n_hours": int(g.size), "complete": bool(g.size >= MIN_HOURS_PER_DAY),
                "mean": rnd(g.mean()), "min": rnd(g.min()), "max": rnd(g.max()), "p90": rnd(g.quantile(0.9)),
                "peak_hour": int(g.idxmax().hour), "low_hour": int(g.idxmin().hour),
                "hours_gt_100": int((g > 100).sum()), "level_of_mean": aqi_level(g.mean()),
            })
    return pd.DataFrame(rows)


def analyze_area(s: pd.Series) -> dict:
    s = s.dropna()
    by_day = s.groupby(s.index.date)
    good_days = [d for d, g in by_day if g.size >= MIN_HOURS_PER_DAY]
    res = {"days_covered": len(good_days), "n_hours": int(s.size)}
    if len(good_days) < MIN_DAYS:
        res["status"] = "insufficient"
        return res
    s = s[np.isin(s.index.date, good_days)]
    grp = s.groupby(s.index.hour)
    mean, med, p90 = (grp.mean().reindex(range(24)), grp.median().reindex(range(24)),
                      grp.quantile(0.9).reindex(range(24)))
    prob100 = grp.apply(lambda x: (x > 100).mean()).reindex(range(24))
    m = mean.interpolate(limit_direction="both").to_numpy()
    smooth = (np.roll(m, 1) + m + np.roll(m, -1)) / 3
    amp = float(np.nanmax(m) - np.nanmin(m))

    # Đỉnh: cực đại cục bộ (vòng 24h) nổi bật ≥ max(3, 25% biên độ) so với 2 đáy kề bên
    peaks = []
    for h in range(24):
        if smooth[h] >= smooth[(h - 1) % 24] and smooth[h] > smooth[(h + 1) % 24]:
            left = min(smooth[(h - k) % 24] for k in range(1, 7))
            right = min(smooth[(h + k) % 24] for k in range(1, 7))
            prom = smooth[h] - max(left, right)
            if prom >= max(3.0, 0.25 * amp):
                peaks.append({"hour": h, "value": rnd(m[h]), "prominence": rnd(prom), "period": _peak_label(h)})
    peaks.sort(key=lambda p: -p["value"])
    main_peak = int(np.nanargmax(m))
    trough = int(np.nanargmin(m))

    # Độ ổn định giờ đỉnh
    day_peaks = [int(g.idxmax().hour) for d, g in s.groupby(s.index.date)]
    consistency = np.mean([_circ_dist(h, main_peak) <= 2 for h in day_peaks])

    # Chu kỳ: tự tương quan sau khi khử xu hướng (trừ TB trượt 24h), và phổ tần số
    full = s.resample("h").mean()
    filled = full.fillna(pd.Series(m[full.index.hour], index=full.index))
    resid = filled - filled.rolling(24, center=True, min_periods=12).mean()
    acf24 = resid.autocorr(24)
    acf12 = resid.autocorr(12)
    x = (filled - filled.mean()).to_numpy()
    spec = np.abs(np.fft.rfft(x)) ** 2
    freqs = np.fft.rfftfreq(len(x), d=1.0)
    valid = (freqs > 1 / 96) & (freqs < 1 / 4)  # chu kỳ 4h..96h
    dom_period = float(1 / freqs[valid][np.argmax(spec[valid])]) if valid.any() else None
    share24 = float(spec[valid][np.abs(1 / freqs[valid] - 24) < 1.5].sum() / spec[valid].sum()) if valid.any() else None

    daily_mean = s.groupby(s.index.date).mean()
    slope = np.polyfit(np.arange(len(daily_mean)), daily_mean.to_numpy(), 1)[0] if len(daily_mean) >= 3 else None
    dow = s.groupby(s.index.day_of_week).mean()
    weekend = dow.reindex([5, 6]).mean() - dow.reindex(range(5)).mean()

    if amp < 10:
        ctype = "Ổn định – dao động trong ngày nhỏ (< 10 AQI)"
    elif len(peaks) >= 2:
        ctype = "Hai đỉnh: " + " & ".join(sorted({p["period"] for p in peaks[:2]}))
    else:
        ctype = f"Một đỉnh vào {_peak_label(main_peak)}"
    strength = ("mạnh" if acf24 is not None and acf24 >= 0.4 else "trung bình" if acf24 is not None and acf24 >= 0.2
                else "yếu")
    res.update({
        "status": "ok",
        "mean": rnd(s.mean()), "level_of_mean": aqi_level(s.mean()),
        "profile_mean": [rnd(v) for v in mean], "profile_median": [rnd(v) for v in med],
        "profile_p90": [rnd(v) for v in p90], "prob_gt_100_by_hour_pct": [rnd(v * 100) for v in prob100],
        "peak_hour": main_peak, "peak_value": rnd(m[main_peak]), "peaks": peaks,
        "cleanest_hour": trough, "cleanest_value": rnd(m[trough]),
        "daily_amplitude": rnd(amp), "relative_amplitude_pct": rnd(amp / max(s.mean(), 1) * 100),
        "period_means": {k: rnd(mean.reindex(list(v)).mean()) for k, v in PERIODS.items()},
        "peak_hour_consistency_pct": rnd(consistency * 100),
        "risky_hours_p100_ge_25pct": [h for h in range(24) if (prob100.iloc[h] or 0) >= 0.25],
        "cycle_24h_autocorr": rnd(acf24, 2), "cycle_12h_autocorr": rnd(acf12, 2),
        "cycle_strength": strength, "dominant_period_hours": rnd(dom_period),
        "share_of_variance_near_24h_pct": rnd(share24 * 100 if share24 is not None else None),
        "weekend_minus_weekday": rnd(weekend), "daily_trend_aqi_per_day": rnd(slope, 2),
        "worst_day": {"date": str(daily_mean.idxmax()), "mean": rnd(daily_mean.max())},
        "best_day": {"date": str(daily_mean.idxmin()), "mean": rnd(daily_mean.min())},
        "cycle_type": ctype,
    })
    return res


def compute_patterns(days: int | None = 28) -> dict:
    df = load_data(days)
    now = datetime.now(VN_TZ).isoformat(timespec="seconds")
    if df.empty:
        return {"generated_at": now, "status": "insufficient", "days_available": 0, "days_required": MIN_DAYS,
                "areas": {}}
    hourly = station_hourly(df)
    if hourly.empty:
        return {"generated_at": now, "status": "insufficient", "days_available": 0, "days_required": MIN_DAYS,
                "data_range": [str(df["Timestamp"].min()), str(df["Timestamp"].max())], "areas": {}}
    meta = df.drop_duplicates("Station Name").set_index("Station Name")[["Province", "Region"]]
    areas: dict[str, tuple[str, pd.Series]] = {NATIONAL: ("national", hourly.mean(axis=1))}
    for col, kind in (("Region", "region"), ("Province", "province")):
        for name, sts in meta.groupby(col).groups.items():
            cols = [c for c in sts if c in hourly]
            if cols:
                areas[name] = (kind, hourly[cols].mean(axis=1))

    area_frame = pd.DataFrame({n: s for n, (_, s) in areas.items()})
    kinds = {n: k for n, (k, _) in areas.items()}
    daily = pd.concat([daily_summary(hourly), daily_summary(area_frame, kinds)], ignore_index=True)
    result = {}
    for name, (kind, s) in areas.items():
        r = analyze_area(s)
        r["type"] = kind
        r["stations"] = ([c for c in hourly.columns if meta.loc[c, "Region" if kind == "region" else "Province"] == name]
                         if kind != "national" else list(hourly.columns))
        # Ma trận ngày × giờ 14 ngày gần nhất cho dashboard
        tail = s.dropna()
        tail = tail[tail.index >= tail.index.max() - pd.Timedelta(days=14)] if len(tail) else tail
        pv = tail.groupby([tail.index.date, tail.index.hour]).mean().unstack().reindex(columns=range(24))
        r["heatmap"] = {"dates": [str(d) for d in pv.index], "values": [[rnd(v) for v in row] for row in pv.to_numpy()]}
        result[name] = r

    days_avail = max((r.get("days_covered", 0) for r in result.values()), default=0)
    return {
        "generated_at": now,
        "window_days": days,
        "data_range": [str(df["Timestamp"].min()), str(df["Timestamp"].max())],
        "status": "ok" if days_avail >= MIN_DAYS else "insufficient",
        "days_available": days_avail, "days_required": MIN_DAYS,
        "areas": result,
        "_daily": daily,
    }


# ----------------------------------------------------------------------------- LLM diễn giải hằng tuần
class AreaInsight(BaseModel):
    area: str
    cycle_type: str = Field(description="Kiểu chu kỳ, ví dụ 'Hai đỉnh sáng & tối'")
    peak_hours: str = Field(description="Khung giờ ô nhiễm cao điển hình")
    safest_hours: str = Field(description="Khung giờ sạch nhất")
    insight: str = Field(description="2-3 câu diễn giải quy luật kèm số liệu và giả thuyết nguyên nhân")
    recommendation: str = Field(description="Khuyến nghị gắn với chu kỳ của khu vực")


class WeeklyRec(BaseModel):
    audience: str
    priority: str
    action: str
    when: str
    reason: str


class WeeklyPatterns(BaseModel):
    headline: str
    overview: str = Field(description="Tóm tắt 3-5 câu về quy luật chung")
    area_insights: list[AreaInsight]
    cross_region_comparison: str
    recommendations: list[WeeklyRec]
    data_quality_notes: list[str]
    report_markdown: str = Field(description="Báo cáo Markdown đầy đủ")


WEEKLY_PROMPT = """Bạn là chuyên gia chất lượng không khí. Dựa trên chỉ số chu kỳ đã tính sẵn (JSON) cho từng khu vực
ở Việt Nam, hãy diễn giải QUY LUẬT và CHU KỲ ô nhiễm trong ngày: khu vực nào có đỉnh giờ nào, ổn định đến đâu
(peak_hour_consistency_pct), chu kỳ 24h mạnh hay yếu (cycle_24h_autocorr, share_of_variance_near_24h_pct),
khung giờ rủi ro (prob_gt_100_by_hour_pct), khác biệt cuối tuần, xu hướng theo ngày; so sánh Bắc – Trung – Nam.
Phân biệt dữ liệu và giả thuyết (giờ cao điểm giao thông, nghịch nhiệt đêm, đốt sinh khối, công nghiệp...).
Giá trị là AQI (thang US-EPA), giờ Việt Nam. Khu vực có ít trạm thì nói rõ độ đại diện hạn chế.
report_markdown gồm: "## 1. Tóm tắt", "## 2. Quy luật theo khu vực" (bảng: khu vực | kiểu chu kỳ | giờ đỉnh |
giờ sạch | độ ổn định | độ mạnh chu kỳ), "## 3. So sánh vùng miền", "## 4. Khung giờ khuyến nghị cho người dân",
"## 5. Khuyến nghị quản lý", "## 6. Hạn chế"."""


def run_llm(patterns: dict) -> dict | None:
    import llm_client

    payload = {k: v for k, v in patterns.items() if not k.startswith("_")}
    payload["areas"] = {n: {k: v for k, v in r.items() if k != "heatmap"} for n, r in payload["areas"].items()}
    parts = [("text", f"<patterns>\n{json.dumps(payload, ensure_ascii=False, separators=(',', ':'))}\n</patterns>")]
    run_id = llm_client.new_run_id("weekly")
    entry = {"id": run_id, "kind": "weekly_patterns", "created_at": datetime.now(VN_TZ).isoformat(timespec="seconds"),
             "data_range": patterns.get("data_range"), "model": llm_client.DEFAULT_MODEL}
    try:
        result, meta = llm_client.generate_structured(WEEKLY_PROMPT, parts, WeeklyPatterns)
    except llm_client.LLMError as e:
        entry.update(status="error", error=str(e)[:500])
        llm_client.write_log(entry)
        print(f"[LLM] Lỗi: {e}", file=sys.stderr)
        return None
    rep = result.model_dump()
    entry.update(status="ok", **meta, headline=rep["headline"], n_areas=len(rep["area_insights"]))
    llm_client.write_log(entry, {"meta": entry, **rep})
    print(f"[LLM] {run_id}: {rep['headline']}")
    return {"run_id": run_id, **rep}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Quy luật & chu kỳ ô nhiễm trong ngày theo khu vực")
    ap.add_argument("--days", type=int, default=28, help="cửa sổ phân tích (0 = toàn bộ)")
    ap.add_argument("--llm", action="store_true", help="nhờ Gemini diễn giải (khi đủ dữ liệu)")
    a = ap.parse_args(argv)
    pat = compute_patterns(a.days or None)
    os.makedirs(PATTERN_DIR, exist_ok=True)
    daily = pat.pop("_daily", None)
    if daily is not None:
        daily.to_csv(os.path.join(PATTERN_DIR, "daily_summary.csv"), index=False, encoding="utf-8")
    if pat["status"] != "ok":
        print(f"Chưa đủ dữ liệu: {pat['days_available']}/{MIN_DAYS} ngày đầy đủ — chưa tìm quy luật.")
    elif a.llm:
        llm = run_llm(pat)
        if llm:
            pat["llm"] = llm
    path = os.path.join(PATTERN_DIR, "patterns.json")
    old = json.load(open(path, encoding="utf-8")) if os.path.exists(path) else {}
    if "llm" not in pat and old.get("llm"):
        pat["llm"] = old["llm"]  # giữ diễn giải LLM gần nhất giữa các lần tính lại
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(pat, fh, ensure_ascii=False, indent=1)
    ok = [n for n, r in pat["areas"].items() if r.get("status") == "ok"]
    print(f"Đã phân tích {len(ok)}/{len(pat['areas'])} khu vực ({pat['days_available']} ngày) -> {path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
