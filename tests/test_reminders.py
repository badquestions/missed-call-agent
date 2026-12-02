"""Tests for REMINDERS (the appointment double-check): the scheduled send
(scripts/remind.py calls app/reminders.send_due), the deterministic reply
parsing, the silent stamps, the one owner exception text, and Addition A -
the booking confirmation disclosing a stamped call wish. A business without
a "reminders" block must behave exactly as v1."""
import json
import os
import tempfile
import time
from datetime import datetime
from zoneinfo import ZoneInfo

os.environ.update(DB_PATH=tempfile.mktemp(suffix=".db"), LLM_PROVIDER="fake", SMS_MODE="console",
                  DEV_ROUTES="1", BUSINESSES_FILE="config/businesses.example.json")

from fastapi.testclient import TestClient  # noqa: E402

from app import db, reminders  # noqa: E402
from app.config import get_business  # noqa: E402
from app.main import app  # noqa: E402

db.init()
client = TestClient(app)

NY = ZoneInfo("America/New_York")
RBIZ, OWNER = "+15555550700", "+15555550711"     # scheduling + triage + reminders
PLAIN_BIZ = "+15555550200"                       # no blocks at all


def texts_to(number):
    return [r["body"] for r in reversed(db.list_outbox()) if r["to_number"] == number]


def miss(customer, biz=RBIZ):
    return client.post("/voice/after-dial", data={"To": biz, "From": customer, "DialCallStatus": "no-answer"})


def text(customer, body, biz=RBIZ):
    return client.post("/sms/incoming", data={"To": biz, "From": customer, "Body": body})


def complete_lead(c, issue="AC is dead", biz=RBIZ):
    miss(c, biz=biz)
    text(c, issue, biz=biz)
    text(c, "12 Main St, Hicksville", biz=biz)
    text(c, "Maria", biz=biz)


def conv_of(c):
    return [r for r in db.list_conversations() if r["customer"] == c][0]


def _booked(c, biz=RBIZ):
    complete_lead(c, biz=biz)
    text(c, "1", biz=biz)
    assert "booked for" in texts_to(c)[-1].lower()
    appt = db.upcoming_appointment(biz, c)
    assert appt
    return appt


def _reminded(c, biz=RBIZ):
    """A booked customer whose double-check has (supposedly) already gone out:
    the send side is unit-tested below; the reply side only reads this stamp."""
    appt = _booked(c, biz)
    db.update_appointment(appt["id"], reminded=time.time())
    return db.get_appointment(appt["id"])


# ---------------- config + moment (unit, frozen dates) ----------------

UBIZ = {"name": "Unit Reminders", "owner_phone": "+19999999990",
        "scheduling": {"enabled": True, "timezone": "America/New_York"},
        "reminders": {"enabled": True}}


def test_reminders_config_defaults_and_disabled():
    assert reminders.get_config({}) is None
    assert reminders.get_config({"reminders": {"enabled": False}}) is None
    assert reminders.get_config({"reminders": {"enabled": True}}) == {"when": "day_before", "time": "18:00"}
    assert reminders.get_config({"reminders": {"enabled": True, "when": "morning_of"}}) == \
        {"when": "morning_of", "time": "08:00"}
    cfg = reminders.get_config({"reminders": {"enabled": True, "when": "morning_of", "time": "07:30"}})
    assert cfg["time"] == "07:30"
    assert reminders.get_config({"reminders": {"enabled": True, "when": "whenever"}})["when"] == "day_before"


def test_reminder_moment_variants():
    start = datetime(2026, 12, 10, 10, 0, tzinfo=NY).timestamp()   # a Thursday
    assert reminders.reminder_moment(UBIZ, start) == \
        datetime(2026, 12, 9, 18, 0, tzinfo=NY).timestamp()         # day before, 18:00
    morning = dict(UBIZ, reminders={"enabled": True, "when": "morning_of"})
    assert reminders.reminder_moment(morning, start) == \
        datetime(2026, 12, 10, 8, 0, tzinfo=NY).timestamp()         # morning of, 08:00


# ---------------- due selection + sending (unit, seeded rows) ----------------

def _seed(num, when, customer):
    start = when.timestamp()
    return db.try_book(num, customer, start, start + 3600, "N", "i", "a")


def test_due_selection():
    num = "+19999999991"
    now = datetime(2026, 12, 9, 18, 30, tzinfo=NY).timestamp()
    due_tomorrow = _seed(num, datetime(2026, 12, 10, 10, tzinfo=NY), "+15550001201")
    _seed(num, datetime(2026, 12, 11, 10, tzinfo=NY), "+15550001202")        # moment is tomorrow: not yet
    due_tonight = _seed(num, datetime(2026, 12, 9, 20, tzinfo=NY), "+15550001203")
    _seed(num, datetime(2026, 12, 8, 10, tzinfo=NY), "+15550001204")        # past: never due
    done = _seed(num, datetime(2026, 12, 10, 12, tzinfo=NY), "+15550001205")
    db.update_appointment(done, reminded=now - 60)                          # already reminded
    _seed("+19999999992", datetime(2026, 12, 10, 10, tzinfo=NY), "+15550001206")  # another business
    ids = sorted(a["id"] for a in reminders.due_appointments(num, UBIZ, now_ts=now))
    assert ids == sorted([due_tomorrow, due_tonight])
    early = datetime(2026, 12, 9, 17, 0, tzinfo=NY).timestamp()             # before the 18:00 moment
    assert due_tomorrow not in [a["id"] for a in reminders.due_appointments(num, UBIZ, now_ts=early)]


def test_no_config_no_behaviour():
    plain = {"name": "Plain", "owner_phone": "+19999999989",
             "scheduling": {"enabled": True, "timezone": "America/New_York"}}
    num = "+19999999995"
    _seed(num, datetime(2026, 12, 10, 10, tzinfo=NY), "+15550001231")
    now = datetime(2026, 12, 9, 18, 30, tzinfo=NY).timestamp()
    assert reminders.due_appointments(num, plain, now_ts=now) == []
    assert reminders.plan_due(num, plain, now_ts=now) == []
    assert reminders.send_due(num, plain, now_ts=now) == []


def test_send_due_idempotent_and_skips_optouts():
    num = "+19999999993"
    now = datetime(2026, 12, 9, 18, 30, tzinfo=NY).timestamp()
    a = _seed(num, datetime(2026, 12, 10, 10, tzinfo=NY), "+15550001211")
    b = _seed(num, datetime(2026, 12, 10, 12, tzinfo=NY), "+15550001212")
    db.set_opted_out(num, "+15550001212")
    planned = reminders.plan_due(num, UBIZ, now_ts=now)
    assert [c for c, _ in planned] == ["+15550001211"]            # opt-outs are never planned
    assert db.get_appointment(a)["reminded"] == 0                 # a plan stamps/sends nothing
    sent = reminders.send_due(num, UBIZ, now_ts=now)
    assert [c for c, _ in sent] == ["+15550001211"]
    assert sent[0][1].startswith("Reminder from Unit Reminders") and "YES CALL" in sent[0][1]
    assert db.get_appointment(a)["reminded"] > 0
    assert db.get_appointment(b)["reminded"] == 0                 # opted out: untouched
    assert reminders.send_due(num, UBIZ, now_ts=now) == []        # re-run is a no-op
    assert len([t for t in texts_to("+15550001211") if "Reminder from" in t]) == 1


def test_send_due_uses_customers_language():
    num = "+19999999994"
    c = "+15550001221"
    hist = [{"role": "assistant", "content": "Hola"},
            {"role": "user", "content": "Hola, necesito ayuda con mi calefacción"}]
    cid = db.create_conversation(num, c, hist)
    db.save_conversation(cid, hist, {"name": "Maria"}, "closed", 2)
    _seed(num, datetime(2026, 12, 10, 10, tzinfo=NY), c)
    sent = reminders.send_due(num, UBIZ, now_ts=datetime(2026, 12, 9, 18, 30, tzinfo=NY).timestamp())
    assert [x[0] for x in sent] == [c]
    assert sent[0][1].startswith("Recordatorio de") and "SÍ" in sent[0][1]


# ---------------- Addition A: the booking confirmation discloses the stamp ----------------

def test_booking_confirmation_mentions_call_when_wished():
    c = "+15550001110"
    miss(c)
    text(c, "AC is dead, please call me")
    text(c, "12 Main St, Hicksville")
    text(c, "Maria")
    assert "book you in" in texts_to(c)[-1]
    text(c, "1")
    last = texts_to(c)[-1]
    assert "booked for" in last.lower()
    assert "I've also let the owner know you'd like a call." in last


def test_booking_confirmation_plain_without_wish():
    c = "+15550001111"
    complete_lead(c)
    text(c, "1")
    last = texts_to(c)[-1]
    assert "booked for" in last.lower()
    assert "let the owner know" not in last


def test_booking_confirmation_call_line_spanish():
    c = "+15550001112"
    miss(c)
    text(c, "Hola, mi aire acondicionado no funciona")
    text(c, "12 Main St, Hicksville")
    text(c, "Maria")
    assert "book you in" in texts_to(c)[-1]
    text(c, "1, llámenme por favor")
    assert "También le avisé al dueño que le gustaría una llamada." in texts_to(c)[-1]


# ---------------- reply handling (flow, on the shared test business) ----------------

def test_reply_yes_confirms_silently():
    c = "+15550001101"
    appt = _reminded(c)
    owner_before = len(texts_to(OWNER))
    text(c, "YES")
    assert "confirmed for" in texts_to(c)[-1]
    row = db.get_appointment(appt["id"])
    assert row["confirmed"] == 1 and row["onway_call"] == 0
    assert len(texts_to(OWNER)) == owner_before        # plain confirmations never reach the owner


def test_reply_yes_call_stamps_and_texts_owner_exactly_once():
    c = "+15550001102"
    appt = _reminded(c)
    text(c, "YES CALL")
    last = texts_to(c)[-1]
    assert "confirmed for" in last and "knows you'd like a call" in last
    row = db.get_appointment(appt["id"])
    assert row["confirmed"] == 1 and row["onway_call"] == 1
    exc = [t for t in texts_to(OWNER) if "wants a call before arrival" in t and c in t]
    assert len(exc) == 1 and "Reminder reply" in exc[0]
    text(c, "CALL")                                    # asking again changes nothing for the owner
    exc = [t for t in texts_to(OWNER) if "wants a call before arrival" in t and c in t]
    assert len(exc) == 1


def test_reply_call_alone_stamps_call_not_confirmed():
    c = "+15550001103"
    appt = _reminded(c)
    text(c, "CALL")
    row = db.get_appointment(appt["id"])
    assert row["onway_call"] == 1 and row["confirmed"] == 0
    assert "knows you'd like a call" in texts_to(c)[-1]
    exc = [t for t in texts_to(OWNER) if "wants a call before arrival" in t and c in t]
    assert len(exc) == 1


def test_reply_no_hands_them_the_change_menu():
    c = "+15550001104"
    _reminded(c)
    text(c, "NO")
    assert "Reply MOVE for a new time" in texts_to(c)[-1]


def test_reply_cant_make_it_hands_them_the_change_menu():
    c = "+15550001105"
    _reminded(c)
    text(c, "sorry, I can't make it")
    assert "Reply MOVE for a new time" in texts_to(c)[-1]


def test_reply_garbage_one_reask_then_left_alone():
    c = "+15550001106"
    appt = _reminded(c)
    text(c, "banana")
    assert "didn't catch that" in texts_to(c)[-1]
    assert db.get_appointment(appt["id"])["remind_reasks"] == 1
    text(c, "banana again")
    assert "didn't catch that" not in texts_to(c)[-1]
    assert "passed that along" in texts_to(c)[-1]      # normal post-close handling resumes


def test_reply_spanish_confirms_in_spanish():
    c = "+15550001113"
    miss(c)
    text(c, "Hola, mi aire acondicionado no funciona")
    text(c, "12 Main St, Hicksville")
    text(c, "Maria")
    text(c, "1")
    assert "booked for" in texts_to(c)[-1].lower()
    appt = db.upcoming_appointment(RBIZ, c)
    db.update_appointment(appt["id"], reminded=time.time())
    text(c, "SÍ")
    assert "está confirmada" in texts_to(c)[-1]
    assert db.get_appointment(appt["id"])["confirmed"] == 1


def test_unreminded_customer_is_never_intercepted():
    c = "+15550001107"
    appt = _booked(c)                                  # booked, but no reminder went out
    text(c, "YES")
    assert "passed that along" in texts_to(c)[-1]      # exactly v1's post-close behaviour
    row = db.get_appointment(appt["id"])
    assert row["confirmed"] == 0 and "confirmed for" not in texts_to(c)[-1]


def test_stop_still_wins_over_a_reminder():
    c = "+15550001108"
    _reminded(c)
    before = len(texts_to(c))
    text(c, "STOP")
    assert db.is_opted_out(RBIZ, c)
    assert len(texts_to(c)) == before                  # instant, silent opt-out
