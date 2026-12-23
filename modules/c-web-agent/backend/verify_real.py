"""Windows: python backend/verify_real.py [--gemini] [--serve | --existing C_URL]."""
import argparse
from datetime import timedelta
from uuid import uuid4

import httpx

from app.config import Settings
from app.models import now, utc_string


def check(ok, message):
    if not ok:
        raise SystemExit("FAIL · " + message)


def health(client, cfg, c, mode):
    a, b = cfg.a_api_base_url.rstrip("/"), cfg.b_api_base_url.rstrip("/")
    check(a and b, "需指定 A_API_BASE_URL 及 B_API_BASE_URL")
    print(f"A={a} B={b} C={c}", flush=True)
    for prefix, base in (("A_", a), ("B_", b)):
        routes = client.get(base + "/openapi.json").raise_for_status().json()["paths"]
        for key, path in cfg.paths.items():
            if not key.startswith(prefix):
                continue
            path = path.replace("{id}", "{event_id}" if prefix == "B_" else "{feedback_id}")
            methods = {"A_FEEDBACK_CREATE_PATH": ("post",), "A_FEEDBACK_ITEM_PATH": ("get", "put"),
                       "B_ADVICE_PATH": ("post",)}.get(key, ("get",))
            check(all(m in routes.get(path, {}) for m in methods), f"{key} {path} 未掛載或方法不符")
    latest = client.get(a + cfg.paths["A_INDOOR_PATH"], params={"room_id": "room-01"}).raise_for_status().json()
    check(latest and latest["room_id"] == "room-01", "A room-01 無量測")
    info = client.get(b + "/api/v1/health").raise_for_status().json()
    check(info["status"] == "ok", "B health")
    print("B", info["a_source"], info["event_sink"], "worker_error", bool(info["worker"]["last_error"]),
          "sync_pending", info["event_sync"]["versions_pending"])
    check(client.get(c + "/api/health").raise_for_status().json()["status"] == "ok", "C health")
    status = client.get(c + "/api/system/status").raise_for_status().json()
    print("C", status)
    check((status["data_mode"], status["agent_mode"]) == ("real", mode), "C 模式不符")
    if mode == "gemini":
        check(status["model"] == cfg.gemini_model, "Gemini 模型與驗收設定不同")
    check(status.get("source_label") == cfg.source_label, "C 的來源標示與驗收設定不同")
    check(status.get("events_since_hours") == cfg.b_events_since_hours, "事件回查設定不同")
    return info


def chats(client, c, mode, fixture):
    session = uuid4().hex
    weather = {"get_weather_forecast"}
    indoor = {"get_indoor_readings", "get_confirmed_device_state"}
    expected = {"indoor": ["DK-01"], "outing": ["DK-04"], "laundry": ["DK-04", "DK-05"]}
    target = now() + timedelta(hours=3)
    for question, intent, tools, fields in [
        ("去臺中市西區適合外出嗎？", "outing", weather, {"target_time": utc_string(target)}),
        ("那還需要準備什麼？", "outing", weather, {}),
        ("那適合曬衣服嗎？", "laundry", indoor | weather, {}),
        ("我房間適合開除濕機嗎？", "indoor", indoor, {}),
    ]:
        response = client.post(c + "/api/chat", json={"message": question, "session_id": session, **fields})
        r = response.raise_for_status().json()
        print(question, r["agent_mode"], r["status"], r["rule_version"], r["rule_ids"],
              r["latency_ms"], "ms", r["agent_error"] or "", flush=True)
        check(response.headers["X-Data-Mode"] == r["data_mode"] == "real" and r["agent_mode"] == mode
              and not r["agent_error"] and r["status"] == "ok" and r["intent"] == intent, "回答模式、狀態或意圖")
        used = {t["name"] for t in r["tools_used"] if t["status"] == "ok"}
        check(tools | {"get_lifestyle_advice"} <= used, "工具缺漏")
        evidence = r["evidence"]
        check(r["answer"].strip() and r["rule_version"] and isinstance(r["rule_ids"], list)
              and any("B 規則" in e["source"] for e in evidence), "答案或 B 規則證據缺漏")
        if fixture:
            check(r["rule_ids"] == expected[intent] and all("合成測試" in e["source"] for e in evidence),
                  "測試規則或來源標記不符")
        if weather <= tools:
            check(any("臺中市西區" in e["detail"] and e["at"] <= utc_string(target) < e["until"]
                      for e in evidence if e["at"] and e["until"]), "地點或目標時間未沿用")
        if indoor <= tools:
            check(any("room-01" in e["detail"] and e["at"] for e in evidence), "缺室內證據")


def isolated_checks(client, c, info, write_feedback):
    api = c + "/api"
    room = {"room_id": "room-01"}
    check(info["event_sync"]["events_synced"] > 0 and not info["event_sync"]["versions_pending"], "B → A 同步")
    latest = client.get(api + "/indoor/latest", params=room).raise_for_status().json()
    history = client.get(api + "/indoor/history", params=room).raise_for_status().json()
    check(not latest["is_stale"] and latest in history, "最新與歷史量測")
    forecast = client.get(api + "/weather/forecast", params={
        "location_id":"臺中市西區", "target_time":utc_string(now() + timedelta(hours=3))
    }).raise_for_status().json()
    check(forecast["status"] == "ok" and forecast["precipitation_probability_pct"] == 60
          and "合成測試" in forecast["source"], "預報來源與降雨機率")
    old = client.get(api + "/indoor/latest", params={"room_id": "room-02"}).raise_for_status().json()
    check(old["is_stale"], "A 過期旗標")
    events = client.get(api + "/events", params=room).raise_for_status().json()
    check(events, "無候選事件")
    event = events[0]
    eid = event["event_id"]
    check(client.get(api + "/events/" + eid).raise_for_status().json() == event, "事件明細")
    if not write_feedback:
        return
    url = api + "/feedback"
    t = now()
    ask = {"feedback_id": uuid4().hex, "event_id": eid, "asked_at": utc_string(t),
           "expires_at": utc_string(t + timedelta(minutes=15))}
    item = url + "/" + ask["feedback_id"]
    for _ in range(2):
        check(client.post(url, json=ask).raise_for_status().json()["feedback_version"] == 1, "詢問重送")
    reply = {"feedback_version": 1, "status": "confirmed", "operation_label": "ac", "replied_at": utc_string(now())}
    for _ in range(2):
        check(client.put(item, json=reply).raise_for_status().json()["feedback_version"] == 2, "回覆重送")
    reply["operation_label"] = "mixed"
    check(client.put(item, json=reply).status_code == 409, "舊版本衝突")
    reply["feedback_version"] = 2
    saved = client.put(item, json=reply).raise_for_status().json()
    check(client.get(item).raise_for_status().json() == saved and
          client.get(url, params={"event_id": eid}).raise_for_status().json() == [saved], "回饋列表或明細")
    versions = client.get(item + "/history").raise_for_status().json()
    check([(v["feedback_version"], v["operation_label"]) for v in versions] ==
          [(1, None), (2, "ac"), (3, "mixed")], "更正歷史")
    print("事件同步、詢問與回覆重送、409、更正 v1 → v3 OK")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--gemini", action="store_true", help="呼叫 Google，拒絕模板降級")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--serve", action="store_true", help="保留合成事件供網頁操作")
    group.add_argument("--existing", metavar="C_URL", help="只查詢既有整合服務，不寫回饋")
    args = parser.parse_args()
    mode = "gemini" if args.gemini else "template"
    with httpx.Client(timeout=180, trust_env=False) as client:
        if args.existing:
            c = args.existing.rstrip("/")
            health(client, Settings.load(), c, mode)
            chats(client, c, mode, False)
        else:
            from demo_stack import stack
            print("獨立資料庫 · 合成量測與預報 · 非即時感測或 CWA Live")
            with stack(args.gemini, args.serve) as (cfg, c, folder):
                info = health(client, cfg, c, mode)
                isolated_checks(client, c, info, not args.serve)
                chats(client, c, mode, True)
                if args.serve:
                    print("開啟", c, "· Ctrl+C 關閉並清除本次臨時資料", flush=True)
                    import time
                    while True:
                        time.sleep(1)
    print("PASS · RealProvider +", mode, "·", "既有服務" if args.existing else "合成資料")


if __name__ == "__main__":
    try:
        main()
    except httpx.HTTPError as exc:
        raise SystemExit(f"FAIL · {type(exc).__name__} {exc.request.url.path}") from None
    except KeyboardInterrupt:
        pass
