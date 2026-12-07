"""
Lõi dùng chung: danh mục trạm, schema dữ liệu sạch, quy tắc kiểm soát chất lượng (QC),
lưu trữ phân vùng theo tháng và hàm đọc dữ liệu cho phân tích.

QUY CHUẨN DỮ LIỆU (áp dụng tại thời điểm thu thập — xem clean_feed()):
  R1  Kiểu dữ liệu   : ép số; '-', '', None -> rỗng (null). AQI làm tròn số nguyên, chỉ số khác 1 chữ số thập phân.
  R2  Miền giá trị   : ngoài RANGES -> null + cờ 'range:<trường>'.
  R3  Khóa duy nhất  : (station_uid, measured_at_utc). Bản ghi đã có -> không ghi lại (chống trùng).
  R4  Thời gian      : measured_at lưu cả giờ địa phương (kèm múi giờ) và UTC; fetched_at là UTC.
  R5  Tương lai      : measured_at > fetched_at + 1h -> loại (invalid:future).
  R6  Quá cũ         : measured_at cũ hơn MAX_LAG_HOURS -> không lưu (stale), chỉ ghi nhật ký.
  R7  Nhất quán      : chỉ số thành phần > AQI tổng + 1 -> giữ giá trị gốc + cờ 'gt_aqi:<chất>'
                       (dấu hiệu trạm trả nồng độ thô, không phải AQI thành phần).
  R8  Rỗng           : không có AQI lẫn chất ô nhiễm nào -> loại (invalid:empty).
  R9  Nhật ký        : MỌI lần gọi trạm đều ghi vào data/logs/crawl_YYYY-MM.csv (kể cả lỗi/trùng/cũ).
Ở bước phân tích (load_data): chuỗi (trạm × chất) có > 20% bản ghi mang cờ gt_aqi bị loại khỏi phân tích
vì không cùng thang đo; dữ liệu gốc vẫn được giữ nguyên trong file.
"""
from __future__ import annotations

import csv
import glob
import json
import os
from datetime import datetime, timedelta, timezone
from functools import lru_cache

import numpy as np
import pandas as pd

ROOT = os.path.dirname(os.path.abspath(__file__))
STATIONS_FILE = os.path.join(ROOT, "stations.json")
DATA_DIR = os.environ.get("AQI_DATA_DIR") or os.path.join(ROOT, "data")  # có thể trỏ sang thư mục khác để test
CLEAN_DIR = os.path.join(DATA_DIR, "clean")
LOG_DIR = os.path.join(DATA_DIR, "logs")
STATUS_FILE = os.path.join(DATA_DIR, "station_status.json")
OUTPUT_DIR = os.path.join(ROOT, "output")  # ảnh PNG sinh cục bộ/CI, không commit

VN_TZ = timezone(timedelta(hours=7))
MAX_LAG_HOURS = 72
GT_AQI_EXCLUDE_SHARE = 0.20

POLL_FIELDS = {"pm25": "PM2.5", "pm10": "PM10", "co": "CO", "no2": "NO2", "o3": "O3", "so2": "SO2"}
WEATHER_FIELDS = {"t": "temperature", "h": "humidity", "p": "pressure", "w": "wind_speed"}
RANGES = {
    "aqi": (0, 999), "pm25": (0, 999), "pm10": (0, 999), "co": (0, 999), "no2": (0, 999),
    "o3": (0, 999), "so2": (0, 999), "temperature": (-10, 50), "humidity": (0, 100),
    "pressure": (850, 1100), "wind_speed": (0, 60),
}
CLEAN_COLUMNS = [
    "station_uid", "station_name", "province", "region", "lat", "lon",
    "measured_at_local", "measured_at_utc", "fetched_at_utc",
    "aqi", "aqi_level", "dominant_pollutant",
    "pm25", "pm10", "co", "no2", "o3", "so2",
    "temperature", "humidity", "pressure", "wind_speed", "qc_flags",
]
LOG_COLUMNS = ["run_id", "fetched_at_utc", "station_uid", "station_name", "status", "http_code",
               "measured_at_utc", "lag_hours", "qc_flags", "message"]

# Tên cột "phân tích" (giữ tương thích với aqi_charts / aqi_forecast)
POLLUTANTS = list(POLL_FIELDS.values())
WEATHER = ["Temperature", "Humidity", "Wind Speed", "Pressure"]
UNITS = {"AQI": "AQI", **{p: "AQI thành phần" for p in POLLUTANTS},
         "Temperature": "°C", "Humidity": "%", "Wind Speed": "m/s", "Pressure": "hPa"}

AQI_LEVELS = [  # (ngưỡng trên, nhãn, màu) — thang US-EPA mà WAQI sử dụng
    (50, "Tốt", "#00e400"),
    (100, "Trung bình", "#ffff00"),
    (150, "Kém (nhóm nhạy cảm)", "#ff7e00"),
    (200, "Xấu", "#ff0000"),
    (300, "Rất xấu", "#8f3f97"),
    (500, "Nguy hại", "#7e0023"),
]


# ----------------------------------------------------------------------------- tiện ích
def aqi_level(value) -> str:
    if value is None or pd.isna(value):
        return "Không xác định"
    for upper, label, _ in AQI_LEVELS:
        if value <= upper:
            return label
    return AQI_LEVELS[-1][1]


def aqi_color(value) -> str:
    if value is None or pd.isna(value):
        return "#bdbdbd"
    for upper, _, color in AQI_LEVELS:
        if value <= upper:
            return color
    return AQI_LEVELS[-1][2]


def short_name(station: str) -> str:
    return station


def safe_name(text: str) -> str:
    return "".join(c if c.isalnum() or c in "-_" else "_" for c in text).strip("_")


safe_name_underscore = safe_name_alnum = safe_name


def rnd(x, nd: int = 1):
    """Làm tròn an toàn cho JSON (NaN -> None)."""
    if x is None:
        return None
    try:
        if pd.isna(x):
            return None
    except (TypeError, ValueError):
        pass
    if isinstance(x, (np.integer,)):
        return int(x)
    return round(float(x), nd)


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


# ----------------------------------------------------------------------------- danh mục trạm
def load_stations(active_only: bool = True) -> list[dict]:
    with open(STATIONS_FILE, encoding="utf-8") as fh:
        st = json.load(fh)["stations"]
    return [s for s in st if s.get("active", True)] if active_only else st


# ----------------------------------------------------------------------------- QC
def _num(v):
    if v is None or (isinstance(v, str) and v.strip() in ("", "-")):
        return None
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    return None if np.isnan(x) else x


def clean_feed(data: dict, station: dict, fetched_at: datetime) -> tuple[dict | None, str, list[str], float | None]:
    """Chuẩn hóa 1 phản hồi feed WAQI. Trả về (bản ghi | None, trạng thái, cờ QC, độ trễ giờ)."""
    flags: list[str] = []
    t = data.get("time") or {}
    try:
        local = datetime.strptime(t["s"], "%Y-%m-%d %H:%M:%S")
        tz = t.get("tz") or "+07:00"
        sign = 1 if tz[0] == "+" else -1
        hh, mm = int(tz[1:3]), int(tz[4:6])
        local = local.replace(tzinfo=timezone(sign * timedelta(hours=hh, minutes=mm)))
    except (KeyError, ValueError, TypeError):
        return None, "invalid:time", ["invalid:time"], None
    utc = local.astimezone(timezone.utc)
    lag = (fetched_at - utc).total_seconds() / 3600
    if lag < -1:
        return None, "invalid:future", ["invalid:future"], round(lag, 2)
    if lag > MAX_LAG_HOURS:
        return None, "stale", [], round(lag, 2)

    iaqi = data.get("iaqi") or {}
    row = {"aqi": _num(data.get("aqi"))}
    for k in POLL_FIELDS:
        row[k] = _num((iaqi.get(k) or {}).get("v"))
    for k, name in WEATHER_FIELDS.items():
        row[name] = _num((iaqi.get(k) or {}).get("v"))
    for k, (lo, hi) in RANGES.items():
        if row[k] is not None and not (lo <= row[k] <= hi):
            flags.append(f"range:{k}")
            row[k] = None
    if row["aqi"] is None and all(row[k] is None for k in POLL_FIELDS):
        return None, "invalid:empty", ["invalid:empty"], round(lag, 2)
    if row["aqi"] is not None:
        for k in POLL_FIELDS:
            if row[k] is not None and row[k] > row["aqi"] + 1:
                flags.append(f"gt_aqi:{k}")

    row = {k: (int(round(v)) if k == "aqi" and v is not None else (round(v, 1) if v is not None else None))
           for k, v in row.items()}
    rec = {
        "station_uid": station["uid"], "station_name": station["name"],
        "province": station["province"], "region": station["region"],
        "lat": (data.get("city") or {}).get("geo", [None, None])[0],
        "lon": (data.get("city") or {}).get("geo", [None, None])[1],
        "measured_at_local": local.isoformat(), "measured_at_utc": utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "fetched_at_utc": fetched_at.strftime("%Y-%m-%dT%H:%M:%SZ"),
        **row,
        "aqi_level": aqi_level(row["aqi"]),
        "dominant_pollutant": data.get("dominentpol") or None,
        "qc_flags": ";".join(flags),
    }
    return rec, "ok", flags, round(lag, 2)


# ----------------------------------------------------------------------------- lưu trữ
def partition_path(folder: str, prefix: str, ts_utc: str) -> str:
    return os.path.join(folder, f"{prefix}{ts_utc[:7]}.csv")


def existing_keys(months: list[str]) -> set[tuple[int, str]]:
    keys = set()
    for m in months:
        p = os.path.join(CLEAN_DIR, f"{m}.csv")
        if os.path.exists(p):
            df = pd.read_csv(p, usecols=["station_uid", "measured_at_utc"])
            keys.update(zip(df["station_uid"].astype(int), df["measured_at_utc"]))
    return keys


def append_rows(path: str, rows: list[dict], columns: list[str]):
    if not rows:
        return
    os.makedirs(os.path.dirname(path), exist_ok=True)
    new = not os.path.exists(path)
    with open(path, "a", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=columns, extrasaction="ignore")
        if new:
            w.writeheader()
        w.writerows(rows)


# ----------------------------------------------------------------------------- đọc cho phân tích
def _clean_files() -> list[str]:
    return sorted(glob.glob(os.path.join(CLEAN_DIR, "*.csv")))


@lru_cache(maxsize=4)
def _load_cached(sig: tuple, days: int | None) -> pd.DataFrame:
    files = [f for f, _ in sig]
    if not files:
        return pd.DataFrame()
    raw = pd.concat([pd.read_csv(f, encoding="utf-8") for f in files], ignore_index=True)
    raw = raw.drop_duplicates(["station_uid", "measured_at_utc"], keep="last")
    ts = pd.to_datetime(raw["measured_at_utc"], utc=True).dt.tz_convert(VN_TZ).dt.tz_localize(None)
    df = pd.DataFrame({
        "Timestamp": ts,
        "Station UID": raw["station_uid"].astype(int),
        "Station Name": raw["station_name"],
        "Province": raw["province"],
        "Region": raw["region"],
        "Latitude": pd.to_numeric(raw["lat"], errors="coerce"),
        "Longitude": pd.to_numeric(raw["lon"], errors="coerce"),
        "AQI": pd.to_numeric(raw["aqi"], errors="coerce"),
        **{name: pd.to_numeric(raw[k], errors="coerce") for k, name in POLL_FIELDS.items()},
        "Temperature": pd.to_numeric(raw["temperature"], errors="coerce"),
        "Humidity": pd.to_numeric(raw["humidity"], errors="coerce"),
        "Pressure": pd.to_numeric(raw["pressure"], errors="coerce"),
        "Wind Speed": pd.to_numeric(raw["wind_speed"], errors="coerce"),
        "Dominant": raw["dominant_pollutant"],
        "qc_flags": raw["qc_flags"].fillna(""),
    })
    if days:
        df = df[df["Timestamp"] >= df["Timestamp"].max() - pd.Timedelta(days=days)]

    # Loại chuỗi (trạm × chất) không cùng thang AQI (xem R7)
    excluded = []
    for k, name in POLL_FIELDS.items():
        flagged = df["qc_flags"].str.contains(f"gt_aqi:{k}", regex=False)
        share = flagged.groupby(df["Station Name"]).mean()
        has = df[name].notna().groupby(df["Station Name"]).sum()
        for st in share[(share > GT_AQI_EXCLUDE_SHARE) & (has > 0)].index:
            df.loc[df["Station Name"] == st, name] = np.nan
            excluded.append({"station": st, "pollutant": name, "share_gt_aqi_pct": rnd(share[st] * 100)})
    df = df.sort_values("Timestamp").reset_index(drop=True)
    df["date"] = df["Timestamp"].dt.date
    df["hour"] = df["Timestamp"].dt.hour
    df["Air Quality Level"] = df["AQI"].map(aqi_level)
    df.attrs["excluded_series"] = excluded
    return df


def load_data(days: int | None = None) -> pd.DataFrame:
    """Đọc toàn bộ dữ liệu sạch (data/clean/*.csv). days: chỉ lấy N ngày gần nhất."""
    sig = tuple((f, os.path.getmtime(f)) for f in _clean_files())
    df = _load_cached(sig, days)
    out = df.copy()
    out.attrs = dict(df.attrs)
    return out


def hourly_series(sub: pd.DataFrame, col: str, max_gap_hours: int = 3) -> pd.Series:
    """Chuỗi theo giờ đều đặn; nội suy khoảng trống ngắn (≤ max_gap_hours)."""
    s = sub.set_index("Timestamp")[col].astype(float).resample("h").mean()
    return s.interpolate(limit=max_gap_hours, limit_area="inside")
