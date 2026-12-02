"""One function, three backends. The agent never cares which model answers.
complete(system, messages) -> the model's raw text."""
import json
import os
import re

import httpx


def complete(system: str, messages: list[dict]) -> str:
    provider = os.getenv("LLM_PROVIDER", "fake")
    if provider == "anthropic":
        r = httpx.post(
            "https://api.anthropic.com/v1/messages",
            headers={"x-api-key": os.environ["ANTHROPIC_API_KEY"],
                     "anthropic-version": "2023-06-01", "content-type": "application/json"},
            json={"model": os.getenv("ANTHROPIC_MODEL", "claude-haiku-4-5-20251001"),
                  "max_tokens": 400, "system": system, "messages": messages},
            timeout=30,
        )
        r.raise_for_status()
        return r.json()["content"][0]["text"]
    if provider == "ollama":  # free, runs on your own machine
        r = httpx.post(
            "http://localhost:11434/api/chat",
            json={"model": os.getenv("OLLAMA_MODEL", "qwen3.5:9b"), "stream": False, "format": "json",
                  "think": False,  # qwen3-class models "think" out loud for minutes by
                                   # default; this agent needs a short JSON reply, not an essay
                  "messages": [{"role": "system", "content": system}] + messages},
            timeout=300,  # a cold model load + first reply can legitimately take a while
        )
        r.raise_for_status()
        return r.json()["message"]["content"]
    return _fake_support(system, messages) if "text-message support assistant" in system \
        else _fake_lead(system, messages)


# Phrases the fake model treats as non-leads / mere messages. Kept narrow on purpose:
# a misfire closes the conversation with no owner text, so "selling" alone is too broad -
# only solicitor-style selling (services/marketing/leads) counts, not "selling my car".
_NOT_A_LEAD = re.compile(
    r"wrong number|solicit|cold call|job application|looking for a job|apply(ing)? for a job|"
    r"are you hiring|position open|selling (services|marketing|leads|insurance|ads)\b", re.I)
_MESSAGE = re.compile(
    r"just (wanted to )?let(ting)? you know|just a message|existing customer|"
    r"pass (this|a message) (along|on|to)|message for the owner", re.I)
_LIFE_SAFETY = re.compile(
    r"smell\w* (of |like )?gas|gas leak|carbon monoxide|\bco (alarm|detector)|\bsmoke\b|\bfire\b|"
    r"can(?:not|'t) breathe|unconscious|not breathing|chest pain|\btrapped\b|intruder", re.I)
_PROPERTY_URGENT = re.compile(r"flood\w*|burst pipe|water (is )?(pouring|gushing|everywhere)", re.I)


def _fake_lead(system: str, messages: list[dict]) -> str:
    """Rule-based stand-in so you can develop and test with no API key and no cost.
    It reads the COLLECT line from the system prompt (agent._system writes it) and fills
    those fields positionally: turn 1 = first collected field, turn 2 = second, and so on.
    When the system prompt carries an AVAILABLE SLOTS block it also understands picking
    a slot number or declining. Also recognizes not_a_lead and message conversations."""
    users = [m["content"] for m in messages if m["role"] == "user" and not m["content"].startswith("[event]")]
    n = len(users)
    blob = " ".join(users).lower()

    m = re.search(r"^COLLECT:\s*(.+)$", system, re.M)   # the machine-readable collect contract
    collect = [f.strip() for f in m.group(1).split(",")] if m \
        else ["issue", "address_or_area", "name"]
    life_safety = bool(_LIFE_SAFETY.search(blob))
    property_urgent = bool(_PROPERTY_URGENT.search(blob))
    emergency = life_safety or property_urgent

    if life_safety:
        return json.dumps({
            "reply": "Get to safety and call 911 now. I've alerted the owner urgently.",
            "lead": {"issue": users[-1]}, "emergency": True, "done": False,
            "booking": None, "kind": "lead"})

    if _NOT_A_LEAD.search(blob):
        return json.dumps({"reply": "No worries - this is the business's text line. Have a good one!",
                           "lead": {}, "emergency": False, "done": True, "booking": None,
                           "kind": "not_a_lead"})

    lead = {}
    if _MESSAGE.search(blob):                       # existing customer passing along a message
        if n >= 1:
            lead["issue"] = users[0]
        if n >= 2:
            lead["name"] = users[1]
        done = n >= 2
        reply = "Thanks! Who's this?" if n == 1 else "Thanks, I've passed your message along."
        return json.dumps({"reply": reply, "lead": lead, "emergency": emergency,
                           "done": done, "booking": None, "kind": "message"})

    for i in range(min(n, len(collect))):            # positional: user's turns fill COLLECT fields
        lead[collect[i]] = users[i]
    slots = re.findall(r"^(\d+)\) (.+)$", system, re.M)  # the numbered slots we offered

    booking, done = None, n >= len(collect)
    if slots and n > len(collect) and not emergency:  # customer is answering the slot offer
        last = users[-1]
        m = re.search(r"\b(\d+)\b", last)
        if m and 1 <= int(m.group(1)) <= len(slots):
            booking, done = int(m.group(1)), True
            reply = f"Booking slot {booking}."
        elif re.search(r"\b(no|nope|nah|call me|don't|dont)\b", last, re.I):
            reply = "No problem, we'll call you."
        else:
            done = False
            reply = "Which number would you like?"
    elif n < len(collect):
        nxt = collect[n]
        if nxt == "address_or_area":
            reply = "Got it. What's the address or town where you need service?"
        elif nxt == "name":
            reply = "Thanks. And what's your name?"
        else:
            reply = f"Thanks! What's your {nxt.replace('_', ' ')}?"
    else:
        reply = "Thanks! Someone from the team will call you back shortly."
    return json.dumps({"reply": reply, "lead": lead, "emergency": emergency,
                       "done": done, "booking": booking, "kind": "lead"})


def _fake_support(system: str, messages: list[dict]) -> str:
    """Scripted stand-in for the support bot. Understands tool calls: keyword ->
    tool call, then turns the [tool result] into a plain-English reply."""
    users = [m["content"] for m in messages if m["role"] == "user"]
    last = users[-1] if users else ""

    m = re.search(r"\[tool result: (\w+)\] (\{.*\})", last, re.S)
    if m:  # second turn: turn the tool result into a human reply
        name, raw = m.group(1), m.group(2)
        try:
            res = json.loads(raw)
        except json.JSONDecodeError:
            res = {}
        if name == "check_health":
            reply = ("All systems are running fine on my end." if res.get("ok")
                     else f"Something looks off: {res.get('detail', 'unknown error')}. I've flagged it for a human.")
        elif name == "check_twilio":
            reply = (f"Your Twilio balance is {res['balance']}." if res.get("balance")
                     else "I couldn't reach the Twilio dashboard just now — I've flagged it for a human.")
        elif name == "escalate":
            reply = "Got it — I've flagged this for a human and you'll hear back shortly."
        else:
            reply = "Done — let me know if you need anything else."
        return json.dumps({"reply": reply, "tool": None})

    low = last.lower()
    if re.search(r"\b(down|offline|working|running|up\?)\b", low):
        return json.dumps({"reply": None, "tool": {"name": "check_health", "args": {}}})
    if re.search(r"\b(balance|twilio|bill|cost|charged)\b", low):
        return json.dumps({"reply": None, "tool": {"name": "check_twilio", "args": {}}})
    if re.search(r"\b(human|person|call me|someone real)\b", low):
        return json.dumps({"reply": None, "tool": {"name": "escalate", "args": {"summary": last[:200]}}})
    if "hour" in low:
        return json.dumps({"reply": "To change your hours, just text me the new hours and I'll update your config, usually same day.", "tool": None})
    if "lead" in low:
        return json.dumps({"reply": "Every lead arrives by text the moment it's captured, with booked appointments listed in the summary.", "tool": None})
    return json.dumps({"reply": None, "tool": {"name": "escalate", "args": {"summary": last[:200]}}})
