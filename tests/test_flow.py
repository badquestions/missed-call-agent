import os
import tempfile
from datetime import datetime
from zoneinfo import ZoneInfo

os.environ.update(DB_PATH=tempfile.mktemp(suffix=".db"), LLM_PROVIDER="fake", SMS_MODE="console",
                  DEV_ROUTES="1", BUSINESSES_FILE="config/businesses.example.json")

from fastapi.testclient import TestClient  # noqa: E402

from app import db, schedule  # noqa: E402
from app.main import app  # noqa: E402

client = TestClient(app)

# business WITHOUT scheduling (the original lead-capture flow)
BIZ, OWNER = "+15555550200", "+15555550222"
# business WITH scheduling
SCHED_BIZ, SCHED_OWNER = "+15555550100", "+15555550111"


def texts_to(number):
    return [r["body"] for r in reversed(db.list_outbox()) if r["to_number"] == number]  # oldest first


def miss(customer, status="no-answer", biz=BIZ):
    return client.post("/voice/after-dial", data={"To": biz, "From": customer, "DialCallStatus": status})


def text(customer, body, biz=BIZ):
    return client.post("/sms/incoming", data={"To": biz, "From": customer, "Body": body})


def test_incoming_call_rings_owner():
    r = client.post("/voice/incoming", data={"To": BIZ, "From": "+15550000001"})
    assert OWNER in r.text and "after-dial" in r.text


def test_answered_call_sends_nothing():
    miss("+15550000002", "completed")
    assert texts_to("+15550000002") == []


def test_full_lead_capture():
    c = "+15550000003"
    miss(c)
    assert "automated assistant" in texts_to(c)[0] and "STOP" in texts_to(c)[0]
    text(c, "AC is blowing warm air")
    text(c, "12 Main St, Hicksville")
    text(c, "Maria")
    owner = texts_to(OWNER)
    assert len(owner) == 1 and "New lead" in owner[0] and "Maria" in owner[0] and "Hicksville" in owner[0]
    assert "Appointment:" not in owner[0]  # no scheduling on this business
    assert db.list_conversations()[0]["status"] == "closed"


def test_repeat_caller_not_spammed():
    c = "+15550000004"
    miss(c)
    miss(c)
    assert len(texts_to(c)) == 1


def test_stop_is_respected():
    c = "+15550000005"
    miss(c)
    text(c, "STOP")
    before = len(texts_to(c))
    text(c, "hello?")
    assert len(texts_to(c)) == before


def test_emergency_alerts_owner_immediately():
    c = "+15550000006"
    miss(c)
    text(c, "I smell gas in the basement")
    assert "911" in texts_to(c)[-1]
    assert any("URGENT" in t for t in texts_to(OWNER))


def test_burst_pipe_is_urgent_without_911_advice():
    c = "+15550000017"
    miss(c)
    text(c, "A pipe burst and water is pouring everywhere")
    assert "911" not in texts_to(c)[-1]
    assert any("URGENT" in t and c in t for t in texts_to(OWNER))


def test_routine_gas_appliance_is_not_an_emergency():
    c = "+15550000018"
    miss(c)
    text(c, "My gas furnace stopped working")
    assert "911" not in texts_to(c)[-1]
    assert not any("URGENT" in t and c in t for t in texts_to(OWNER))


def test_urgency_inferred_from_words_soon():
    # urgency is never asked and never offered as a choice: the words of the job set the tier
    c = "+15550000020"
    miss(c)
    for line in ("My furnace stopped working", "12 Main St", "Maria"):
        text(c, line)
    assert any("Urgency: soon" in t and c in t for t in texts_to(OWNER))


def test_urgency_defaults_to_routine():
    c = "+15550000021"
    miss(c)
    for line in ("I want to schedule annual maintenance", "12 Main St", "Maria"):
        text(c, line)
    assert any("Urgency: routine" in t and c in t for t in texts_to(OWNER))


def test_bad_signature_rejected(monkeypatch):
    monkeypatch.setenv("TWILIO_VALIDATE", "1")
    monkeypatch.setenv("TWILIO_AUTH_TOKEN", "secret")
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://example.com")
    r = client.post("/sms/incoming", data={"To": BIZ, "From": "+1", "Body": "hi"},
                    headers={"X-Twilio-Signature": "nope"})
    assert r.status_code == 403


def _closed_lead(c, biz=BIZ):
    miss(c, biz=biz)
    for line in ("AC is dead", "12 Main St", "Maria"):
        text(c, line, biz=biz)


def test_thanks_after_close_is_quiet():
    c = "+15550000007"
    _closed_lead(c)
    n_cust, n_owner = len(texts_to(c)), len(texts_to(OWNER))
    text(c, "thanks!")
    assert len(texts_to(c)) == n_cust and len(texts_to(OWNER)) == n_owner


def test_update_after_close_forwarded_not_interrogated():
    c = "+15550000008"
    _closed_lead(c)
    n_cust = len(texts_to(c))
    text(c, "also the basement is damp now")
    assert texts_to(c)[n_cust:] == ["Thanks, I've passed that along to Demo Electric."]
    assert any("Update from" in t and "basement" in t for t in texts_to(OWNER))
    text(c, "and the thermostat is blank")      # forwarded, but no second acknowledgment
    assert len(texts_to(c)) == n_cust + 1
    assert sum("New lead" in t and c in t for t in texts_to(OWNER)) == 1  # still only one summary


def test_followup_forwards_are_capped():
    c = "+15550000009"
    _closed_lead(c)
    before = len(texts_to(OWNER))
    for i in range(6):
        text(c, f"update number {i}")
    assert len(texts_to(OWNER)) - before == 3


def test_danger_after_close_gets_safety_message():
    c = "+15550000010"
    _closed_lead(c)
    text(c, "I smell gas now")
    assert "911" in texts_to(c)[-1]
    assert any("URGENT update" in t for t in texts_to(OWNER))


def test_property_update_after_close_is_urgent_without_911_advice():
    c = "+15550000019"
    _closed_lead(c)
    text(c, "A pipe burst and the basement is flooding")
    assert "911" not in texts_to(c)[-1]
    assert "shut off the water" in texts_to(c)[-1].lower()
    assert any("URGENT update" in t for t in texts_to(OWNER))


# ---------------- scheduling ----------------

def _complete_sched_lead(c):
    """Drive a full lead on the scheduling business; returns after the slot offer."""
    _closed_lead(c, biz=SCHED_BIZ)
    assert "book you in" in texts_to(c)[-1] and "1)" in texts_to(c)[-1]
    assert db.list_conversations()[0]["status"] == "open"  # not closed until booked/declined


def test_scheduling_offer_and_book():
    c = "+15550000111"
    _complete_sched_lead(c)
    text(c, "2", biz=SCHED_BIZ)
    assert "booked for" in texts_to(c)[-1].lower()
    owner = texts_to(SCHED_OWNER)
    assert any("New lead" in t and "Appointment:" in t and c in t for t in owner)
    assert db.list_conversations()[0]["status"] == "closed"
    assert len(db.list_appointments(SCHED_BIZ)) >= 1


def test_scheduling_double_booking_offers_new_slots():
    a, b = "+15550000112", "+15550000113"
    _complete_sched_lead(a)
    _complete_sched_lead(b)          # B's offer is generated BEFORE A books
    text(a, "1", biz=SCHED_BIZ)      # A takes slot 1
    assert "booked for" in texts_to(a)[-1].lower()
    text(b, "1", biz=SCHED_BIZ)      # B picks the same slot -> taken
    assert "just got taken" in texts_to(b)[-1]
    assert not any("Appointment:" in t and b in t for t in texts_to(SCHED_OWNER))
    text(b, "1", biz=SCHED_BIZ)      # B picks from the fresh list -> books
    assert "booked for" in texts_to(b)[-1].lower()
    assert any("Appointment:" in t and b in t for t in texts_to(SCHED_OWNER))


def test_scheduling_decline_closes_with_lead_only():
    c = "+15550000114"
    _complete_sched_lead(c)
    text(c, "no thanks, just call me", biz=SCHED_BIZ)
    owner = texts_to(SCHED_OWNER)
    assert any("New lead" in t and c in t for t in owner)
    assert not any("Appointment:" in t and c in t for t in owner)
    assert db.list_conversations()[0]["status"] == "closed"


def test_scheduling_invalid_pick_reoffers():
    c = "+15550000115"
    _complete_sched_lead(c)
    text(c, "9", biz=SCHED_BIZ)
    assert "didn't catch" in texts_to(c)[-1]
    assert db.list_conversations()[0]["status"] == "open"
    text(c, "2", biz=SCHED_BIZ)
    assert "booked for" in texts_to(c)[-1].lower()


def test_scheduling_emergency_skips_booking():
    c = "+15550000116"
    _complete_sched_lead(c)
    text(c, "I smell gas, I'll take slot 2", biz=SCHED_BIZ)
    assert "booked for" not in texts_to(c)[-1].lower()
    assert not any("Appointment:" in t and c in t for t in texts_to(SCHED_OWNER))
    assert any("URGENT" in t for t in texts_to(SCHED_OWNER))


def test_second_booking_blocked_for_same_customer():
    import time
    c = "+15550000117"
    _complete_sched_lead(c)
    text(c, "1", biz=SCHED_BIZ)
    assert "booked for" in texts_to(c)[-1].lower()
    assert len([a for a in db.list_appointments(SCHED_BIZ) if a["customer"] == c]) == 1
    # days later (past the follow-up window) the same number runs the flow again
    # with a new problem: the lead is captured, but no second appointment is made
    old = time.time() - 100 * 3600
    db._q("UPDATE conversations SET created=?, updated=? WHERE customer=?", (old, old, c), write=True)
    _closed_lead(c, biz=SCHED_BIZ)
    assert "already booked" in texts_to(c)[-1]
    assert len([a for a in db.list_appointments(SCHED_BIZ) if a["customer"] == c]) == 1
    assert any("Already booked:" in t and c in t for t in texts_to(SCHED_OWNER))


def test_try_book_one_active_per_customer():
    import time
    biz_no, now = "+19999999997", time.time()
    s1 = {"start": now + 86400, "end": now + 90000, "label": "d1"}
    s2 = {"start": now + 172800, "end": now + 176400, "label": "d2"}
    s3 = {"start": now + 259200, "end": now + 262800, "label": "d3"}
    assert schedule.try_book(biz_no, "+15550000901", s1, "A", "x", "y")
    assert schedule.try_book(biz_no, "+15550000901", s2, "A", "x", "y") is None  # second active: refused
    assert schedule.try_book(biz_no, "+15550000902", s2, "B", "x", "y")          # another customer: fine
    assert db.try_book(biz_no, "+15550000903", now - 7200, now - 3600, "C", "x", "y")  # a past visit
    assert schedule.try_book(biz_no, "+15550000903", s3, "C", "x", "y")          # ...does not block rebooking


def _booked_customer(c, pick="1"):
    _complete_sched_lead(c)
    text(c, pick, biz=SCHED_BIZ)
    assert "booked for" in texts_to(c)[-1].lower()
    mine = [a for a in db.list_appointments(SCHED_BIZ) if a["customer"] == c]
    assert len(mine) == 1
    return mine[0]


def test_change_flow_move_by_text():
    c = "+15550000118"
    appt = _booked_customer(c)
    text(c, "I need to move my appointment", biz=SCHED_BIZ)
    assert "MOVE" in texts_to(c)[-1] and "CANCEL" in texts_to(c)[-1]
    text(c, "MOVE", biz=SCHED_BIZ)
    assert "1)" in texts_to(c)[-1]
    text(c, "1", biz=SCHED_BIZ)
    assert "moved to" in texts_to(c)[-1]
    mine = [a for a in db.list_appointments(SCHED_BIZ) if a["customer"] == c]
    assert len(mine) == 1 and mine[0]["start"] != appt["start"] and mine[0]["moves"] == 1
    assert any("Appointment moved" in t and c in t for t in texts_to(SCHED_OWNER))


def test_change_flow_cancel_frees_slot():
    c = "+15550000119"
    _booked_customer(c)
    text(c, "cancel my appointment", biz=SCHED_BIZ)
    assert "MOVE" in texts_to(c)[-1]
    text(c, "CANCEL", biz=SCHED_BIZ)   # menu verb, NOT an opt-out (flow is open)
    assert "YES" in texts_to(c)[-1]
    text(c, "YES", biz=SCHED_BIZ)
    assert "cancelled" in texts_to(c)[-1].lower()
    assert [a for a in db.list_appointments(SCHED_BIZ) if a["customer"] == c] == []
    assert any("Appointment cancelled" in t and c in t for t in texts_to(SCHED_OWNER))
    assert not db.is_opted_out(SCHED_BIZ, c)


def test_change_flow_cutoff_blocks_text_changes():
    import time
    c = "+15550000120"
    appt = _booked_customer(c)
    soon = time.time() + 3600   # inside the default 4h cutoff
    db._q("UPDATE appointments SET start=?, end=? WHERE id=?", (soon, soon + 3600, appt["id"]), write=True)
    text(c, "I need to move my appointment", biz=SCHED_BIZ)
    text(c, "MOVE", biz=SCHED_BIZ)
    assert "too close" in texts_to(c)[-1]
    mine = [a for a in db.list_appointments(SCHED_BIZ) if a["customer"] == c]
    assert len(mine) == 1 and mine[0]["id"] == appt["id"]


def test_change_flow_move_cap():
    c = "+15550000121"
    appt = _booked_customer(c)
    db._q("UPDATE appointments SET moves=2 WHERE id=?", (appt["id"],), write=True)  # default cap is 2
    text(c, "reschedule my appointment", biz=SCHED_BIZ)
    text(c, "MOVE", biz=SCHED_BIZ)
    assert "already moved" in texts_to(c)[-1]
    assert len([a for a in db.list_appointments(SCHED_BIZ) if a["customer"] == c]) == 1


def test_change_entry_via_CHANGE_after_followup_window():
    import time
    c = "+15550000122"
    _booked_customer(c)
    old = time.time() - 100 * 3600
    db._q("UPDATE conversations SET created=?, updated=? WHERE customer=?", (old, old, c), write=True)
    text(c, "CHANGE", biz=SCHED_BIZ)
    assert "MOVE" in texts_to(c)[-1] and "CANCEL" in texts_to(c)[-1]
    text(c, "KEEP", biz=SCHED_BIZ)
    assert "still booked" in texts_to(c)[-1]
    assert len([a for a in db.list_appointments(SCHED_BIZ) if a["customer"] == c]) == 1


def test_changes_config_defaults():
    cfg = schedule.changes_config({"scheduling": {"enabled": True}})
    assert cfg == {"mode": "self_serve", "cutoff_hours": 4.0, "max_moves": 2}
    assert schedule.changes_config({}) is None


def test_live_gas_gets_advice_not_questions():
    c = "+15550000125"
    _complete_sched_lead(c)   # slots are on the table when the gas text lands
    text(c, "I smell gas in my basement", biz=SCHED_BIZ)
    reply = texts_to(c)[-1]
    assert "call 911" in reply and "alerted the owner" in reply
    assert "?" not in reply and "feel" not in reply.lower()   # advice, never an interview
    assert "booked for" not in reply.lower()
    assert any("URGENT" in t for t in texts_to(SCHED_OWNER))
    assert db.list_conversations()[0]["status"] == "closed"


def test_live_gas_first_message_skips_intake():
    c = "+15550000126"
    miss(c, biz=SCHED_BIZ)
    text(c, "There's a gas leak at my house", biz=SCHED_BIZ)
    reply = texts_to(c)[-1]
    assert "call 911" in reply and "?" not in reply   # no name/address questions in an emergency
    assert any("URGENT" in t for t in texts_to(SCHED_OWNER))


def test_live_burst_pipe_alerts_owner_immediately():
    c = "+15550000127"
    miss(c, biz=SCHED_BIZ)
    text(c, "A pipe burst and water is pouring everywhere", biz=SCHED_BIZ)
    reply = texts_to(c)[-1]
    assert "shut off the water" in reply and "911" not in reply   # advice, no 911 for property
    urgent = lambda: [t for t in texts_to(SCHED_OWNER) if c in t and "URGENT" in t]
    assert urgent()                                               # owner woken on turn one
    assert db.list_conversations()[0]["status"] == "open"         # intake still continues
    text(c, "water is still pouring in", biz=SCHED_BIZ)
    assert len(urgent()) == 1                                     # alert fires exactly once


def test_wants_a_human_always_promises_callback():
    c = "+15550000128"
    miss(c, biz=SCHED_BIZ)
    text(c, "Can I talk to a real person?", biz=SCHED_BIZ)
    assert "call you back" in texts_to(c)[-1]              # the promise, every time
    assert any(c in t for t in texts_to(SCHED_OWNER))      # ...and it reaches the owner
    assert db.list_conversations()[0]["status"] == "closed"


def test_human_request_never_overrides_gas_safety():
    c = "+15550000129"
    miss(c, biz=SCHED_BIZ)
    text(c, "I smell gas, can I talk to a real person?", biz=SCHED_BIZ)
    assert "call 911" in texts_to(c)[-1]                   # safety branch wins


def test_spanish_gas_gets_spanish_safety_reply():
    c = "+15550000130"
    miss(c, biz=SCHED_BIZ)
    text(c, "Huele a gas en mi casa", biz=SCHED_BIZ)
    reply = texts_to(c)[-1]
    assert "911" in reply and "llame" in reply and "?" not in reply
    assert any("URGENT" in t for t in texts_to(SCHED_OWNER))


def test_monthly_report_counts_the_work():
    from app import report
    c = "+15550000123"
    _booked_customer(c)
    text(c, "I need to move my appointment", biz=SCHED_BIZ)
    text(c, "MOVE", biz=SCHED_BIZ)
    text(c, "1", biz=SCHED_BIZ)
    assert "moved to" in texts_to(c)[-1]
    now = datetime.now(ZoneInfo("America/New_York"))
    st = report.monthly_stats(SCHED_BIZ, now.year, now.month)
    assert st["caught"] >= 1 and st["booked"] >= 1 and st["moved"] >= 1
    body = report.monthly_report_text(SCHED_BIZ, now.year, now.month)
    assert "front-desk report" in body and "missed call" in body


def test_monthly_report_month_bounds():
    import time
    from app import report
    c = "+15550000124"
    _booked_customer(c)
    old = time.time() - 40 * 86400
    db._q("UPDATE conversations SET created=? WHERE customer=?", (old, c), write=True)
    then = datetime.fromtimestamp(old, ZoneInfo("America/New_York"))
    assert report.monthly_stats(SCHED_BIZ, then.year, then.month)["caught"] >= 1
    assert report.monthly_stats(SCHED_BIZ, 2021, 3) == {"caught": 0, "booked": 0, "moved": 0, "cancelled": 0}


def test_available_slots_respect_hours_and_bookings():
    biz = {"scheduling": {"enabled": True, "timezone": "America/New_York",
                          "slot_minutes": 60, "days_ahead": 7, "offer_count": 3,
                          "hours": {"mon": ["08:00", "17:00"]}}}
    now = datetime(2026, 10, 12, 9, 0, tzinfo=ZoneInfo("America/New_York"))  # a Monday
    slots = schedule.available_slots(biz, "+19999999999", now=now)
    assert len(slots) == 3 and all("Mon, Oct 12" in s["label"] for s in slots)
    assert schedule.try_book("+19999999999", "+18888888888", slots[0], "T", "i", "a")
    again = schedule.available_slots(biz, "+19999999999", now=now)
    assert again[0]["start"] != slots[0]["start"]  # the booked slot is skipped
    assert schedule.try_book("+19999999999", "+17777777777", slots[0], "T", "i", "a") is None
