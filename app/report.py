"""The monthly owner report - the retention engine of the Front Desk bundle.

Everything it says is counted from records the system already keeps:
conversations (missed calls caught), the owner summaries in the outbox
(jobs booked), and the change-flow receipts (appointments moved /
cancelled). No estimates and no invented numbers - if the system did
no work, the report says zero, which is exactly why owners trust it
when it says fourteen."""
from datetime import datetime
from zoneinfo import ZoneInfo

from . import db, schedule
from .config import get_business


def month_bounds(biz: dict, year: int, month: int) -> tuple[float, float]:
    """[start, end) epoch bounds of a month in the business's timezone."""
    s = schedule.get_config(biz) or {}
    tz = ZoneInfo(s.get("timezone", "America/New_York"))
    start = datetime(year, month, 1, tzinfo=tz)
    end = datetime(year + (1 if month == 12 else 0), 1 if month == 12 else month + 1, 1, tzinfo=tz)
    return start.timestamp(), end.timestamp()


def monthly_stats(business_number: str, year: int, month: int) -> dict:
    biz = get_business(business_number)
    start, end = month_bounds(biz, year, month)
    convs = db.conversations_between(business_number, start, end)
    out = [r for r in db.outbox_between(business_number, start, end)
           if r["to_number"] == biz["owner_phone"]]
    return {
        "caught": len(convs),
        "booked": sum(1 for r in out if "\nAppointment:" in r["body"]),
        "moved": sum(1 for r in out if r["body"].startswith("Appointment moved")),
        "cancelled": sum(1 for r in out if r["body"].startswith("Appointment cancelled")),
    }


def monthly_report_text(business_number: str, year: int, month: int) -> str:
    biz = get_business(business_number)
    st = monthly_stats(business_number, year, month)
    s = schedule.get_config(biz) or {}
    tz = ZoneInfo(s.get("timezone", "America/New_York"))
    month_name = datetime(year, month, 1, tzinfo=tz).strftime("%B")
    lines = [f"Your {month_name} front-desk report for {biz['name']}:",
             f"- {st['caught']} missed call(s) caught and answered",
             f"- {st['booked']} job(s) booked straight into your calendar"]
    if st["moved"] or st["cancelled"]:
        lines.append(f"- {st['moved']} appointment(s) moved, {st['cancelled']} cancelled "
                     "by text (slots freed instantly)")
    lines.append("Every one of those callers would have reached voicemail.")
    lines.append("Questions or changes? Text the support line anytime.")
    return "\n".join(lines)
