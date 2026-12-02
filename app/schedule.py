"""Appointment slots. Pure date math over the business's configured hours.

Python owns the calendar end to end: it generates the free slots, the model only
offers the exact list it is given, and Python books the customer's pick. The model
never invents times and never books anything itself - a booking only happens when
Python writes a row to the appointments table."""
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from . import db

WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")


def get_config(biz: dict) -> dict | None:
    """The business's scheduling config, or None when scheduling is off."""
    s = biz.get("scheduling") or {}
    return s if s.get("enabled") else None


def _label(dt: datetime) -> str:
    return dt.strftime("%a, %b %d at %I:%M %p").replace(" 0", " ")


def _ceil_to_slot(dt: datetime, slot_min: int) -> datetime:
    dt = dt.replace(second=0, microsecond=0)
    rest = dt.minute % slot_min
    return dt if rest == 0 else dt + timedelta(minutes=slot_min - rest)


def available_slots(biz: dict, business_number: str, count: int | None = None,
                    now: datetime | None = None) -> list[dict]:
    """The next free slots: inside business hours, `slot_minutes` long each,
    skipping anything already booked. Each slot: {"start","end","label"}."""
    s = get_config(biz)
    if not s:
        return []
    tz = ZoneInfo(s.get("timezone", "America/New_York"))
    slot_min = int(s.get("slot_minutes", 60))
    days_ahead = int(s.get("days_ahead", 7))
    count = count or int(s.get("offer_count", 3))
    hours = s.get("hours", {})

    now = now or datetime.now(tz)
    cursor = _ceil_to_slot(now + timedelta(hours=2), slot_min)  # never sooner than 2h out

    out: list[dict] = []
    for d in range(days_ahead + 1):
        day = (cursor + timedelta(days=d)).date()
        span = hours.get(WEEKDAYS[day.weekday()])
        if not span:
            continue
        oh, om = (int(x) for x in span[0].split(":"))
        ch, cm = (int(x) for x in span[1].split(":"))
        open_dt = datetime(day.year, day.month, day.day, oh, om, tzinfo=tz)
        close_dt = datetime(day.year, day.month, day.day, ch, cm, tzinfo=tz)
        t = _ceil_to_slot(max(open_dt, cursor), slot_min)
        while t + timedelta(minutes=slot_min) <= close_dt and len(out) < count:
            start_ts = t.timestamp()
            end_ts = (t + timedelta(minutes=slot_min)).timestamp()
            if db.slot_free(business_number, start_ts, end_ts):
                out.append({"start": start_ts, "end": end_ts, "label": _label(t)})
            t += timedelta(minutes=slot_min)
        if len(out) >= count:
            break
    return out


def changes_config(biz: dict) -> dict | None:
    """The business's appointment-changes policy, or None when scheduling is off.
    Defaults match the intake form's pre-selected answers: self-serve changes,
    nothing inside 4 hours of the appointment, at most 2 moves per appointment."""
    s = get_config(biz)
    if not s:
        return None
    c = s.get("changes") or {}
    return {"mode": str(c.get("mode", "self_serve")),
            "cutoff_hours": float(c.get("cutoff_hours", 4)),
            "max_moves": int(c.get("max_moves", 2))}


def label_for(biz: dict, start_ts: float) -> str:
    """Human label for a stored appointment timestamp, in the business's timezone."""
    s = get_config(biz) or {}
    tz = ZoneInfo(s.get("timezone", "America/New_York"))
    return _label(datetime.fromtimestamp(start_ts, tz))


def try_book(business_number: str, customer: str, slot: dict,
             name: str | None, issue: str | None, address: str | None) -> int | None:
    """Book the slot if it is still free. Returns the appointment id, or None
    when someone else grabbed it first."""
    return db.try_book(business_number, customer, slot["start"], slot["end"],
                       name, issue, address)
