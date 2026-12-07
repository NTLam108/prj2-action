# Giám sát chất lượng không khí Việt Nam

Hệ thống tự động thu thập dữ liệu chất lượng không khí của 27 trạm trên cả nước từ [WAQI](https://waqi.info) **mỗi giờ**. Dữ liệu được làm sạch theo quy chuẩn rồi hiển thị trên **dashboard thời gian thực**. Mỗi ngày, Google Gemini **phân tích, dự báo và đưa ra khuyến nghị**. Khi đã đủ 7 ngày dữ liệu, hệ thống **tìm quy luật và chu kỳ ô nhiễm trong ngày** của từng khu vực.

```
                ┌──────────── GitHub Actions (pipeline.yml) ────────────┐
 WAQI API ──► main.py ──► data/clean/*.csv ──► aqi_patterns.py ──► data/patterns/
   (mỗi giờ)   (QC)        data/logs/*.csv       (chu kỳ, mỗi giờ; LLM mỗi tuần)
                                │
                                ├──► aqi_llm_analyst.py ──► data/llm/  (Gemini, mỗi ngày)
                                ▼
                         build_dashboard.py ──► docs/data/*.json ──► GitHub Pages (dashboard)
                └────────────────────────────────────────────────────────┘
```

## Lịch chạy tự động

| Tác vụ | Lịch (giờ Việt Nam) | Kết quả |
|---|---|---|
| Thu thập dữ liệu + cập nhật dashboard | Mỗi giờ, phút 07 | `data/clean/`, `data/logs/`, dashboard |
| Phân tích LLM hằng ngày | 08:20 mỗi ngày | `data/llm/` (hiện trạng, dự báo 24h, khuyến nghị) |
| Quy luật & chu kỳ + diễn giải LLM | 08:40 thứ Hai | `data/patterns/patterns.json` |

Crawl chạy vào phút lẻ (:07) thay vì :00, vì GitHub thường trễ hoặc bỏ các lịch chạy vào giờ tròn.

## Cài đặt lần đầu trên GitHub

1. Vào **Settings → Secrets and variables → Actions → Secrets** và thêm:
   - `WAQI_TOKEN` (bắt buộc): lấy tại https://aqicn.org/data-platform/token/
   - `GEMINI_API_KEY` (cho phân tích AI): lấy tại https://aistudio.google.com/apikey
2. Không bắt buộc: ở tab **Variables**, thêm `GEMINI_MODEL` (mặc định `gemini-4-hydrogen`) và `GEMINI_FALLBACK_MODEL` (mặc định `gemini-3.8-flash`).
3. Vào **Settings → Pages → Build and deployment → Source** và chọn **GitHub Actions**.
4. Vào tab **Actions → AQI Pipeline → Run workflow** và chọn `all` để chạy lần đầu.

Dashboard sẽ có tại `https://<tên-tài-khoản>.github.io/<tên-repo>/`.

## Chạy trên máy

```bash
pip install -r requirements.txt
cp .env.example .env              # rồi điền WAQI_TOKEN, GEMINI_API_KEY

python main.py                    # thu thập 1 lần
python aqi_patterns.py            # tổng hợp theo ngày + quy luật (cần đủ 7 ngày)
python aqi_llm_analyst.py         # phân tích AI hằng ngày
python build_dashboard.py         # sinh dữ liệu dashboard
python -m http.server 8000 -d docs   # mở http://localhost:8000
```

Các lệnh hữu ích khác:

| Lệnh | Tác dụng |
|---|---|
| `python aqi_llm_analyst.py --dry-run` | Chỉ tạo prompt (`output/llm_prompt.json`), không gọi API |
| `python aqi_llm_analyst.py --list-models` | Liệt kê các model Gemini mà key của bạn dùng được |
| `python aqi_patterns.py --llm` | Tính quy luật rồi nhờ Gemini diễn giải |
| `python aqi_charts.py --days 7` | Vẽ ảnh PNG cho từng trạm vào `output/` (không commit) |

## Quy chuẩn thu thập và làm sạch dữ liệu

Các quy tắc được áp dụng ngay lúc thu thập, trong `aqi_core.clean_feed`:

| Mã | Quy tắc | Xử lý |
|---|---|---|
| R1 | Kiểu dữ liệu | Ép kiểu số; `'-'`, rỗng → null |
| R2 | Miền giá trị (AQI 0–999, độ ẩm 0–100, nhiệt độ −10–50…) | Giá trị ngoài miền → null, gắn cờ `range:<trường>` |
| R3 | Khóa duy nhất `(station_uid, measured_at_utc)` | Bản ghi trùng không ghi lại |
| R4 | Thời gian | Lưu cả giờ địa phương (kèm múi giờ) và UTC |
| R5 | Thời điểm đo ở tương lai | Loại bỏ |
| R6 | Dữ liệu cũ hơn 72 giờ | Không lưu, chỉ ghi nhật ký |
| R7 | Chỉ số thành phần lớn hơn AQI tổng | Giữ giá trị gốc, gắn cờ `gt_aqi:<chất>`. Nếu hơn 20% bản ghi của một chuỗi bị gắn cờ, chuỗi đó bị loại khỏi phân tích vì không cùng thang AQI |
| R8 | Không có AQI và cũng không có chất ô nhiễm nào | Loại bỏ |
| R9 | Mọi lượt gọi trạm | Ghi vào `data/logs/crawl_YYYY-MM.csv` |

Trạng thái từng trạm lưu trong `data/station_status.json`:
- **Trực tuyến**: dữ liệu trễ ≤ 3 giờ.
- **Trễ**: dữ liệu trễ 3–24 giờ.
- **Mất kết nối**: trễ hơn 24 giờ, hoặc lỗi từ 6 lần liên tiếp.

Dữ liệu được lưu theo từng tháng (`data/clean/2026-12.csv`…).

## Dashboard

| Tab | Nội dung |
|---|---|
| Tổng quan | Chỉ số chính (KPI), bản đồ AQI, xếp hạng trạm, nhận định AI, xu hướng 7 ngày và chu kỳ ngày theo miền |
| Trạm quan trắc | Bảng trạm có lọc theo miền và tìm kiếm, sparkline 24h; chi tiết từng trạm với chuỗi 7 ngày, dự báo 24h và khoảng tin cậy 80% |
| Phân tích AI | Điểm rủi ro, phát hiện chính, cảnh báo 24h, đánh giá theo khu vực, khuyến nghị theo đối tượng, báo cáo đầy đủ |
| Quy luật & chu kỳ | Giờ đỉnh, giờ sạch, độ ổn định giờ đỉnh, độ mạnh chu kỳ 24h, bản đồ nhiệt ngày × giờ, so sánh khu vực, diễn giải AI hằng tuần |
| Nhật ký AI | Lịch sử mọi lần gọi LLM (cả lần lỗi), bấm vào một dòng để xem lại báo cáo |
| Chất lượng dữ liệu | Tỷ lệ gọi trạm thành công, số bản ghi mỗi lần crawl, chuỗi bị loại, trạng thái từng trạm |

Dashboard tự tải lại dữ liệu mỗi 60 giây và hỗ trợ chế độ sáng/tối. Nội dung do LLM sinh ra được lọc bằng DOMPurify trước khi hiển thị.

## Quy luật và chu kỳ ô nhiễm (`aqi_patterns.py`)

Chỉ chạy khi đã có **ít nhất 7 ngày đủ dữ liệu** (≥ 12 giờ/ngày). Phân tích được làm cho từng tỉnh, từng miền và toàn mạng lưới:
- Tổng hợp theo ngày: trung bình, cao nhất, P90, giờ đỉnh, số giờ AQI vượt 100 (`data/patterns/daily_summary.csv`).
- Hồ sơ theo giờ trong ngày (trung bình, trung vị, P90), các đỉnh trong ngày, giờ sạch nhất, biên độ dao động.
- Độ ổn định giờ đỉnh: tỷ lệ ngày có đỉnh nằm trong ±2 giờ quanh giờ đỉnh điển hình.
- Độ mạnh chu kỳ 24 giờ (tự tương quan với độ trễ 24h) và chu kỳ trội (phân tích phổ tần số).
- Khác biệt cuối tuần so với ngày thường, xu hướng theo ngày, khả năng AQI vượt 100 theo từng giờ, và phân loại kiểu chu kỳ.

## Cấu trúc mã nguồn

| File | Vai trò |
|---|---|
| `stations.json` | Danh mục trạm (uid WAQI, tỉnh, miền); đặt `active: false` để tạm ngừng một trạm |
| `main.py` | Crawler: thử lại khi lỗi, QC, chống trùng, ghi nhật ký, cập nhật trạng thái trạm |
| `aqi_core.py` | Schema, quy tắc QC, lưu trữ theo tháng, hàm đọc dữ liệu cho phân tích |
| `aqi_forecast.py` | Dự báo AQI 24h (mức nền EWMA + chu kỳ ngày), có kiểm tra lại độ chính xác |
| `aqi_charts.py` | Vẽ biểu đồ PNG và xuất số liệu biểu đồ cho LLM đọc |
| `aqi_patterns.py` | Tổng hợp theo ngày, quy luật và chu kỳ, diễn giải LLM hằng tuần |
| `aqi_llm_analyst.py` | Phân tích LLM hằng ngày (đầu ra JSON có cấu trúc) |
| `llm_client.py` | Gọi Gemini (thử lại, model dự phòng) và ghi nhật ký LLM |
| `build_dashboard.py` | Sinh `docs/data/*.json` cho dashboard |
| `docs/` | Dashboard tĩnh (HTML/CSS/JS, ECharts, Leaflet) |

## Lưu ý khi đọc dữ liệu

- **Thang AQI (US-EPA):** 0–50 Tốt · 51–100 Trung bình · 101–150 Kém (nhóm nhạy cảm) · 151–200 Xấu · 201–300 Rất xấu · trên 300 Nguy hại.
- **Chỉ số thành phần:** PM2.5, PM10… là chỉ số AQI thành phần, không phải nồng độ µg/m³. Một số trạm cảm biến trả nồng độ thô; các chuỗi này bị loại khỏi phân tích theo quy tắc R7.
- **Giờ hiển thị:** mọi thời gian trên dashboard là giờ Việt Nam.
- **Phân tích AI:** do mô hình tự động sinh ra, chỉ mang tính tham khảo.
