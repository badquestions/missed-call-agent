"""Tiny SQLite layer. Three tables:
conversations - one row per missed-call lead (chat history + extracted lead info)
optouts       - people who texted STOP; we never text them again
outbox        - audit log of every text we send (also how tests check behaviour)"""
import json
import os
import sqlite3
import time


def _conn():
    c = sqlite3.connect(os.getenv("DB_PATH", "data.db"))
    c.row_factory = sqlite3.Row
    return c


def _q(sql, args=(), one=False, write=False):
    c = _conn()
    try:
        cur = c.execute(sql, args)
        rows = cur.fetchone() if one else cur.fetchall()
        if write:
            c.commit()
        return rows
    finally:
        c.close()


def init():
    c = _conn()
    c.executescript(
        """
        CREATE TABLE IF NOT EXISTS conversations(
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          business TEXT NOT NULL, customer TEXT NOT NULL,
          status TEXT NOT NULL DEFAULT 'open',
          history TEXT NOT NULL DEFAULT '[]',
          lead TEXT NOT NULL DEFAULT '{}',
          notified INTEGER NOT NULL DEFAULT 0,
          slots TEXT NOT NULL DEFAULT '[]',
          created REAL NOT NULL, updated REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS appointments(
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          business TEXT NOT NULL, customer TEXT NOT NULL,
          start REAL NOT NULL, end REAL NOT NULL,
          name TEXT, issue TEXT, address TEXT, created REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS triage_alerts(
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          business TEXT NOT NULL, customer TEXT NOT NULL, conversation INTEGER,
          urgent INTEGER NOT NULL DEFAULT 0,
          status TEXT NOT NULL DEFAULT 'open',
          action TEXT, status_sent INTEGER NOT NULL DEFAULT 0,
          created REAL NOT NULL, updated REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS waitlist(
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          business TEXT NOT NULL, customer TEXT NOT NULL, conversation INTEGER,
          status TEXT NOT NULL DEFAULT 'waiting',
          offer_start REAL, offer_end REAL, offer_ts REAL,
          created REAL NOT NULL, updated REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS optouts(
          business TEXT, customer TEXT, ts REAL, PRIMARY KEY(business, customer));
        CREATE TABLE IF NOT EXISTS outbox(
          id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL,
          to_number TEXT, from_number TEXT, body TEXT);
        """
    )
    c.commit()
    c.close()
    # migrate databases created before the scheduling feature: add the slots column
    cols = [r["name"] for r in _q("PRAGMA table_info(conversations)")]
    if "slots" not in cols:
        _q("ALTER TABLE conversations ADD COLUMN slots TEXT NOT NULL DEFAULT '[]'", write=True)
    # migrate databases created before the changes feature: count moves per appointment
    acols = [r["name"] for r in _q("PRAGMA table_info(appointments)")]
    if "moves" not in acols:
        _q("ALTER TABLE appointments ADD COLUMN moves INTEGER NOT NULL DEFAULT 0", write=True)
    # migrate databases created before the reminders feature: the double-check
    # state (when the reminder went out, whether they confirmed, whether they
    # want a call before arrival, how many times we re-asked)
    for col, ddl in (("reminded", "REAL NOT NULL DEFAULT 0"),
                     ("confirmed", "INTEGER NOT NULL DEFAULT 0"),
                     ("onway_call", "INTEGER NOT NULL DEFAULT 0"),
                     ("remind_reasks", "INTEGER NOT NULL DEFAULT 0")):
        if col not in acols:
            _q(f"ALTER TABLE appointments ADD COLUMN {col} {ddl}", write=True)


def create_conversation(business, customer, history) -> int:
    now = time.time()
    c = _conn()
    try:
        cur = c.execute(
            "INSERT INTO conversations(business,customer,history,created,updated) VALUES(?,?,?,?,?)",
            (business, customer, json.dumps(history), now, now),
        )
        c.commit()
        return cur.lastrowid
    finally:
        c.close()


def open_conversation(business, customer):
    return _q(
        "SELECT * FROM conversations WHERE business=? AND customer=? AND status='open' ORDER BY id DESC LIMIT 1",
        (business, customer), one=True)


def recent_conversation(business, customer, within=86400):
    return _q(
        "SELECT * FROM conversations WHERE business=? AND customer=? AND created>? ORDER BY id DESC LIMIT 1",
        (business, customer, time.time() - within), one=True)


def save_conversation(cid, history, lead, status, notified):
    _q("UPDATE conversations SET history=?, lead=?, status=?, notified=?, updated=? WHERE id=?",
       (json.dumps(history), json.dumps(lead), status, notified, time.time(), cid), write=True)


def is_opted_out(business, customer) -> bool:
    return _q("SELECT 1 FROM optouts WHERE business=? AND customer=?", (business, customer), one=True) is not None


def set_opted_out(business, customer):
    _q("INSERT OR IGNORE INTO optouts VALUES(?,?,?)", (business, customer, time.time()), write=True)


def log_outbox(to_number, from_number, body):
    _q("INSERT INTO outbox(ts,to_number,from_number,body) VALUES(?,?,?,?)",
       (time.time(), to_number, from_number, body), write=True)


def list_conversations():
    return [dict(r) for r in _q("SELECT * FROM conversations ORDER BY id DESC LIMIT 50")]


def get_slots(cid) -> list:
    """The appointment slots currently offered to this customer (may be empty)."""
    row = _q("SELECT slots FROM conversations WHERE id=?", (cid,), one=True)
    try:
        return json.loads(row["slots"]) if row and row["slots"] else []
    except (json.JSONDecodeError, TypeError):
        return []


def set_slots(cid, slots: list) -> None:
    _q("UPDATE conversations SET slots=? WHERE id=?", (json.dumps(slots), cid), write=True)


def slot_free(business: str, start: float, end: float) -> bool:
    """True when no existing appointment overlaps [start, end)."""
    row = _q("SELECT 1 FROM appointments WHERE business=? AND NOT (end <= ? OR start >= ?) LIMIT 1",
             (business, start, end), one=True)
    return row is None


def upcoming_appointment(business: str, customer: str):
    """The customer's next appointment with this business that hasn't ended yet, or None.
    Identity here is the phone number: one number, one business, one active appointment."""
    return _q("SELECT * FROM appointments WHERE business=? AND customer=? AND end>? ORDER BY start LIMIT 1",
              (business, customer, time.time()), one=True)


def try_book(business: str, customer: str, start: float, end: float,
             name: str | None, issue: str | None, address: str | None) -> int | None:
    """Book the slot if it is still free. Check + insert on one connection so two
    customers racing for the same slot can't both win. Returns the id or None.
    Also refuses when this customer already holds an active appointment with this
    business - one active appointment per customer, enforced here at the write path
    so no caller (model output included) can create a second one."""
    c = _conn()
    try:
        already = c.execute(
            "SELECT 1 FROM appointments WHERE business=? AND customer=? AND end>? LIMIT 1",
            (business, customer, time.time())).fetchone()
        if already:
            return None
        taken = c.execute(
            "SELECT 1 FROM appointments WHERE business=? AND NOT (end <= ? OR start >= ?) LIMIT 1",
            (business, start, end)).fetchone()
        if taken:
            return None
        cur = c.execute(
            "INSERT INTO appointments(business,customer,start,end,name,issue,address,created)"
            " VALUES(?,?,?,?,?,?,?,?)",
            (business, customer, start, end, name, issue, address, time.time()))
        c.commit()
        return cur.lastrowid
    finally:
        c.close()


def list_appointments(business: str):
    return [dict(r) for r in _q("SELECT * FROM appointments WHERE business=? ORDER BY start", (business,))]


def get_appointment(appt_id: int):
    row = _q("SELECT * FROM appointments WHERE id=?", (appt_id,), one=True)
    return dict(row) if row else None


def update_appointment(appt_id: int, **fields) -> None:
    """Stamp state onto an appointment row (reminders: reminded/confirmed/
    onway_call/remind_reasks). Same generic updater shape as the triage tables."""
    if not fields:
        return
    cols = ", ".join(f"{k}=?" for k in fields)
    _q(f"UPDATE appointments SET {cols} WHERE id=?",
       (*fields.values(), appt_id), write=True)


def try_reschedule(business: str, customer: str, appt_id: int,
                   new_start: float, new_end: float) -> dict | None:
    """Move an appointment atomically: on ONE connection, verify the appointment is
    still this customer's and still upcoming, verify the new slot is free (ignoring
    the appointment being moved), then delete + insert as a single commit. The
    customer never holds zero or two appointments at any instant, and the move
    counter rides along on the new row. Returns the new appointment row or None."""
    c = _conn()
    try:
        row = c.execute("SELECT * FROM appointments WHERE id=? AND business=? AND customer=?",
                        (appt_id, business, customer)).fetchone()
        if row is None or row["end"] <= time.time():
            return None
        clash = c.execute(
            "SELECT 1 FROM appointments WHERE business=? AND id<>? AND NOT (end <= ? OR start >= ?) LIMIT 1",
            (business, appt_id, new_start, new_end)).fetchone()
        if clash:
            return None
        c.execute("DELETE FROM appointments WHERE id=?", (appt_id,))
        cur = c.execute(
            "INSERT INTO appointments(business,customer,start,end,name,issue,address,created,moves)"
            " VALUES(?,?,?,?,?,?,?,?,?)",
            (business, customer, new_start, new_end, row["name"], row["issue"],
             row["address"], row["created"], row["moves"] + 1))
        c.commit()
        new = c.execute("SELECT * FROM appointments WHERE id=?", (cur.lastrowid,)).fetchone()
        return dict(new)
    finally:
        c.close()


def cancel_appointment(business: str, customer: str, appt_id: int) -> dict | None:
    """Cancel (delete) the customer's own upcoming appointment; the slot is freed the
    instant the row goes. Returns the cancelled row, or None if it isn't theirs /
    isn't upcoming anymore."""
    c = _conn()
    try:
        row = c.execute("SELECT * FROM appointments WHERE id=? AND business=? AND customer=?",
                        (appt_id, business, customer)).fetchone()
        if row is None or row["end"] <= time.time():
            return None
        c.execute("DELETE FROM appointments WHERE id=?", (appt_id,))
        c.commit()
        return dict(row)
    finally:
        c.close()


def list_outbox():
    return [dict(r) for r in _q("SELECT * FROM outbox ORDER BY id DESC LIMIT 100")]


def get_conversation(cid: int):
    row = _q("SELECT * FROM conversations WHERE id=?", (cid,), one=True)
    return dict(row) if row else None


# ---------------- triage: owner alerts ----------------
# One row per actionable owner alert on a triage-enabled business - URGENT
# (emergency-tier) alerts only; routine summaries are read-only and never land
# here. The owner's 1/2/3 quick-reply binds to the newest row still 'open'.
# status walks open -> acted | released | superseded.

def create_alert(business: str, customer: str, conversation_id, urgent: bool) -> int:
    now = time.time()
    c = _conn()
    try:
        cur = c.execute(
            "INSERT INTO triage_alerts(business,customer,conversation,urgent,created,updated)"
            " VALUES(?,?,?,?,?,?)",
            (business, customer, conversation_id, 1 if urgent else 0, now, now))
        c.commit()
        return cur.lastrowid
    finally:
        c.close()


def open_alerts(business: str) -> list:
    """Actionable alerts for a business, newest first."""
    return [dict(r) for r in _q(
        "SELECT * FROM triage_alerts WHERE business=? AND status='open' ORDER BY id DESC",
        (business,))]


def update_alert(alert_id: int, **fields) -> None:
    if not fields:
        return
    cols = ", ".join(f"{k}=?" for k in fields)
    _q(f"UPDATE triage_alerts SET {cols}, updated=? WHERE id=?",
       (*fields.values(), time.time(), alert_id), write=True)


def supersede_alerts(business: str, conversation_id, keep_id: int | None = None) -> None:
    """Close out any other open alerts for the same conversation once one is acted
    on - a later stray reply must never act on a lead the owner already handled."""
    _q("UPDATE triage_alerts SET status='superseded', updated=? WHERE business=? AND conversation=?"
       " AND status='open' AND id<>?",
       (time.time(), business, conversation_id, keep_id or -1), write=True)


# ---------------- triage: waitlist ----------------
# One row per customer waiting for a slot with one business. status walks
# waiting -> offered -> claimed | passed | done | left. FIFO by id within a business.

def waitlist_add(business: str, customer: str, conversation_id) -> dict:
    """Join the waitlist (idempotent: an active row for this customer is reused)."""
    row = _q("SELECT * FROM waitlist WHERE business=? AND customer=? AND status IN ('waiting','offered')"
             " ORDER BY id LIMIT 1", (business, customer), one=True)
    if row:
        return dict(row)
    now = time.time()
    c = _conn()
    try:
        cur = c.execute(
            "INSERT INTO waitlist(business,customer,conversation,created,updated) VALUES(?,?,?,?,?)",
            (business, customer, conversation_id, now, now))
        c.commit()
        new = c.execute("SELECT * FROM waitlist WHERE id=?", (cur.lastrowid,)).fetchone()
        return dict(new)
    finally:
        c.close()


def waitlist_row(waitlist_id: int):
    row = _q("SELECT * FROM waitlist WHERE id=?", (waitlist_id,), one=True)
    return dict(row) if row else None


def waitlist_for(business: str, customer: str):
    """The customer's active (waiting/offered) waitlist row with this business, if any."""
    row = _q("SELECT * FROM waitlist WHERE business=? AND customer=? AND status IN ('waiting','offered')"
             " ORDER BY id LIMIT 1", (business, customer), one=True)
    return dict(row) if row else None


def waitlist_next_waiting(business: str):
    """The head of the line: the oldest row still simply waiting (not yet offered)."""
    row = _q("SELECT * FROM waitlist WHERE business=? AND status='waiting' ORDER BY id LIMIT 1",
             (business,), one=True)
    return dict(row) if row else None


def waitlist_offered(business: str) -> list:
    return [dict(r) for r in _q(
        "SELECT * FROM waitlist WHERE business=? AND status='offered' ORDER BY id", (business,))]


def update_waitlist(waitlist_id: int, **fields) -> None:
    if not fields:
        return
    cols = ", ".join(f"{k}=?" for k in fields)
    _q(f"UPDATE waitlist SET {cols}, updated=? WHERE id=?",
       (*fields.values(), time.time(), waitlist_id), write=True)


def count_appointments_between(business: str, start_ts: float, end_ts: float) -> int:
    """Appointments starting inside [start_ts, end_ts). Cancelled appointments are
    deleted rows in this schema, so they are excluded structurally."""
    row = _q("SELECT COUNT(*) AS n FROM appointments WHERE business=? AND start>=? AND start<?",
             (business, start_ts, end_ts), one=True)
    return int(row["n"]) if row else 0


def conversations_between(business: str, start_ts: float, end_ts: float):
    return [dict(r) for r in _q(
        "SELECT * FROM conversations WHERE business=? AND created>=? AND created<? ORDER BY created",
        (business, start_ts, end_ts))]


def outbox_between(from_number: str, start_ts: float, end_ts: float):
    return [dict(r) for r in _q(
        "SELECT * FROM outbox WHERE from_number=? AND ts>=? AND ts<? ORDER BY ts",
        (from_number, start_ts, end_ts))]
