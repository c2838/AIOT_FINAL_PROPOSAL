"""Offline routing checks. A configured Gemini key here is a dummy, never sent."""
from datetime import timedelta
from unittest.mock import Mock, patch

import pytest
from fastapi.testclient import TestClient

from app.agent.service import Agent
from app.config import Settings
from app.main import create_app
from app.models import Chat, TAIPEI, now
from app.services.runtime import Runtime

OUTING = "明天下午去臺中市西區適合嗎？"
POEM = "對酒當歌，人生幾何"


def assert_unknown(body):
    assert (body["intent"], body["status"]) == ("unknown", "clarify")
    assert body["agent_mode"] == "template" and body["agent_error"] is None
    assert body["evidence"] == body["tools_used"] == body["rule_ids"] == []
    assert body["rule_version"] is None
    assert all(word in body["answer"] for word in ("室內", "外出", "曬衣", "候選事件", "描述"))


@pytest.mark.parametrize("mode,key", [
    ("template", ""), ("gemini", "offline"), ("gemini", ""), ("auto", "offline"), ("auto", ""),
])
def test_unknown_bypasses_model_and_every_provider(mode, key):
    cfg = Settings(data_mode="real", agent_mode=mode, gemini_api_key=key)
    provider = Mock()
    agent = Agent(cfg, provider)
    with patch("app.agent.service.generate") as generate, patch("app.agent.service.ToolRun") as tools:
        result = agent.chat(Chat(session_id="first", message=POEM, location_id="臺中市西區", target_time=now()))
    assert_unknown(result.model_dump())
    assert result.data_mode == "real"
    generate.assert_not_called()
    tools.assert_not_called()
    assert not provider.mock_calls
    assert agent.sessions.previous(("first", "room-01", "normal")) == []


@pytest.mark.parametrize("text", [
    POEM, "幫我寫一首愛情詩", "今天心情很好", "隨便聊聊", "我要去吃飯了", "我去買衣服",
    "我昨天去臺中市西區", "那明天要去唱歌呢？", "那你會寫詩嗎？", "下午去散步聽音樂", "候選人政見", "那臺中市西區有什麼美食？",
])
def test_off_topic_never_inherits_or_corrupts_context(tmp_path, text):
    rt = Runtime(Settings(mock_db=tmp_path / "test.sqlite", agent_mode="template"))

    def ask(message):
        return rt.agent.chat(Chat(session_id="test", message=message))

    assert_unknown(ask(text).model_dump())
    with patch.object(rt.provider, "weather", wraps=rt.provider.weather) as weather:
        assert ask(OUTING).status == "ok"
        original = weather.call_args.args[0]
        with patch("app.agent.service.ToolRun") as tools:
            assert_unknown(ask(text).model_dump())
            tools.assert_not_called()
        assert len(rt.agent.sessions.previous(("test", "room-01", "normal"))) == 1
        follow = ask("那還有什麼要注意的？")
        assert (follow.intent, follow.status) == ("outing", "ok")
        assert weather.call_args.args[0] == original
        assert ask("那晚上呢？").intent == "outing"
        evening = weather.call_args.args[0]
        assert evening.location_id == original.location_id == "臺中市西區"
        assert original.target_time.astimezone(TAIPEI).hour == 15
        assert evening.target_time == original.target_time + timedelta(hours=4)
        assert ask("我房間濕度多少？").intent == "indoor"


@pytest.mark.parametrize("text,intent,status", [
    ("我房間濕度多少？", "indoor", "ok"),
    ("需要開除濕機嗎？", "indoor", "ok"),
    ("冷氣目前有開嗎？", "state", "ok"),
    (OUTING, "outing", "ok"),
    ("明天下午會下雨嗎？", "outing", "clarify"),
    ("臺中市西區會下雨嗎？", "outing", "clarify"),
    ("下午適合曬衣服嗎？", "laundry", "clarify"),
    ("有沒有待確認的候選事件？", "events", "ok"),
    ("那還有什麼要注意的？", "unknown", "clarify"),
    ("那晚上呢？", "unknown", "clarify"),
    ("臺中市西區", "unknown", "clarify"),
])
def test_first_turn(tmp_path, text, intent, status):
    agent = Runtime(Settings(mock_db=tmp_path / "first.sqlite")).agent
    result = agent.chat(Chat(session_id="new", message=text))
    assert (result.intent, result.status) == (intent, status)
    if status == "clarify":
        assert result.tools_used == []


def test_api_clarification_and_room_isolation(tmp_path):
    cfg = Settings(mock_db=tmp_path / "api.sqlite", agent_mode="template")
    with TestClient(create_app(cfg)) as client:
        def ask(text, room="room-01"):
            r = client.post("/api/chat", json={"session_id": "s", "room_id": room, "message": text})
            assert r.status_code == 200
            return r.json()

        assert_unknown(ask(POEM))
        missing = ask("明天下午會下雨嗎？")
        assert missing["intent"] == "outing" and "行政區" in missing["answer"]
        assert_unknown(ask("今天心情很好"))
        assert_unknown(ask("臺中市西區", room="room-02"))
        completed = ask("臺中市西區")
        assert completed["intent"] == "outing" and completed["status"] == "ok"
        assert "臺中市西區" in completed["evidence"][0]["detail"]
        schema = client.get("/openapi.json").json()["components"]["schemas"]["ChatResponse"]
        assert "unknown" in schema["properties"]["intent"]["enum"]


def test_unknown_not_forwarded_to_next_gemini_turn(tmp_path):
    cfg = Settings(mock_db=tmp_path / "gemini.sqlite", agent_mode="gemini", gemini_api_key="offline")
    agent = Runtime(cfg).agent

    def fake_generate(settings, req, history, run, intent):
        return intent, run.finish(intent)

    with patch("app.agent.service.generate", side_effect=fake_generate) as generate:
        def ask(text):
            return agent.chat(Chat(session_id="s", message=text))

        assert ask(OUTING).agent_mode == "gemini"
        assert_unknown(ask(POEM).model_dump())
        assert generate.call_count == 1
        follow = ask("那晚上呢？")
        assert (follow.agent_mode, follow.intent, follow.status) == ("gemini", "outing", "ok")
        assert generate.call_count == 2
        assert [turn["question"] for turn in generate.call_args.args[2]] == [OUTING]
