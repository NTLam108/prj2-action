"""
Vẽ TẤT CẢ biểu đồ của dự án trong một lần chạy.

Tối ưu so với các script cũ:
  * Đọc + làm sạch CSV đúng 1 lần (bỏ bản ghi trùng, ép kiểu số, '-' -> NaN).
  * Vẽ song song theo trạm (multiprocessing), backend Agg, dpi mặc định 150.
  * Mỗi biểu đồ trả về "dữ liệu của biểu đồ" (số liệu tóm tắt) -> chart_data/summary.json
    để LLM đọc và phân tích (xem aqi_llm_analyst.py).

Cách dùng:
  python aqi_charts.py                       # vẽ tất cả
  python aqi_charts.py --only aqi heatmap_pm25
  python aqi_charts.py --workers 4 --dpi 200 --days 7
  python aqi_charts.py --list                # xem danh sách loại biểu đồ
"""
from __future__ import annotations

import argparse
import json
import os
import time
from concurrent.futures import ProcessPoolExecutor
from datetime import datetime

import matplotlib

matplotlib.use("Agg")
import matplotlib.dates as mdates  # noqa: E402
import matplotlib.pyplot as plt  # noqa: E402
import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402
from matplotlib.colors import BoundaryNorm, ListedColormap  # noqa: E402

from aqi_core import (  # noqa: E402
    AQI_LEVELS, OUTPUT_DIR, POLLUTANTS, UNITS, VN_TZ, aqi_color, aqi_level, hourly_series,
    load_data, rnd, safe_name_alnum, safe_name_underscore, short_name,
)
from aqi_forecast import forecast_station  # noqa: E402

SUMMARY_DIR = os.path.join(OUTPUT_DIR, "chart_data")
DEFAULT_DPI = 150

plt.rcParams.update({
    "axes.spines.top": False,
    "axes.spines.right": False,
    "axes.grid": True,
    "grid.alpha": 0.3,
    "grid.linestyle": "--",
    "axes.titleweight": "bold",
    "figure.autolayout": False,
})

AQI_CMAP = ListedColormap([c for _, _, c in AQI_LEVELS])
AQI_NORM = BoundaryNorm([0] + [u for u, _, _ in AQI_LEVELS], AQI_CMAP.N)
AIO_INDICATORS = ["AQI", "PM2.5", "PM10", "CO", "NO2", "O3", "SO2", "Temperature", "Humidity", "Wind Speed"]


def _save(fig, path: str, dpi: int) -> str:
    path = os.path.join(OUTPUT_DIR, path)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fig.savefig(path, dpi=dpi, bbox_inches="tight")
    plt.close(fig)
    return path


def _aqi_bands(ax, ymax: float):
    lower = 0
    for upper, label, color in AQI_LEVELS:
        if lower >= ymax:
            break
        ax.axhspan(lower, min(upper, ymax), color=color, alpha=0.12, lw=0)
        lower = upper


def _level_share(values: pd.Series) -> dict:
    v = values.dropna()
    if v.empty:
        return {}
    return {k: rnd(c / len(v) * 100) for k, c in v.map(aqi_level).value_counts().items()}


# ----------------------------------------------------------------------------- #
# Biểu đồ theo từng trạm. Mỗi hàm: (sub_df, station, dpi) -> (đường_dẫn, tóm_tắt)
# ----------------------------------------------------------------------------- #
def chart_aqi(sub, station, dpi):
    """AQI theo thời gian + trung bình trượt 24h + nền màu mức AQI (thay aqi_chart.py)."""
    s = hourly_series(sub, "AQI")
    roll = s.rolling(24, min_periods=6).mean()
    ymax = max(160, np.nanmax(s.to_numpy()) * 1.1)

    fig, ax = plt.subplots(figsize=(13, 5))
    _aqi_bands(ax, ymax)
    ax.plot(s.index, s, lw=0.7, color="#555", alpha=0.6, label="AQI theo giờ")
    ax.plot(roll.index, roll, lw=2, color="#d62728", label="Trung bình trượt 24h")
    ax.set_ylim(0, ymax)
    ax.set_title(f"AQI theo thời gian — {short_name(station)}")
    ax.set_ylabel("AQI")
    ax.xaxis.set_major_formatter(mdates.DateFormatter("%d/%m"))
    ax.legend(loc="upper left")
    path = _save(fig, f"charts/aqi_{safe_name_underscore(station)}.png", dpi)

    daily = s.resample("D").mean().dropna()
    last14 = daily.tail(14)
    slope = np.polyfit(np.arange(len(last14)), last14.to_numpy(), 1)[0] if len(last14) >= 3 else None
    v = s.dropna()
    last7, prev7 = v[v.index > v.index[-1] - pd.Timedelta(days=7)], v[
        (v.index <= v.index[-1] - pd.Timedelta(days=7)) & (v.index > v.index[-1] - pd.Timedelta(days=14))]
    return path, {
        "n_hours": int(v.size),
        "mean": rnd(v.mean()), "median": rnd(v.median()), "p95": rnd(v.quantile(0.95)),
        "max": rnd(v.max()), "max_time": str(v.idxmax()), "min": rnd(v.min()),
        "last": rnd(v.iloc[-1]), "last_time": str(v.index[-1]), "last_level": aqi_level(v.iloc[-1]),
        "mean_last_7d": rnd(last7.mean()), "mean_prev_7d": rnd(prev7.mean()),
        "trend_last_14d_aqi_per_day": rnd(slope, 2),
        "pct_time_by_level": _level_share(v),
        "worst_days": {str(d.date()): rnd(x) for d, x in daily.nlargest(5).items()},
    }


def chart_aio(sub, station, dpi):
    """Tất cả chỉ số dạng small-multiples (mỗi chỉ số 1 trục riêng) — thay AIOcharts.py.
    Bản cũ vẽ 10 chỉ số khác đơn vị trên 1 trục nên các đường nhỏ bị đè bẹp."""
    cols = [c for c in AIO_INDICATORS if c in sub and sub[c].notna().sum() > 0]
    fig, axes = plt.subplots((len(cols) + 1) // 2, 2, figsize=(15, 2.3 * ((len(cols) + 1) // 2)),
                             sharex=True, squeeze=False)
    summary = {}
    for ax, col in zip(axes.flat, cols):
        s = hourly_series(sub, col)
        d = s.resample("D").mean()
        ax.plot(s.index, s, lw=0.5, color="#9e9e9e")
        ax.plot(d.index, d, lw=1.8, color="#1f77b4")
        ax.set_title(f"{col} ({UNITS.get(col, '')})", fontsize=10, loc="left")
        ax.tick_params(labelsize=8)
        v = s.dropna()
        summary[col] = {
            "mean": rnd(v.mean()), "max": rnd(v.max()), "last": rnd(v.iloc[-1]) if len(v) else None,
            "mean_last_7d": rnd(v[v.index > v.index[-1] - pd.Timedelta(days=7)].mean()) if len(v) else None,
            "coverage_pct": rnd(sub[col].notna().mean() * 100),
        }
        if v.nunique() <= 1:
            summary[col]["warning"] = "Giá trị không đổi suốt kỳ — nhiều khả năng cảm biến lỗi/giá trị mặc định"
    for ax in list(axes.flat)[len(cols):]:
        ax.set_visible(False)
    for ax in axes[-1]:
        ax.xaxis.set_major_formatter(mdates.DateFormatter("%d/%m"))
    fig.suptitle(f"Tổng hợp các chỉ số (xám: theo giờ, xanh: TB ngày)\nTrạm: {short_name(station)}",
                 fontweight="bold")
    fig.tight_layout()
    return _save(fig, f"AIOcharts/{safe_name_underscore(station)}.png", dpi), summary


def _chart_heatmap(sub, station, dpi, col, folder):
    """Ma trận ngày × giờ (thay cho ~75 đường chồng nhau ở Timecharts.py)."""
    pv = sub.pivot_table(index="date", columns="hour", values=col, aggfunc="mean").reindex(columns=range(24))
    fig, ax = plt.subplots(figsize=(12, max(5, len(pv) * 0.16)))
    im = ax.imshow(pv.to_numpy(), aspect="auto", cmap=AQI_CMAP, norm=AQI_NORM, interpolation="nearest")
    ax.set_xticks(range(24))
    step = max(1, len(pv) // 25)
    ax.set_yticks(range(0, len(pv), step))
    ax.set_yticklabels([d.strftime("%d/%m") for d in pv.index[::step]], fontsize=8)
    ax.set_xlabel("Giờ trong ngày")
    ax.set_ylabel("Ngày")
    ax.grid(False)
    ax.set_title(f"{col} theo ngày × giờ — {short_name(station)}")
    cb = fig.colorbar(im, ax=ax, pad=0.01)
    cb.set_label(f"{col} ({UNITS[col]})")
    path = _save(fig, os.path.join(folder, f"{safe_name_alnum(station)}_{col}_time_chart.png"), dpi)
    by_hour = pv.mean()
    return path, {
        "peak_hour": int(by_hour.idxmax()), "lowest_hour": int(by_hour.idxmin()),
        "days_with_any_hour_above_100": int((pv > 100).any(axis=1).sum()),
        "days_with_any_hour_above_150": int((pv > 150).any(axis=1).sum()),
        "n_days": int(len(pv)),
    }


def _chart_profile(sub, station, dpi, col, folder, fname, color):
    """Trung bình ± độ lệch chuẩn theo giờ trong ngày (thay Timecharts2/AQI_TimeCharts2)."""
    agg = sub.groupby("hour")[col].agg(["mean", "std"]).reindex(range(24))
    fig, ax = plt.subplots(figsize=(11, 5))
    _aqi_bands(ax, max(160, (agg["mean"] + agg["std"]).max() * 1.1))
    ax.plot(agg.index, agg["mean"], marker="o", color=color, label=f"{col} trung bình")
    ax.fill_between(agg.index, agg["mean"] - agg["std"], agg["mean"] + agg["std"],
                    color=color, alpha=0.2, label="± Độ lệch chuẩn")
    ax.set_xticks(range(24))
    ax.set_xlabel("Giờ trong ngày")
    ax.set_ylabel(f"{col} ({UNITS[col]})")
    ax.set_title(f"{col} trung bình theo giờ — {short_name(station)}")
    ax.legend(loc="upper left")
    path = _save(fig, os.path.join(folder, f"{safe_name_alnum(station)}_{fname}.png"), dpi)
    m = agg["mean"]
    day, night = m.loc[7:18].mean(), pd.concat([m.loc[19:23], m.loc[0:6]]).mean()
    return path, {
        "hourly_mean": [rnd(x) for x in m], "hourly_std": [rnd(x) for x in agg["std"]],
        "peak_hour": int(m.idxmax()), "peak_value": rnd(m.max()),
        "lowest_hour": int(m.idxmin()), "lowest_value": rnd(m.min()),
        "daily_amplitude": rnd(m.max() - m.min()),
        "mean_daytime_7_18h": rnd(day), "mean_night_19_6h": rnd(night),
    }


def chart_correlation(sub, station, dpi):
    """Ma trận tương quan (thay data_relationship.py — bản cũ dùng cột 'Location' không tồn tại)."""
    cols = [c for c in ["AQI", *POLLUTANTS, "Temperature", "Humidity", "Wind Speed", "Pressure"]
            if c in sub and sub[c].notna().mean() >= 0.3 and sub[c].nunique() > 1]
    corr = sub[cols].corr()
    fig, ax = plt.subplots(figsize=(1 + 0.75 * len(cols), 0.75 * len(cols)))
    im = ax.imshow(corr, cmap="coolwarm", vmin=-1, vmax=1)
    ax.set_xticks(range(len(cols)), cols, rotation=45, ha="right")
    ax.set_yticks(range(len(cols)), cols)
    ax.grid(False)
    for i in range(len(cols)):
        for j in range(len(cols)):
            ax.text(j, i, f"{corr.iat[i, j]:.2f}", ha="center", va="center", fontsize=8)
    fig.colorbar(im, ax=ax, fraction=0.046)
    ax.set_title(f"Tương quan các chỉ số — {short_name(station)}")
    path = _save(fig, f"Correlation/{safe_name_underscore(station)}.png", dpi)
    aqi_corr = corr["AQI"].drop("AQI").sort_values(key=abs, ascending=False)
    return path, {"corr_with_AQI": {k: rnd(v, 2) for k, v in aqi_corr.items()}}


def chart_forecast(sub, station, dpi):
    """Lịch sử 5 ngày + dự báo AQI 24h tới với khoảng tin cậy 80%."""
    fc = forecast_station(sub, dataset_end=sub.attrs.get("dataset_end"))
    if fc is None:
        return None, None
    hist, pred = fc["_history"], fc["_pred"]
    ymax = max(160, np.nanmax(np.r_[hist.to_numpy(), fc["_upper"].to_numpy()]) * 1.1)
    fig, ax = plt.subplots(figsize=(12, 5))
    _aqi_bands(ax, ymax)
    ax.plot(hist.index, hist, color="#333", lw=1.4, label="Quan trắc")
    ax.plot(pred.index, pred, color="#d62728", lw=2, ls="--", label="Dự báo")
    ax.fill_between(pred.index, fc["_lower"], fc["_upper"], color="#d62728", alpha=0.15, label="Khoảng tin cậy 80%")
    ax.axvline(hist.dropna().index[-1], color="#777", lw=1)
    ax.set_ylim(0, ymax)
    ax.xaxis.set_major_formatter(mdates.DateFormatter("%d/%m %Hh"))
    stale = f"  [CẢNH BÁO: trạm mất dữ liệu {fc['hours_since_last_data']}h]" if fc["is_stale"] else ""
    ax.set_title(f"Dự báo AQI {fc['horizon_hours']}h tới — {short_name(station)}{stale}")
    ax.set_ylabel("AQI")
    ax.legend(loc="upper left")
    path = _save(fig, f"Forecast/{safe_name_underscore(station)}.png", dpi)
    return path, {k: v for k, v in fc.items() if not k.startswith("_")}


STATION_CHARTS = {
    "aqi": chart_aqi,
    "aio": chart_aio,
    "heatmap_pm25": lambda s, n, d: _chart_heatmap(s, n, d, "PM2.5", "Timechart"),
    "heatmap_aqi": lambda s, n, d: _chart_heatmap(s, n, d, "AQI", "AQI_Timechart"),
    "profile_pm25": lambda s, n, d: _chart_profile(s, n, d, "PM2.5", "Timechart2", "PM2.5_std_by_hour", "#1f77b4"),
    "profile_aqi": lambda s, n, d: _chart_profile(s, n, d, "AQI", "AQI_Timechart2", "AQI_std_by_hour", "#d62728"),
    "correlation": chart_correlation,
    "forecast": chart_forecast,
}
GLOBAL_CHARTS = ["province", "overview"]
ALL_CHARTS = list(STATION_CHARTS) + GLOBAL_CHARTS


# Cột bắt buộc của từng biểu đồ: thiếu dữ liệu thì bỏ qua với thông báo dễ hiểu (không gửi traceback cho LLM)
REQUIRED_COL = {"aqi": "AQI", "heatmap_aqi": "AQI", "profile_aqi": "AQI", "correlation": "AQI",
                "forecast": "AQI", "heatmap_pm25": "PM2.5", "profile_pm25": "PM2.5"}


def _render_station(args):
    station, sub, keys, dpi = args
    last_t = sub["Timestamp"].max()
    out, files = {"uid": int(sub["Station UID"].iat[0]), "province": sub["Province"].iat[0],
                  "region": sub["Region"].iat[0],
                  "last_data_time": str(last_t),
                  "hours_since_last_data": int((sub.attrs["dataset_end"] - last_t) / pd.Timedelta(hours=1)),
                  "lat": rnd(sub["Latitude"].iat[-1], 5), "lon": rnd(sub["Longitude"].iat[-1], 5)}, []
    for key in keys:
        col = REQUIRED_COL.get(key)
        if col and sub[col].notna().sum() < 2:
            out[key] = {"skipped": f"Không đủ dữ liệu {col} tại trạm này"}
            continue
        try:
            path, summ = STATION_CHARTS[key](sub, station, dpi)
        except Exception as e:  # một biểu đồ lỗi không làm hỏng cả lô
            out[key] = {"skipped": f"Không tính được ({type(e).__name__}) — dữ liệu chưa đủ hoặc bất thường"}
            continue
        if summ is None:
            out[key] = {"skipped": "Chưa đủ dữ liệu (cần ≥ 72 giờ quan trắc)"}
            continue
        if path:
            files.append(path)
            out[key] = summ
    return station, out, files


# ----------------------------------------------------------------------------- #
# Biểu đồ tổng hợp nhiều trạm
# ----------------------------------------------------------------------------- #
def chart_provinces(df, dpi):
    """So sánh PM2.5 (TB ngày) giữa các trạm cùng tỉnh — tổng quát hóa CityCharts.py cho mọi tỉnh có ≥2 trạm.
    Tên file cố định (không gắn timestamp) để không sinh rác mỗi lần chạy."""
    files, summary = [], {}
    for prov, g in df.groupby("Province"):
        stations = [st for st in g["Station Name"].unique() if g.loc[g["Station Name"] == st, "PM2.5"].notna().any()]
        if len(stations) < 2:
            continue
        fig, ax = plt.subplots(figsize=(14, 6))
        ymax = 0
        means = {}
        for i, st in enumerate(stations):
            d = hourly_series(g[g["Station Name"] == st], "PM2.5").resample("D").mean()
            ax.plot(d.index, d, marker="o", ms=3, lw=1.6, color=plt.cm.tab10(i % 10), label=short_name(st))
            ymax = max(ymax, np.nanmax(d.to_numpy()))
            means[short_name(st)] = rnd(d.mean())
        for upper, label, color in AQI_LEVELS[:3]:
            ax.axhline(upper, color=color, ls="--", lw=1.2, label=f"Ngưỡng {label} ({upper})")
        ax.set_ylim(0, max(160, ymax * 1.1))
        ax.xaxis.set_major_formatter(mdates.DateFormatter("%d/%m"))
        ax.set_title(f"PM2.5 trung bình ngày tại các trạm — {prov}")
        ax.set_ylabel("PM2.5 (AQI thành phần)")
        ax.legend(bbox_to_anchor=(1.01, 1), loc="upper left", fontsize=9)
        files.append(_save(fig, f"CityCharts/{safe_name_underscore(prov)}_PM25.png", dpi))
        worst = max(means, key=lambda k: means[k] or -1)
        summary[prov] = {"station_mean_pm25": means, "worst_station": worst,
                         "spread": rnd(max(v for v in means.values() if v is not None)
                                       - min(v for v in means.values() if v is not None))}
    return files, summary


def chart_overview(df, station_summ, dpi):
    files = []
    # 1) Xếp hạng trạm theo AQI trung bình
    # Dùng chuỗi theo giờ (như các biểu đồ từng trạm) để số liệu nhất quán giữa các biểu đồ
    hourly = {st: hourly_series(g, "AQI").dropna() for st, g in df.groupby("Station Name")}
    rank = pd.DataFrame({st: {"mean": s.mean(), "p95": s.quantile(0.95)} for st, s in hourly.items() if len(s)}).T
    rank = rank.sort_values("mean")
    fig, ax = plt.subplots(figsize=(11, 0.42 * len(rank) + 1.5))
    y = np.arange(len(rank))
    ax.barh(y, rank["mean"], color=[aqi_color(v) for v in rank["mean"]], edgecolor="#333", lw=0.5)
    ax.scatter(rank["p95"], y, marker="|", s=200, color="#000", label="P95")
    ax.set_yticks(y, [short_name(s) for s in rank.index], fontsize=9)
    ax.set_xlabel("AQI")
    ax.set_title("Xếp hạng trạm theo AQI trung bình (màu = mức AQI)")
    ax.legend(loc="lower right")
    files.append(_save(fig, "Overview/station_ranking.png", dpi))

    # 2) Ma trận trạm × ngày (AQI TB ngày)
    daily = (df.set_index("Timestamp").groupby("Station Name")["AQI"].resample("D").mean()
             .unstack().reindex(rank.index[::-1]))
    fig, ax = plt.subplots(figsize=(16, 0.38 * len(daily) + 2))
    im = ax.imshow(daily.to_numpy(), aspect="auto", cmap=AQI_CMAP, norm=AQI_NORM, interpolation="nearest")
    ax.set_yticks(range(len(daily)), [short_name(s) for s in daily.index], fontsize=8)
    step = max(1, daily.shape[1] // 20)
    ax.set_xticks(range(0, daily.shape[1], step), [d.strftime("%d/%m") for d in daily.columns[::step]], fontsize=8)
    ax.grid(False)
    fig.colorbar(im, ax=ax, pad=0.01).set_label("AQI TB ngày")
    ax.set_title("AQI trung bình ngày — tất cả trạm")
    files.append(_save(fig, "Overview/daily_aqi_all_stations.png", dpi))

    # 3) Tổng quan dự báo 24h
    fc = {s: v["forecast"] for s, v in station_summ.items() if isinstance(v.get("forecast"), dict)
          and "forecast_mean" in v["forecast"] and not v["forecast"]["is_stale"]}
    if fc:
        order = sorted(fc, key=lambda s: fc[s]["forecast_mean"])
        fig, ax = plt.subplots(figsize=(11, 0.42 * len(order) + 1.5))
        y = np.arange(len(order))
        means = [fc[s]["forecast_mean"] for s in order]
        ax.barh(y, means, color=[aqi_color(v) for v in means], edgecolor="#333", lw=0.5, label="TB dự báo")
        ax.scatter([fc[s]["forecast_max"] for s in order], y, marker="D", color="#000", s=25, label="Đỉnh dự báo")
        ax.scatter([fc[s]["last_observed"] for s in order], y, marker="o", facecolor="none",
                   edgecolor="#1f77b4", s=40, label="Giá trị hiện tại")
        ax.set_yticks(y, [short_name(s) for s in order], fontsize=9)
        ax.set_xlabel("AQI")
        ax.set_title("Dự báo AQI 24h tới theo trạm (bỏ qua trạm mất dữ liệu >24h)")
        ax.legend(loc="lower right")
        files.append(_save(fig, "Overview/forecast_24h.png", dpi))

    return files, {
        "ranking_by_mean_aqi_desc": {short_name(s): rnd(r["mean"]) for s, r in rank[::-1].iterrows()},
        "network_mean_aqi_last_24h": rnd(df[df["Timestamp"] > df["Timestamp"].max() - pd.Timedelta(hours=24)]["AQI"].mean()),
        "network_mean_aqi_window": rnd(df["AQI"].mean()),
    }


# ----------------------------------------------------------------------------- #
def build_all(only=None, workers=None, dpi=DEFAULT_DPI, days: int | None = 14) -> dict:
    t0 = time.perf_counter()
    df = load_data(days)
    if df.empty:
        raise SystemExit("Chưa có dữ liệu trong data/clean/. Chạy `python main.py` để thu thập trước.")
    keys = [k for k in (only or ALL_CHARTS) if k in STATION_CHARTS]
    if "overview" in (only or ALL_CHARTS) and "forecast" not in keys:
        keys.append("forecast")  # overview cần dữ liệu dự báo
    # Độ "cũ" của trạm tính theo thời gian thực (không phải theo bản ghi cuối của bộ dữ liệu)
    now_vn = datetime.now(VN_TZ).replace(tzinfo=None)
    end = max(df["Timestamp"].max(), now_vn)
    tasks = []
    for st, g in df.groupby("Station Name"):
        if len(g) >= 2:
            g = g.copy()
            g.attrs["dataset_end"] = end
            tasks.append((st, g, keys, dpi))

    station_summ, files = {}, []
    workers = max(1, workers or min(len(tasks), os.cpu_count() or 1))
    if workers > 1:
        with ProcessPoolExecutor(max_workers=workers) as ex:
            results = list(ex.map(_render_station, tasks))
    else:
        results = [_render_station(t) for t in tasks]
    for st, summ, f in results:
        station_summ[st] = summ
        files += f

    summary = {
        "generated_at": now_vn.isoformat(timespec="seconds") + "+07:00",
        "data_range": [str(df["Timestamp"].min()), str(df["Timestamp"].max())],
        "data_age_hours": rnd((now_vn - df["Timestamp"].max()) / pd.Timedelta(hours=1)),
        "window_days": days,
        "n_records": int(len(df)),
        "n_stations": int(df["Station Name"].nunique()),
        "excluded_series": df.attrs.get("excluded_series", []),
        "notes": [
            "Mọi thời gian là giờ Việt Nam (UTC+7).",
            "PM2.5, PM10, CO, NO2, O3, SO2 nhìn chung là chỉ số AQI thành phần (thang US-EPA từ WAQI), không phải "
            "nồng độ µg/m³. Một số trạm cảm biến trả nồng độ thô: các chuỗi đó đã bị loại (xem excluded_series).",
            "Thang AQI: 0-50 Tốt, 51-100 Trung bình, 101-150 Kém (nhóm nhạy cảm), 151-200 Xấu, "
            "201-300 Rất xấu, >300 Nguy hại.",
            "Dự báo: mô hình thống kê 'mức nền EWMA + chu kỳ ngày', kèm sai số backtest 7 ngày.",
        ],
        "stations": station_summ,
    }
    selected = only or ALL_CHARTS
    if "province" in selected:
        f, summary["provinces"] = chart_provinces(df, dpi)
        files += f
    if "overview" in selected:
        f, summary["overview"] = chart_overview(df, station_summ, dpi)
        files += f
        summary["overview_images"] = f

    os.makedirs(SUMMARY_DIR, exist_ok=True)
    out_path = os.path.join(SUMMARY_DIR, "summary.json")
    if only and os.path.exists(out_path):
        # Chỉ vẽ một phần -> gộp vào summary cũ thay vì ghi đè mất dữ liệu các biểu đồ khác
        with open(out_path, encoding="utf-8") as fh:
            old = json.load(fh)
        for st, summ in summary["stations"].items():
            old.setdefault("stations", {}).setdefault(st, {}).update(summ)
        summary = {**old, **{k: v for k, v in summary.items() if k != "stations"}, "stations": old["stations"]}
    with open(out_path, "w", encoding="utf-8") as fh:
        json.dump(summary, fh, ensure_ascii=False, indent=1)
    print(f"Đã vẽ {len(files)} biểu đồ cho {len(tasks)} trạm trong {time.perf_counter() - t0:.1f}s "
          f"({workers} tiến trình). Dữ liệu biểu đồ: {SUMMARY_DIR}/summary.json")
    return summary


def main(argv=None):
    ap = argparse.ArgumentParser(description="Vẽ tất cả biểu đồ chất lượng không khí")
    ap.add_argument("--only", nargs="+", choices=ALL_CHARTS, help="chỉ vẽ các loại này")
    ap.add_argument("--workers", type=int, default=None, help="số tiến trình song song (mặc định = số CPU)")
    ap.add_argument("--dpi", type=int, default=DEFAULT_DPI)
    ap.add_argument("--days", type=int, default=14, help="chỉ dùng N ngày gần nhất (0 = toàn bộ)")
    ap.add_argument("--list", action="store_true", help="liệt kê loại biểu đồ")
    a = ap.parse_args(argv)
    if a.list:
        print("\n".join(ALL_CHARTS))
        return
    build_all(a.only, a.workers, a.dpi, a.days or None)


if __name__ == "__main__":
    main()
