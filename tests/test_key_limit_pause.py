"""A used-up key limit pauses the batch instead of turning every pair into 無法查核."""

from io import BytesIO
import json
from urllib.error import HTTPError

import pytest

from src.complete_source import KEY_LIMIT, key_limit_reached
from src.jev_adapter import DecisionError, OpenRouterJevAdapter
from src.stage_two_models import BudgetExhausted, OpenRouterTransport, StageTwoModels

LIMIT = {"error": {"message": "Key limit exceeded (total limit). Manage it using https://openrouter.ai/settings/keys",
                   "code": 403}}
MODERATION = {"error": {"message": "Input was flagged by moderation", "code": 403}}


def refuse(monkeypatch, target, payload):
    sent = []

    def urlopen(request, timeout):
        sent.append(request)
        body = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        raise HTTPError(request.full_url, 403, "Forbidden", {}, BytesIO(body))

    monkeypatch.setattr(target, urlopen)
    return sent


def test_key_limit_pauses_and_sends_nothing_more(monkeypatch):
    sent = refuse(monkeypatch, "src.stage_two_models.urlopen", LIMIT)
    transport = OpenRouterTransport("fixture", max_requests=9, min_interval=0)
    first = StageTwoModels(transport).q1("claim", "title")
    assert first["status"] == "api_error" and KEY_LIMIT in first["error"]
    assert KEY_LIMIT in transport.pause_reason
    with pytest.raises(BudgetExhausted, match=KEY_LIMIT):
        StageTwoModels(transport).llm("claim", "title")
    assert len(sent) == 1


@pytest.mark.parametrize("payload", [MODERATION, b"<html>", b"[]", {"error": "x"}, {"error": {"message": None}}])
def test_other_403_only_fails_its_own_request(monkeypatch, payload):
    sent = refuse(monkeypatch, "src.stage_two_models.urlopen", payload)
    transport = OpenRouterTransport("fixture", max_requests=9, min_interval=0)
    for _ in range(2):
        result = StageTwoModels(transport).q1("claim", "title")
        assert result["status"] == "api_error" and "HTTP 403" in result["error"]
    assert not transport.pause_reason and len(sent) == 2


@pytest.mark.parametrize("payload, stops", [(LIMIT, True), (MODERATION, False)])
def test_pasted_text_path_stops_only_for_key_limit(monkeypatch, payload, stops):
    refuse(monkeypatch, "src.jev_adapter.urlopen", payload)
    question = {"type": "choice"}
    with pytest.raises(DecisionError) as failure:
        OpenRouterJevAdapter("fixture")._ask({}, "title_relevance", question)
    assert failure.value.stop_batch is stops


def test_key_limit_needs_status_403():
    assert key_limit_reached(403, LIMIT)
    assert not key_limit_reached(400, LIMIT)
