"""設備、外出、曬衣規則（DESIGN.md §6）→ C 的 Advice。

給 C：POST /api/v1/advice
    {"intent": "indoor|outing|laundry", "indoor": Measurement|null, "weather": Weather|null,
     "device_state": State|null, "preferences": {...}|null}

- 數值判定全部在這裡；C／LLM 只能轉述 recommendation 與 evidence。
- C 已在證據列出室內讀值與預報值，B 的 evidence 只補「近 30 分鐘趨勢」與「規則門檻與來源」。
- 門檻 basis：source＝有外部來源；team_default＝團隊預設，可由 preferences 覆寫，報告須說明。
"""
from __future__ import annotations

from datetime import datetime

from b_analytics.contracts import Advice, Evidence, Measurement, State, Weather

RULESET_VERSION = "rules/1.1.0"

RULES: dict[str, dict] = {
    "DK-01": {"title": "室內濕度偏高", "threshold": {"relative_humidity_pct": 60}, "basis": "source",
              "source": "US EPA《A Brief Guide to Mold, Moisture and Your Home》[7]",
              "limitation": "60% 為室內濕度參考值，不是舒適度或黴菌問題的診斷。"},
    "DK-02": {"title": "溫度上升且濕度下降的解讀",
              "threshold": {"temperature_delta_c": 0.5, "relative_humidity_delta_pct_points": -2.0},
              "basis": "source", "source": "NOAA/NWS《Dew Point vs. Humidity》[8]",
              "limitation": "溫度上升本身就會讓相對濕度下降，不能據此判定除濕機已開啟。"},
    "DK-03": {"title": "室內偏熱", "threshold": {"temperature_c": 28}, "basis": "team_default",
              "source": "團隊預設；熱舒適受多項因素影響 [4][6]",
              "limitation": "未量測風速、輻射、衣著與活動量；28 °C 為團隊預設，可依個人偏好調整。"},
    "DK-04": {"title": "目的地／時段可能降雨", "threshold": {"pop_pct": 30, "pop_pct_high": 70},
              "basis": "team_default", "source": "中央氣象署鄉鎮預報 3 小時降雨機率 [9][10]；門檻為團隊預設",
              "limitation": "降雨機率是預報，不等於實際會下雨；鄉鎮預報代表點為區公所，與實際位置可能不同。"},
    "DK-05": {"title": "室內晾衣條件", "threshold": {"relative_humidity_pct": 70}, "basis": "team_default",
              "source": "團隊預設（參考 [7] 的室內濕度建議）",
              "limitation": "不預測乾燥時間；衣物材質、厚度與通風都會影響結果。"},
    "DK-06": {"title": "外出氣溫提醒", "threshold": {"temperature_c_hot": 33, "temperature_c_cold": 15},
              "basis": "team_default", "source": "中央氣象署鄉鎮預報溫度；門檻為團隊預設",
              "limitation": "33 °C／15 °C 是團隊預設提醒門檻，不是氣象署的高溫或低溫特報標準。"},
}

DEVICE_NAMES = {"ac": "冷氣", "dehumidifier": "除濕機", "window": "窗戶"}


def rule_evidence(rule_id: str) -> Evidence:
    r = RULES[rule_id]
    th = "、".join(f"{k}={v}" for k, v in r["threshold"].items())
    return Evidence(source=f"B 規則 {rule_id}（{RULESET_VERSION}）", detail=f"{r['title']}；門檻 {th}；依據：{r['source']}。")


def device_status(state: State | None, device: str) -> str:
    """只有 confirmed 且有對應設備的操作與動作才回 on／off，其餘一律 unknown。"""
    if state is None or state.state != "confirmed" or state.operation is None:
        return "unknown"
    op = state.operation
    if op.operation_label != device or op.action is None:
        return "unknown"
    return "on" if op.action in ("on", "open") else "off"


def _indoor_problem(m: Measurement | None) -> tuple[str, str] | None:
    if m is None:
        return "missing", "沒有室內量測"
    if m.quality_flag == "invalid_range":
        return "invalid", "室內量測超出合理範圍"
    if m.quality_flag == "missing" or m.temperature_c is None or m.relative_humidity_pct is None:
        return "missing", "室內量測有缺值"
    if m.is_stale:
        return "stale", "室內量測已過期"
    return None


def _weather_problem(w: Weather | None) -> tuple[str, str] | None:
    if w is None:
        return "clarify", "沒有目的地預報，請提供行政區與目標時段"
    if w.status != "ok":
        return w.status, f"目的地預報狀態為 {w.status}"
    return None


def _fail(status: str, msg: str) -> Advice:
    return Advice(recommendation=msg + "，暫時無法提供建議。", status=status, limitations=[msg + "。"],
                  rule_version=RULESET_VERSION)


def advise(intent: str, indoor: Measurement | None = None, weather: Weather | None = None,
           device_state: State | None = None, preferences: dict | None = None,
           trend: dict | None = None, trend_note: str | None = None) -> Advice:
    pref = preferences or {}
    texts: list[str] = []
    ids: list[str] = []
    ev: list[Evidence] = []
    lim: list[str] = []

    def fire(rid: str, text: str) -> None:
        ids.append(rid)
        texts.append(text)
        ev.append(rule_evidence(rid))
        if RULES[rid]["limitation"] not in lim:
            lim.append(RULES[rid]["limitation"])

    if intent not in ("indoor", "outing", "laundry"):
        return Advice(recommendation="B 只處理室內設備、外出與曬衣建議。", status="clarify",
                      limitations=["意圖不在 B 的規則範圍。"], rule_version=RULESET_VERSION)

    if intent in ("indoor", "laundry"):
        p = _indoor_problem(indoor)
        if p:
            return _fail(*p)
    if intent in ("outing", "laundry"):
        p = _weather_problem(weather)
        if p:
            return _fail(*p)

    if trend:
        ev.append(Evidence(source="B 趨勢分析（室內量測）",
                           detail=(f"近 {trend['minutes']:g} 分鐘溫度變化 {trend['temperature_delta_c']:+.2f} °C，"
                                   f"相對濕度變化 {trend['relative_humidity_delta_pct_points']:+.2f} 個百分點。"),
                           at=trend["from"], until=trend["to"]))
    elif intent in ("indoor", "laundry"):
        lim.append(trend_note or "無法取得近 30 分鐘的量測，未判斷趨勢。")

    if intent == "indoor":
        T, RH = indoor.temperature_c, indoor.relative_humidity_pct
        rh_thr = RULES["DK-01"]["threshold"]["relative_humidity_pct"]
        t_thr = float(pref.get("comfort_temp_max", RULES["DK-03"]["threshold"]["temperature_c"]))
        dehu, ac = device_status(device_state, "dehumidifier"), device_status(device_state, "ac")
        if RH >= rh_thr:
            if dehu == "on":
                fire("DK-01", f"室內濕度 {RH:.0f}%，操作日誌顯示除濕機已開啟，可再觀察一段時間。")
            else:
                fire("DK-01", f"室內濕度 {RH:.0f}%，達 {rh_thr}% 參考值，可考慮使用除濕機或加強通風。"
                     + ("目前無法確認除濕機狀態。" if dehu == "unknown" else ""))
        if T >= t_thr:
            fire("DK-03", f"室內溫度 {T:.1f} °C，冷氣已確認開啟。" if ac == "on"
                 else f"室內溫度 {T:.1f} °C，達 {t_thr:g} °C，若覺得悶熱可考慮使用冷氣或電扇。")
        th2 = RULES["DK-02"]["threshold"]
        if trend and trend["temperature_delta_c"] >= th2["temperature_delta_c"] \
                and trend["relative_humidity_delta_pct_points"] <= th2["relative_humidity_delta_pct_points"]:
            fire("DK-02", "近期溫度上升、相對濕度下降，可能只是升溫造成的相對濕度變化，不代表除濕機已開啟。")
        if not ids:
            texts.append(f"室內 {T:.1f} °C、濕度 {RH:.0f}%，未達任何規則門檻，暫時不需要調整設備。")
            ev.append(rule_evidence("DK-01"))

    elif intent == "outing":
        pop, th4 = weather.precipitation_probability_pct, RULES["DK-04"]["threshold"]
        if pop is None:
            lim.append("這個時段沒有降雨機率預報。")
        elif pop >= th4["pop_pct_high"]:
            fire("DK-04", f"降雨機率 {pop:.0f}%，建議帶傘並預留交通時間，或改排室內行程。")
        elif pop >= th4["pop_pct"]:
            fire("DK-04", f"降雨機率 {pop:.0f}%，建議攜帶折傘。")
        t, th6 = weather.temperature_c, RULES["DK-06"]["threshold"]
        if t is not None and t >= th6["temperature_c_hot"]:
            fire("DK-06", f"預報氣溫約 {t:.0f} °C，注意防曬與補水。")
        elif t is not None and t <= th6["temperature_c_cold"]:
            fire("DK-06", f"預報氣溫約 {t:.0f} °C，建議帶外套。")
        if not ids:
            texts.append("這個時段的預報沒有達到降雨或氣溫提醒門檻，可以照常安排外出。")
            ev.append(rule_evidence("DK-04"))

    else:  # laundry
        pop = weather.precipitation_probability_pct
        rh_in, rh_out = indoor.relative_humidity_pct, weather.relative_humidity_pct
        if pop is None:
            lim.append("這個時段沒有降雨機率預報，無法判斷戶外曬衣。")
        elif pop >= RULES["DK-04"]["threshold"]["pop_pct"]:
            fire("DK-04", f"曬衣時段降雨機率 {pop:.0f}%，不建議戶外曬衣。")
        else:
            fire("DK-04", f"曬衣時段降雨機率 {pop:.0f}%，戶外曬衣可列入選項。")
        thr = RULES["DK-05"]["threshold"]["relative_humidity_pct"]
        dehu = device_status(device_state, "dehumidifier")
        if rh_in >= thr:
            fire("DK-05", f"室內濕度 {rh_in:.0f}%，除濕機已確認開啟，室內晾衣可行。" if dehu == "on"
                 else f"室內濕度 {rh_in:.0f}%，達 {thr}%，室內晾衣建議搭配除濕機或通風。")
        else:
            fire("DK-05", f"室內濕度 {rh_in:.0f}%，室內晾衣條件尚可，保持通風。")
        if rh_out is not None:
            texts.append(f"預報戶外相對濕度約 {rh_out:.0f}%。")

    return Advice(recommendation=" ".join(texts), rule_ids=ids, evidence=ev, limitations=lim, status="ok",
                  rule_version=RULESET_VERSION)


def trend_for(source, room_id: str, at: datetime, window_min: int = 30) -> tuple[dict | None, str | None]:
    """從 A 讀最近 window 的量測算趨勢。失敗不影響建議，只加限制。"""
    from datetime import timedelta
    from b_analytics.quality import trend
    from b_analytics.sources import SourceError
    try:
        rows = source.history(room_id, at - timedelta(minutes=window_min + 2), at + timedelta(seconds=1))
    except SourceError as e:
        return None, f"讀不到 A 的歷史量測（{e}），未判斷趨勢。"
    t = trend(rows, at, timedelta(minutes=window_min))
    return t, (None if t else f"近 {window_min} 分鐘的有效量測不足，未判斷趨勢。")
