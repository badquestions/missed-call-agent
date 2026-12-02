"""REMINDERS. The appointment double-check. A scheduled script (scripts/remind.py,
hourly cron - SETUP.md §8) texts customers ahead of their appointment: confirm
you'll be there, want a call before we head over (add CALL), or reply CHANGE to
move it. Deterministic end to end - Python picks who is due, templates do the
talking, and the replies are parsed by the rules in agent._handle_reminder_reply.
The owner hears only the exceptions (a pre-arrival call ask, via owner_call_text;
can't-make-its ride the existing change flow). Plain confirmations are silent
stamps on the appointment row.

A business with no "reminders" block (or enabled=false) gets none of this - v1
behaviour, byte for byte."""
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from . import db, schedule, sms


def get_config(biz: dict) -> dict | None:
    """The business's reminders config with defaults filled in, or None when
    reminders are off for this business (the v1 path - nothing in this module
    may run). Default send moment: the day before the appointment at 18:00
    business-local; "morning_of" defaults to 08:00. "time" overrides either."""
    r = biz.get("reminders") or {}
    if not r.get("enabled"):
        return None
    when = str(r.get("when", "day_before"))
    if when not in ("day_before", "morning_of"):
        when = "day_before"
    return {"when": when,
            "time": str(r.get("time", "18:00" if when == "day_before" else "08:00"))}


def _tz(biz: dict) -> ZoneInfo:
    s = schedule.get_config(biz) or {}
    return ZoneInfo(s.get("timezone", "America/New_York"))


def reminder_moment(biz: dict, start_ts: float) -> float:
    """When this appointment's double-check should go out, as an epoch: the
    configured local time on the day before (or the morning of) the appointment,
    in the business's timezone."""
    cfg = get_config(biz) or {"when": "day_before", "time": "18:00"}
    tz = _tz(biz)
    day = datetime.fromtimestamp(start_ts, tz).date()
    if cfg["when"] == "day_before":
        day -= timedelta(days=1)
    hh, mm = (int(x) for x in cfg["time"].split(":"))
    return datetime(day.year, day.month, day.day, hh, mm, tzinfo=tz).timestamp()


def due_appointments(business_number: str, biz: dict,
                     now_ts: float | None = None) -> list:
    """Appointments whose reminder moment has arrived, that haven't started yet
    and haven't been reminded. An appointment booked after its moment passed
    (a next-morning job booked in the evening) is simply due right away."""
    if not get_config(biz):
        return []
    now_ts = now_ts if now_ts is not None else time.time()
    return [a for a in db.list_appointments(business_number)
            if not a["reminded"] and a["start"] > now_ts
            and reminder_moment(biz, a["start"]) <= now_ts]


def customer_lang(business_number: str, customer: str) -> str:
    """The language of the customer's own conversation with this business, so
    the double-check arrives in the language they booked in."""
    from . import triage  # lazy, mirrors triage's own lazy imports
    for conv in db.list_conversations():
        if conv["business"] == business_number and conv["customer"] == customer:
            return triage.lang_for_conversation(conv["id"])
    return "en"


# ---------------- customer-facing templates ----------------
# Templates on purpose, like triage: the model never words a confirmation.

def reminder_text(biz: dict, label: str, lang: str) -> str:
    if lang == "es":
        return (f"Recordatorio de {biz['name']}: tiene su cita para el {label}.\n"
                "Responda SÍ para confirmar que estará allí\n"
                "Responda SÍ LLAMADA para confirmar + recibir una llamada antes "
                "de que salgamos\n"
                "Responda CHANGE para cambiarla")
    return (f"Reminder from {biz['name']}: you're booked for {label}.\n"
            "Reply YES to confirm you'll be there\n"
            "Reply YES CALL to confirm + get a call before we head over\n"
            "Reply CHANGE to move it")


def ack_text(biz: dict, label: str, lang: str, confirmed: bool, wants_call: bool) -> str:
    """The reply to a parsed double-check answer. Stamps are silent; this just
    tells the customer what got noted - including a call ask, which is noted
    for the owner, never promised as a guaranteed call."""
    if lang == "es":
        if confirmed and wants_call:
            return (f"Gracias - su cita del {label} está confirmada, y {biz['name']} "
                    "sabe que le gustaría una llamada antes de que salgan.")
        if confirmed:
            return (f"Gracias - su cita del {label} está confirmada. "
                    f"{biz['name']} le atenderá entonces.")
        return (f"Gracias - {biz['name']} sabe que le gustaría una llamada antes "
                "de que salgan. Responda SÍ para confirmar que estará allí.")
    if confirmed and wants_call:
        return (f"Thanks - you're confirmed for {label}, and {biz['name']} knows "
                "you'd like a call before they head over.")
    if confirmed:
        return f"Thanks - you're confirmed for {label}. {biz['name']} will see you then."
    return (f"Thanks - {biz['name']} knows you'd like a call before they head over. "
            "Reply YES to confirm you'll be there.")


def reask_text(biz: dict, label: str, lang: str) -> str:
    if lang == "es":
        return (f"Perdón, no entendí. Para su cita del {label} con {biz['name']}:\n"
                "Responda SÍ para confirmar que estará allí\n"
                "Responda SÍ LLAMADA para confirmar + recibir una llamada antes "
                "de que salgamos\n"
                "Responda CHANGE para cambiarla")
    return (f"Sorry, I didn't catch that. For your {label} appointment with "
            f"{biz['name']}:\n"
            "Reply YES to confirm you'll be there\n"
            "Reply YES CALL to confirm + get a call before we head over\n"
            "Reply CHANGE to move it")


def owner_call_text(biz: dict, appt: dict) -> str:
    """The one owner text a reminder can cause on its own: a customer asked for
    a call before arrival. Same receipt shape as the change flow's texts."""
    label = schedule.label_for(biz, appt["start"])
    return (f"Reminder reply for {biz['name']}\n"
            f"{appt.get('name') or appt['customer']}: {label} - wants a call before arrival\n"
            f"Call back: {appt['customer']}")


# ---------------- the send side ----------------

def plan_due(business_number: str, biz: dict,
             now_ts: float | None = None) -> list[tuple[str, str]]:
    """(customer, text) pairs that WOULD go out right now - the dry run. Opted-out
    customers are never texted, so they are not planned either."""
    out = []
    for appt in due_appointments(business_number, biz, now_ts):
        if db.is_opted_out(business_number, appt["customer"]):
            continue
        label = schedule.label_for(biz, appt["start"])
        out.append((appt["customer"],
                    reminder_text(biz, label,
                                  customer_lang(business_number, appt["customer"]))))
    return out


def send_due(business_number: str, biz: dict,
             now_ts: float | None = None) -> list[tuple[str, str]]:
    """Send every due double-check for one business and stamp each row as it
    goes, so a re-run (or an overlapping cron) is a no-op: idempotent."""
    sent = []
    for appt in due_appointments(business_number, biz, now_ts):
        if db.is_opted_out(business_number, appt["customer"]):
            continue
        label = schedule.label_for(biz, appt["start"])
        body = reminder_text(biz, label,
                             customer_lang(business_number, appt["customer"]))
        sms.send_sms(appt["customer"], business_number, body)
        db.update_appointment(appt["id"], reminded=time.time())
        sent.append((appt["customer"], body))
    return sent
