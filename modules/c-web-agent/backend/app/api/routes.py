from datetime import timedelta
from fastapi import APIRouter, Query as Param
from pydantic import BaseModel
from app.models import (Ask, Chat, ErrorEnvelope, Event, Feedback, Health,
    Id, Measurement, Query, Reply, Scenario, SystemStatus, Time, Weather, now)
from app.models.chat import ChatResponse
from app.providers.interfaces import Problem
from app.services.queries import forecast, reading


class ReplayInfo(BaseModel):
    source_start: Time
    source_end: Time
    featured_event_id: str


class ServiceStatus(SystemStatus):
    source_label: str
    events_since_hours: float | None
    replay: ReplayInfo | None = None


def routes(rt, *, replay: ReplayInfo | None = None):
    router = APIRouter(prefix="/api", responses={n:{"model":ErrorEnvelope} for n in (404, 409, 422, 502, 503)})
    p = rt.provider

    @router.get("/health")
    def health() -> Health:
        return Health()

    @router.get("/system/status", response_model_exclude_unset=True)
    def status() -> ServiceStatus:
        return ServiceStatus(**({"replay": replay} if replay else {}), source_label=rt.cfg.source_label,
            events_since_hours=rt.cfg.b_events_since_hours if rt.cfg.data_mode == "real" else None,
            data_mode=rt.cfg.data_mode, agent_mode=rt.cfg.active_agent,
            model=rt.cfg.gemini_model if rt.cfg.active_agent == "gemini" else None)

    @router.post("/chat")
    def chat(data: Chat) -> ChatResponse:
        return rt.agent.chat(data)

    @router.get("/indoor/latest")
    def indoor(room_id: Id, scenario: Scenario = "normal") -> Measurement:
        return reading(p, rt.cfg, Query(room_id=room_id, scenario=scenario))

    @router.get("/indoor/history")
    def history(room_id: Id, start: Time | None = Param(None, alias="from"), to: Time | None = None, scenario: Scenario = "normal") -> list[Measurement]:
        end = to or now()
        start = start or end-timedelta(hours=1)
        if not timedelta(0) < end-start <= timedelta(days=1):
            raise Problem("invalid", "查詢區間限一天以內。", 422)
        return p.history(Query(room_id=room_id, scenario=scenario), start, end)

    @router.get("/weather/forecast")
    def weather(location_id: Id, target_time: Time, scenario: Scenario = "normal") -> Weather:
        result = forecast(p, Query(location_id=location_id, target_time=target_time, scenario=scenario), rt.cfg)
        if rt.cfg.data_mode == "real" and rt.cfg.source_profile != "unspecified":
            return result.model_copy(update={"source": (rt.cfg.source_label + " · " + result.source)[:100]})
        return result

    @router.get("/events")
    def events(room_id: Id) -> list[Event]:
        return p.events(room_id)

    @router.get("/events/{event_id}")
    def event(event_id: Id) -> Event:
        return p.event(event_id)

    @router.post("/feedback", status_code=201)
    def ask(data: Ask) -> Feedback:
        return p.ask(data)

    @router.get("/feedback")
    def feedback_list(event_id: Id) -> list[Feedback]:
        return p.feedback_list(event_id)

    @router.get("/feedback/{feedback_id}")
    def feedback(feedback_id: Id) -> Feedback:
        return p.feedback(feedback_id)

    @router.put("/feedback/{feedback_id}")
    def reply(feedback_id: Id, data: Reply) -> Feedback:
        return p.reply(feedback_id, data)

    @router.get("/feedback/{feedback_id}/history")
    def revisions(feedback_id: Id) -> list[Feedback]:
        return p.revisions(feedback_id)

    return router
