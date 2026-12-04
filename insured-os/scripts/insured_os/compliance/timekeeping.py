"""State local time, with a fallback when the time zone database is missing.

Some Windows Pythons ship without tzdata, so zoneinfo can't find
"America/New_York". Then we use fixed standard offsets plus the US daylight
saving rule (second Sunday in March to first Sunday in November, 2 am).
That is close but not exact around the switch, and the result says so.
"""

from datetime import date, datetime, time, timedelta, timezone
from typing import Dict, Optional, Tuple

try:
    from zoneinfo import ZoneInfo  # Python 3.9+
except Exception:  # noqa: BLE001
    ZoneInfo = None  # type: ignore

# zone: (standard offset in hours, observes US daylight saving)
FALLBACK_OFFSETS: Dict[str, Tuple[float, bool]] = {
    "America/New_York": (-5, True), "America/Detroit": (-5, True), "America/Indiana/Indianapolis": (-5, True),
    "America/Kentucky/Louisville": (-5, True), "America/Chicago": (-6, True), "America/Menominee": (-6, True),
    "America/Denver": (-7, True), "America/Boise": (-7, True), "America/Phoenix": (-7, False),
    "America/Los_Angeles": (-8, True), "America/Anchorage": (-9, True), "America/Adak": (-10, True),
    "Pacific/Honolulu": (-10, False), "America/Puerto_Rico": (-4, False), "America/St_Thomas": (-4, False),
    "Pacific/Guam": (10, False), "Pacific/Saipan": (10, False), "Pacific/Pago_Pago": (-11, False),
}

_zone_cache: Dict[str, object] = {}


def _real_zone(name: str):
    if name in _zone_cache:
        return _zone_cache[name]
    z = None
    if ZoneInfo is not None:
        try:
            z = ZoneInfo(name)
        except Exception:  # noqa: BLE001  (ZoneInfoNotFoundError, bad key, missing tzdata)
            z = None
    _zone_cache[name] = z
    return z


def zone_available(name: str) -> bool:
    return _real_zone(name) is not None


def _nth_sunday(year: int, month: int, n: int) -> date:
    d = date(year, month, 1)
    d += timedelta(days=(6 - d.weekday()) % 7)
    return d + timedelta(weeks=n - 1)


def _fallback_offset(name: str, utc_dt: datetime) -> timedelta:
    std, dst = FALLBACK_OFFSETS.get(name, (-5, True))
    off = timedelta(hours=std)
    if not dst:
        return off
    local_std = (utc_dt + off).replace(tzinfo=None)
    y = local_std.year
    start = datetime.combine(_nth_sunday(y, 3, 2), time(2, 0))
    end = datetime.combine(_nth_sunday(y, 11, 1), time(1, 0))  # 2 am daylight = 1 am standard
    return off + timedelta(hours=1) if start <= local_std < end else off


def to_local(utc_dt: datetime, zone: str) -> Tuple[datetime, bool]:
    """(naive local wall time, exact). exact is False when the fallback was used."""
    if utc_dt.tzinfo is None:
        utc_dt = utc_dt.replace(tzinfo=timezone.utc)
    z = _real_zone(zone)
    if z is not None:
        return utc_dt.astimezone(z).replace(tzinfo=None), True
    u = utc_dt.astimezone(timezone.utc)
    return (u + _fallback_offset(zone, u)).replace(tzinfo=None), False


def from_local(local_naive: datetime, zone: str) -> Tuple[datetime, bool]:
    """Aware UTC time for a wall-clock time in a zone. (utc, exact)."""
    z = _real_zone(zone)
    if z is not None:
        return local_naive.replace(tzinfo=z).astimezone(timezone.utc), True
    std, _dst = FALLBACK_OFFSETS.get(zone, (-5, True))
    guess = (local_naive - timedelta(hours=std)).replace(tzinfo=timezone.utc)
    off = _fallback_offset(zone, guess)
    return (local_naive - off).replace(tzinfo=timezone.utc), False


def parse_hhmm(value) -> Optional[time]:
    try:
        h, m = str(value).strip().split(":")[:2]
        return time(int(h), int(m))
    except (ValueError, AttributeError):
        return None


def fmt_time(t) -> str:
    """9:00 pm style, for plain messages."""
    if isinstance(t, datetime):
        t = t.time()
    h = t.hour % 12 or 12
    suffix = "am" if t.hour < 12 else "pm"
    return "%d:%02d %s" % (h, t.minute, suffix) if t.minute else "%d %s" % (h, suffix)


def parse_when(value) -> Optional[datetime]:
    """ISO date-time, aware or naive. None when it can't be read."""
    if isinstance(value, datetime):
        return value
    if not value:
        return None
    s = str(value).strip().replace("Z", "+00:00")
    if " " in s and "T" not in s:
        s = s.replace(" ", "T", 1)
    try:
        return datetime.fromisoformat(s)
    except ValueError:
        return None


def parse_date(value) -> Optional[date]:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value or "").strip()[:10])
    except ValueError:
        return None


def add_months(d: date, months: int) -> date:
    m = d.month - 1 + months
    y = d.year + m // 12
    m = m % 12 + 1
    days = [31, 29 if (y % 4 == 0 and (y % 100 != 0 or y % 400 == 0)) else 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31][m - 1]
    return date(y, m, min(d.day, days))


def federal_holidays(year: int) -> Dict[date, str]:
    """US federal holidays (observed dates). Stand-in for state holiday lists."""
    def observed(d: date) -> date:
        if d.weekday() == 5:
            return d - timedelta(days=1)
        if d.weekday() == 6:
            return d + timedelta(days=1)
        return d

    def nth(month, weekday, n):
        d = date(year, month, 1)
        d += timedelta(days=(weekday - d.weekday()) % 7)
        return d + timedelta(weeks=n - 1)

    def last(month, weekday):
        d = date(year, month + 1, 1) - timedelta(days=1) if month < 12 else date(year, 12, 31)
        return d - timedelta(days=(d.weekday() - weekday) % 7)

    return {
        observed(date(year, 1, 1)): "New Year's Day",
        nth(1, 0, 3): "Martin Luther King Jr. Day",
        nth(2, 0, 3): "Presidents' Day",
        last(5, 0): "Memorial Day",
        observed(date(year, 6, 19)): "Juneteenth",
        observed(date(year, 7, 4)): "Independence Day",
        nth(9, 0, 1): "Labor Day",
        nth(10, 0, 2): "Columbus Day",
        observed(date(year, 11, 11)): "Veterans Day",
        nth(11, 3, 4): "Thanksgiving",
        observed(date(year, 12, 25)): "Christmas",
    }
