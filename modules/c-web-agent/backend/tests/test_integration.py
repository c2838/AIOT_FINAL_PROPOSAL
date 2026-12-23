from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr, ValidationError

from app.config import Settings
from app.main import create_app
from app.models import Chat, TAIPEI, now
from app.providers.real import RealProvider
from app.services.runtime import Runtime
from demo_stack import stack
from verify_real import health, isolated_checks, chats


@pytest.mark.parametrize("hours,expected", [("", {}), ("336", {"since_hours": "336"}), ("0.5", {"since_hours": "0.5"})])
def test_event_window(monkeypatch, hours, expected):
    monkeypatch.setenv("B_EVENTS_SINCE_HOURS", hours)
    provider = RealProvider(Settings.load())
    with patch.object(provider, "call", return_value=[]) as call:
        provider.events("room-01")
        assert call.call_args.kwargs["params"] == {"room_id": "room-01", **expected}


@pytest.mark.parametrize("hours", ["0", "-1", "721", "NaN"])
def test_event_window_limits(hours):
    with pytest.raises(ValidationError):
        Settings(b_events_since_hours=hours)


@pytest.mark.parametrize("intent,question,rule", [
    ("outing", "明天下午去台中市西區適合嗎？", "OUT-RAIN"),
    ("laundry", "明天下午台中市西區適合曬衣嗎？", "DRY-RAIN-RH"),
])
def test_two_turn_context_with_unchanged_form(tmp_path, intent, question, rule):
    runtime = Runtime(Settings(mock_db=tmp_path / "context.sqlite"))
    form = dict(session_id="a", location_id="臺北市信義區", target_time=now())
    with patch.object(runtime.provider, "weather", wraps=runtime.provider.weather) as weather:
        first = runtime.agent.chat(Chat(message=question, **form))
        q1 = weather.call_args.args[0]
        second = runtime.agent.chat(Chat(message="那還有什麼要注意的？", **form))
        assert weather.call_count == 2 and weather.call_args.args[0] == q1
        assert q1.location_id == "臺中市西區" and q1.target_time.astimezone(TAIPEI).hour == 15
        assert first.intent == second.intent == intent and second.rule_ids == [rule]
        assert first.status == second.status == "ok"
        runtime.agent.chat(Chat(message="那晚上呢？", session_id="a"))
        q2 = weather.call_args.args[0]
        assert q2.target_time == q1.target_time + timedelta(hours=4)
        runtime.agent.chat(Chat(message="改成臺中市南區呢？", session_id="a"))
        q3 = weather.call_args.args[0]
        assert q3.target_time == q2.target_time and q3.location_id == "臺中市南區"


def test_session_room_and_scenario_are_isolated(tmp_path):
    with TestClient(create_app(Settings(mock_db=tmp_path / "a.sqlite"))) as api:
        def ask(text, **changes):
            return api.post("/api/chat", json={"session_id": "s", "message": text, **changes}).json()
        assert ask("明天下午去臺中市西區")["status"] == "ok"
        for fields in ({"session_id": "other"}, {"room_id": "room-02"}, {"scenario": "stale"}):
            assert ask("要帶傘嗎？", **fields)["status"] == "clarify"
        assert ask("那呢？", location_id="臺中市南區")["evidence"][0]["detail"].startswith("臺中市南區")


requires_stack = pytest.mark.skipif(
    not all((Path(__file__).resolve().parents[3] / name).is_dir() for name in ("a-data", "b-analytics")),
    reason="需要完整 integration/demo 目錄",
)


@requires_stack
def test_gemini_timeout_falls_back_with_real_rules():
    with stack() as (cfg, c, folder):
        runtime = Runtime(cfg.model_copy(update={"agent_mode": "gemini", "gemini_api_key": SecretStr("fake")}))
        with patch("app.agent.service.generate", side_effect=TimeoutError("sensitive")):
            reply = runtime.agent.chat(Chat(session_id="demo", message="明天下午去臺中市西區"))
            follow = runtime.agent.chat(Chat(session_id="demo", message="那呢？"))
        for r in (reply, follow):
            assert r.agent_mode == "template" and r.data_mode == "real" and r.status == "ok"
            assert "TimeoutError" in r.agent_error and "sensitive" not in r.agent_error
            assert r.intent == "outing" and r.rule_ids == ["DK-04"] and r.rule_version.startswith("rules/")
            assert any("臺中市西區" in e.detail for e in r.evidence)


@requires_stack
def test_real_http_stack():
    with stack() as (cfg, c, folder), httpx.Client(trust_env=False, timeout=10) as client:
        info = health(client, cfg, c, "template")
        isolated_checks(client, c, info, True)
        chats(client, c, "template", True)
        unrelated = client.post(c + "/api/chat", json={"session_id": "poem", "message": "對酒當歌，人生幾何"})
        unrelated.raise_for_status()
        body = unrelated.json()
        assert (body["data_mode"], body["intent"], body["status"]) == ("real", "unknown", "clarify")
        assert not body["tools_used"] and not body["evidence"] and not body["rule_ids"]
        chat = client.post(c + "/api/chat", json={"session_id":"old","message":"房間濕度","room_id":"room-02"}).json()
        assert chat["status"] == "stale" and not chat["rule_ids"]
        assert "已過期" in chat["evidence"][0]["source"]
        assert client.get(c + "/api/indoor/latest", params={"room_id":"missing"}).status_code == 404
    assert not folder.exists()
