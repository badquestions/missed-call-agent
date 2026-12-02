"""Tests for TRIAGE (TRIAGE-DESIGN.md): load line, owner quick-reply, graceful
release, waitlist, owner-silence status text, and the per-trade priority tables.
Everything here runs on triage-enabled businesses; a business without a triage
block must behave exactly as v1 (pinned by test_triage_absent_means_v1)."""
import json
import os
import tempfile
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

os.environ.update(DB_PATH=tempfile.mktemp(suffix=".db"), LLM_PROVIDER="fake", SMS_MODE="console",
                  DEV_ROUTES="1", BUSINESSES_FILE="config/businesses.example.json")

from fastapi.testclient import TestClient  # noqa: E402

from app import agent, db, schedule, triage  # noqa: E402
from app.config import get_business  # noqa: E402
from app.main import app  # noqa: E402

db.init()
client = TestClient(app)

NY = ZoneInfo("America/New_York")
TBIZ, OWNER = "+15555550700", "+15555550711"     # scheduling + triage (+ an override)
PLAIN_BIZ, PLAIN_OWNER = "+15555550200", "+15555550222"   # no triage block at all


def texts_to(number):
    return [r["body"] for r in reversed(db.list_outbox()) if r["to_number"] == number]


def miss(customer, biz=TBIZ):
    return client.post("/voice/after-dial", data={"To": biz, "From": customer, "DialCallStatus": "no-answer"})


def text(customer, body, biz=TBIZ):
    return client.post("/sms/incoming", data={"To": biz, "From": customer, "Body": body})


def complete_lead(c, issue="AC is dead", biz=TBIZ):
    miss(c, biz=biz)
    text(c, issue, biz=biz)
    text(c, "12 Main St, Hicksville", biz=biz)
    text(c, "Maria", biz=biz)


def decline(c, biz=TBIZ):
    text(c, "no thanks, just call me", biz=biz)
    assert db.list_conversations()[0]["status"] == "closed"


def conv_of(c):
    return [r for r in db.list_conversations() if r["customer"] == c][0]


# ---------------- config ----------------

def test_triage_config_defaults_and_disabled():
    assert triage.get_config({}) is None
    assert triage.get_config({"triage": {"enabled": False}}) is None
    cfg = triage.get_config({"triage": {"enabled": True}})
    assert cfg["owner_reply_window_minutes"] == 15 and cfg["waitlist_claim_minutes"] == 30
    assert cfg["tight_at"] == 1 and cfg["full_at"] == 4
    assert cfg["quick_reply"] is True and cfg["waitlist"] is True


# ---------------- load line (unit, frozen dates) ----------------

UBIZ = {"name": "Unit Biz", "owner_phone": "+19999999994",
        "scheduling": {"enabled": True, "timezone": "America/New_York"},
        "triage": {"enabled": True}}
DAY = datetime(2026, 12, 9, 12, 0, tzinfo=NY)   # a Wednesday, safely in the future


def _seed(bnum, when, customer):
    start = when.timestamp()
    return db.try_book(bnum, customer, start, start + 3600, "N", "i", "a")


def test_load_descriptor_levels():
    num = "+19999999995"
    assert triage.load_descriptor(UBIZ, num, now=DAY) == "Your day: OPEN (0 jobs)"
    _seed(num, DAY.replace(hour=8), "+15550000801")
    assert triage.load_descriptor(UBIZ, num, now=DAY) == "Your day: TIGHT (1 job)"
    _seed(num, DAY.replace(hour=9), "+15550000802")
    assert triage.load_descriptor(UBIZ, num, now=DAY) == "Your day: TIGHT (2 jobs)"
    _seed(num, DAY.replace(hour=10), "+15550000803")
    _seed(num, DAY.replace(hour=11), "+15550000804")
    assert triage.load_descriptor(UBIZ, num, now=DAY) == "Your day: FULL (4 jobs)"


def test_load_descriptor_business_timezone_and_isolation():
    num, other = "+19999999996", "+19999999998"
    _seed(num, datetime(2026, 12, 8, 23, 30, tzinfo=NY), "+15550000811")   # yesterday in NY
    _seed(num, datetime(2026, 12, 9, 23, 30, tzinfo=NY), "+15550000812")   # today in NY (tomorrow in UTC)
    _seed(num, datetime(2026, 12, 10, 0, 30, tzinfo=NY), "+15550000813")   # tomorrow in NY
    _seed(other, DAY.replace(hour=8), "+15550000814")                        # another business entirely
    _seed(other, DAY.replace(hour=9), "+15550000815")
    assert triage.load_descriptor(UBIZ, num, now=DAY) == "Your day: TIGHT (1 job)"
    assert triage.load_descriptor(UBIZ, other, now=DAY) == "Your day: TIGHT (2 jobs)"


def test_load_descriptor_cancelled_not_counted():
    num = "+19999999997"
    a = _seed(num, DAY.replace(hour=8), "+15550000821")
    _seed(num, DAY.replace(hour=9), "+15550000822")
    assert "(2 jobs)" in triage.load_descriptor(UBIZ, num, now=DAY)
    gone = db.cancel_appointment(num, "+15550000821", a)
    assert gone and gone["id"] == a
    assert triage.load_descriptor(UBIZ, num, now=DAY) == "Your day: TIGHT (1 job)"


# ---------------- priority tables (unit, frozen dates) ----------------

PLAIN = {"triage": {"enabled": True},
         "scheduling": {"enabled": True, "timezone": "America/New_York"}}


def _pf(body, biz, month):
    return triage.priority_floor(body, biz, now=datetime(2026, month, 15, 12, 0, tzinfo=NY))


def test_priority_no_heat_is_seasonal():
    assert _pf("no heat in the house", PLAIN, 1) == "emergency"    # January: drop everything
    assert _pf("no heat in the house", PLAIN, 7) == "routine"      # July: it can queue
    assert _pf("no heat in the house", PLAIN, 4) == "soon"         # shoulder months
    assert _pf("no heat in the house", PLAIN, 10) == "soon"


def test_priority_burst_pipe_emergency_every_month():
    for m in range(1, 13):
        assert _pf("a burst pipe in the basement", PLAIN, m) == "emergency"


def test_priority_sewage_and_running_toilet():
    assert _pf("sewage backup in the basement", PLAIN, 6) == "emergency"
    assert _pf("the toilet keeps running", PLAIN, 6) == "routine"


def test_priority_business_override_wins():
    biz = get_business(TBIZ)   # example config overrides "running toilet" -> soon
    assert _pf("I have a running toilet that won't stop", biz, 6) == "soon"
    assert _pf("I have a running toilet that won't stop", PLAIN, 6) == "routine"


def test_v1_classifier_itself_unchanged():
    # the table lives in triage only; v1's word classifier is untouched
    assert agent.classify_urgency("no heat") == "soon"
    assert agent.classify_urgency("the toilet keeps running") == "routine"


# ---------------- load line + quick-reply (flow) ----------------

def test_routine_close_no_alert_and_owner_digits_do_nothing():
    """The scope ruling (TRIAGE-DESIGN.md): actionable alerts are URGENT-only.
    A routine lead that closes with no appointment registers NO open alert -
    its summary (load line included) is for the owner to READ - and the
    owner's 1/2/3 with only routine summaries around does nothing at all.
    Runs before any urgent-alert test, so the business has zero alerts here."""
    c = "+15550000700"
    complete_lead(c)
    decline(c)
    summary = [t for t in texts_to(OWNER) if "New lead" in t and c in t]
    assert summary and "Your day:" in summary[0]      # the summary still informs
    assert db.open_alerts(TBIZ) == []                # ...but it is not actionable
    owner_before, cust_before = len(texts_to(OWNER)), len(texts_to(c))
    for digit in ("1", "2", "3"):
        text(OWNER, digit, biz=TBIZ)
    assert len(texts_to(c)) == cust_before           # no customer text fired
    assert not any("Done -" in t for t in texts_to(OWNER)[owner_before:])
    assert db.open_alerts(TBIZ) == []


def test_alert_carries_load_line():
    c = "+15550000701"
    miss(c)
    text(c, "A pipe burst and water is pouring everywhere")
    urgent = [t for t in texts_to(OWNER) if "URGENT" in t and c in t]
    assert urgent and "Your day:" in urgent[0]
    assert any(w in urgent[0] for w in ("OPEN", "TIGHT", "FULL"))


def test_urgent_alert_carries_quick_reply_footer():
    """The enactment catch (Oct 21): the codes are useless if the alert never
    mentions them. The urgent alert carries the footer; a routine summary and
    a no-triage business's urgent alert do not."""
    c = "+15550000717"
    miss(c)
    text(c, "A pipe burst and water is pouring everywhere")
    urgent = [t for t in texts_to(OWNER) if "URGENT" in t and c in t]
    assert urgent and triage.ALERT_FOOTER in urgent[0]
    text(OWNER, "1", biz=TBIZ)   # consume the alert - an open one would leak
    assert [a for a in db.open_alerts(TBIZ) if a["customer"] == c] == []
    r = "+15550000718"
    complete_lead(r)
    decline(r)
    summary = [t for t in texts_to(OWNER) if "New lead" in t and r in t]
    assert summary and triage.ALERT_FOOTER not in summary[0]
    p = "+15550000719"
    miss(p, biz=PLAIN_BIZ)
    text(p, "A pipe burst and water is pouring everywhere", biz=PLAIN_BIZ)
    plain = [t for t in texts_to(PLAIN_OWNER) if "URGENT" in t and p in t]
    assert plain and triage.ALERT_FOOTER not in plain[0]


def test_quick_reply_calling():
    c = "+15550000702"
    miss(c)
    text(c, "A pipe burst and water is pouring everywhere")
    text(OWNER, "1", biz=TBIZ)                       # owner answers the alert
    assert "calling you now" in texts_to(c)[-1]
    assert any("Done -" in t and c in t for t in texts_to(OWNER))
    n = len(texts_to(c))
    text(OWNER, "1", biz=TBIZ)                       # nothing new for THIS customer
    assert len(texts_to(c)) == n


def test_quick_reply_from_non_owner_ignored():
    c = "+15550000703"
    miss(c)
    text(c, "A pipe burst and water is pouring everywhere")
    before = len(db.open_alerts(TBIZ))
    text("+15559990001", "1")                        # a stranger texting "1" is just a customer
    assert "calling you now" not in " ".join(texts_to(c))
    assert len(db.open_alerts(TBIZ)) == before       # the alert is still the owner's to answer


def test_quick_reply_release_urgent_then_followups_capped():
    """Release lives on the URGENT alert (the routine-lead version of this test
    went away with the scope ruling - routine leads get no alert to act on).
    A burst-pipe lead completes intake, closes unbooked, and the owner's 3
    releases it; everything after that is the capped follow-up path."""
    c = "+15550000704"
    miss(c)
    text(c, "A pipe burst and water is pouring everywhere")
    text(c, "12 Main St, Freeport")
    text(c, "Tonya")
    assert conv_of(c)["status"] == "closed"
    text(OWNER, "3", biz=TBIZ)
    last = texts_to(c)[-1]
    assert "isn't able to take this on" in last
    assert "shut off the water" in last              # property-urgent: safety advice rides along
    assert json.loads(conv_of(c)["lead"])["released"] is True
    assert conv_of(c)["status"] == "closed"
    assert any("released" in t and c in t for t in texts_to(OWNER))
    # later texts: capped post-close follow-ups, never a fresh interrogation or booking
    text(c, "any update on my job?")
    assert "passed that along" in texts_to(c)[-1]
    assert any("Update from" in t and c in t for t in texts_to(OWNER))
    assert sum(1 for t in texts_to(OWNER) if "New lead" in t and c in t) == 1
    assert not any("book you in" in t for t in texts_to(c))


def test_quick_reply_release_burst_pipe_keeps_safety_advice():
    c = "+15550000705"
    miss(c)
    text(c, "A pipe burst and water is pouring everywhere")
    text(OWNER, "3", biz=TBIZ)
    last = texts_to(c)[-1]
    assert "shut off the water" in last and "isn't able to take this on" in last
    assert json.loads(conv_of(c)["lead"])["released"] is True


def test_two_alerts_bind_newest_first():
    a, b = "+15550000706", "+15550000707"
    for c in (a, b):
        miss(c)
        text(c, "A pipe burst and water is pouring everywhere")
    text(OWNER, "3", biz=TBIZ)                       # newest alert first: B is released
    assert "isn't able to take this on" in texts_to(b)[-1]
    assert "isn't able to take this on" not in " ".join(texts_to(a))
    text(OWNER, "1", biz=TBIZ)                       # the next reply binds to A's still-open alert
    assert "calling you now" in texts_to(a)[-1]


def test_two_alerts_reverse_actions():
    a, b = "+15550000708", "+15550000709"
    for c in (a, b):
        miss(c)
        text(c, "A pipe burst and water is pouring everywhere")
    text(OWNER, "1", biz=TBIZ)                       # newest first: B gets the call notice
    assert "calling you now" in texts_to(b)[-1]
    assert "calling you now" not in " ".join(texts_to(a))
    text(OWNER, "3", biz=TBIZ)                       # then A is released
    assert "isn't able to take this on" in texts_to(a)[-1]


def test_owner_silence_status_text_exactly_once_then_late_reply():
    c = "+15550000710"
    miss(c)
    text(c, "A pipe burst and water is pouring everywhere")
    old = time.time() - 3600                          # the alert is an hour old, window is 15m
    db._q("UPDATE triage_alerts SET created=? WHERE business=? AND customer=?",
          (old, TBIZ, c), write=True)
    biz = get_business(TBIZ)
    triage.process_timeouts(TBIZ, biz)
    status = [t for t in texts_to(c) if "will reach out as soon as they can" in t]
    assert len(status) == 1
    triage.process_timeouts(TBIZ, biz)                # sweeping again sends nothing new
    assert len([t for t in texts_to(c) if "will reach out" in t]) == 1
    text(OWNER, "1", biz=TBIZ)                        # a LATE owner reply still resolves cleanly
    assert "calling you now" in texts_to(c)[-1]
    assert len([t for t in texts_to(c) if "will reach out" in t]) == 1


def test_quick_reply_offer_reopens_and_books():
    """Owner '2' on a closed URGENT lead: the conversation reopens, the offer
    goes out, the pick books, and the owner is re-notified with the appointment.
    Built on a sewage lead - emergency-tier via the triage priority table -
    because the scripted fake brain will not return a slot pick for a
    property-urgent conversation (its own `not emergency` guard); the reopen
    mechanics are identical, and the burst-pipe offer route is pinned by
    test_quick_reply_offer_waits_for_intake_on_emergency."""
    c = "+15550000711"
    miss(c)
    text(c, "There is a sewage backup in my basement")
    text(c, "12 Main St, Hicksville")
    text(c, "Maria")
    assert conv_of(c)["status"] == "closed"           # emergency: closed, never offered slots
    mine = [a for a in db.open_alerts(TBIZ) if a["customer"] == c]
    assert mine and mine[0]["urgent"]                 # the URGENT alert is the open one
    text(OWNER, "2", biz=TBIZ)
    assert "book you in" in texts_to(c)[-1] and "1)" in texts_to(c)[-1]
    text(c, "1")
    assert "booked for" in texts_to(c)[-1].lower()
    assert len([a for a in db.list_appointments(TBIZ) if a["customer"] == c]) == 1
    assert any("Appointment:" in t and c in t for t in texts_to(OWNER))


def test_quick_reply_offer_waits_for_intake_on_emergency():
    c = "+15550000712"
    miss(c)
    text(c, "A pipe burst and water is pouring everywhere")
    text(OWNER, "2", biz=TBIZ)                        # owner orders an offer mid-intake
    assert any("aren't complete yet" in t for t in texts_to(OWNER))
    assert "book you in" not in " ".join(texts_to(c))
    text(c, "12 Main St, Freeport")
    text(c, "Tonya")                                  # intake completes -> the offer fires
    assert "book you in" in texts_to(c)[-1]


def test_emergency_without_owner_directive_gets_no_offer():
    c = "+15550000713"
    miss(c)
    text(c, "A pipe burst and water is pouring everywhere")
    text(c, "12 Main St, Freeport")
    text(c, "Tonya")
    assert not any("book you in" in t or "WAITLIST" in t for t in texts_to(c))
    assert conv_of(c)["status"] == "closed"


def test_safety_net_outranks_open_alert():
    c = "+15550000714"
    miss(c)
    text(c, "A pipe burst and water is pouring everywhere")   # alert open, owner hasn't replied
    text(c, "I smell gas in my basement")
    assert "call 911" in texts_to(c)[-1]                       # safety branch, untouched by triage
    text(OWNER, "3", biz=TBIZ)                                 # ...and the alert still works after
    assert "isn't able to take this on" in texts_to(c)[-1]


def test_priority_sewage_raises_flow_urgency():
    c = "+15550000715"
    miss(c)
    text(c, "There is a sewage backup in my basement")
    text(c, "12 Main St, Hicksville")
    text(c, "Maria")
    assert any("URGENT" in t and "Urgency: emergency" in t and c in t for t in texts_to(OWNER))
    assert not any("book you in" in t for t in texts_to(c))    # emergencies still skip slots


def test_triage_absent_means_v1():
    c = "+15550000716"
    complete_lead(c, biz=PLAIN_BIZ)
    summaries = [t for t in texts_to(PLAIN_OWNER) if "New lead" in t and c in t]
    assert summaries and "Your day:" not in summaries[0]        # no load line without triage
    assert db.open_alerts(PLAIN_BIZ) == []                     # no actionable alerts
    before = len(texts_to(PLAIN_OWNER))
    text(PLAIN_OWNER, "1", biz=PLAIN_BIZ)                      # the owner's "1" is just a text (v1)
    assert not any("Done -" in t for t in texts_to(PLAIN_OWNER)[before:])


# ---------------- wants-a-call summary line ----------------
# A callback wish that is NOT a human demand (no "real person", no literal
# "call me" INSTEAD of a pick) used to evaporate: the customer got booked and
# the owner never heard about the call. Now it rides on the lead and prints as
# one "Wants a call" line in the summary; the owner decides whether to call.

def _summary_for(c, owner=OWNER):
    rows = [t for t in texts_to(owner) if "New lead" in t and c in t]
    assert rows, f"no summary for {c}"
    return rows[0]


def test_wants_call_pick_plus_call_books_and_stamps_summary():
    c = "+15550000960"
    complete_lead(c)
    assert "book you in" in texts_to(c)[-1]             # slots are on the table
    text(c, "1 and id like a call")                     # a pick AND a call wish, one text
    assert "booked for" in texts_to(c)[-1].lower()      # the pick still wins the booking
    summary = _summary_for(c)
    assert "Appointment:" in summary and "Wants a call" in summary
    assert summary.index("Appointment:") < summary.index("Wants a call")
    assert json.loads(conv_of(c)["lead"])["wants_call"] is True


def test_plain_booking_has_no_wants_call_line():
    c = "+15550000961"
    complete_lead(c)
    text(c, "1")
    assert "booked for" in texts_to(c)[-1].lower()
    summary = _summary_for(c)
    assert "Appointment:" in summary and "Wants a call" not in summary
    assert not json.loads(conv_of(c)["lead"]).get("wants_call")


def test_wants_call_mid_intake_persists_to_final_summary():
    c = "+15550000962"
    miss(c)
    text(c, "AC is dead, please call me")                # the wish arrives on turn one...
    text(c, "12 Main St, Hicksville")
    text(c, "Maria")
    assert "book you in" in texts_to(c)[-1]
    text(c, "2")
    assert "booked for" in texts_to(c)[-1].lower()
    summary = _summary_for(c)                            # ...and is still there at the end
    assert "Appointment:" in summary and "Wants a call" in summary
    assert json.loads(conv_of(c)["lead"])["wants_call"] is True


def test_wants_call_negation_does_not_stamp():
    c = "+15550000963"
    complete_lead(c)
    text(c, "don't call me, just book 1")
    assert "booked for" in texts_to(c)[-1].lower()      # the booking still happens
    summary = _summary_for(c)
    assert "Appointment:" in summary and "Wants a call" not in summary
    assert not json.loads(conv_of(c)["lead"]).get("wants_call")


def test_wants_call_spanish_stamps_summary():
    c = "+15550000964"
    miss(c)
    text(c, "Hola, mi aire acondicionado no funciona")
    text(c, "12 Main St, Hicksville")
    text(c, "Maria")
    assert "book you in" in texts_to(c)[-1]
    text(c, "1, llámenme por favor")
    assert "booked for" in texts_to(c)[-1].lower()
    summary = _summary_for(c)
    assert "Appointment:" in summary and "Wants a call" in summary


def test_human_request_flow_has_no_wants_call_line():
    c = "+15550000965"
    miss(c)
    text(c, "can I talk to a real person? please call me")
    assert "will call you back shortly" in texts_to(c)[-1]   # the promised-callback path, unchanged
    summary = _summary_for(c)
    assert "talk to a real person" in summary                # the owner hears the ask itself...
    assert "Wants a call" not in summary                     # ...not via a duplicate stamp
    assert not json.loads(conv_of(c)["lead"]).get("wants_call")
    assert conv_of(c)["status"] == "closed"


# ---------------- waitlist ----------------
# From here on the TBIZ book gets filled solid; these tests share that state in
# file order, the same way a real day accumulates.

def _exhaust_slots():
    dummies = 0
    while True:
        slots = schedule.available_slots(get_business(TBIZ), TBIZ, count=500)
        if not slots:
            return
        for s in slots:
            dummies += 1
            assert db.try_book(TBIZ, f"+1555999{dummies:04d}", s["start"], s["end"], "D", "i", "a")


def _clear_waitlist():
    """Retire every active waitlist row so a test's own customers are the line."""
    db._q("UPDATE waitlist SET status='done' WHERE business=? AND status IN ('waiting','offered')",
          (TBIZ,), write=True)


def _join_waitlist(c, issue="AC is dead"):
    complete_lead(c, issue=issue)
    assert "WAITLIST" in texts_to(c)[-1]               # full book -> the waitlist is offered
    text(c, "WAITLIST")
    assert "on the waitlist" in texts_to(c)[-1]
    row = db.waitlist_for(TBIZ, c)
    assert row and row["status"] == "waiting"
    return row


def _free_slot_via_dummy_cancel(dummy, day_offset):
    """Book a synthetic off-hours slot for a dummy, then free it through the real
    change flow - the cancellation hook is what offers it to the waitlist."""
    day = datetime.now(NY) + timedelta(days=day_offset)
    start = day.replace(hour=18, minute=0, second=0, microsecond=0).timestamp()
    assert db.try_book(TBIZ, dummy, start, start + 3600, "Dummy", "checkup", "1 Way")
    text(dummy, "cancel my appointment")
    text(dummy, "CANCEL")
    text(dummy, "YES")
    assert [a for a in db.list_appointments(TBIZ) if a["customer"] == dummy] == []
    return start


def test_waitlist_claim_on_cancellation():
    b = "+15550000720"
    complete_lead(b)
    assert "book you in" in texts_to(b)[-1]
    text(b, "1")                                       # B holds a normal booking
    b_appt = [a for a in db.list_appointments(TBIZ) if a["customer"] == b][0]
    _exhaust_slots()
    w1, w2 = "+15550000721", "+15550000722"
    _join_waitlist(w1)
    _join_waitlist(w2)
    assert any("Waitlist:" in t and w1 in t for t in texts_to(OWNER))
    text(b, "cancel my appointment")                   # B frees the slot...
    text(b, "CANCEL")
    text(b, "YES")
    offer = [t for t in texts_to(w1) if "Reply YES within" in t]
    assert len(offer) == 1                             # ...and it goes to the head of the line
    assert not any("Reply YES within" in t for t in texts_to(w2))
    text(w1, "YES")
    assert "booked for" in texts_to(w1)[-1].lower()
    mine = [a for a in db.list_appointments(TBIZ) if a["customer"] == w1]
    assert len(mine) == 1 and mine[0]["start"] == b_appt["start"]
    assert db.waitlist_row(db.waitlist_for(TBIZ, w2)["id"])["status"] == "waiting"
    assert any("Appointment:" in t and w1 in t for t in texts_to(OWNER))


def test_waitlist_join_offer_and_decline():
    full = "+15550000723"
    complete_lead(full)
    assert "WAITLIST" in texts_to(full)[-1]           # still a full book
    text(full, "WAITLIST")
    assert "on the waitlist" in texts_to(full)[-1]
    assert any("Waitlist:" in t and full in t for t in texts_to(OWNER))
    assert all(a["customer"] != full for a in db.open_alerts(TBIZ))   # joining registers no actionable alert
    no = "+15550000724"
    complete_lead(no)
    text(no, "call me")                                # declining closes with a plain summary
    assert db.waitlist_for(TBIZ, no) is None
    assert any("New lead" in t and no in t for t in texts_to(OWNER))
    assert not any("Waitlist:" in t and no in t for t in texts_to(OWNER))
    assert all(a["customer"] != no for a in db.open_alerts(TBIZ))     # a plain close registers none either


def test_waitlist_offer_expires_to_next_in_line():
    _clear_waitlist()
    w1, w2 = "+15550000725", "+15550000726"
    _join_waitlist(w1)
    _join_waitlist(w2)
    start = _free_slot_via_dummy_cancel("+15550000727", 1)
    assert any("Reply YES within" in t for t in texts_to(w1))
    row = db.waitlist_for(TBIZ, w1)
    db._q("UPDATE waitlist SET offer_ts=? WHERE id=?", (time.time() - 3600, row["id"]), write=True)
    triage.process_timeouts(TBIZ, get_business(TBIZ))   # the claim window lapses
    assert db.waitlist_row(row["id"])["status"] == "passed"
    assert any("Reply YES within" in t for t in texts_to(w2))   # next in line gets it
    text(w2, "YES")
    mine = [a for a in db.list_appointments(TBIZ) if a["customer"] == w2]
    assert len(mine) == 1 and mine[0]["start"] == start


def test_waitlist_claim_race_loses_safe():
    _clear_waitlist()
    w = "+15550000728"
    _join_waitlist(w)
    start = _free_slot_via_dummy_cancel("+15550000729", 2)
    assert any("Reply YES within" in t for t in texts_to(w))
    racer = "+15550000730"
    assert db.try_book(TBIZ, racer, start, start + 3600, "R", "i", "a")   # direct booking wins
    text(w, "YES")
    assert "just taken" in texts_to(w)[-1]
    assert [a for a in db.list_appointments(TBIZ) if a["customer"] == w] == []
    assert len([a for a in db.list_appointments(TBIZ) if a["start"] == start]) == 1
    assert db.waitlist_for(TBIZ, w)["status"] == "waiting"                  # still first in line


def test_waitlist_pass_goes_to_next():
    _clear_waitlist()
    w1, w2 = "+15550000731", "+15550000732"
    _join_waitlist(w1)
    _join_waitlist(w2)
    _free_slot_via_dummy_cancel("+15550000733", 3)
    assert any("Reply YES within" in t for t in texts_to(w1))
    text(w1, "NO")
    assert "next person" in texts_to(w1)[-1]
    assert db.waitlist_for(TBIZ, w1) is None or db.waitlist_for(TBIZ, w1)["status"] != "offered"
    assert any("Reply YES within" in t for t in texts_to(w2))


def test_stop_mid_waitlist_offer():
    _clear_waitlist()
    w1, w2 = "+15550000734", "+15550000735"
    _join_waitlist(w1)
    _join_waitlist(w2)
    _free_slot_via_dummy_cancel("+15550000736", 4)
    assert any("Reply YES within" in t for t in texts_to(w1))
    text(w1, "STOP")
    assert db.is_opted_out(TBIZ, w1)
    row = [r for r in db._q("SELECT * FROM waitlist WHERE business=? AND customer=?", (TBIZ, w1))][0]
    assert row["status"] == "left"
    assert any("Reply YES within" in t for t in texts_to(w2))   # the offer moved on at once
