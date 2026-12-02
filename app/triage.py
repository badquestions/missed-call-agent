"""TRIAGE. The deterministic layer that helps the owner DECIDE what to do with a
lead: how full is today, what happens when he answers an alert with 1/2/3, who is
waiting for a cancellation. No model anywhere in here - every rule is Python, every
customer-facing text is a template, and every business rule comes from the
business's own "triage" config block (set at intake, like scheduling.changes).

Design rules (TRIAGE-DESIGN.md):
  1. The agent never silently drops a lead.
  2. The owner decides; the agent makes it one reply (1/2/3 on an alert).
  3. Prioritization inputs are facts: words, live schedule load, per-trade tables.
A business with no "triage" block (or enabled=false) gets none of this - v1
behaviour, byte for byte."""
import re
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from . import db, schedule, sms

RANKS = {"routine": 0, "soon": 1, "emergency": 2}


def get_config(biz: dict) -> dict | None:
    """The business's triage config with defaults filled in, or None when triage
    is off for this business (the v1 path - nothing in this module may run)."""
    t = biz.get("triage") or {}
    if not t.get("enabled"):
        return None
    load = t.get("load") or {}
    return {
        "owner_reply_window_minutes": float(t.get("owner_reply_window_minutes", 15)),
        "waitlist_claim_minutes": float(t.get("waitlist_claim_minutes", 30)),
        "quick_reply": bool(t.get("quick_reply", True)),
        "waitlist": bool(t.get("waitlist", True)),
        "tight_at": int(load.get("tight_at", 1)),
        "full_at": int(load.get("full_at", 4)),
        "priority_overrides": [o for o in (t.get("priority_overrides") or [])
                               if isinstance(o, dict) and o.get("match") and o.get("tier") in RANKS],
    }


def _tz(biz: dict) -> ZoneInfo:
    s = schedule.get_config(biz) or {}
    return ZoneInfo(s.get("timezone", "America/New_York"))


# ---------------- load line ----------------

def load_descriptor(biz: dict, business_number: str, now: datetime | None = None) -> str:
    """'Your day: OPEN (0 jobs)' / TIGHT / FULL, counted from the appointments
    table for the business-local today. This is the conflict the owner needs to
    see the second an alert lands: not just WHAT the job is, but what it would
    have to displace."""
    cfg = get_config(biz) or {"tight_at": 1, "full_at": 4}
    tz = _tz(biz)
    now = now or datetime.now(tz)
    day = now.date()
    start = datetime(day.year, day.month, day.day, tzinfo=tz).timestamp()
    end = start + 24 * 3600
    n = db.count_appointments_between(business_number, start, end)
    word = "FULL" if n >= cfg["full_at"] else ("TIGHT" if n >= cfg["tight_at"] else "OPEN")
    return f"Your day: {word} ({n} job{'s' if n != 1 else ''})"


# ---------------- priority tables ----------------
# The "industry knowledge" as data, not model vibes: active damage and
# life-safety are already forced by agent's deterministic nets before this runs.
# What lives here is the tier judgment a good dispatcher carries: sewage is never
# routine, and "no heat" is an emergency in January and a shrug in July.

SEWAGE_WORDS = re.compile(r"sewage|sewer (backup|backed|line)", re.I)
NO_HEAT_WORDS = re.compile(r"no heat|no heating|without heat|heat (is|went) out", re.I)
_HEATING_MONTHS = {11, 12, 1, 2, 3}     # Nov-Mar: a dead furnace can freeze pipes / people
_SUMMER_MONTHS = {5, 6, 7, 8, 9}        # May-Sep: heating work queues like anything else


def priority_floor(text: str, biz: dict, now: datetime | None = None) -> str:
    """The deterministic urgency floor for a triage-enabled business: the v1
    word-based tier, adjusted by the per-trade table above, with the business's
    own configured overrides applied last (an owner's rule beats the table)."""
    from . import agent  # lazy: agent imports this module
    tier = agent.classify_urgency(text)
    if SEWAGE_WORDS.search(text):
        tier = "emergency"
    if NO_HEAT_WORDS.search(text) and tier != "emergency":
        month = (now or datetime.now(_tz(biz))).astimezone(_tz(biz)).month
        if month in _HEATING_MONTHS:
            tier = "emergency"
        elif month in _SUMMER_MONTHS:
            tier = "routine"
        else:
            tier = "soon"
    cfg = get_config(biz)
    for override in (cfg or {}).get("priority_overrides", []):
        if str(override["match"]).lower() in text.lower():
            tier = override["tier"]          # business-level override wins
    return tier


def raised(current: str | None, floor: str) -> str:
    """Raise-only merge: a table tier can lift a too-low label, never lower one
    the deterministic nets or the model already set higher."""
    if RANKS.get(str(current), -1) >= RANKS[floor]:
        return str(current)
    return floor


# ---------------- language ----------------

def lang_of(blob: str) -> str:
    """Pick the canned-text language the way agent.py does for its own replies."""
    from . import agent  # lazy: agent imports this module
    return "es" if agent.SPANISH_HINT.search(blob or "") else "en"


def lang_for_conversation(conversation_id) -> str:
    row = db.get_conversation(conversation_id) if conversation_id else None
    if not row:
        return "en"
    import json
    try:
        history = json.loads(row["history"])
    except (json.JSONDecodeError, TypeError):
        return "en"
    return lang_of(" ".join(m.get("content", "") for m in history if m.get("role") == "user"))


# The urgent alert's footer: the owner is told the 1/2/3 codes exist in the
# alert itself (added Oct 21 after the in-chat enactment caught that the alert
# never mentioned them). Exact wording approved by the user.
ALERT_FOOTER = "Reply 1: I'm calling them · 2: offer next opening · 3: can't take it"


# ---------------- customer-facing templates ----------------
# Triage texts are templates on purpose: the model never words a decision.

def calling_text(biz: dict, lang: str) -> str:
    if lang == "es":
        return f"El dueño de {biz['name']} le va a llamar ahora."
    return f"The owner of {biz['name']} is calling you now."


def status_text(biz: dict, lang: str) -> str:
    if lang == "es":
        return (f"Hola, soy el asistente automático de {biz['name']} otra vez. El dueño ya "
                "recibió su solicitud y se comunicará con usted en cuanto pueda. "
                "Gracias por su paciencia.")
    return (f"Hi, this is the automated assistant for {biz['name']} again. The owner has "
            "been alerted about your request and will reach out as soon as they can. "
            "Thanks for your patience.")


def release_text(biz: dict, lang: str, property_urgent: bool = False) -> str:
    """The graceful release: honest, kind, safety advice first where relevant,
    door left open. Never blame, never a fake promise."""
    from . import agent  # lazy: reuse the exact vetted shutoff wording, unchanged
    if lang == "es":
        body = (f"Lamentamos decirle que {biz['name']} no puede aceptar este trabajo en este "
                "momento, y no queremos dejarle esperando. Si es urgente, otra compañía local "
                "podría atenderle antes. Gracias por pensar en nosotros.")
    else:
        body = (f"We're sorry - {biz['name']} isn't able to take this on right now, and we "
                "don't want to leave you waiting. If it's urgent, another local company may "
                "be able to get to you sooner. Thank you for thinking of us.")
    return (agent.WATER_REPLY[lang] + " " + body) if property_urgent else body


def waitlist_offer_text(biz: dict, name: str | None, lang: str, claim_minutes: float) -> str:
    if lang == "es":
        return (f"Gracias{', ' + name if name else ''}. Todos los espacios de {biz['name']} "
                "están llenos por ahora. ¿Quiere entrar a la lista de espera? Responda "
                "ESPERA y le avisaré en cuanto se abra un espacio: tendrá "
                f"{claim_minutes:g} minutos para aceptarlo. O diga «llámenme» si prefiere.")
    return (f"Thanks{', ' + name if name else ' there'}! All of {biz['name']}'s upcoming "
            "slots are full right now. Want me to put you on the waitlist? Reply WAITLIST "
            f"and I'll text you the moment a slot opens - you'll have {claim_minutes:g} "
            "minutes to claim it. Or say 'call me' instead.")


def waitlist_joined_text(biz: dict, lang: str) -> str:
    if lang == "es":
        return (f"Ya está en la lista de espera de {biz['name']}. Si se abre un espacio, "
                "le avisaré por aquí. Es en orden de llegada.")
    return (f"You're on the waitlist for {biz['name']}. If a slot opens up, I'll text "
            "you here - first come, first served.")


def claim_offer_text(biz: dict, label: str, lang: str, claim_minutes: float) -> str:
    if lang == "es":
        return (f"Buenas noticias: se abrió un espacio con {biz['name']}: {label}. "
                f"Responda SÍ en los próximos {claim_minutes:g} minutos para reservarlo, "
                "o NO para pasarlo a la siguiente persona.")
    return (f"Good news - a slot just opened with {biz['name']}: {label}. Reply YES "
            f"within {claim_minutes:g} minutes to book it, or NO to pass it to the "
            "next person in line.")


def claimed_text(biz: dict, label: str, lang: str) -> str:
    if lang == "es":
        return f"Su cita quedó reservada para el {label}. {biz['name']} le atenderá entonces."
    return f"You're booked for {label}. {biz['name']} will see you then."


def claim_failed_text(biz: dict, lang: str) -> str:
    if lang == "es":
        return ("Lo siento, ese espacio se ocupó justo ahora. Sigue en la lista de "
                "espera y le avisaré en cuanto se abra otro.")
    return ("Sorry, that slot was just taken. You're still on the waitlist and I'll "
            "text you the moment another one opens.")


def pass_text(biz: dict, lang: str) -> str:
    if lang == "es":
        return "Sin problema. Le ofreceré el espacio a la siguiente persona en la lista."
    return "No problem - I'll offer that slot to the next person in line."


# ---------------- the waitlist offer engine ----------------

def offer_slot_to_head(biz: dict, business_number: str, slot: dict) -> bool:
    """Offer one specific freed/open slot to the head of the waitlist. Skips (and
    retires) anyone who opted out or has since booked. Returns True when an offer
    went out. The slot itself is only ever TAKEN by db.try_book at claim time -
    offering never reserves, so a direct booking can legitimately win the race
    and the claim then fails safe."""
    cfg = get_config(biz)
    if not cfg or not cfg["waitlist"]:
        return False
    if not db.slot_free(business_number, slot["start"], slot["end"]):
        return False
    while True:
        head = db.waitlist_next_waiting(business_number)
        if not head:
            return False
        if db.is_opted_out(business_number, head["customer"]):
            db.update_waitlist(head["id"], status="left")
            continue
        if db.upcoming_appointment(business_number, head["customer"]):
            db.update_waitlist(head["id"], status="done")
            continue
        db.update_waitlist(head["id"], status="offered", offer_start=slot["start"],
                           offer_end=slot["end"], offer_ts=time.time())
        lang = lang_for_conversation(head["conversation"])
        sms.send_sms(head["customer"], business_number,
                     claim_offer_text(biz, schedule.label_for(biz, slot["start"]), lang,
                                      cfg["waitlist_claim_minutes"]))
        return True


# ---------------- timeouts ----------------

def process_timeouts(business_number: str, biz: dict, now_ts: float | None = None) -> dict:
    """The lazy sweep (no scheduler exists in this app; like the follow-up window,
    time is checked when the next event arrives - and tests call this directly
    after backdating timestamps, the same pattern v1 tests use).

    Two jobs:
    - an owner alert nobody answered inside the window earns the customer
      EXACTLY ONE status text, so nobody hangs in silence;
    - a waitlist offer whose claim window lapsed passes the slot down the line.
    The owner can still act after the status text - it promises nothing more
    than 'the owner has been alerted', so a late 1/2/3 never contradicts it."""
    cfg = get_config(biz)
    out = {"status_texts": 0, "offers_expired": 0}
    if not cfg:
        return out
    now_ts = now_ts if now_ts is not None else time.time()
    window = cfg["owner_reply_window_minutes"] * 60
    for alert in db.open_alerts(business_number):
        if alert["status_sent"] or alert["created"] + window > now_ts:
            continue
        if db.is_opted_out(business_number, alert["customer"]):
            db.update_alert(alert["id"], status_sent=1)
            continue
        import json
        conv = db.get_conversation(alert["conversation"])
        lead = {}
        if conv:
            try:
                lead = json.loads(conv["lead"])
            except (json.JSONDecodeError, TypeError):
                lead = {}
        if lead.get("released"):
            db.update_alert(alert["id"], status_sent=1)
            continue
        sms.send_sms(alert["customer"], business_number,
                     status_text(biz, lang_for_conversation(alert["conversation"])))
        db.update_alert(alert["id"], status_sent=1)
        out["status_texts"] += 1
    claim = cfg["waitlist_claim_minutes"] * 60
    for row in db.waitlist_offered(business_number):
        if row["offer_ts"] and row["offer_ts"] + claim <= now_ts:
            db.update_waitlist(row["id"], status="passed")
            out["offers_expired"] += 1
            offer_slot_to_head(biz, business_number,
                               {"start": row["offer_start"], "end": row["offer_end"]})
    return out
