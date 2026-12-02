"""The web server. Twilio (the phone company API) calls these URLs when things happen:
  /voice/incoming   - someone dialed the business's number -> we ring the owner's real phone
  /voice/after-dial - ringing ended -> if the owner didn't pick up, start the text conversation
  /sms/incoming     - the customer texted back -> hand it to the agent"""
import os
from xml.sax.saxutils import escape

from dotenv import load_dotenv

load_dotenv()

from fastapi import Depends, FastAPI, HTTPException, Request  # noqa: E402
from fastapi.responses import Response  # noqa: E402

from . import agent, db, sms, support  # noqa: E402
from .config import get_business  # noqa: E402

db.init()
app = FastAPI(title="Missed-call agent")


def _twiml(inner: str = "") -> Response:
    return Response(f"<?xml version='1.0' encoding='UTF-8'?><Response>{inner}</Response>",
                    media_type="application/xml")


async def _verified(request: Request) -> dict:
    form = dict((await request.form()).items())
    if os.getenv("TWILIO_VALIDATE", "0") == "1":
        url = os.getenv("PUBLIC_BASE_URL", "").rstrip("/") + request.url.path
        if not sms.valid_signature(url, form, request.headers.get("X-Twilio-Signature", "")):
            raise HTTPException(status_code=403, detail="bad signature")
    return form


@app.get("/health")
def health():
    return {"ok": True}


@app.post("/voice/incoming")
async def voice_incoming(form: dict = Depends(_verified)):
    biz = get_business(form.get("To", ""))
    if not biz:
        return _twiml("<Say>Sorry, this number is not set up.</Say>")
    return _twiml(f'<Dial timeout="20" action="/voice/after-dial">{escape(biz["owner_phone"])}</Dial>')


@app.post("/voice/after-dial")
async def voice_after_dial(form: dict = Depends(_verified)):
    if form.get("DialCallStatus") != "completed":  # no-answer / busy / failed = a missed call
        agent.start_conversation(form.get("To", ""), form.get("From", ""))
        return _twiml("<Say>Sorry we missed your call. We are texting you right now.</Say>")
    return _twiml()


@app.post("/sms/incoming")
async def sms_incoming(form: dict = Depends(_verified)):
    agent.handle_inbound(form.get("To", ""), form.get("From", ""), form.get("Body", ""))
    return _twiml()


@app.post("/support/incoming")
async def support_incoming(form: dict = Depends(_verified)):
    """Texts to YOUR support line (from your clients, not their customers)."""
    support.handle_support_inbound(form.get("To", ""), form.get("From", ""), form.get("Body", ""))
    return _twiml()


if os.getenv("DEV_ROUTES", "0") == "1":  # local debugging only; never enable in production
    @app.get("/dev/conversations")
    def dev_conversations():
        return db.list_conversations()

    @app.get("/dev/outbox")
    def dev_outbox():
        return db.list_outbox()

    @app.get("/dev/appointments")
    def dev_appointments(business: str = ""):
        return db.list_appointments(business) if business else []
