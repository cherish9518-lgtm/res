#!/usr/bin/env python3
"""네이버 예약 빈자리 확인 → 텔레그램 알림.

정해 둔 기간·요일·시간 조건에 맞는 날짜의 예약 상태를 10분마다 조회하고,
직전에는 마감이었는데 지금은 예약할 수 있는 날짜만 알린다. 표준 라이브러리만 쓴다.

GitHub Actions에서 --loop 로 실행한다. 한 번 켜지면 5시간 30분 동안 계속 돌면서
10분마다 네이버를 확인하고, 그 사이에는 텔레그램 명령을 기다렸다가 바로 답한다.
끝날 때 다음 실행을 스스로 이어 준다 (.github/workflows/check.yml).

조건은 텔레그램에서 봇에게 보내서 바꾼다 (한 번 정하면 바꿀 때까지 유지):
  /period 12/28~1/10 · /days 금토일 · /time 18~22 · /status · /stop · /resume · /help

실행:
  python3 check.py --loop     # 계속 돌기 (LOOP_MINUTES 분 동안, CHECK_INTERVAL_MIN 분 간격)
  python3 check.py            # 한 번만: 명령 확인 + 예약 확인 + 알림 + 상태 저장
  python3 check.py --dry-run  # 예약 확인만 (텔레그램·저장 안 함)
  DEBUG=1 python3 check.py    # 네이버 응답 원문도 출력
"""
import http.client
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

KST = timezone(timedelta(hours=9))

# ── 감시 대상 (예약 페이지 주소의 숫자 세 개) ──────────────────────────────
BUSINESS_TYPE_ID = int(os.environ.get("NAVER_BUSINESS_TYPE_ID") or 13)
BUSINESS_ID = os.environ.get("NAVER_BUSINESS_ID") or "1785744"
BIZ_ITEM_ID = os.environ.get("NAVER_BIZ_ITEM_ID") or "8253537"
# 기간 기본값. 텔레그램에서 "기간 …"을 보내면 그 값이 state.json에 저장돼 이 값보다 우선한다.
WATCH_START = os.environ.get("WATCH_START") or "2026-12-01"
WATCH_END = os.environ.get("WATCH_END") or "2027-01-31"

STATE_FILE = Path(os.environ.get("STATE_FILE") or "state.json")
DEBUG = bool(os.environ.get("DEBUG"))

BOOKING_URL = (
    f"https://m.booking.naver.com/booking/{BUSINESS_TYPE_ID}"
    f"/bizes/{BUSINESS_ID}/items/{BIZ_ITEM_ID}"
)
GRAPHQL_URL = "https://m.booking.naver.com/graphql"
HEADERS = {
    "Content-Type": "application/json",
    "Accept": "application/json",
    "User-Agent": "Mozilla/5.0",
    "Referer": BOOKING_URL,
}

HOURLY_PAUSE_SEC = 0.7       # 날짜별 조회 사이 간격
MAX_SPAN_DAYS = 62           # 한 번에 볼 수 있는 기간 상한 (오늘부터 며칠)
BACKOFF_MINUTES = 30         # 요청 제한에 걸리면 쉬는 시간
FAIL_NOTIFY_AFTER = 6        # 연속 실패가 이 횟수가 되면 한 번 알림 (10분 간격이면 1시간)

RATE_LIMIT_MARKERS = ("toomanyrequests", "too many requests", "rate limit", "ratelimit")
WEEKDAYS = "월화수목금토일"
STATS = {"watch_days": 0, "sale_days": 0}   # 마지막 조회의 대상 일수·판매일 수 (요약 메시지용)
LAST_CHECK = {"at": None}    # 이 프로세스에서 마지막으로 네이버 확인에 성공한 시각

LOOP_MINUTES = float(os.environ.get("LOOP_MINUTES") or 330)          # --loop 한 번의 길이
CHECK_INTERVAL_MIN = float(os.environ.get("CHECK_INTERVAL_MIN") or 10)  # 네이버 확인 간격
LONG_POLL_SEC = 25           # 텔레그램 명령을 기다리는 한 번의 길이
STATE_PUSH_CMD = os.environ.get("STATE_PUSH_CMD") or ""   # 상태가 바뀌면 실행할 명령 (저장소에 기록)


class NaverError(Exception):
    """조회 실패 (연결·응답 형식·GraphQL 오류)."""


class RateLimited(NaverError):
    """네이버가 요청을 제한함. 잠시 쉬어야 한다."""


class QueryRejected(NaverError):
    """네이버가 조회 항목을 받아들이지 않음. 더 단순한 조회로 다시 해 볼 만하다."""


class NotifyError(Exception):
    """텔레그램 발송 실패."""


def log(msg: str) -> None:
    print(msg, flush=True)


# ── HTTP ─────────────────────────────────────────────────────────────────
def http_post(url: str, body: bytes, headers: dict, timeout: int = 20):
    """POST 한 번. (상태 코드, 본문 문자열)을 돌려준다. 테스트에서 바꿔 끼운다."""
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace")


def looks_rate_limited(text: str) -> bool:
    low = (text or "").lower()
    return any(m in low for m in RATE_LIMIT_MARKERS)


def gql(op_name: str, query: str, variables: dict) -> dict:
    """네이버 예약 GraphQL 호출. data 부분을 돌려준다."""
    body = json.dumps(
        {"operationName": op_name, "variables": variables, "query": query}
    ).encode("utf-8")
    try:
        status, text = http_post(f"{GRAPHQL_URL}?opName={op_name}", body, HEADERS)
    except (urllib.error.URLError, http.client.HTTPException, OSError) as e:
        raise NaverError(f"{op_name}: 연결 실패 ({e})") from e

    if DEBUG:
        log(f"[DEBUG] {op_name} HTTP {status}: {text[:4000]}")

    if status == 429:
        raise RateLimited(f"{op_name}: HTTP 429")
    try:
        data = json.loads(text)
    except ValueError:
        if status == 403 or looks_rate_limited(text[:2000]):
            raise RateLimited(f"{op_name}: HTTP {status}")
        raise NaverError(f"{op_name}: HTTP {status}, JSON이 아님: {text[:120]!r}")
    if not isinstance(data, dict):
        raise NaverError(f"{op_name}: 예상 밖 응답 형식 ({type(data).__name__})")

    errors = data.get("errors")
    if errors:
        msg = json.dumps(errors, ensure_ascii=False)[:300]
        if looks_rate_limited(msg):
            raise RateLimited(f"{op_name}: {msg}")
        raise QueryRejected(f"{op_name}: GraphQL 오류 (HTTP {status}) {msg}")
    if status == 403:
        raise RateLimited(f"{op_name}: HTTP 403")
    if status == 400:
        raise QueryRejected(f"{op_name}: HTTP 400")
    if status >= 400:
        raise NaverError(f"{op_name}: HTTP {status}")
    return data.get("data") or {}


# ── 네이버 조회 ───────────────────────────────────────────────────────────
def _schedule_params(start: str, end: str) -> dict:
    return {
        "scheduleParams": {
            "businessId": BUSINESS_ID,
            "bizItemId": BIZ_ITEM_ID,
            "businessTypeId": BUSINESS_TYPE_ID,
            "startDateTime": f"{start}T00:00:00+09:00",
            "endDateTime": f"{end}T23:59:59+09:00",
        }
    }


DAILY_QUERY_FULL = (
    "query schedule($scheduleParams: ScheduleParams) {"
    " schedule(input: $scheduleParams) { bizItemSchedule { daily { date summary {"
    " dateKey stock bookingCount hasBookableSlots isSaleDay } } } } }"
)
DAILY_QUERY_BASIC = (
    "query schedule($scheduleParams: ScheduleParams) {"
    " schedule(input: $scheduleParams) { bizItemSchedule { daily { date } } } }"
)


def _hourly_query(fields: str) -> str:
    return (
        "query hourlySchedule($scheduleParams: ScheduleParams) {"
        " schedule(input: $scheduleParams) { bizItemSchedule { hourly {"
        f" {fields} }} }} }} }}"
    )


HOURLY_BASE_FIELDS = "unitStartTime unitStock unitBookingCount isUnitSaleDay"
HOURLY_QUERIES = [
    _hourly_query(HOURLY_BASE_FIELDS + " isUnitBusinessDay"),
    _hourly_query(HOURLY_BASE_FIELDS),
]


def _num(v) -> int:
    try:
        return int(v or 0)
    except (TypeError, ValueError):
        return 0


def fetch_daily(start: str, end: str) -> dict:
    """날짜별 요약을 {날짜: {sale, stock, booked, bookable}} 로 돌려준다.

    네이버는 같은 응답에 날짜별 맵(daily.date)과 요약 목록(daily.summary)을 준다.
    요약이 있으면 그 값을 우선한다. 요약 항목을 지원하지 않는 상품이면
    날짜별 맵만 다시 요청한다.
    """
    variables = _schedule_params(start, end)
    try:
        data = gql("schedule", DAILY_QUERY_FULL, variables)
    except QueryRejected as e:
        # 서버 오류나 연결 실패일 때는 다시 두드리지 않는다. 항목 문제일 때만 재시도.
        log(f"  요약 포함 조회를 받지 않음 → 기본 조회로 재시도 ({e})")
        data = gql("schedule", DAILY_QUERY_BASIC, variables)

    try:
        daily = data["schedule"]["bizItemSchedule"]["daily"] or {}
    except (KeyError, TypeError) as e:
        raise NaverError(f"schedule: 예상 밖 응답 구조 ({e})") from e

    days: dict = {}
    date_map = daily.get("date")
    if isinstance(date_map, dict):
        for key, d in date_map.items():
            if not isinstance(d, dict):
                continue
            days[str(key)[:10]] = {
                "sale": bool(d.get("isSaleDay")),
                "stock": _num(d.get("stock")),
                "booked": _num(d.get("bookingCount")),
                "bookable": d.get("hasBookableSlots"),
            }
    for d in daily.get("summary") or []:
        if not isinstance(d, dict) or not d.get("dateKey"):
            continue
        days[str(d["dateKey"])[:10]] = {
            "sale": bool(d.get("isSaleDay")),
            "stock": _num(d.get("stock")),
            "booked": _num(d.get("bookingCount")),
            "bookable": d.get("hasBookableSlots"),
        }
    return days


def fetch_hourly(day: str) -> list:
    """그 날짜의 시간대 목록. 시간대를 안 쓰는 상품이면 빈 목록."""
    variables = _schedule_params(day, day)
    last_err = None
    for query in HOURLY_QUERIES:
        try:
            data = gql("hourlySchedule", query, variables)
        except QueryRejected as e:
            last_err = e          # isUnitBusinessDay 미지원일 수 있음 → 다음 쿼리
            continue
        try:
            hourly = data["schedule"]["bizItemSchedule"].get("hourly") or []
        except (KeyError, TypeError, AttributeError) as e:
            raise NaverError(f"hourlySchedule: 예상 밖 응답 구조 ({e})") from e
        return [
            s for s in hourly
            if isinstance(s, dict) and str(s.get("unitStartTime") or "").startswith(day)
        ]
    raise last_err or NaverError("hourlySchedule: 조회 실패")


# ── 설정 (텔레그램으로 바꾼다) ────────────────────────────────────────────
def default_config() -> dict:
    return {
        "start": WATCH_START,
        "end": WATCH_END,
        "weekdays": list(range(7)),   # 0=월 … 6=일
        "time_from": None,            # "18:00" 같은 문자열 또는 None
        "time_to": None,
        "paused": False,
    }


def load_config(state: dict) -> dict:
    """저장된 설정을 읽는다. 텔레그램으로 바꾼 적이 없으면 파일 위쪽 기본값."""
    cfg = default_config()
    saved = state.get("config")
    if not isinstance(saved, dict):
        return cfg
    try:
        start = date.fromisoformat(str(saved.get("start")))
        end = date.fromisoformat(str(saved.get("end")))
        if start <= end:
            cfg["start"], cfg["end"] = start.isoformat(), end.isoformat()
    except ValueError:
        pass
    wd = saved.get("weekdays")
    if isinstance(wd, list) and wd and all(isinstance(i, int) and 0 <= i <= 6 for i in wd):
        cfg["weekdays"] = sorted(set(wd))
    for key in ("time_from", "time_to"):
        v = saved.get(key)
        if isinstance(v, str) and re.fullmatch(r"\d{2}:\d{2}", v):
            cfg[key] = v
    cfg["paused"] = bool(saved.get("paused"))
    return cfg


def fmt_date(day: str) -> str:
    d = date.fromisoformat(day)
    return f"{d.month}/{d.day}({WEEKDAYS[d.weekday()]})"


def describe_config(cfg: dict) -> str:
    parts = [f"기간 {fmt_date(cfg['start'])}~{fmt_date(cfg['end'])}"]
    if len(cfg["weekdays"]) < 7:
        parts.append("요일 " + "".join(WEEKDAYS[i] for i in cfg["weekdays"]))
    if cfg["time_from"] or cfg["time_to"]:
        parts.append(f"시간 {cfg['time_from'] or '처음'}~{cfg['time_to'] or '끝'}")
    return " · ".join(parts)


DATE_RE = re.compile(r"(?:(\d{4})\s*[-./년]\s*)?(\d{1,2})\s*[-./월]\s*(\d{1,2})\s*일?")
TIME_RE = re.compile(r"(\d{1,2})(?:\s*[:시]\s*(\d{1,2}))?")
RESET_WORDS = ("전체", "모두", "전부", "매일", "해제", "없음")


def parse_period(arg: str, today: date) -> tuple:
    """'12/28~1/10', '2026-12-28 2027-01-10', '1/15' → (시작, 끝).

    연도를 안 쓰면 끝 날짜는 오늘 이후 가장 가까운 그 날짜, 시작 날짜는 끝 날짜
    이전의 가장 가까운 그 날짜로 본다. ('12/1~1/31'을 12월 말에 보내면 올해
    12/1 ~ 내년 1/31)
    """
    toks = DATE_RE.findall(arg)
    if not toks:
        raise ValueError("날짜를 찾지 못했습니다. 예: /period 12/28~1/10")
    if len(toks) > 2:
        raise ValueError("날짜는 시작과 끝 두 개만 적어 주세요. 예: /period 12/28~1/10")
    try:
        ey, em, ed = toks[-1]
        if ey:
            end = date(int(ey), int(em), int(ed))
        else:
            end = date(today.year, int(em), int(ed))
            if end < today:
                end = date(today.year + 1, int(em), int(ed))
        if len(toks) == 1:
            start = end
        else:
            sy, sm, sd = toks[0]
            if sy:
                start = date(int(sy), int(sm), int(sd))
            else:
                start = date(end.year, int(sm), int(sd))
                if start > end:
                    start = date(end.year - 1, int(sm), int(sd))
    except ValueError:
        raise ValueError("달력에 없는 날짜입니다. 예: /period 12/28~1/10") from None
    if start > end:
        raise ValueError("시작 날짜가 끝 날짜보다 늦습니다.")
    if end < today:
        raise ValueError("이미 지난 기간입니다.")
    if (end - max(start, today)).days + 1 > MAX_SPAN_DAYS:
        raise ValueError(f"기간이 너무 깁니다. 오늘부터 최대 {MAX_SPAN_DAYS}일까지 됩니다.")
    return start.isoformat(), end.isoformat()


def parse_weekdays(arg: str) -> list:
    a = arg.replace(" ", "").replace(",", "").replace("요일", "")
    if not a:
        raise ValueError("요일을 적어 주세요. 예: /days 금토일")
    if a in RESET_WORDS:
        return list(range(7))
    picked = set()
    if "주말" in a:
        picked |= {5, 6}
        a = a.replace("주말", "")
    if "평일" in a:
        picked |= {0, 1, 2, 3, 4}
        a = a.replace("평일", "")
    for ch in a:
        if ch not in WEEKDAYS:
            raise ValueError("요일을 이해하지 못했습니다. 예: /days 금토일 , /days 주말 , /days 전체")
        picked.add(WEEKDAYS.index(ch))
    return sorted(picked)


def parse_time_window(arg: str) -> tuple:
    a = arg.strip()
    if not a:
        raise ValueError("시간을 적어 주세요. 예: /time 18~22")
    if a.replace(" ", "") in RESET_WORDS:
        return None, None
    found = TIME_RE.findall(a)
    if not found or len(found) > 2:
        raise ValueError("시간을 이해하지 못했습니다. 예: /time 18~22 , /time 18시 이후 , /time 전체")
    times = []
    for h, m in found:
        h, m = int(h), int(m or 0)
        if h == 24 and m == 0:
            h, m = 23, 59
        if not (0 <= h <= 23 and 0 <= m <= 59):
            raise ValueError("시간은 24시간제로 적어 주세요. 예: /time 18~22")
        times.append(f"{h:02d}:{m:02d}")
    if len(times) == 2:
        if times[0] > times[1]:
            raise ValueError("시작 시간이 끝 시간보다 늦습니다.")
        return times[0], times[1]
    if any(w in a for w in ("이전", "까지", "전에")):
        return None, times[0]
    return times[0], None


HELP_TEXT = "\n".join([
    "보낼 수 있는 명령",
    "/period 12/28~1/10  (= 기간 12/28~1/10)",
    "/days 금토일  (= 요일 금토일, 되돌리기: /days 전체)",
    "/time 18~22  (= 시간 18~22, 되돌리기: /time 전체)",
    "/status  (= 상태)",
    "/stop , /resume  (= 중지, 시작)",
    "",
    "한 번 정하면 바꿀 때까지 유지됩니다.",
])

# 텔레그램의 "/" 메뉴에는 영문 소문자 명령만 올릴 수 있어서 영문 이름을 같이 둔다.
MENU_VERSION = 1
MENU = [
    ("period", "기간 지정 — 예: /period 12/28~1/10"),
    ("days", "요일 지정 — 예: /days 금토일 , /days 전체"),
    ("time", "시간 지정 — 예: /time 18~22 , /time 전체"),
    ("status", "현재 조건과 지금 가능한 날짜"),
    ("stop", "확인 멈추기"),
    ("resume", "다시 시작"),
    ("help", "명령 목록"),
]
COMMAND_WORDS = [                    # (동작, 인식하는 말)
    ("period", ("기간", "period")),
    ("days", ("요일", "days")),
    ("time", ("시간", "time")),
    ("status", ("상태", "status")),
    ("stop", ("중지", "stop")),
    ("resume", ("시작", "재개", "resume", "start")),
    ("help", ("도움말", "help")),
]


def split_command(raw: str) -> tuple:
    """'/period@my_bot 12/28~1/10' → ('period', '12/28~1/10'). 모르는 말이면 (None, 원문)."""
    t = raw.strip().lstrip("/").strip()
    low = t.lower()
    for action, words in COMMAND_WORDS:
        for w in words:
            if low.startswith(w):
                rest = re.sub(r"^@\w+", "", t[len(w):])
                return action, rest.strip()
    return None, t


def apply_commands(texts: list, cfg: dict, today: date) -> tuple:
    """명령을 cfg에 반영한다. (답장 목록, 조건이 바뀌었나, 상태를 물었나)"""
    replies, changed, want_status, need_help = [], False, False, False
    for raw in texts:
        action, arg = split_command(raw)
        try:
            if action == "period":
                cfg["start"], cfg["end"] = parse_period(arg, today)
                changed = True
            elif action == "days":
                cfg["weekdays"] = parse_weekdays(arg)
                changed = True
            elif action == "time":
                cfg["time_from"], cfg["time_to"] = parse_time_window(arg)
                changed = True
            elif action == "status":
                want_status = True
            elif action == "stop":
                cfg["paused"] = True
                replies.append("확인을 멈췄습니다. /resume 을 보내면 다시 확인합니다.")
            elif action == "resume":
                if cfg["paused"]:
                    cfg["paused"] = False
                    changed = True
                else:
                    need_help = True
            elif action == "help":
                need_help = True
            else:
                replies.append(f"이해하지 못했습니다: {arg[:40]}")
                need_help = True
        except ValueError as e:
            replies.append(str(e))
    if need_help:
        replies.append(HELP_TEXT)
    return replies, changed, want_status


# ── 판정 ─────────────────────────────────────────────────────────────────
def open_times(slots: list, now: datetime, cfg: dict) -> list:
    """지금 예약할 수 있고 시간 조건에 맞는 시간대(HH:MM) 목록."""
    out = []
    for s in slots:
        if not s.get("isUnitSaleDay"):
            continue
        if s.get("isUnitBusinessDay") is False:     # 영업시간 밖
            continue
        start = str(s.get("unitStartTime") or "")
        try:
            dt = datetime.strptime(start[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=KST)
        except ValueError:
            continue
        if dt <= now:
            continue
        hhmm = start[11:16]
        if cfg["time_from"] and hhmm < cfg["time_from"]:
            continue
        if cfg["time_to"] and hhmm > cfg["time_to"]:
            continue
        if _num(s.get("unitStock")) - _num(s.get("unitBookingCount")) > 0:
            out.append(hhmm)
    return sorted(set(out))


def watch_dates(today: date, cfg: dict) -> list:
    start = max(today, date.fromisoformat(cfg["start"]))
    end = date.fromisoformat(cfg["end"])
    out = []
    d = start
    while d <= end and len(out) < MAX_SPAN_DAYS:
        if d.weekday() in cfg["weekdays"]:
            out.append(d.isoformat())
        d += timedelta(days=1)
    return out


def check_all(now: datetime, prev_available: dict, cfg: dict) -> dict:
    """조건에 맞는 날짜 중 지금 예약 가능한 날짜를 {날짜: [시간대...]} 로 돌려준다.

    시간대 없이 하루 단위로 파는 상품은 시간대 목록이 빈 채로 들어간다.
    날짜별 조회가 실패한 날은 직전 상태를 그대로 둔다 (모르는 것을 마감으로
    단정하면 다음 실행에서 거짓 알림이 나간다).
    """
    dates = watch_dates(now.date(), cfg)
    STATS["watch_days"] = len(dates)
    STATS["sale_days"] = 0
    if not dates:
        log("조건에 맞는 날짜가 없습니다.")
        return {}
    days = fetch_daily(dates[0], dates[-1])
    sale_days = sum(1 for d in dates if days.get(d, {}).get("sale"))
    log(f"날짜별 조회: 응답 {len(days)}일, 감시 대상 {len(dates)}일 중 판매일 {sale_days}일")
    if not days:
        # 조회 형식이 바뀌었거나 막힌 경우다. 조용히 '전부 마감'으로 넘기면
        # 고장 난 채로 아무 알림도 안 오게 된다.
        raise NaverError("schedule: 응답에 날짜 정보가 없음")
    STATS["sale_days"] = sale_days

    available: dict = {}
    hourly_calls = 0
    for day in dates:
        info = days.get(day)
        if not info or not info["sale"]:
            continue                                 # 판매일 아님
        has_day_stock = info["stock"] > 0
        day_open = info["stock"] > info["booked"] or info["bookable"] is True
        if has_day_stock and not day_open:
            continue                                 # 하루 정원이 찼음 → 마감
        # 여기까지 온 날: 하루 재고가 남아 보이거나(day_open),
        # 하루 재고가 0이라 시간대로만 재고를 관리하는 날. 시간대를 확인한다.
        if hourly_calls:
            time.sleep(HOURLY_PAUSE_SEC)
        hourly_calls += 1
        try:
            slots = fetch_hourly(day)
        except RateLimited:
            raise
        except NaverError as e:
            log(f"  {day}: 시간대 조회 실패 → 직전 상태 유지 ({e})")
            if day in prev_available:
                available[day] = prev_available[day]
            continue
        if not slots:
            if day_open:                             # 하루 단위 상품
                available[day] = []
            continue
        times = open_times(slots, now, cfg)
        if times:
            available[day] = times
    log(f"시간대 조회 {hourly_calls}회, 예약 가능 {len(available)}일")
    return available


# ── 텔레그램 ─────────────────────────────────────────────────────────────
def _secret(name: str) -> str:
    """비밀값을 읽는다. 붙여 넣을 때 딸려 온 공백·줄바꿈은 떼어 낸다."""
    return (os.environ.get(name) or "").strip()


def tg_call(method: str, params: dict, timeout: int = 20):
    token = _secret("TELEGRAM_BOT_TOKEN")
    if not token or not _secret("TELEGRAM_CHAT_ID"):
        raise NotifyError("TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID 가 설정되지 않음")
    if not re.fullmatch(r"\d+:[A-Za-z0-9_-]+", token):
        raise NotifyError("TELEGRAM_BOT_TOKEN 형식이 맞지 않음 (숫자:글자 형태여야 함)")
    body = urllib.parse.urlencode(params).encode("utf-8")
    headers = {"Content-Type": "application/x-www-form-urlencoded"}
    try:
        status, resp = http_post(
            f"https://api.telegram.org/bot{token}/{method}", body, headers, timeout=timeout
        )
    except (urllib.error.URLError, http.client.HTTPException, OSError, ValueError) as e:
        # 주소에 토큰이 들어 있으므로 예외 원문 대신 종류만 남긴다.
        raise NotifyError(f"텔레그램 연결 실패 ({type(e).__name__})") from None
    if status != 200:
        raise NotifyError(f"텔레그램 {method} 응답 HTTP {status}: {resp[:200]}")
    try:
        return json.loads(resp).get("result")
    except (ValueError, AttributeError):
        raise NotifyError(f"텔레그램 {method} 응답을 읽지 못함") from None


def send_telegram(text: str) -> None:
    tg_call("sendMessage", {
        "chat_id": _secret("TELEGRAM_CHAT_ID"),
        "text": text,
        "disable_web_page_preview": "true",
    })


def poll_commands(state: dict, wait: int = 0) -> list:
    """지난 확인 뒤로 내 대화방에 온 메시지 본문 목록.

    wait 초 동안 새 메시지를 기다린다 (그 전에 오면 바로 돌아온다).

    처음 실행할 때는 그동안 쌓인 메시지(봇을 처음 열 때 보낸 /start 등)를
    명령으로 치지 않고 건너뛴다. 다른 사람이 봇에게 보낸 메시지는 무시한다.
    """
    offset = state.get("tg_offset")
    if not isinstance(offset, int):
        last = tg_call("getUpdates", {"offset": -1, "limit": 1, "timeout": 0}) or []
        state["tg_offset"] = (last[-1]["update_id"] + 1) if last else 0
        return []
    updates = tg_call(
        "getUpdates", {"offset": offset, "limit": 100, "timeout": int(wait)}, timeout=int(wait) + 15
    ) or []
    my_chat = _secret("TELEGRAM_CHAT_ID")
    texts = []
    for u in updates:
        if not isinstance(u, dict) or not isinstance(u.get("update_id"), int):
            continue
        state["tg_offset"] = max(state["tg_offset"], u["update_id"] + 1)
        msg = u.get("message") or {}
        if str((msg.get("chat") or {}).get("id")) != my_chat:
            continue
        if isinstance(msg.get("text"), str) and msg["text"].strip():
            texts.append(msg["text"].strip())
    return texts


# ── 메시지 ───────────────────────────────────────────────────────────────
def fmt_day(day: str, times: list) -> str:
    head = fmt_date(day)
    if not times:
        return head
    shown = ", ".join(times[:8]) + (f" 외 {len(times) - 8}개" if len(times) > 8 else "")
    return f"{head} {shown}"


def build_alert(new_days: dict) -> str:
    lines = ["🎉 예약 가능해진 날짜"]
    lines += [fmt_day(d, t) for d, t in sorted(new_days.items())]
    lines += ["", f"예약: {BOOKING_URL}"]
    return "\n".join(lines)


def build_overview(title: str, cfg: dict, available: dict, checked: bool = True) -> str:
    """시작·설정 변경·상태 답장에 쓰는 요약."""
    lines = [title, describe_config(cfg)]
    if not checked:
        lines.append("지금은 네이버 확인을 못 해서, 가능한 날짜는 다음 확인 뒤에 알려 드립니다.")
    elif STATS["watch_days"] == 0:
        lines.append("이 조건에 맞는 날짜가 없습니다.")
    else:
        lines.append(f"조건에 맞는 {STATS['watch_days']}일 중 예약을 받는 날은 {STATS['sale_days']}일입니다.")
        if available:
            lines.append("")
            lines.append("지금 예약 가능한 날짜:")
            lines += [fmt_day(d, t) for d, t in sorted(available.items())]
        else:
            lines.append("지금은 전부 마감입니다.")
    return "\n".join(lines)


# ── 상태 ─────────────────────────────────────────────────────────────────
def load_state() -> dict:
    try:
        state = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        return state if isinstance(state, dict) else {}
    except (OSError, ValueError):
        return {}


def save_state(state: dict) -> None:
    text = json.dumps(state, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    try:
        if STATE_FILE.read_text(encoding="utf-8") == text:
            return
    except OSError:
        pass
    STATE_FILE.write_text(text, encoding="utf-8")
    if STATE_PUSH_CMD:
        # 오래 도는 실행이 중간에 끊겨도 설정과 직전 상태가 남도록 바뀔 때마다 기록한다.
        try:
            r = subprocess.run(STATE_PUSH_CMD, shell=True, timeout=90,
                               capture_output=True, text=True)
            if r.returncode != 0:
                log(f"상태 기록 실패: {(r.stderr or r.stdout).strip()[-200:]}")
        except (OSError, subprocess.SubprocessError) as e:
            log(f"상태 기록 실패: {type(e).__name__}")


# ── 실행 ─────────────────────────────────────────────────────────────────
def run(now: datetime, dry_run: bool = False, texts=None, do_check: bool = True) -> int:
    """한 번의 처리.

    texts: 이미 받아 온 명령 목록. None이면 여기서 텔레그램을 확인한다.
    do_check: 네이버 확인 차례인지. False여도 조건이 바뀌었으면 바로 확인한다.
    """
    state = load_state()
    cfg = load_config(state)
    prev = state.get("available") if isinstance(state.get("available"), dict) else {}
    today = now.date()

    def notify(text: str) -> None:
        if dry_run:
            log("[dry-run] 알림 내용:\n" + text)
        else:
            send_telegram(text)

    def try_notify(text: str) -> bool:
        try:
            notify(text)
            return True
        except NotifyError as e:
            log(f"발송 실패: {e}")
            return False

    def finish(code: int) -> int:
        if not dry_run:
            save_state(state)
        return code

    # 1) 텔레그램으로 온 명령 반영
    replies, changed, want_status = [], False, False
    if not dry_run and state.get("menu_version") != MENU_VERSION:
        try:
            tg_call("setMyCommands", {"commands": json.dumps(
                [{"command": c, "description": d} for c, d in MENU], ensure_ascii=False)})
            state["menu_version"] = MENU_VERSION
            log('텔레그램 "/" 메뉴 등록')
        except NotifyError as e:
            log(f"메뉴 등록 실패: {e}")
    if not dry_run:
        if texts is None:
            try:
                texts = poll_commands(state)
            except NotifyError as e:
                log(f"명령 확인 실패: {e}")
                texts = []
        if texts:
            log(f"명령 {len(texts)}건 수신")
            replies, changed, want_status = apply_commands(texts, cfg, today)
            state["config"] = cfg
            if changed:
                state["rebaseline"] = True      # 새 조건의 현재 상태를 한 번 알려 줘야 함
                state.pop("ended_for", None)
    for r in replies:
        try_notify(r)

    # 2) 중지 상태
    if cfg["paused"]:
        log("중지 상태입니다. 네이버는 확인하지 않습니다.")
        if want_status or changed:
            try_notify("지금은 중지 상태입니다. /resume 을 보내면 다시 확인합니다.\n" + describe_config(cfg))
        return finish(0)

    # 3) 기간이 끝났으면 한 번 알리고, 새 기간이 올 때까지 쉰다.
    if today > date.fromisoformat(cfg["end"]):
        log("감시 기간이 끝났습니다.")
        if state.get("ended_for") != cfg["end"] or want_status:
            if try_notify(
                f"감시 기간({describe_config(cfg)})이 끝났습니다.\n"
                "새 기간을 보내면 다시 확인합니다. 예: /period 2/1~2/14"
            ):
                state["ended_for"] = cfg["end"]
        return finish(0)

    need_baseline = bool(state.get("rebaseline")) or not state.get("initialized")

    # 확인 차례가 아니고 조건도 그대로면 네이버를 두드리지 않는다.
    if not do_check and not changed and not need_baseline:
        if want_status:
            if LAST_CHECK["at"] is None:
                do_check = True                      # 아직 확인한 적이 없으면 지금 확인
            else:
                mins = max(0, int((now - LAST_CHECK["at"]).total_seconds() // 60))
                try_notify(build_overview(f"현재 설정 ({mins}분 전 확인 기준)", cfg, prev))
        if not do_check:
            return finish(0)

    def report_without_check(reason: str) -> None:
        """네이버를 못 본 실행에서 설정 변경·상태 요청에 답한다."""
        if changed:
            try_notify(build_overview("설정을 적용했습니다", cfg, {}, checked=False))
        elif want_status:
            try_notify(build_overview("현재 설정", cfg, {}, checked=False) + f"\n({reason})")

    # 4) 요청 제한에 걸려 쉬는 중이면 이번 실행은 건너뛴다.
    until = state.get("backoff_until")
    if until:
        try:
            if now < datetime.fromisoformat(until):
                log(f"요청 제한으로 {until} 까지 쉽니다. 이번 확인은 건너뜁니다.")
                report_without_check("네이버 요청 제한으로 잠시 쉬는 중")
                return finish(0)
        except ValueError:
            pass
        state.pop("backoff_until", None)

    # 5) 조회
    try:
        available = check_all(now, {} if need_baseline else prev, cfg)
    except NaverError as e:
        limited = isinstance(e, RateLimited)
        log(f"조회 실패{' (요청 제한)' if limited else ''}: {e}")
        if limited:
            state["backoff_until"] = (now + timedelta(minutes=BACKOFF_MINUTES)).isoformat(
                timespec="seconds"
            )
        fails = int(state.get("fail_count") or 0) + 1
        state["fail_count"] = fails
        threshold = FAIL_NOTIFY_AFTER if state.get("initialized") else 1
        if fails == threshold:
            if try_notify(
                f"⚠️ 예약 확인이 {fails}번 연속 실패했습니다.\n"
                f"마지막 원인: {str(e)[:200]}\n계속 시도하며, 정상화되면 알립니다."
            ):
                state["fail_notified"] = True
            else:
                state["fail_count"] = fails - 1      # 다음 실행에서 다시 시도
        report_without_check("네이버 확인 실패")
        return finish(0)

    LAST_CHECK["at"] = now
    state["fail_count"] = 0
    recovered = bool(state.pop("fail_notified", False))
    for day, times in sorted(available.items()):
        log("  가능: " + fmt_day(day, times))

    # 6) 알림
    exit_code = 0
    try:
        if need_baseline:
            # 처음 시작했거나 조건을 바꾼 직후: 현재 상태를 한 번 알려 주고 기준으로 삼는다.
            first = not state.get("initialized")
            title = "감시 시작 (10분 간격)" if first else "설정을 적용했습니다"
            tail = "\n\n앞으로는 마감이 풀린 날짜가 생길 때만 알립니다."
            if first:
                tail += f"\n조건을 바꾸려면 / 를 눌러 명령을 고르세요. (/help)\n{BOOKING_URL}"
            notify(build_overview(title, cfg, available) + tail)
            state["initialized"] = True
            state.pop("rebaseline", None)
            state["available"] = available
        else:
            if recovered:
                notify("예약 확인이 다시 정상으로 돌아왔습니다.")
            new_days = {d: t for d, t in available.items() if d not in prev}
            if new_days:
                notify(build_alert(new_days))
                log(f"알림 발송: {', '.join(sorted(new_days))}")
            else:
                log("새로 풀린 날짜 없음")
            state["available"] = available
            if want_status:
                try_notify(build_overview("현재 설정", cfg, available))
    except NotifyError as e:
        # 발송에 실패한 내용은 저장하지 않는다 → 다음 실행에서 다시 보낸다.
        log(f"알림 발송 실패: {e}")
        if recovered:
            state["fail_notified"] = True
        if not need_baseline:
            state["available"] = {d: t for d, t in available.items() if d in prev}
        exit_code = 1
    return finish(exit_code)


def loop(minutes: float, interval_min: float) -> int:
    """minutes 분 동안 돈다. interval_min 분마다 네이버를 확인하고,
    그 사이에는 텔레그램 명령을 기다렸다가 오면 바로 처리한다."""
    deadline = time.monotonic() + minutes * 60
    next_check = time.monotonic()                    # 시작하자마자 한 번 확인
    log(f"계속 실행 시작: {minutes:g}분 동안, 네이버 확인 {interval_min:g}분 간격")
    while time.monotonic() < deadline:
        due = time.monotonic() >= next_check
        texts = None
        if not due:
            wait = int(max(1, min(LONG_POLL_SEC, next_check - time.monotonic())))
            state = load_state()
            before = state.get("tg_offset")
            try:
                texts = poll_commands(state, wait=wait)
            except NotifyError as e:
                log(f"명령 확인 실패: {e}")
                time.sleep(min(15, wait))
                continue
            if state.get("tg_offset") != before:
                save_state(state)
            if not texts:
                continue
        now = datetime.now(KST)
        if due:
            log(f"── 확인 {now:%m-%d %H:%M} KST")
        try:
            run(now, texts=texts, do_check=due)
        except Exception as e:                       # 한 번의 오류로 전체가 멈추지 않게
            log(f"예상 밖 오류: {type(e).__name__}: {e}")
            time.sleep(30)
        if due:
            next_check = time.monotonic() + interval_min * 60
    log("계속 실행 종료 (다음 실행이 이어받습니다)")
    return 0


def main() -> int:
    if "--loop" in sys.argv[1:]:
        log(f"대상 {BOOKING_URL}")
        return loop(LOOP_MINUTES, CHECK_INTERVAL_MIN)
    dry_run = "--dry-run" in sys.argv[1:]
    now = datetime.now(KST)
    log(f"확인 시각 {now:%Y-%m-%d %H:%M} KST / 대상 {BOOKING_URL}")
    return run(now, dry_run=dry_run)


if __name__ == "__main__":
    sys.exit(main())
