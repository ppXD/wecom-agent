"""WeCom timestamp parsing & message text classification utilities."""

from __future__ import annotations

import re
from datetime import datetime, timedelta
from typing import Optional

_WEEKDAY_MAP = {"一": 0, "二": 1, "三": 2, "四": 3, "五": 4, "六": 5, "日": 6, "天": 6}

_RE_FULL_DATE = re.compile(r"(\d{4})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日(?:\s*(\d{1,2}):(\d{2}))?")
_RE_MONTH_DAY = re.compile(r"(?<!\d)(\d{1,2})\s*月\s*(\d{1,2})\s*日(?:\s*(\d{1,2}):(\d{2}))?")
_RE_SLASH_DATE = re.compile(r"(?:(\d{4})/)?(\d{1,2})/(\d{1,2})(?:\s*(\d{1,2}):(\d{2}))?")
_RE_WEEKDAY = re.compile(r"(?:星期|周)([一二三四五六日天])(?:\s*(\d{1,2}):(\d{2}))?")
_RE_REL_DAY = re.compile(r"^(今天|昨天|前天|Yesterday|Today)(?:\s*(\d{1,2}):(\d{2}))?$", re.I)
_RE_TIME_ONLY = re.compile(r"^(?:上午|下午|晚上|凌晨|早上)?\s*(\d{1,2}):(\d{2})$")
_RE_JUST_NOW = re.compile(r"^(?:刚刚|剛剛|just\s*now)$", re.I)
_RE_MINS_AGO = re.compile(r"^(\d+)\s*(?:分钟|分鐘)前$")
_RE_HOURS_AGO = re.compile(r"^(\d+)\s*(?:小时|小時)前$")


def is_timestamp_text(text: str) -> bool:
    """Return True if a WeCom AXStaticText looks like a chat timestamp banner."""
    s = text.strip()
    if not s or len(s) > 32:
        return False
    m_time = _RE_TIME_ONLY.match(s)
    if m_time:
        hh, mm = int(m_time.group(1)), int(m_time.group(2))
        return 0 <= hh <= 23 and 0 <= mm <= 59
    return bool(
        _RE_FULL_DATE.search(s)
        or _RE_MONTH_DAY.search(s)
        or _RE_WEEKDAY.search(s)
        or _RE_REL_DAY.match(s)
        or _RE_SLASH_DATE.fullmatch(s)
    )


def parse_wecom_timestamp(text: str, now: Optional[datetime] = None) -> Optional[datetime]:
    """Parse WeCom Chinese/English relative or absolute timestamp into a local datetime."""
    s = text.strip()
    if not s:
        return None
    ref = now or datetime.now()

    if _RE_JUST_NOW.match(s):
        return ref

    m = _RE_MINS_AGO.match(s)
    if m:
        return ref - timedelta(minutes=int(m.group(1)))

    m = _RE_HOURS_AGO.match(s)
    if m:
        return ref - timedelta(hours=int(m.group(1)))

    m = _RE_FULL_DATE.search(s)
    if m:
        y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
        hh, mm = int(m.group(4) or 0), int(m.group(5) or 0)
        return datetime(y, mo, d, hh, mm)

    m = _RE_MONTH_DAY.search(s)
    if m:
        mo, d = int(m.group(1)), int(m.group(2))
        hh, mm = int(m.group(3) or 0), int(m.group(4) or 0)
        y = ref.year
        dt = datetime(y, mo, d, hh, mm)
        if dt > ref + timedelta(days=2):
            dt = datetime(y - 1, mo, d, hh, mm)
        return dt

    m = _RE_REL_DAY.match(s)
    if m:
        word = m.group(1).lower()
        hh, mm = int(m.group(2) or 0), int(m.group(3) or 0)
        delta = 0 if word in ("今天", "today") else (1 if word in ("昨天", "yesterday") else 2)
        base = (ref - timedelta(days=delta)).date()
        return datetime(base.year, base.month, base.day, hh, mm)

    m = _RE_WEEKDAY.search(s)
    if m:
        wd = _WEEKDAY_MAP[m.group(1)]
        hh, mm = int(m.group(2) or 0), int(m.group(3) or 0)
        days_ago = (ref.weekday() - wd) % 7
        if days_ago == 0 and datetime(ref.year, ref.month, ref.day, hh, mm) > ref:
            days_ago = 7
        base = (ref - timedelta(days=days_ago)).date()
        return datetime(base.year, base.month, base.day, hh, mm)

    m = _RE_TIME_ONLY.match(s)
    if m:
        hh, mm = int(m.group(1)), int(m.group(2))
        if ("下午" in s or "晚上" in s) and hh < 12:
            hh += 12
        if not (0 <= hh <= 23 and 0 <= mm <= 59):
            return None
        return datetime(ref.year, ref.month, ref.day, hh, mm)

    m = _RE_SLASH_DATE.fullmatch(s)
    if m:
        y = int(m.group(1)) if m.group(1) else ref.year
        mo, d = int(m.group(2)), int(m.group(3))
        hh, mm = int(m.group(4) or 0), int(m.group(5) or 0)
        try:
            dt = datetime(y, mo, d, hh, mm)
            if not m.group(1) and dt > ref + timedelta(days=2):
                dt = datetime(y - 1, mo, d, hh, mm)
            return dt
        except ValueError:
            return None

    return None
