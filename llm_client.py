"""
Lớp gọi LLM (Google Gemini) dùng chung + nhật ký LLM.

- Đầu ra có cấu trúc (JSON theo schema Pydantic) để dashboard hiển thị được.
- Tự thử lại khi 429/5xx; tùy chọn chuyển sang GEMINI_FALLBACK_MODEL khi model chính quá tải.
- MỌI lần gọi (thành công hay lỗi) đều được ghi vào data/llm/log.jsonl;
  nội dung đầy đủ lưu ở data/llm/reports/<id>.json.
"""
from __future__ import annotations

import json
import os
import time
from datetime import datetime

from pydantic import BaseModel

try:
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:
    pass

from aqi_core import DATA_DIR, VN_TZ

LLM_DIR = os.path.join(DATA_DIR, "llm")
LOG_FILE = os.path.join(LLM_DIR, "log.jsonl")
REPORT_DIR = os.path.join(LLM_DIR, "reports")
DEFAULT_MODEL = os.environ.get("GEMINI_MODEL") or "gemini-4-hydrogen"


class LLMError(RuntimeError):
    pass


def _client():
    from google import genai
    from google.genai import types

    api_key = os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")
    if not api_key:
        raise LLMError("Thiếu GEMINI_API_KEY (điền vào .env hoặc GitHub secret). "
                       "Lấy key tại https://aistudio.google.com/apikey")
    retry = types.HttpRetryOptions(attempts=5, initial_delay=5.0, max_delay=60.0,
                                   http_status_codes=[429, 500, 502, 503, 504])
    return genai.Client(api_key=api_key, http_options=types.HttpOptions(retry_options=retry))


def explain_error(e, model: str | None = None) -> str:
    msg = str(getattr(e, "message", "") or e)
    if "API_KEY_INVALID" in str(e) or "API key not valid" in msg:
        hint = "GEMINI_API_KEY không hợp lệ."
    else:
        hint = {
            400: "Yêu cầu không hợp lệ.",
            403: "API key không có quyền dùng model này.",
            404: f"Không tìm thấy model '{model}' — chạy `python aqi_llm_analyst.py --list-models`.",
            429: "Vượt hạn mức (quota/rate limit).",
        }.get(getattr(e, "code", None), "Lỗi máy chủ Gemini." if getattr(e, "code", 0) >= 500 else "")
    return f"Gemini {getattr(e, 'code', '?')}: {hint} {msg}".strip()


def list_models() -> list[str]:
    from google.genai import errors

    client = _client()
    try:
        return [m.name.removeprefix("models/") for m in client.models.list()
                if "generateContent" in (m.supported_actions or [])]
    except errors.APIError as e:
        raise LLMError(explain_error(e)) from e


def generate_structured(system: str, parts: list[tuple[str, object]], schema: type[BaseModel],
                        model: str | None = None, temperature: float = 0.4) -> tuple[BaseModel, dict]:
    """parts: [('text', str) | ('image:<tên>', bytes PNG)]. Trả về (đối tượng schema, metadata)."""
    from google.genai import errors, types

    model = model or DEFAULT_MODEL
    fallback = os.environ.get("GEMINI_FALLBACK_MODEL") or None
    contents = [types.Part.from_text(text=v) if k == "text"
                else types.Part.from_bytes(data=v, mime_type="image/png") for k, v in parts]
    config = types.GenerateContentConfig(
        system_instruction=system, temperature=temperature,
        response_mime_type="application/json", response_schema=schema,
    )
    client = _client()  # giữ tham chiếu trong suốt lời gọi (client bị thu hồi sẽ đóng kết nối)
    models = [model] + ([fallback] if fallback and fallback != model else [])
    t0 = time.perf_counter()
    for i, m in enumerate(models):
        try:
            resp = client.models.generate_content(model=m, contents=contents, config=config)
            break
        except (errors.ServerError, errors.ClientError) as e:
            overloaded = isinstance(e, errors.ServerError) or e.code == 429
            if overloaded and i + 1 < len(models):
                continue
            raise LLMError(explain_error(e, m)) from e

    fb = resp.prompt_feedback
    if fb and fb.block_reason:
        raise LLMError(f"Gemini chặn yêu cầu: {fb.block_reason}")
    reason = resp.candidates[0].finish_reason if resp.candidates else None
    reason_name = getattr(reason, "name", str(reason))
    parsed = resp.parsed
    if parsed is None:
        try:
            parsed = schema.model_validate_json(resp.text or "")
        except Exception as e:
            raise LLMError(f"Không đọc được JSON từ Gemini (finish_reason={reason_name}): {e}") from e
    u = resp.usage_metadata
    meta = {
        "model": m,
        "duration_s": round(time.perf_counter() - t0, 1),
        "input_tokens": getattr(u, "prompt_token_count", None),
        "output_tokens": getattr(u, "candidates_token_count", None),
        "finish_reason": reason_name,
    }
    return parsed, meta


# ----------------------------------------------------------------------------- nhật ký LLM
def new_run_id(kind: str) -> str:
    return f"{datetime.now(VN_TZ):%Y%m%d-%H%M%S}-{kind}"


def write_log(entry: dict, report: dict | None = None):
    """Ghi 1 dòng vào log.jsonl (+ file báo cáo đầy đủ nếu có)."""
    os.makedirs(REPORT_DIR, exist_ok=True)
    if report is not None:
        path = os.path.join(REPORT_DIR, f"{entry['id']}.json")
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(report, fh, ensure_ascii=False, indent=1)
        entry["report_file"] = os.path.relpath(path, DATA_DIR).replace("\\", "/")
    with open(LOG_FILE, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, ensure_ascii=False) + "\n")


def read_log() -> list[dict]:
    if not os.path.exists(LOG_FILE):
        return []
    with open(LOG_FILE, encoding="utf-8") as fh:
        return [json.loads(line) for line in fh if line.strip()]
