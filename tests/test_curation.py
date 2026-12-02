import json
import os
import tempfile

os.environ.update(DB_PATH=tempfile.mktemp(suffix=".db"), LLM_PROVIDER="fake", SMS_MODE="console",
                  DEV_ROUTES="1")

# This file writes its OWN businesses config: a curated auto repair shop.
# (Each test file gets its own env before importing app - see the shared-import DB_PATH lesson.)
AUTO = {
    "name": "Indy Auto Works",
    "trade": "auto repair",
    "service_area": "Indianapolis, IN",
    "hours": "Mon-Fri 8am-5pm",
    "owner_phone": "+15555550333",
    "ask_address": False,
    "services": ["brakes", "oil changes", "tires"],
    "not_offered": ["body work", "paint"],
    "notes": "Customers bring their car to the shop - never ask for a home address.",
    "intake": [{"key": "vehicle", "label": "Vehicle", "ask": "What car is it - year, make and model?"}],
}
BIZ_NUM = "+15555550300"
OWNER = "+15555550333"
_cfg_path = tempfile.mktemp(suffix=".json")
with open(_cfg_path, "w") as f:
    json.dump({BIZ_NUM: AUTO}, f)
os.environ["BUSINESSES_FILE"] = _cfg_path

from fastapi.testclient import TestClient  # noqa: E402

from app import agent, db  # noqa: E402
from app.main import app  # noqa: E402

db.init()
client = TestClient(app)


def texts_to(number):
    return [r["body"] for r in reversed(db.list_outbox()) if r["to_number"] == number]  # oldest first


def miss(customer, status="no-answer"):
    return client.post("/voice/after-dial", data={"To": BIZ_NUM, "From": customer, "DialCallStatus": status})


def text(customer, body):
    return client.post("/sms/incoming", data={"To": BIZ_NUM, "From": customer, "Body": body})


def test_prompt_carries_the_curation():
    sys = agent._system(AUTO)
    assert "COLLECT: issue, name, vehicle" in sys          # machine-readable order: no address
    assert "brakes" in sys and "oil changes" in sys       # services offered
    assert "body work" in sys                             # services NOT offered
    assert "never ask for a home address" in sys          # owner notes
    assert "What car is it" in sys                        # intake question
    assert '"kind"' in sys or "not_a_lead" in sys         # kind classification contract


def test_default_business_keeps_old_collect_order():
    sys = agent._system({"name": "X", "trade": "plumbing", "service_area": "NY", "hours": "9-5",
                         "owner_phone": "+1"})
    assert "COLLECT: issue, address_or_area, name" in sys


def test_no_address_flow_completes_and_summarizes_vehicle():
    c = "+15550000301"
    miss(c)
    text(c, "brakes are grinding")
    text(c, "Dave")
    text(c, "2019 F-150")
    owner = texts_to(OWNER)
    assert len(owner) == 1
    summary = owner[0]
    assert "New lead" in summary
    assert "Dave" in summary and "brakes" in summary
    assert "Vehicle: 2019 F-150" in summary              # intake field under its label
    assert "Where: ?" not in summary and "Where:" not in summary  # no address was ever asked
    assert db.list_conversations()[0]["status"] == "closed"


def test_wrong_number_gets_polite_close_and_owner_gets_nothing():
    c = "+15550000302"
    miss(c)
    before = len(texts_to(OWNER))
    text(c, "sorry, wrong number")
    assert len(texts_to(OWNER)) == before                # the owner is never bothered
    assert db.list_conversations()[0]["status"] == "closed"


def test_job_seeker_gets_polite_close():
    c = "+15550000303"
    miss(c)
    before = len(texts_to(OWNER))
    text(c, "hi, I'm looking for a job, are you hiring mechanics?")
    assert len(texts_to(OWNER)) == before
    assert db.list_conversations()[0]["status"] == "closed"


def test_message_kind_relays_to_owner():
    c = "+15550000304"
    miss(c)
    before = len(texts_to(OWNER))
    text(c, "just wanted to let you know your tech left his toolbox in my driveway")
    text(c, "Dave")
    new_owner = texts_to(OWNER)[before:]
    assert len(new_owner) == 1
    assert "Message" in new_owner[0] and "New lead" not in new_owner[0]
    assert "toolbox" in new_owner[0] and "Dave" in new_owner[0]
    assert "Appointment:" not in new_owner[0]             # messages never offer booking
    assert db.list_conversations()[0]["status"] == "closed"


def test_spam_thread_does_not_forward_followups():
    c = "+15550000305"
    miss(c)
    text(c, "sorry, wrong number")
    before = len(texts_to(OWNER))
    text(c, "hello?")                                    # spammer texts again within the window
    assert len(texts_to(OWNER)) == before
