import re
from collections import OrderedDict, deque
from threading import Lock
from datetime import timedelta
from app.models import TAIPEI, Query, now
from app.models.chat import ChatIntent

# Recognize a destination separately from a request for outing advice.
DISTRICT = r"[臺新桃基竹苗彰南雲嘉屏宜花澎金連高][\u4e00-\u9fff]{1,2}?[市縣][\u4e00-\u9fff]{1,4}?[區鄉鎮市]"
SLOTS = {"上午": 9, "早上": 9, "中午": 12, "下午": 15, "晚上": 19}
INTENTS = (
    ("laundry", re.compile(r"[曬晒晾](?:乾|衣|被|毛巾)|衣服.{0,8}[曬晒晾]")),
    ("events", re.compile(r"候選事件|待確認事件|待回覆|待回饋|事件(?:列表|清單|回饋|詢問)|^(?:有沒有|有哪些|查看|查詢)?事件(?:嗎|呢)?$")),
    ("state", re.compile(r"設備狀態|(?:冷氣|除濕機|窗戶|設備)(?:現在|目前)?還?(?:狀態|有沒有開|有開|已開啟|開著|關了|是否開啟)")),
    ("outing", re.compile(r"外出|出門|帶(?:雨)?傘|天氣|下雨|降雨|氣象|戶外(?:溫度|濕度|氣溫)")),
    ("indoor", re.compile(r"除濕|冷氣|濕度|溫度|開窗|室內環境|房間(?:環境|悶|熱|冷)|^(?:房間|室內)$")),
)

KNOWN_INTENTS = {key for key, _ in INTENTS}
TIME_SLOT = "|".join(SLOTS)
PERIOD = rf"(?:(?:今天|明天)(?:{TIME_SLOT})?|{TIME_SLOT}|現在|此刻)"
DESTINATION = re.compile(
    rf"(?:請問)?(?:我)?{PERIOD}?(?:想|要|適合|可以)?去{DISTRICT}(?:適合嗎|可以嗎|好嗎|嗎)?"
)

# Require a complete follow-up, not just a prefix like 那 or a date anywhere in the text.
FOLLOW_UP = re.compile(
    r"那呢|還有呢|為什麼|那?(?:還有)?什麼(?:需要|要)?注意的?(?:嗎|呢)?|"
    r"那?還?(?:需要|要)準備什麼|那?還有(?:其他)?(?:建議|注意事項)(?:嗎|呢)?"
)
SLOT_REPLY = re.compile(
    r"(?:那麼?)?(?:改成|換成|改到|換到|在|是)?"
    rf"(?:{PERIOD}(?:在?{DISTRICT})?|{DISTRICT}{PERIOD}?)(?:呢|可以嗎|適合嗎)?"
)


def classify(text, prior) -> ChatIntent:
    for intent, pattern in INTENTS:
        if pattern.search(text):
            return intent
    if DESTINATION.fullmatch(text):
        return "outing"
    previous = prior.get("intent")
    if previous in ("outing", "laundry") and SLOT_REPLY.fullmatch(text):
        return previous
    if FOLLOW_UP.fullmatch(text) and previous in KNOWN_INTENTS:
        return previous
    return "unknown"


class Sessions:
    def __init__(self):
        self.items = OrderedDict()
        self.lock = Lock()

    def previous(self, key):
        with self.lock:
            if key not in self.items:
                return []
            self.items.move_to_end(key)
            return list(self.items[key])

    def remember(self, key, turn):
        with self.lock:
            self.items.setdefault(key, deque(maxlen=4)).append(turn)
            self.items.move_to_end(key)
            if len(self.items) > 128:
                self.items.popitem(last=False)


def resolve(req, history):
    prior = history[-1] if history else {}
    msg = re.sub(r"[\s，,。！？!?]+", "", req.message.replace("台", "臺"))
    intent = classify(msg, prior)
    match = re.search(DISTRICT, msg)
    # The dashboard resends unchanged controls. A previous text override still applies.
    place = req.location_id if req.location_id != prior.get("location_filter") else None
    location = match[0] if match else place or prior.get("location")
    target = req.target_time if req.target_time != prior.get("time_filter") else None
    previous = prior.get("target")
    local = now().astimezone(TAIPEI)
    slot = next((hr for word, hr in SLOTS.items() if word in msg), None)
    if slot is not None:
        day = target or previous or local
        if "今天" in msg or "明天" in msg:
            day = local + timedelta(days=int("明天" in msg))
        target = day.astimezone(TAIPEI).replace(hour=slot, minute=0, second=0, microsecond=0)
    elif "現在" in msg or "此刻" in msg:
        target = local
    elif "明天" in msg or "今天" in msg:
        clock = target or previous
        if clock:
            day = local + timedelta(days=int("明天" in msg))
            target = clock.astimezone(TAIPEI).replace(year=day.year, month=day.month, day=day.day)
    elif not target:
        target = previous
    return intent, Query(room_id=req.room_id, location_id=location, target_time=target, scenario=req.scenario)
