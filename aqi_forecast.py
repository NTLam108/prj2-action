"""
Dự báo AQI ngắn hạn (mặc định 24h) cho từng trạm — chỉ dùng pandas/numpy.

Mô hình: "mức nền + chu kỳ ngày"
  * profile[h]  : độ lệch trung bình theo giờ trong ngày (lấy trong `window_days` gần nhất)
  * level       : EWMA của chuỗi đã khử chu kỳ ngày (bám theo diễn biến gần đây)
  * dự báo(t+k) : mean + (level - mean)·φ^k + profile[giờ(t+k)]   (hồi quy dần về trung bình)
Độ tin cậy được đo bằng backtest trên `backtest_days` ngày cuối, so với dự báo
"persistence" (giữ nguyên giá trị hiện tại) để biết mô hình có thực sự tốt hơn không.
"""
from __future__ import annotations

import numpy as np
import pandas as pd

from aqi_core import aqi_level, hourly_series, rnd


def _fit_predict(s: pd.Series, horizon: int, window_days: int, phi: float, halflife: float):
    hist = s.dropna()
    hist = hist[hist.index > hist.index[-1] - pd.Timedelta(days=window_days)]
    mean = hist.mean()
    profile = (hist.groupby(hist.index.hour).mean() - mean).reindex(range(24)).fillna(0.0)
    deseason = hist - profile.reindex(hist.index.hour).to_numpy()
    level = deseason.ewm(halflife=halflife).mean().iloc[-1]

    start = hist.index[-1]
    idx = pd.date_range(start + pd.Timedelta(hours=1), periods=horizon, freq="h")
    k = np.arange(1, horizon + 1)
    pred = mean + (level - mean) * phi**k + profile.reindex(idx.hour).to_numpy()
    return pd.Series(np.clip(pred, 0, None), index=idx)


def forecast_station(
    sub: pd.DataFrame,
    dataset_end: pd.Timestamp | None = None,
    col: str = "AQI",
    horizon: int = 24,
    window_days: int = 14,
    backtest_days: int = 7,
    phi: float = 0.95,
    halflife: float = 6.0,
) -> dict | None:
    s = hourly_series(sub, col)
    if s.dropna().shape[0] < 72:
        return None

    # ---- Backtest: điểm gốc mỗi 24h trong backtest_days ngày cuối ----
    errs_model, errs_naive, residuals = [], [], []
    last = s.dropna().index[-1]
    for d in range(backtest_days, 0, -1):
        origin = last - pd.Timedelta(hours=24 * d)
        train = s[s.index <= origin].dropna()
        if train.shape[0] < 72:
            continue
        t0 = train.index[-1]  # gốc thực tế = điểm quan trắc cuối cùng (dữ liệu có thể có lỗ hổng)
        actual = s[(s.index > t0) & (s.index <= t0 + pd.Timedelta(hours=horizon))].dropna()
        if actual.size < 6:
            continue
        pred = _fit_predict(train, horizon, window_days, phi, halflife).reindex(actual.index)
        errs_model.append(float((pred - actual).abs().mean()))
        errs_naive.append(float((train.iloc[-1] - actual).abs().mean()))
        residuals.extend((actual - pred).dropna().tolist())

    pred = _fit_predict(s, horizon, window_days, phi, halflife)
    sigma = float(np.std(residuals)) if residuals else float(s.dropna().tail(24 * 7).std())
    lower = np.clip(pred - 1.28 * sigma, 0, None)  # ~80% khoảng tin cậy
    upper = pred + 1.28 * sigma

    mae_m = float(np.mean(errs_model)) if errs_model else None
    mae_n = float(np.mean(errs_naive)) if errs_naive else None
    peak_t = pred.idxmax()
    stale_h = None
    if dataset_end is not None:
        stale_h = int((dataset_end - s.dropna().index[-1]) / pd.Timedelta(hours=1))
    return {
        "indicator": col,
        # Trạm ngừng gửi dữ liệu lâu -> dự báo chỉ mang tính tham khảo cho thời điểm cũ
        "hours_since_last_data": stale_h,
        "is_stale": bool(stale_h is not None and stale_h > 24),
        "issued_at": str(s.dropna().index[-1]),
        "horizon_hours": horizon,
        "last_observed": rnd(s.dropna().iloc[-1]),
        "forecast_mean": rnd(pred.mean()),
        "forecast_max": rnd(pred.max()),
        "forecast_peak_time": str(peak_t),
        "forecast_min": rnd(pred.min()),
        "expected_level": aqi_level(pred.mean()),
        "worst_level": aqi_level(pred.max()),
        "hours_above_100": int((pred > 100).sum()),
        "interval_80pct_halfwidth": rnd(1.28 * sigma),
        "backtest_mae_model": rnd(mae_m),
        "backtest_mae_persistence": rnd(mae_n),
        "model_beats_persistence": (mae_m is not None and mae_n is not None and mae_m < mae_n),
        # Chuỗi 3 giờ/lần để gọn khi gửi LLM
        "series_3h": {str(t): rnd(v) for t, v in pred.iloc[::3].items()},
        "_pred": pred,  # dùng nội bộ để vẽ, bị loại khi xuất JSON
        "_lower": lower,
        "_upper": upper,
        "_history": s.tail(24 * 5),
    }
