"""Sending texts + verifying that incoming webhooks really come from Twilio."""
import base64
import hashlib
import hmac
import os

import httpx

from . import db


def send_sms(to: str, from_: str, body: str) -> None:
    db.log_outbox(to, from_, body)  # audit log of everything we send
    if os.getenv("SMS_MODE", "console") == "console":
        print(f"  [SMS {from_} -> {to}] {body}")
        return
    sid, token = os.environ["TWILIO_ACCOUNT_SID"], os.environ["TWILIO_AUTH_TOKEN"]
    r = httpx.post(
        f"https://api.twilio.com/2010-04-01/Accounts/{sid}/Messages.json",
        data={"To": to, "From": from_, "Body": body},
        auth=(sid, token), timeout=15,
    )
    r.raise_for_status()


def valid_signature(url: str, params: dict, signature: str) -> bool:
    """Twilio signs each webhook: base64(HMAC-SHA1(auth_token, url + sorted key+value pairs)).
    Without this check, anyone who finds your URL could trigger texts."""
    token = os.environ.get("TWILIO_AUTH_TOKEN", "")
    data = url + "".join(k + str(params[k]) for k in sorted(params))
    digest = hmac.new(token.encode(), data.encode(), hashlib.sha1).digest()
    return hmac.compare_digest(base64.b64encode(digest).decode(), signature)
