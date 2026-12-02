"""Tests for the support bot: your clients texting YOU for help."""
import os
import tempfile

os.environ.update(DB_PATH=tempfile.mktemp(suffix=".db"), LLM_PROVIDER="fake", SMS_MODE="console",
                  DEV_ROUTES="1", BUSINESSES_FILE="config/businesses.example.json")

from fastapi.testclient import TestClient  # noqa: E402

from app import db  # noqa: E402
from app.main import app  # noqa: E402

db.init()  # this file uses its own temp DB; app.main only init'd the first file's

client = TestClient(app)
SUPPORT, YOU = "+15555550900", "+15555550909"


def texts_to(number):
    return [r["body"] for r in reversed(db.list_outbox()) if r["to_number"] == number]  # oldest first


def text(customer, body):
    return client.post("/support/incoming", data={"To": SUPPORT, "From": customer, "Body": body})


def test_support_answers_runbook_question_without_escalating():
    c = "+15550000201"
    text(c, "how do I change my hours?")
    replies = texts_to(c)
    assert len(replies) == 1 and "hours" in replies[0].lower()
    assert texts_to(YOU) == []  # handled, no human needed


def test_support_health_check_tool():
    c = "+15550000202"
    text(c, "is the system down right now?")
    assert "running fine" in texts_to(c)[-1]


def test_support_escalates_to_human():
    c = "+15550000203"
    text(c, "I need to talk to a human about this")
    assert "flagged" in texts_to(c)[-1].lower()
    you = texts_to(YOU)
    assert len(you) == 1 and "escalation" in you[0].lower() and c in you[0]


def test_support_twilio_check_in_demo_mode():
    c = "+15550000204"
    text(c, "what's my Twilio balance?")
    # console/demo mode can't reach Twilio: honest reply, no fake numbers
    assert "couldn't reach" in texts_to(c)[-1]


def test_support_unknown_number_ignored():
    r = client.post("/support/incoming", data={"To": "+19999999999", "From": "+15550000205", "Body": "hi"})
    assert r.status_code == 200
    assert texts_to("+15550000205") == []
