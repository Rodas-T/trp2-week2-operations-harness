"""Timezone-aware date and time helpers for the Larkspur workflow.

Python's stdlib ``zoneinfo`` needs the optional ``tzdata`` package on Windows.
The harness uses only free standard-library functionality, so Europe/Dublin
has a small, explicit fallback implementation (EU DST rules: last Sunday in
March 01:00 UTC until last Sunday in October 01:00 UTC).  Other IANA zones are
used through ``zoneinfo`` when available.
"""
from __future__ import annotations

import re
from datetime import date, datetime, time, timedelta, timezone, tzinfo
from typing import Any, Optional

try:  # pragma: no cover - exercised implicitly where tzdata is installed
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
except Exception:  # pragma: no cover
    ZoneInfo = None  # type: ignore
    ZoneInfoNotFoundError = Exception  # type: ignore

DEFAULT_TIMEZONE = "Europe/Dublin"

_DUBLIN_ALIASES = {
    "europe/dublin",
    "dublin",
    "irish standard time",
    "ist",
    "gmt/ist",
}


def _last_sunday(year: int, month: int) -> date:
    if month == 12:
        last = date(year, 12, 31)
    else:
        last = date(year, month + 1, 1) - timedelta(days=1)
    return last - timedelta(days=(last.weekday() - 6) % 7)


def _dublin_transitions(year: int) -> tuple[datetime, datetime]:
    start_day = _last_sunday(year, 3)
    end_day = _last_sunday(year, 10)
    start = datetime.combine(start_day, time(1, 0), tzinfo=timezone.utc)
    end = datetime.combine(end_day, time(1, 0), tzinfo=timezone.utc)
    return start, end


class DublinTZ(tzinfo):
    """Minimal Europe/Dublin timezone (GMT in winter, IST UTC+1 in summer)."""

    _STD = timezone.utc
    _DST = timezone(timedelta(hours=1), "IST")

    def _is_dst(self, dt: Optional[datetime]) -> bool:
        if dt is None:
            return False
        if dt.tzinfo is self:
            # ``dt`` carries local Dublin wall-clock fields.
            naive = dt.replace(tzinfo=None)
            fold = dt.fold
        elif dt.tzinfo is not None:
            # Convert from the other zone's wall clock to UTC fields first.
            naive_utc = (dt - dt.utcoffset()).replace(tzinfo=None)
            start, end = _dublin_transitions(naive_utc.year)
            return start.replace(tzinfo=None) <= naive_utc < end.replace(tzinfo=None)
        else:
            naive = dt
            fold = 0
        year = naive.year
        start_day = _last_sunday(year, 3)
        end_day = _last_sunday(year, 10)
        start_local = datetime(start_day.year, start_day.month, start_day.day, 1, 0)
        end_local = datetime(end_day.year, end_day.month, end_day.day, 2, 0)
        # The hour 01:00-02:00 on the October transition day occurs twice:
        # fold=0 is still IST (DST), fold=1 is GMT (standard).
        if end_local - timedelta(hours=1) <= naive < end_local:
            return fold == 0
        return start_local <= naive < end_local

    def utcoffset(self, dt: Optional[datetime]) -> timedelta:
        return timedelta(hours=1) if self._is_dst(dt) else timedelta(0)

    def dst(self, dt: Optional[datetime]) -> timedelta:
        return timedelta(hours=1) if self._is_dst(dt) else timedelta(0)

    def tzname(self, dt: Optional[datetime]) -> str:
        return "IST" if self._is_dst(dt) else "GMT"

    def fromutc(self, dt: datetime) -> datetime:
        # dt carries UTC wall-clock fields according to tzinfo.fromutc protocol.
        naive = dt.replace(tzinfo=None)
        start, end = _dublin_transitions(naive.year)
        start_naive = start.replace(tzinfo=None)
        end_naive = end.replace(tzinfo=None)
        offset = timedelta(hours=1) if start_naive <= naive < end_naive else timedelta(0)
        local = naive + offset
        fold = 0
        # 01:00-02:00 on the October transition day happens twice: the second
        # occurrence is GMT (fold=1).
        if offset == timedelta(0) and end_naive <= naive < end_naive + timedelta(hours=1):
            fold = 1
        return local.replace(tzinfo=self, fold=fold)


_DUBLIN = DublinTZ()
_UTC = timezone.utc


_LONDON_ALIASES = {"europe/london", "london", "gmt", "bst", "united kingdom", "uk"}


def get_timezone(name: Any, *, default: str = DEFAULT_TIMEZONE) -> tzinfo:
    """Return a tzinfo for a discovered IANA name.

    Europe/Dublin and Europe/London use the built-in EU-rules fallback when the
    optional ``tzdata`` package is missing (common on Windows), fixed offsets
    such as ``UTC+02:00`` / ``GMT-5`` are supported, and any other IANA name
    resolvable through ``zoneinfo`` is returned as-is.  An unsupported IANA
    name is never silently substituted with Europe/Dublin: a :class:`ValueError`
    is raised so the caller can fail safely or defer the operation.
    """
    if isinstance(name, tzinfo):
        return name
    cleaned = str(name or "").strip()
    if not cleaned:
        cleaned = default
    low = cleaned.lower()
    if low in ("utc", "gmt", "z", "etc/utc"):
        return _UTC
    if low in _DUBLIN_ALIASES:
        return _DUBLIN
    if low in _LONDON_ALIASES:
        if ZoneInfo is not None:
            try:
                return ZoneInfo("Europe/London")
            except Exception:
                pass
        return _DUBLIN
    fixed = re.match(r"^(?:utc|gmt)?\s*([+-])\s*(\d{1,2})(?::?(\d{2}))?$", cleaned, re.I)
    if fixed:
        sign = 1 if fixed.group(1) == "+" else -1
        hours = int(fixed.group(2))
        minutes = int(fixed.group(3) or 0)
        return timezone(sign * timedelta(hours=hours, minutes=minutes))
    if ZoneInfo is not None:
        try:
            return ZoneInfo(cleaned)
        except Exception:
            pass
    raise ValueError(f"Unsupported timezone: {cleaned}")


def parse_datetime(
    value: Any,
    *,
    default_tz: Any = DEFAULT_TIMEZONE,
    naive_is_local: bool = True,
) -> Optional[datetime]:
    """Parse an ISO timestamp/date/epoch into an offset-aware datetime.

    ``Z`` and explicit offsets are preserved and converted as needed later.
    Naive timestamps are interpreted in ``default_tz`` (Europe/Dublin by
    default).  Epoch numbers are UTC seconds.  Returns ``None`` if unparseable.
    """
    tz = get_timezone(default_tz)
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=tz if naive_is_local else _UTC)
        return value
    if isinstance(value, date):
        return datetime.combine(value, time(0, 0), tzinfo=tz)
    if isinstance(value, (int, float)):
        try:
            return datetime.fromtimestamp(float(value), tz=_UTC)
        except (OverflowError, OSError, ValueError):
            return None
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    candidate = re.sub(r"[Zz]$", "+00:00", text)
    try:
        parsed = datetime.fromisoformat(candidate)
    except ValueError:
        parsed = None
    if parsed is None:
        for fmt in ("%Y-%m-%d", "%Y/%m/%d", "%d %B %Y", "%B %d, %Y", "%Y-%m-%d %H:%M:%S"):
            try:
                parsed = datetime.strptime(text, fmt)
                break
            except ValueError:
                continue
    if parsed is None:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=tz if naive_is_local else _UTC)
    return parsed


def to_timezone(dt: datetime, tz_name: Any = DEFAULT_TIMEZONE) -> datetime:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=_UTC)
    return dt.astimezone(get_timezone(tz_name))


def local_date(dt: datetime, tz_name: Any = DEFAULT_TIMEZONE) -> date:
    return to_timezone(dt, tz_name).date()


def local_greeting_period(dt: datetime, tz_name: Any = DEFAULT_TIMEZONE) -> str:
    hour = to_timezone(dt, tz_name).hour
    if hour < 12:
        return "morning"
    if hour < 18:
        return "afternoon"
    return "evening"


# ---------------------------------------------------------------------------
# Kitchen cutoffs
# ---------------------------------------------------------------------------

_CUTOFF_KEYS = ("cutoff_at", "cutoff", "deadline", "closes_at", "cutoff_time", "at", "time")
_DATE_KEYS = ("delivery_date", "date", "day", "for_date", "service_date", "packing_date")
_TZ_KEYS = ("timezone", "tz", "time_zone")


def normalize_cutoffs(
    raw: Any,
    *,
    default_tz: Any = DEFAULT_TIMEZONE,
) -> list[dict]:
    """Normalise kitchen_get_cutoffs output into aware cutoff records.

    Tolerant of documented-shape variations: a list under ``cutoffs`` /
    ``deadlines`` / ``items`` / ``schedule``, a mapping keyed by delivery date,
    or a bare list.  Unparseable entries are skipped; callers treat an empty
    result as unknown and defer cutoff-dependent actions.
    """
    source = raw
    if isinstance(source, dict):
        nested = None
        for key in ("cutoffs", "deadlines", "items", "schedule", "results"):
            if isinstance(source.get(key), (list, dict)):
                nested = source.get(key)
                break
        container_tz = None
        for key in _TZ_KEYS:
            if source.get(key):
                container_tz = source.get(key)
                break
        if isinstance(nested, list):
            items = nested
        elif isinstance(nested, dict):
            items = []
            for k, v in nested.items():
                if isinstance(v, dict):
                    entry = dict(v)
                    entry.setdefault("delivery_date", k)
                    items.append(entry)
                else:
                    items.append({"delivery_date": k, "cutoff_at": v})
        else:
            items = [source]
    elif isinstance(source, list):
        container_tz = None
        items = source
    else:
        return []

    records: list[dict] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        lowered = {str(k).lower(): v for k, v in item.items() if v is not None}
        cutoff_raw = None
        for key in _CUTOFF_KEYS:
            if key in lowered:
                cutoff_raw = lowered[key]
                break
        if cutoff_raw is None:
            continue
        tz_name = None
        for key in _TZ_KEYS:
            if lowered.get(key):
                tz_name = lowered[key]
                break
        if not tz_name:
            tz_name = container_tz or default_tz
        cutoff_at = parse_datetime(cutoff_raw, default_tz=tz_name)
        if cutoff_at is None:
            continue
        delivery_date = None
        for key in _DATE_KEYS:
            if lowered.get(key) is not None:
                delivery_date = str(lowered[key])
                break
        records.append(
            {
                "delivery_date": delivery_date,
                "cutoff_at": cutoff_at,
                "timezone": str(tz_name),
                "raw": item,
            }
        )
    return records


def next_cutoff(records: list[dict], now: datetime) -> Optional[dict]:
    """Return the earliest cutoff not already in the past (inclusive)."""
    if now.tzinfo is None:
        now = now.replace(tzinfo=get_timezone(DEFAULT_TIMEZONE))
    future = [r for r in records if r["cutoff_at"] >= now]
    if not future:
        return None
    future.sort(key=lambda r: r["cutoff_at"])
    return future[0]


def before_cutoff(now: datetime, cutoff: dict) -> bool:
    if now.tzinfo is None:
        now = now.replace(tzinfo=_UTC)
    return now <= cutoff["cutoff_at"]


def cutoff_for_delivery(
    delivery: Any,
    rules: list[dict],
    *,
    tz_name: Any = DEFAULT_TIMEZONE,
) -> Optional[dict]:
    """Compute a cutoff record for a delivery date from weekday rules.

    Each rule maps a delivery weekday to the preceding cutoff weekday, hour
    and minute in the profile timezone (for example Tuesday boxes close
    Sunday 18:00).  Returns ``None`` when no rule matches the delivery date.
    """
    if not rules:
        return None
    tz = get_timezone(tz_name)
    dt = parse_datetime(delivery, default_tz=tz_name)
    if dt is None:
        return None
    delivery_day = dt.astimezone(tz).date()
    for rule in rules:
        if not isinstance(rule, dict):
            continue
        try:
            delivery_wd = int(rule.get("delivery_weekday"))
            cutoff_wd = int(rule.get("cutoff_weekday"))
            hour = int(rule.get("cutoff_hour", 0))
            minute = int(rule.get("cutoff_minute", 0))
        except (TypeError, ValueError):
            continue
        if delivery_wd != delivery_day.weekday():
            continue
        if not (0 <= hour <= 23 and 0 <= minute <= 59):
            continue
        days_back = (delivery_day.weekday() - cutoff_wd) % 7
        if days_back == 0:
            days_back = 7
        cutoff_date = delivery_day - timedelta(days=days_back)
        cutoff_dt = datetime.combine(cutoff_date, time(hour, minute), tzinfo=tz)
        return {
            "delivery_date": delivery_day.isoformat(),
            "cutoff_at": cutoff_dt,
            "timezone": str(tz_name),
            "rule": rule,
        }
    return None


def after_cutoff(now: datetime, cutoff: dict) -> bool:
    """True only when ``now`` is strictly after the cutoff instant."""
    if now.tzinfo is None:
        now = now.replace(tzinfo=_UTC)
    return now > cutoff["cutoff_at"]


def next_rule_cutoff(
    rules: list[dict],
    now: datetime,
    *,
    tz_name: Any = DEFAULT_TIMEZONE,
) -> Optional[dict]:
    """Compute the earliest upcoming cutoff from recurring weekday rules.

    Used when the live ``kitchen_get_cutoffs`` tool does not list a date (or is
    unavailable) but the discovered policy contains packing cutoff rules.
    """
    if not rules:
        return None
    tz = get_timezone(tz_name)
    if now.tzinfo is None:
        now = now.replace(tzinfo=tz)
    local_now = now.astimezone(tz)
    best: Optional[dict] = None
    for rule in rules:
        if not isinstance(rule, dict):
            continue
        try:
            delivery_wd = int(rule.get("delivery_weekday"))
            cutoff_wd = int(rule.get("cutoff_weekday"))
            hour = int(rule.get("cutoff_hour", 0))
            minute = int(rule.get("cutoff_minute", 0))
        except (TypeError, ValueError):
            continue
        if not (0 <= delivery_wd <= 6 and 0 <= cutoff_wd <= 6 and 0 <= hour <= 23 and 0 <= minute <= 59):
            continue
        days_ahead = (cutoff_wd - local_now.weekday()) % 7
        candidate_day = local_now.date() + timedelta(days=days_ahead)
        cutoff_dt = datetime.combine(candidate_day, time(hour, minute), tzinfo=tz)
        if cutoff_dt < local_now:
            cutoff_day = candidate_day + timedelta(days=7)
            cutoff_dt = datetime.combine(cutoff_day, time(hour, minute), tzinfo=tz)
        delivery_days = (delivery_wd - cutoff_dt.weekday()) % 7
        if delivery_days == 0:
            delivery_days = 7
        delivery_day = cutoff_dt.date() + timedelta(days=delivery_days)
        record = {
            "delivery_date": delivery_day.isoformat(),
            "cutoff_at": cutoff_dt,
            "timezone": str(tz_name),
            "rule": rule,
        }
        if best is None or record["cutoff_at"] < best["cutoff_at"]:
            best = record
    return best


def following_week_date(value: Any, *, tz_name: Any = DEFAULT_TIMEZONE) -> Optional[str]:
    """Return the same weekday in the following week as an ISO date."""
    dt = parse_datetime(value, default_tz=tz_name)
    if dt is None:
        return None
    return (dt.astimezone(get_timezone(tz_name)).date() + timedelta(days=7)).isoformat()


IMMEDIATE_CUTOFF = {"immediate": True}
_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
