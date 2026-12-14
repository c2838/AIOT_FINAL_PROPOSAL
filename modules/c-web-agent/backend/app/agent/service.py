from time import monotonic
import logging
from app.agent.context import Sessions, resolve
from app.agent.gemini import generate, AgentFailure
from app.agent.tools import ToolRun
from app.models.chat import ChatResponse


UNKNOWN_ANSWER = """我目前無法辨識你想詢問的情境。我可以協助你：

1. 查看室內溫濕度，提供設備使用建議
2. 查詢外出天氣與攜傘建議
3. 評估室內或戶外曬衣條件
4. 查看候選事件、設備狀態與操作回饋

請換個方式描述你的問題，例如「明天下午去臺中市西區需要帶傘嗎？」"""


class Agent:
    def __init__(self, settings, provider):
        self.cfg, self.provider = settings, provider
        self.sessions = Sessions()

    def chat(self, req):
        start = monotonic()
        key = (req.session_id, req.room_id, req.scenario)
        history = self.sessions.previous(key)
        intent, q = resolve(req, history)
        if intent == "unknown":
            # A local clarification must not reach the model, tools, or future model history.
            return ChatResponse(intent="unknown", status="clarify", answer=UNKNOWN_ANSWER,
                                agent_mode="template", data_mode=self.cfg.data_mode,
                                latency_ms=round((monotonic() - start) * 1000))
        run = ToolRun(self.provider, self.cfg, q)
        mode, error = self.cfg.active_agent, None
        if mode == "gemini":
            try:
                intent, result = generate(self.cfg, req, history, run, intent)
            except Exception as exc:
                # Only a known internal message or SDK error class/status leaves this boundary.
                detail = str(exc) if isinstance(exc, AgentFailure) else type(exc).__name__
                code = getattr(exc, "code", None)
                error = f"Gemini 回覆降級：{detail}" + (f" (HTTP {code})" if isinstance(code, int) else "")
                mode = "template"
                previous_traces = list(run.traces)
                run = ToolRun(self.provider, self.cfg, q)
                result = run.finish(intent)
                run.traces[:0] = previous_traces
        else:
            if self.cfg.agent_mode == "gemini":
                error = "Gemini 未啟用：缺少 API 金鑰，使用模板。"
            result = run.finish(intent)
        if self.cfg.data_mode == "real" and self.cfg.source_profile != "unspecified":
            result = result.model_copy(update={"limitations": [
                self.cfg.source_label + "，僅供演示，非即時觀測。", *result.limitations]})
            run.evidence = [e.model_copy(update={"source": self.cfg.source_label + " · " + e.source})
                            for e in run.evidence]
        self.sessions.remember(key, {"question":req.message, "answer":result.recommendation[:600],
            "intent":intent, "location":q.location_id, "target":q.target_time,
            "location_filter":req.location_id, "time_filter":req.target_time})
        msg = ChatResponse(intent=intent, status=result.status, answer=result.recommendation, evidence=run.evidence,
            tools_used=run.traces, limitations=result.limitations, rule_ids=result.rule_ids, rule_version=result.rule_version,
            agent_mode=mode, data_mode=self.cfg.data_mode, agent_error=error, latency_ms=round((monotonic()-start)*1000))
        logging.getLogger("uvicorn.error").info("chat intent=%s status=%s mode=%s ms=%d tools=%s", intent, msg.status,
            mode, msg.latency_ms, [(t.name,t.status,t.latency_ms) for t in run.traces])
        return msg
