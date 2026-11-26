"""한국시간(KST) 처리와 날짜/시간 입력 파싱."""

from __future__ import annotations

import re
from datetime import date, datetime, timedelta, timezone

# 한국은 서머타임이 없어서 고정 +9 로 충분하다 (윈도우에서 tzdata 없이도 동작).
KST = timezone(timedelta(hours=9), "KST")

WEEKDAYS = "월화수목금토일"


def now_kst() -> datetime:
    return datetime.now(KST)


def parse_date(text: str, today: date) -> str:
    """사용자가 입력한 날짜를 YYYYMMDD 로 바꾼다.

    지원: 빈칸/오늘, 내일, 모레, +3, 1225, 12/25, 20261225, 2026-12-25
    """
    s = text.strip().replace(" ", "")
    if s in ("", "오늘"):
        return today.strftime("%Y%m%d")
    relative = {"내일": 1, "모레": 2, "글피": 3}
    if s in relative:
        return (today + timedelta(days=relative[s])).strftime("%Y%m%d")

    m = re.fullmatch(r"\+(\d{1,3})", s)
    if m:
        return (today + timedelta(days=int(m.group(1)))).strftime("%Y%m%d")

    year = None
    m = re.fullmatch(r"(\d{4})[./-]?(\d{1,2})[./-]?(\d{1,2})", s) if len(s) >= 8 else None
    if m:
        year, month, day = int(m.group(1)), int(m.group(2)), int(m.group(3))
    else:
        m = re.fullmatch(r"(\d{2})(\d{2})", s) or re.fullmatch(r"(\d{1,2})[./-](\d{1,2})", s)
        if not m:
            raise ValueError(f"날짜를 못 알아들었어: {text!r} (예: 1225, 12/25, 내일, +3)")
        month, day = int(m.group(1)), int(m.group(2))

    try:
        if year is None:
            d = date(today.year, month, day)
            if d < today:  # 이미 지난 날짜면 내년으로
                d = date(today.year + 1, month, day)
        else:
            d = date(year, month, day)
    except ValueError:
        raise ValueError(f"없는 날짜야: {text!r}") from None

    if d < today:
        raise ValueError(f"이미 지난 날짜야: {d:%Y-%m-%d}")
    return d.strftime("%Y%m%d")


def parse_time(text: str) -> str | None:
    """'8' -> 080000, '0830' / '8:30' / '830' -> 083000. 빈칸이면 None."""
    s = text.strip().replace(" ", "").replace("시", "").replace("분", "")
    if not s:
        return None
    m = (
        re.fullmatch(r"(\d{1,2})", s)
        or re.fullmatch(r"(\d{1,2}):?(\d{2})", s)
        or re.fullmatch(r"(\d{2}):?(\d{2}):?\d{2}", s)  # HHMMSS
    )
    if not m:
        raise ValueError(f"시간을 못 알아들었어: {text!r} (예: 8, 0830, 18:30)")
    hour = int(m.group(1))
    minute = int(m.group(2)) if m.lastindex and m.lastindex >= 2 else 0
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError(f"없는 시간이야: {text!r}")
    return f"{hour:02d}{minute:02d}00"


def train_datetime(yyyymmdd: str, hhmmss: str) -> datetime:
    return datetime.strptime(yyyymmdd + hhmmss[:6].ljust(6, "0"), "%Y%m%d%H%M%S").replace(tzinfo=KST)


def add_minutes(hhmmss: str, minutes: int) -> str:
    """HHMMSS 에 분을 더한다. 하루 범위(000000~235900)를 넘어가지 않게 고정."""
    base = datetime.strptime(hhmmss[:6].ljust(6, "0"), "%H%M%S")
    t = base + timedelta(minutes=minutes)
    if t.date() > base.date():
        return "235900"
    if t.date() < base.date():
        return "000000"
    return t.strftime("%H%M%S")


def fmt_date(yyyymmdd: str) -> str:
    """20261225 -> 12/25(금)"""
    try:
        d = datetime.strptime(yyyymmdd, "%Y%m%d")
    except (TypeError, ValueError):
        return str(yyyymmdd or "")
    return f"{d.month}/{d.day}({WEEKDAYS[d.weekday()]})"


def fmt_time(hhmmss: str) -> str:
    if not hhmmss or len(hhmmss) < 4:
        return str(hhmmss or "")
    return f"{hhmmss[:2]}:{hhmmss[2:4]}"


def fmt_duration(dep_date: str, dep_time: str, arr_date: str, arr_time: str) -> str:
    try:
        minutes = int((train_datetime(arr_date, arr_time) - train_datetime(dep_date, dep_time)).total_seconds() // 60)
    except ValueError:
        return ""
    if minutes < 0:
        return ""
    hours, mins = divmod(minutes, 60)
    return f"{hours}:{mins:02d}"
