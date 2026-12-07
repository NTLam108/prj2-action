"""
Phân tích – đánh giá – dự báo chất lượng không khí hằng ngày bằng LLM (Google Gemini).

LLM "đọc biểu đồ" theo 2 kênh:
  1. Dữ liệu số của từng biểu đồ (output/chart_data/summary.json do aqi_charts.py sinh ra).
  2. Ảnh các biểu đồ tổng quan (output/Overview/*.png).
Kết quả có cấu trúc (JSON) -> data/llm/reports/<id>.json, kèm 1 dòng nhật ký trong data/llm/log.jsonl.

Cách dùng:
  python aqi_llm_analyst.py                  # vẽ lại biểu đồ 7 ngày gần nhất rồi phân tích
  python aqi_llm_analyst.py --dry-run        # chỉ tạo prompt (output/llm_prompt.json), không gọi API
  python aqi_llm_analyst.py --list-models    # liệt kê model Gemini mà key dùng được
Cấu hình (.env): GEMINI_API_KEY, GEMINI_MODEL, GEMINI_FALLBACK_MODEL (tùy chọn).
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime

import pandas as pd
from pydantic import BaseModel, Field

import llm_client
from aqi_core import OUTPUT_DIR, STATUS_FILE, VN_TZ, load_data, rnd

SYSTEM_PROMPT = """Bạn là chuyên gia về chất lượng không khí và sức khỏe môi trường tại Việt Nam, viết bản tin
phân tích hằng ngày cho một dashboard giám sát. Bạn nhận dữ liệu số trích từ các biểu đồ quan trắc (JSON) và
ảnh biểu đồ tổng quan.

Nguyên tắc:
- Chỉ khẳng định điều dữ liệu hỗ trợ; trích con số cụ thể (trạm/khu vực, giờ, giá trị). Mọi giờ là giờ Việt Nam.
- Phân biệt "dữ liệu cho thấy" với "giả thuyết" (giao thông giờ cao điểm, đốt rơm rạ, công nghiệp, nghịch nhiệt...).
- PM2.5, PM10, CO, NO2, O3, SO2 là chỉ số AQI thành phần (thang US-EPA), không phải µg/m³. Chuỗi trong
  `excluded_series` đã bị loại vì không cùng thang đo — nêu trong ghi chú chất lượng dữ liệu nếu đáng kể.
- Trạm có trạng thái `offline`/`delayed` hoặc `is_stale`: không coi là hiện trạng; nêu trong ghi chú dữ liệu.
- Nếu dữ liệu còn ngắn (data_range < 3 ngày) hoặc nhiều biểu đồ `skipped`, nói rõ độ tin cậy hạn chế.
- Độ tin cậy dự báo: so `backtest_mae_model` với `backtest_mae_persistence` và `interval_80pct_halfwidth`.
- Khuyến nghị phải cụ thể, khả thi, gắn với phát hiện (khu vực nào, khung giờ nào, chất nào).
- Trường report_markdown: báo cáo đầy đủ bằng Markdown tiếng Việt, gồm các mục
  "## 1. Tóm tắt", "## 2. Hiện trạng 24 giờ qua", "## 3. Điểm nóng & diễn biến", "## 4. Dự báo 24 giờ tới",
  "## 5. Nguyên nhân khả dĩ", "## 6. Khuyến nghị", "## 7. Hạn chế dữ liệu". Dùng bảng khi so sánh nhiều trạm.
"""


class AreaAssessment(BaseModel):
    area: str = Field(description="Tên khu vực/tỉnh hoặc miền")
    level: str = Field(description="Mức AQI hiện tại: Tốt | Trung bình | Kém (nhóm nhạy cảm) | Xấu | Rất xấu | Nguy hại")
    trend: str = Field(description="tăng | giảm | ổn định | chưa đủ dữ liệu")
    comment: str = Field(description="1-2 câu nhận xét có số liệu")


class ForecastAlert(BaseModel):
    area: str
    time_window: str = Field(description="Khung giờ, ví dụ '19:00–23:00 hôm nay'")
    expected_level: str
    detail: str


class Recommendation(BaseModel):
    audience: str = Field(description="Người dân | Nhóm nhạy cảm | Chính quyền địa phương | Vận hành mạng quan trắc")
    priority: str = Field(description="Cao | Trung bình | Thấp")
    action: str = Field(description="Hành động cụ thể")
    when: str = Field(description="Khung giờ/thời hạn áp dụng")
    reason: str = Field(description="Căn cứ dữ liệu")


class DailyAnalysis(BaseModel):
    headline: str = Field(description="Tiêu đề 1 câu, tối đa ~20 từ")
    overall_level: str = Field(description="Mức chung toàn mạng lưới theo thang AQI")
    risk_score: int = Field(description="Điểm rủi ro sức khỏe 0-100 (0 = rất sạch, 100 = khẩn cấp)")
    summary: str = Field(description="Đoạn tóm tắt 3-5 câu")
    key_findings: list[str] = Field(description="4-7 phát hiện chính, mỗi ý có số liệu")
    areas: list[AreaAssessment]
    forecast_alerts: list[ForecastAlert] = Field(description="Cảnh báo cho 24h tới; rỗng nếu không có")
    recommendations: list[Recommendation] = Field(description="5-10 khuyến nghị")
    data_quality_notes: list[str]
    report_markdown: str


def _compact_summary(summary: dict) -> dict:
    data = json.loads(json.dumps(summary))
    for st in data["stations"].values():
        for key in ("profile_aqi", "profile_pm25"):
            if isinstance(st.get(key), dict):
                st[key].pop("hourly_std", None)
        if isinstance(st.get("profile_pm25"), dict):
            st["profile_pm25"].pop("hourly_mean", None)
    data.pop("overview_images", None)
    return data


def _last_24h() -> dict:
    df = load_data(days=2)
    if df.empty:
        return {}
    df = df[df["Timestamp"] > df["Timestamp"].max() - pd.Timedelta(hours=24)]
    out = {}
    for st, g in df.groupby("Station Name"):
        out[st] = {"mean": rnd(g["AQI"].mean()), "max": rnd(g["AQI"].max()), "min": rnd(g["AQI"].min()),
                   "n_obs": int(g["AQI"].notna().sum()), "last": rnd(g["AQI"].dropna().iloc[-1]) if g["AQI"].notna().any() else None}
    return out


def build_parts(summary: dict, with_images: bool) -> list[tuple[str, object]]:
    status = json.load(open(STATUS_FILE, encoding="utf-8")) if os.path.exists(STATUS_FILE) else {}
    station_state = {v["name"]: {"state": v.get("state"), "lag_hours": v.get("lag_hours")} for v in status.values()}
    payload = {
        "now_vn": datetime.now(VN_TZ).strftime("%Y-%m-%d %H:%M"),
        "station_status": station_state,
        "last_24h_by_station": _last_24h(),
        "chart_data": _compact_summary(summary),
    }
    parts: list[tuple[str, object]] = []
    if with_images:
        for p in summary.get("overview_images", []):
            if os.path.exists(p):
                parts.append(("text", f"Ảnh biểu đồ: {os.path.basename(p)}"))
                parts.append((f"image:{os.path.basename(p)}", open(p, "rb").read()))
    parts.append(("text",
                  "Dữ liệu (JSON). Khóa chính trong chart_data.stations.<trạm>: aqi (chuỗi thời gian), aio (từng chỉ số), "
                  "heatmap_* (ngày × giờ), profile_* (TB theo giờ 0-23h), correlation, forecast (24h, kèm sai số "
                  "backtest); chart_data.provinces; chart_data.overview.\n"
                  f"<data>\n{json.dumps(payload, ensure_ascii=False, separators=(',', ':'))}\n</data>\n"
                  "Hãy trả về bản phân tích hằng ngày theo schema."))
    return parts


def run_daily(days: int = 7, with_images: bool = True, model: str | None = None, dry_run: bool = False) -> dict | None:
    from aqi_charts import build_all

    summary = build_all(days=days)
    parts = build_parts(summary, with_images)
    if dry_run:
        path = os.path.join(OUTPUT_DIR, "llm_prompt.json")
        shown = [v if k == "text" else f"<{k}, {len(v)} bytes>" for k, v in parts]
        with open(path, "w", encoding="utf-8") as fh:
            json.dump({"system": SYSTEM_PROMPT, "parts": shown}, fh, ensure_ascii=False, indent=1)
        print(f"[dry-run] Đã lưu prompt: {path} (~{len(parts[-1][1])} ký tự, "
              f"{sum(k != 'text' for k, _ in parts)} ảnh)")
        return None

    run_id = llm_client.new_run_id("daily")
    entry = {"id": run_id, "kind": "daily", "created_at": datetime.now(VN_TZ).isoformat(timespec="seconds"),
             "data_range": summary["data_range"], "n_stations": summary.get("n_stations"),
             "model": model or llm_client.DEFAULT_MODEL}
    try:
        result, meta = llm_client.generate_structured(SYSTEM_PROMPT, parts, DailyAnalysis, model=model)
    except llm_client.LLMError as e:
        entry.update(status="error", error=str(e)[:500])
        llm_client.write_log(entry)
        print(f"[LLM] Lỗi: {e}", file=sys.stderr)
        return None
    report = result.model_dump()
    entry.update(status="ok", **meta, headline=report["headline"], overall_level=report["overall_level"],
                 risk_score=report["risk_score"], n_alerts=len(report["forecast_alerts"]))
    llm_client.write_log(entry, {"meta": entry, **report})
    print(f"[LLM] {run_id}: {report['headline']} (rủi ro {report['risk_score']}/100, "
          f"{meta['duration_s']}s, in={meta['input_tokens']} out={meta['output_tokens']})")
    return report


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Phân tích chất lượng không khí hằng ngày bằng Gemini")
    ap.add_argument("--days", type=int, default=7, help="khoảng dữ liệu đưa vào phân tích (ngày)")
    ap.add_argument("--no-images", action="store_true", help="không gửi ảnh biểu đồ tổng quan")
    ap.add_argument("--model", default=None, help="mặc định lấy GEMINI_MODEL")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--list-models", action="store_true")
    a = ap.parse_args(argv)
    if a.list_models:
        try:
            print("\n".join(llm_client.list_models()))
        except llm_client.LLMError as e:
            print(e, file=sys.stderr)
            return 1
        return 0
    rep = run_daily(a.days, not a.no_images, a.model, a.dry_run)
    return 0 if (rep is not None or a.dry_run) else 1


if __name__ == "__main__":
    sys.exit(main())
