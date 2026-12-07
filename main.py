"""
Crawler dữ liệu chất lượng không khí từ WAQI — chạy mỗi giờ (GitHub Actions).

Quy trình cho mỗi trạm trong stations.json:
  1. Gọi https://api.waqi.info/feed/@<uid>/ (timeout 20s, tự thử lại khi 429/5xx/lỗi mạng).
  2. Chuẩn hóa + kiểm soát chất lượng (aqi_core.clean_feed — quy chuẩn R1..R9).
  3. Chống trùng theo khóa (station_uid, measured_at_utc) rồi ghi vào data/clean/YYYY-MM.csv.
  4. Ghi nhật ký mọi lần gọi vào data/logs/crawl_YYYY-MM.csv và cập nhật data/station_status.json.

Cách dùng:  python main.py            (cần WAQI_TOKEN trong .env hoặc biến môi trường)
"""
from __future__ import annotations

import json
import os
import sys
import time
from datetime import timedelta

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

try:  # Tự nạp biến từ file .env (nếu có cài python-dotenv)
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:
    pass

from aqi_core import (
    CLEAN_COLUMNS, CLEAN_DIR, LOG_COLUMNS, LOG_DIR, STATUS_FILE, append_rows, clean_feed,
    existing_keys, load_stations, now_utc, partition_path,
)

# Token WAQI đọc từ biến môi trường (không ghi thẳng vào mã nguồn).
# Local: điền vào file .env (xem .env.example). GitHub: secret "WAQI_TOKEN".
WAQI_TOKEN = os.environ.get("WAQI_TOKEN")
FEED_URL = "https://api.waqi.info/feed/@{uid}/"
REQUEST_DELAY_S = 0.5  # lịch sự với API (giới hạn WAQI: 1000 request/phút)


def _session() -> requests.Session:
    s = requests.Session()
    retry = Retry(total=3, backoff_factor=2, status_forcelist=[429, 500, 502, 503, 504],
                  allowed_methods=["GET"], raise_on_status=False)
    s.mount("https://", HTTPAdapter(max_retries=retry))
    s.headers["User-Agent"] = "aqi-vn-monitor/2.0"
    return s


def fetch(session: requests.Session, uid: int) -> tuple[int | None, dict | None, str]:
    try:
        r = session.get(FEED_URL.format(uid=uid), params={"token": WAQI_TOKEN}, timeout=20)
    except requests.RequestException as e:
        return None, None, f"network:{type(e).__name__}"
    if r.status_code != 200:
        return r.status_code, None, f"http:{r.status_code}"
    try:
        body = r.json()
    except ValueError:
        return r.status_code, None, "invalid:json"
    if body.get("status") != "ok" or not isinstance(body.get("data"), dict):
        return r.status_code, None, f"api:{body.get('data')}"[:120]
    return r.status_code, body["data"], ""


def _update_status(status: dict, st: dict, log: dict, rec: dict | None):
    s = status.setdefault(str(st["uid"]), {"name": st["name"], "consecutive_failures": 0})
    s["name"] = st["name"]
    s["last_attempt_utc"] = log["fetched_at_utc"]
    if log["status"] in ("new", "duplicate"):
        s["consecutive_failures"] = 0
        s["last_success_utc"] = log["fetched_at_utc"]
        s["last_measured_utc"] = log["measured_at_utc"]
        s["lag_hours"] = log["lag_hours"]
        if rec is not None:
            s["last_aqi"] = rec["aqi"]
    else:
        s["consecutive_failures"] = s.get("consecutive_failures", 0) + 1
        s["last_error"] = log["status"] + (f" ({log['message']})" if log["message"] else "")
    lag = s.get("lag_hours")
    s["state"] = ("offline" if lag is None or lag > 24 or s["consecutive_failures"] >= 6
                  else "delayed" if lag > 3 else "live")


def main() -> int:
    if not WAQI_TOKEN:
        print("Thiếu biến môi trường WAQI_TOKEN. Lấy token tại https://aqicn.org/data-platform/token/")
        return 1
    stations = load_stations()
    run_at = now_utc()
    run_id = run_at.strftime("%Y%m%dT%H%M%SZ")
    months = sorted({run_at.strftime("%Y-%m"),
                     (run_at.replace(day=1) - timedelta(days=1)).strftime("%Y-%m")})
    keys = existing_keys(months)
    status = json.load(open(STATUS_FILE, encoding="utf-8")) if os.path.exists(STATUS_FILE) else {}

    session = _session()
    new_rows, logs, counts = [], [], {}
    for st in stations:
        fetched_at = now_utc()
        code, data, err = fetch(session, st["uid"])
        log = {"run_id": run_id, "fetched_at_utc": fetched_at.strftime("%Y-%m-%dT%H:%M:%SZ"),
               "station_uid": st["uid"], "station_name": st["name"], "http_code": code,
               "measured_at_utc": "", "lag_hours": "", "qc_flags": "", "message": err}
        rec = None
        if data is None:
            log["status"] = "error"
        else:
            rec, state, flags, lag = clean_feed(data, st, fetched_at)
            log["lag_hours"] = lag if lag is not None else ""
            log["qc_flags"] = ";".join(flags)
            if rec is None:
                log["status"] = state
            else:
                log["measured_at_utc"] = rec["measured_at_utc"]
                key = (int(st["uid"]), rec["measured_at_utc"])
                if key in keys:
                    log["status"] = "duplicate"
                else:
                    log["status"] = "new"
                    keys.add(key)
                    new_rows.append(rec)
        _update_status(status, st, log, rec)
        logs.append(log)
        counts[log["status"]] = counts.get(log["status"], 0) + 1
        time.sleep(REQUEST_DELAY_S)

    # Ghi theo phân vùng tháng của thời điểm đo
    by_month: dict[str, list[dict]] = {}
    for r in new_rows:
        by_month.setdefault(partition_path(CLEAN_DIR, "", r["measured_at_utc"]), []).append(r)
    for path, rows in by_month.items():
        append_rows(path, rows, CLEAN_COLUMNS)
    append_rows(partition_path(LOG_DIR, "crawl_", logs[0]["fetched_at_utc"]), logs, LOG_COLUMNS)
    os.makedirs(os.path.dirname(STATUS_FILE), exist_ok=True)
    with open(STATUS_FILE, "w", encoding="utf-8") as fh:
        json.dump(status, fh, ensure_ascii=False, indent=1, sort_keys=True)

    states = {}
    for s in status.values():
        states[s["state"]] = states.get(s["state"], 0) + 1
    print(f"[{run_id}] {len(stations)} trạm | " + ", ".join(f"{k}={v}" for k, v in sorted(counts.items()))
          + f" | trạng thái trạm: {states}")
    ok = counts.get("new", 0) + counts.get("duplicate", 0)
    return 0 if ok > 0 else 2  # lỗi toàn bộ -> báo đỏ trên GitHub Actions


if __name__ == "__main__":
    sys.exit(main())
