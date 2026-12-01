"""Separate append-only API journal; original transport and model code are untouched."""
import base64
from datetime import datetime, timezone
from http.client import HTTPException
import json
import math
import os
from pathlib import Path
import threading
import time
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from uuid import uuid4

from src.jev_adapter import DECISIONS_URL, DEFAULT_MODEL
from src.stage_two_inputs import audit_json
from src.stage_two_models import ApiResponse, BudgetExhausted, MAX_API_RESPONSE_BYTES, OpenRouterTransport, _retry_seconds


class Journal:
    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()

    def write(self, **event):
        event = audit_json({"timestamp_utc": datetime.now(timezone.utc).isoformat(), **event})
        with self._lock, self.path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(event, ensure_ascii=False, allow_nan=False) + "\n")
            handle.flush()
            os.fsync(handle.fileno())


class RecordingTransport:
    """Preserve complete logical JSON requests/responses, even malformed answers."""
    def __init__(self, delegate, journal):
        self.delegate, self.journal = delegate, journal

    @property
    def pause_reason(self):
        return getattr(self.delegate, "pause_reason", "")

    def __call__(self, endpoint, body):
        exchange = uuid4().hex
        request = json.loads(json.dumps(body, ensure_ascii=False))
        self.journal.write(event="api_request", exchange_id=exchange, endpoint=endpoint, body=request)
        try:
            response = self.delegate(endpoint, body)
        except BaseException as error:
            self.journal.write(event="api_interrupted", exchange_id=exchange, error_type=type(error).__name__)
            raise
        self.journal.write(event="api_response", exchange_id=exchange, payload=response.payload,
                           audit=response.audit, error=response.error)
        return ApiResponse(response.payload, {**response.audit, "exchange_id": exchange,
                                             "request": {"endpoint": endpoint, "body": request},
                                             "response": audit_json(response.payload)}, response.error)


class AuditedJevTransport(OpenRouterTransport):
    """Same retry/budget policy, adding byte-preserving per-attempt wire logs.

    Authorization is never logged. Responses exceeding the original size limit
    are rejected and explicitly marked truncated; they are never treated as valid.
    """
    def __init__(self, api_key, journal, *, max_requests):
        super().__init__(api_key, max_requests=max_requests)
        self.journal = journal

    def __call__(self, endpoint, body):
        if endpoint != DECISIONS_URL or body.get("model") != DEFAULT_MODEL:
            raise ValueError("候選實驗固定使用原 Jev 模型與 Decisions endpoint。")
        start = time.monotonic()
        attempts, payload, error = [], {}, ""
        trace = uuid4().hex
        for attempt in range(self.retries + 1):
            slot = self._reserve()
            if slot is None:
                if attempt == 0:
                    raise BudgetExhausted(self.pause_reason or "本次請求上限已達，進度已保存。")
                break
            waiting = time.monotonic()
            if slot > waiting:
                time.sleep(slot - waiting)
            waited = time.monotonic() - waiting if slot > waiting else 0.
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            request = Request(endpoint, data=data, headers={"Content-Type": "application/json"}, method="POST")
            request.add_unredirected_header("Authorization", f"Bearer {self._key}")
            self.journal.write(event="http_request", trace_id=trace, attempt=attempt + 1,
                               endpoint=endpoint, method="POST", body_base64=base64.b64encode(data).decode(),
                               headers={"Content-Type": "application/json", "Authorization": "[REDACTED]"})
            sent = time.monotonic()
            retry_delay, status, payload, raw, headers = None, None, {}, b"", {}
            try:
                with urlopen(request, timeout=40) as response:
                    status = getattr(response, "status", 200)
                    headers = dict(getattr(response, "headers", {}) or {})
                    raw = response.read(MAX_API_RESPONSE_BYTES + 1)
                if len(raw) > MAX_API_RESPONSE_BYTES:
                    raise ValueError("Response size limit")
                payload = json.loads(raw)
                if not isinstance(payload, dict):
                    payload = {}
                    raise ValueError("Not an object")
                error = ""
            except HTTPError as exc:
                status = exc.code
                headers = dict(exc.headers or {})
                try:
                    raw = exc.read(MAX_API_RESPONSE_BYTES + 1)
                finally:
                    exc.close()
                if status in {429, 500, 502, 503, 504}:
                    retry_after = next((value for key, value in headers.items() if key.lower() == "retry-after"), "")
                    retry_delay = _retry_seconds(retry_after, attempt)
                error = f"OpenRouter HTTP {status}"
            except (OSError, HTTPException):
                error = "OpenRouter 連線失敗或逾時，請求結果不明"
            except (ValueError, TypeError, RecursionError):
                payload, error = {}, "OpenRouter 回應無法解析"
            self.journal.write(event="http_response", trace_id=trace, attempt=attempt + 1,
                               http_status=status, body_base64=base64.b64encode(raw).decode(),
                               headers={k: v for k, v in headers.items() if k.lower() not in {"authorization", "cookie", "set-cookie"}},
                               truncated=len(raw) > MAX_API_RESPONSE_BYTES, error=error)
            attempts.append({"http_status": status, "elapsed_seconds": time.monotonic() - sent,
                             "wait_seconds": waited, "retry_after_seconds": retry_delay, "error": error})
            with self._lock:
                if status in {401, 402}:
                    self._blocked = f"OpenRouter HTTP {status}，批次已暫停。"
                if retry_delay is not None and retry_delay > self.retry_wait_limit:
                    self._blocked = "服務要求的等待時間超過本次重試預算，批次已暫停。"
                elif retry_delay is not None:
                    self._next_call = max(self._next_call, time.monotonic() + retry_delay)
                if status == 429 and (attempt == self.retries or self.remaining == 0) and not self._blocked:
                    self._blocked = "OpenRouter 在本次重試預算內仍回傳 429，批次已保存並暫停。"
                stop = retry_delay is None or retry_delay > self.retry_wait_limit or attempt == self.retries or self.remaining == 0
            if stop:
                break
        usage = payload.get("usage")
        usage = usage if isinstance(usage, dict) else {}
        cost = usage.get("cost")
        cost = float(cost) if type(cost) in (int, float) and math.isfinite(cost) and cost >= 0 else None
        return ApiResponse(payload, {"trace_id": trace, "requested_model": body["model"],
                                    "model": payload.get("model") or body["model"], "request_id": payload.get("id", ""),
                                    "elapsed_seconds": time.monotonic() - start, "attempts": attempts,
                                    "wait_seconds": sum(a["wait_seconds"] for a in attempts),
                                    "usage": audit_json(usage), "cost_usd": cost,
                                    "cost_basis": "api_reported" if cost is not None else "unavailable"}, error)
