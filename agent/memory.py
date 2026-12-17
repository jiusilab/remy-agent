"""
Remy memory v1 - SQLite, written fresh for this repo.

Privacy model (TASK.md Step 2, design §4):
- The raw sender address is NEVER stored. Users are keyed by
  uid = HMAC-SHA256(MEMORY_KEY, sender) (hex, truncated to 32 chars).
- If MEMORY_KEY is absent from the environment, a 32-byte key is generated once
  into data/memory.key with mode 600 and reused.
- Logs carry lengths/counts only, never fact values or message text.

Schema (design §4):
  facts(uid, kind, subject, value, date, created_at, expires_at, pinned, source_len)
  pets(uid, name, species, breed, birthday, notes, state, created_at)
  pet_events(pet_id, type, last_date, interval_days, next_due, note)
  turns(uid, created_at, summary)

`state` on pets is `pending` (asked, no answer yet), `active` (user said yes) or
`declined` (asked once, user said no / ignored). Only ONE gentle ask per pet.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import sqlite3
import time
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Iterator

LOGGER = logging.getLogger("remy.memory")

KINDS = (
    "home_city",
    # Where the user said they are ("I'm in Singapore") without saying it is
    # home. Ranked BELOW home_city and the current message when picking a city,
    # and never displayed as "home city" (live bug, 2026-12-14).
    "current_city",
    "plan",
    "allergy_health",
    "preference",
    "interest",
    "person",
    "routine",
    "pet",
)

TURN_RETENTION_DAYS = 7
MAX_TURNS_KEPT = 6
MAX_RECALL_FACTS = 8

_SCHEMA = """
CREATE TABLE IF NOT EXISTS facts (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    uid         TEXT NOT NULL,
    kind        TEXT NOT NULL,
    subject     TEXT NOT NULL,
    value       TEXT NOT NULL,
    date        TEXT,
    created_at  TEXT NOT NULL,
    expires_at  TEXT,
    pinned      INTEGER NOT NULL DEFAULT 0,
    source_len  INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_facts_uid ON facts(uid);
CREATE UNIQUE INDEX IF NOT EXISTS idx_facts_uid_kind_subject
    ON facts(uid, kind, subject);

CREATE TABLE IF NOT EXISTS pets (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    uid         TEXT NOT NULL,
    name        TEXT NOT NULL,
    species     TEXT,
    breed       TEXT,
    birthday    TEXT,
    notes       TEXT,
    state       TEXT NOT NULL DEFAULT 'pending',
    created_at  TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_pets_uid_name ON pets(uid, name);

CREATE TABLE IF NOT EXISTS pet_events (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    pet_id        INTEGER NOT NULL,
    type          TEXT NOT NULL,
    last_date     TEXT,
    interval_days INTEGER,
    next_due      TEXT,
    note          TEXT,
    FOREIGN KEY (pet_id) REFERENCES pets(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_pet_events_pet ON pet_events(pet_id);

CREATE TABLE IF NOT EXISTS turns (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    uid        TEXT NOT NULL,
    created_at TEXT NOT NULL,
    summary    TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_turns_uid ON turns(uid);

CREATE TABLE IF NOT EXISTS location_guesses (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    uid          TEXT NOT NULL,
    city         TEXT NOT NULL,
    reason       TEXT,
    is_home      INTEGER NOT NULL DEFAULT 0,
    state        TEXT NOT NULL DEFAULT 'pending',
    created_turn INTEGER NOT NULL DEFAULT 0,
    asked_turn   INTEGER,
    created_at   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_location_guesses_uid ON location_guesses(uid);

CREATE TABLE IF NOT EXISTS chat_state (
    uid            TEXT PRIMARY KEY,
    turns          INTEGER NOT NULL DEFAULT 0,
    last_city_nudge INTEGER NOT NULL DEFAULT 0
);
"""


# --------------------------------------------------------------------------
# Key handling
# --------------------------------------------------------------------------
def _data_dir() -> Path:
    raw = os.getenv("REMY_DATA_DIR", "").strip()
    if raw:
        return Path(raw).expanduser()
    return Path(__file__).resolve().parent.parent / "data"


def _key_path() -> Path:
    return _data_dir() / "memory.key"


def load_or_create_memory_key() -> bytes:
    """MEMORY_KEY from env, else data/memory.key (0600), generated on first run."""
    from_env = os.getenv("MEMORY_KEY", "").strip()
    if from_env:
        return from_env.encode("utf-8")
    path = _key_path()
    try:
        if path.exists():
            data = path.read_bytes().strip()
            if data:
                return data
        path.parent.mkdir(parents=True, exist_ok=True)
        generated = secrets.token_hex(32).encode("utf-8")
        # O_EXCL-ish: write then chmod 600 before anyone else can read it.
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            os.write(fd, generated)
        finally:
            os.close(fd)
        os.chmod(path, 0o600)
        LOGGER.info("generated data/memory.key (mode 600, %d bytes)", len(generated))
        return generated
    except FileExistsError:
        return path.read_bytes().strip()
    except OSError as exc:
        LOGGER.warning("memory key file unavailable (%s); using process-local key",
                       type(exc).__name__)
        return os.environ.setdefault("_REMY_EPHEMERAL_KEY", secrets.token_hex(32)).encode("utf-8")


def user_uid(sender: str, key: bytes | None = None) -> str:
    """uid = HMAC-SHA256(MEMORY_KEY, sender) - the only user identifier we store."""
    secret = key if key is not None else load_or_create_memory_key()
    return hmac.new(secret, (sender or "").encode("utf-8"), hashlib.sha256).hexdigest()[:32]


# --------------------------------------------------------------------------
# Store
# --------------------------------------------------------------------------
class MemoryStore:
    def __init__(self, db_path: str | os.PathLike[str] | None = None, *, key: bytes | None = None):
        self.db_path = Path(db_path) if db_path else _data_dir() / "memory.db"
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.key = key if key is not None else load_or_create_memory_key()
        self._init_db()

    # -- plumbing -----------------------------------------------------
    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        """One short-lived connection per operation; always closed (WAL-safe)."""
        conn = sqlite3.connect(str(self.db_path), timeout=5.0)
        try:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("PRAGMA foreign_keys=ON")
            yield conn
            conn.commit()
        finally:
            conn.close()

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.executescript(_SCHEMA)
            # Migrate pre-fix4 DBs: seed the monotonic turn counter from retained turns.
            conn.execute(
                "INSERT OR IGNORE INTO chat_state(uid, turns) "
                "SELECT uid, COUNT(*) FROM turns GROUP BY uid"
            )

    def uid_for(self, sender: str) -> str:
        return user_uid(sender, self.key)

    # -- facts --------------------------------------------------------
    def upsert_fact(
        self,
        uid: str,
        *,
        kind: str,
        subject: str,
        value: str,
        date_str: str | None = None,
        source_len: int = 0,
    ) -> bool:
        kind = (kind or "").strip().lower()
        subject = _norm_subject(subject) or _norm_subject(value)[:60]
        value = (value or "").strip()
        if kind not in KINDS or not subject or not value:
            return False
        date_str = _norm_date(date_str)
        expires = _expiry_for(kind, date_str)
        now = _utcnow()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO facts (uid, kind, subject, value, date, created_at, expires_at,
                                   pinned, source_len)
                VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?)
                ON CONFLICT(uid, kind, subject) DO UPDATE SET
                    value=excluded.value,
                    date=excluded.date,
                    expires_at=excluded.expires_at,
                    created_at=excluded.created_at,
                    source_len=excluded.source_len
                """,
                (uid, kind, subject, value[:300], date_str, now, expires, int(source_len)),
            )
        return True

    def delete_fact(self, uid: str, kind: str, subject: str) -> bool:
        with self._connect() as conn:
            cur = conn.execute(
                "DELETE FROM facts WHERE uid=? AND kind=? AND subject=?",
                (uid, kind.strip().lower(), _norm_subject(subject)),
            )
            return cur.rowcount > 0

    def all_facts(self, uid: str, *, include_expired: bool = False) -> list[dict[str, Any]]:
        """Numbered, stable order: the index is what `forget <n>` refers to."""
        sql = "SELECT * FROM facts WHERE uid=?"
        params: list[Any] = [uid]
        if not include_expired:
            sql += " AND (expires_at IS NULL OR expires_at > ?)"
            params.append(_utcnow())
        sql += " ORDER BY kind, subject, id"
        with self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [{**dict(r), "n": i} for i, r in enumerate(rows, start=1)]

    def purge_expired(self) -> int:
        """Plans expire the day after their date; drop them (and stale turns)."""
        cutoff = (datetime.now(timezone.utc) - timedelta(days=TURN_RETENTION_DAYS)).isoformat()
        now = _utcnow()
        with self._connect() as conn:
            dropped = conn.execute(
                "DELETE FROM facts WHERE expires_at IS NOT NULL AND expires_at <= ?", (now,)
            ).rowcount
            conn.execute("DELETE FROM turns WHERE created_at < ?", (cutoff,))
        return dropped

    def forget(self, uid: str, target: str) -> tuple[str, int]:
        """
        `forget everything`, `forget <n>`, `forget <kind>`, or `forget <words>`.
        Returns (status, count) where status is one of
        everything | numbered | matched | ambiguous | not_found.
        """
        target = (target or "").strip()
        low = target.lower()
        if low in {"everything", "all", "*"}:
            with self._connect() as conn:
                cur = conn.execute("DELETE FROM facts WHERE uid=?", (uid,))
                n = cur.rowcount
                conn.execute("UPDATE pets SET state='declined' WHERE uid=?", (uid,))
                conn.execute(
                    "DELETE FROM pet_events WHERE pet_id IN (SELECT id FROM pets WHERE uid=?)",
                    (uid,),
                )
                conn.execute("DELETE FROM pets WHERE uid=?", (uid,))
                conn.execute("DELETE FROM turns WHERE uid=?", (uid,))
                conn.execute("DELETE FROM location_guesses WHERE uid=?", (uid,))
                conn.execute("DELETE FROM chat_state WHERE uid=?", (uid,))
            return "everything", n

        m = re.search(r"#?(\d+)", low)
        if m:
            idx = int(m.group(1))
            facts = self.all_facts(uid)
            if 1 <= idx <= len(facts):
                fact = facts[idx - 1]
                ok = self.delete_fact(uid, fact["kind"], fact["subject"])
                return "numbered", 1 if ok else 0
            return "not_found", 0

        if low in KINDS:
            with self._connect() as conn:
                cur = conn.execute("DELETE FROM facts WHERE uid=? AND kind=?", (uid, low))
            return "matched", cur.rowcount

        words = [w for w in re.split(r"\W+", low) if len(w) > 2]
        if not words:
            return "not_found", 0
        hits = []
        for fact in self.all_facts(uid):
            hay = f"{fact['subject']} {fact['value']}".lower()
            if any(w in hay for w in words):
                hits.append(fact)
        if len(hits) == 1:
            self.delete_fact(uid, hits[0]["kind"], hits[0]["subject"])
            return "matched", 1
        if len(hits) > 1:
            return "ambiguous", len(hits)
        return "not_found", 0

    # -- recall -------------------------------------------------------
    def recall_for_prompt(self, uid: str, *, today: date | None = None,
                          topics: Iterable[str] = ()) -> list[dict[str, Any]]:
        """
        Code-side recall (no LLM): today/tomorrow plans, home city, allergies,
        birthdays within 7 days, then relevant interests/preferences.
        At most MAX_RECALL_FACTS, ordered by priority.
        """
        today = today or date.today()
        facts = self.all_facts(uid)
        picked: list[dict[str, Any]] = []
        seen: set[int] = set()

        def take(pred, limit: int | None = None) -> None:
            taken = 0
            for fact in facts:
                if fact["id"] in seen or not pred(fact):
                    continue
                seen.add(fact["id"])
                picked.append(fact)
                taken += 1
                if limit and taken >= limit:
                    return

        take(lambda f: f["kind"] == "plan" and _is_today_or_tomorrow(f, today), 4)
        take(lambda f: f["kind"] == "home_city", 1)
        take(lambda f: f["kind"] == "current_city", 1)
        take(lambda f: f["kind"] == "allergy_health", 3)
        take(lambda f: f["kind"] == "person" and _birthday_within(f, today, 7), 2)
        topic_words = {w.lower() for t in topics for w in re.split(r"\W+", t) if len(w) > 2}
        take(
            lambda f: f["kind"] in ("interest", "preference")
            and (not topic_words or any(w in f"{f['subject']} {f['value']}".lower()
                                        for w in topic_words)),
            3,
        )
        if len(picked) < MAX_RECALL_FACTS:
            take(lambda f: f["kind"] in ("routine", "preference", "interest"),
                 MAX_RECALL_FACTS - len(picked))
        return picked[:MAX_RECALL_FACTS]

    # -- pets ---------------------------------------------------------
    def get_pets(self, uid: str) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM pets WHERE uid=? ORDER BY id", (uid,)
            ).fetchall()
        return [dict(r) for r in rows]

    def add_pet(self, uid: str, *, name: str, species: str = "", breed: str = "",
                birthday: str | None = None, notes: str = "", state: str = "active") -> int:
        with self._connect() as conn:
            cur = conn.execute(
                "INSERT INTO pets (uid, name, species, breed, birthday, notes, state, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(uid, name) DO UPDATE SET state=excluded.state",
                (uid, name.strip()[:60], species[:40], breed[:40],
                 _norm_date(birthday), notes[:300], state, _utcnow()),
            )
            return int(cur.lastrowid or 0)

    def set_pet_state(self, uid: str, name: str, state: str) -> bool:
        with self._connect() as conn:
            cur = conn.execute(
                "UPDATE pets SET state=? WHERE uid=? AND name=?", (state, uid, name)
            )
            return cur.rowcount > 0

    def add_pet_event(self, pet_id: int, *, type: str, last_date: str | None = None,
                      interval_days: int | None = None, note: str = "") -> None:
        nxt = None
        last = _norm_date(last_date)
        if last and interval_days:
            try:
                nxt = (date.fromisoformat(last) + timedelta(days=int(interval_days))).isoformat()
            except ValueError:
                nxt = None
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO pet_events (pet_id, type, last_date, interval_days, next_due, note) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (pet_id, type[:30], last, interval_days, nxt, note[:200]),
            )

    def pet_events_due(self, pet_id: int, *, within_days: int = 7,
                       today: date | None = None) -> list[dict[str, Any]]:
        """Due dates are computed in code, never by an LLM."""
        today = today or date.today()
        horizon = today + timedelta(days=within_days)
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT type, next_due, note FROM pet_events WHERE pet_id=? "
                "AND next_due IS NOT NULL ORDER BY next_due",
                (pet_id,),
            ).fetchall()
        out = []
        for r in rows:
            try:
                due = date.fromisoformat(r["next_due"])
            except ValueError:
                continue
            if due <= horizon:
                out.append({
                    "type": r["type"],
                    "next_due": r["next_due"],
                    "note": r["note"],
                    "days": (due - today).days,
                })
        return out

    # -- location inference (confirm once before saving) ---------------
    def add_location_guess(
        self,
        uid: str,
        *,
        city: str,
        reason: str = "",
        is_home: bool = False,
        turn: int = 0,
    ) -> bool:
        """
        Store a pending inferred city guess. Never used for weather until the
        user confirms it. A guess that was already asked (or declined/dropped)
        for the same city is never re-asked.
        """
        city = " ".join((city or "").split()).strip(" .,;:!?")
        if len(city) < 2 or len(city) > 60:
            return False
        if not re.search(r"[A-Za-z\u00C0-\u024F\u4e00-\u9fff]", city):
            return False
        reason = " ".join((reason or "").split())[:160]
        now = _utcnow()
        low = city.lower()
        with self._connect() as conn:
            saved = conn.execute(
                "SELECT value FROM facts WHERE uid=? AND kind IN ('home_city','current_city')",
                (uid,),
            ).fetchall()
            if any((r["value"] or "").strip().lower() == low for r in saved):
                return False
            rows = conn.execute(
                "SELECT * FROM location_guesses WHERE uid=? AND lower(city)=? ORDER BY id DESC",
                (uid, low),
            ).fetchall()
            if any(r["state"] in ("asked", "declined", "dropped", "accepted") for r in rows):
                return False
            pending_same = [r for r in rows if r["state"] == "pending"]
            if pending_same:
                conn.execute(
                    "UPDATE location_guesses SET reason=?, is_home=? WHERE id=?",
                    (reason, 1 if is_home else 0, pending_same[0]["id"]),
                )
                return True
            # A new guess replaces any older unresolved guess without asking twice.
            conn.execute(
                "UPDATE location_guesses SET state='dropped' "
                "WHERE uid=? AND state IN ('pending','asked')",
                (uid,),
            )
            conn.execute(
                "INSERT INTO location_guesses "
                "(uid, city, reason, is_home, state, created_turn, created_at) "
                "VALUES (?, ?, ?, ?, 'pending', ?, ?)",
                (uid, city[:60], reason, 1 if is_home else 0, int(turn), now),
            )
        return True

    def get_location_guess(self, uid: str) -> dict[str, Any] | None:
        """Latest pending or asked guess for this uid, or None."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM location_guesses WHERE uid=? "
                "AND state IN ('pending','asked') ORDER BY id DESC LIMIT 1",
                (uid,),
            ).fetchone()
        return dict(row) if row else None

    def mark_location_guess_asked(self, uid: str, guess_id: int, *, turn: int = 0) -> bool:
        with self._connect() as conn:
            cur = conn.execute(
                "UPDATE location_guesses SET state='asked', asked_turn=? "
                "WHERE id=? AND uid=? AND state='pending'",
                (int(turn), int(guess_id), uid),
            )
            return cur.rowcount > 0

    def resolve_location_guess(self, uid: str, guess_id: int, state: str) -> bool:
        if state not in ("accepted", "declined", "dropped"):
            return False
        with self._connect() as conn:
            cur = conn.execute(
                "UPDATE location_guesses SET state=? WHERE id=? AND uid=?",
                (state, int(guess_id), uid),
            )
            return cur.rowcount > 0

    def is_city_declined(self, uid: str, city: str) -> bool:
        low = " ".join((city or "").split()).strip().lower()
        if not low:
            return False
        with self._connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM location_guesses WHERE uid=? AND lower(city)=? "
                "AND state='declined' LIMIT 1",
                (uid, low),
            ).fetchone()
        return row is not None

    # -- turns --------------------------------------------------------
    def add_turn(self, uid: str, summary: str) -> None:
        text = " ".join((summary or "").split())[:240]
        if not text:
            return
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO turns (uid, created_at, summary) VALUES (?, ?, ?)",
                (uid, _utcnow(), text),
            )
            conn.execute(
                "INSERT INTO chat_state(uid, turns) VALUES (?, 1) "
                "ON CONFLICT(uid) DO UPDATE SET turns = turns + 1",
                (uid,),
            )
            conn.execute(
                "DELETE FROM turns WHERE uid=? AND id NOT IN "
                "(SELECT id FROM turns WHERE uid=? ORDER BY id DESC LIMIT ?)",
                (uid, uid, MAX_TURNS_KEPT),
            )

    def turn_count(self, uid: str) -> int:
        """Total turns recorded for this uid (retained window); 0 = never seen."""
        with self._connect() as conn:
            row = conn.execute("SELECT COUNT(*) FROM turns WHERE uid=?", (uid,)).fetchone()
        return int(row[0]) if row else 0

    def chat_turn_count(self, uid: str) -> int:
        """Monotonic number of turns ever recorded (not capped by retention)."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT turns FROM chat_state WHERE uid=?", (uid,)
            ).fetchone()
        if row is not None:
            return int(row["turns"])
        return self.turn_count(uid)

    def has_any_turn(self, uid: str) -> bool:
        """True once the user has completed at least one turn (first contact is over)."""
        with self._connect() as conn:
            row = conn.execute("SELECT 1 FROM turns WHERE uid=? LIMIT 1", (uid,)).fetchone()
        return row is not None

    def recent_turns(self, uid: str) -> list[str]:
        cutoff = (datetime.now(timezone.utc) - timedelta(days=TURN_RETENTION_DAYS)).isoformat()
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT summary FROM turns WHERE uid=? AND created_at >= ? ORDER BY id DESC LIMIT ?",
                (uid, cutoff, MAX_TURNS_KEPT),
            ).fetchall()
        return [r["summary"] for r in reversed(rows)]


# --------------------------------------------------------------------------
# Extraction (LLM call happens in extract.py; parsing and validation here)
# --------------------------------------------------------------------------
_FACT_RESERVED = {"uid", "id"}


def parse_extraction(raw_text: str) -> dict[str, list[dict[str, Any]]]:
    """Strict JSON parse + schema validation. Anything off-schema is dropped."""
    empty: dict[str, list[dict[str, Any]]] = {"upsert": [], "delete": []}
    text = (raw_text or "").strip()
    if not text:
        return empty
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z]*\n?", "", text)
        text = re.sub(r"\n?```$", "", text).strip()
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        return empty
    try:
        data = json.loads(text[start:end + 1])
    except json.JSONDecodeError:
        return empty
    if not isinstance(data, dict):
        return empty

    out = {"upsert": [], "delete": []}
    for item in data.get("upsert") or []:
        if not isinstance(item, dict):
            continue
        if _FACT_RESERVED & set(item):
            continue
        kind = str(item.get("kind", "")).strip().lower()
        value = str(item.get("value", "")).strip()
        subject = str(item.get("subject", "")).strip()
        if kind not in KINDS or not value:
            continue
        if len(value) > 200 or len(subject) > 60:
            continue
        out["upsert"].append({
            "kind": kind,
            "subject": subject,
            "value": value,
            "date": _norm_date(item.get("date")),
        })
    for item in data.get("delete") or []:
        if not isinstance(item, dict):
            continue
        kind = str(item.get("kind", "")).strip().lower()
        subject = str(item.get("subject", "")).strip()
        if kind in KINDS and subject:
            out["delete"].append({"kind": kind, "subject": subject})
    return out


_GUESS_JUNK = {
    "", "unknown", "none", "n/a", "not provided", "asia", "europe", "usa",
    "earth", "somewhere", "your city", "the city",
}


def parse_city_guess(raw_text: str) -> dict[str, Any] | None:
    """
    Parse the optional ``city_guess`` object from the extractor's JSON reply.
    Returns {city, reason, is_home} or None. Kept separate from parse_extraction
    so existing callers/tests of that function keep their exact shape.
    """
    text = (raw_text or "").strip()
    if not text:
        return None
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z]*\n?", "", text)
        text = re.sub(r"\n?```$", "", text).strip()
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        data = json.loads(text[start:end + 1])
    except json.JSONDecodeError:
        return None
    if not isinstance(data, dict):
        return None
    guess = data.get("city_guess")
    if not isinstance(guess, dict):
        return None
    city = " ".join(str(guess.get("city") or "").split()).strip(" .,;:!?")
    if not (2 <= len(city) <= 60) or city.lower() in _GUESS_JUNK:
        return None
    if not re.search(r"[A-Za-z\u00C0-\u024F\u4e00-\u9fff]", city):
        return None
    reason = " ".join(str(guess.get("reason") or "").split())[:160]
    is_home = bool(guess.get("home") or guess.get("is_home"))
    return {"city": city, "reason": reason, "is_home": is_home}


def apply_extraction(store: MemoryStore, uid: str, extraction: dict[str, Any],
                     *, source_len: int = 0) -> dict[str, int]:
    written = 0
    deleted = 0
    for item in extraction.get("upsert", []):
        if store.upsert_fact(
            uid,
            kind=item["kind"],
            subject=item["subject"],
            value=item["value"],
            date_str=item.get("date"),
            source_len=source_len,
        ):
            written += 1
    for item in extraction.get("delete", []):
        if store.delete_fact(uid, item["kind"], item["subject"]):
            deleted += 1
    return {"written": written, "deleted": deleted}


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------
def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _norm_subject(subject: str) -> str:
    """Lowercase, collapse whitespace, and singularize simple plurals.

    The rule-based writer and the LLM extractor disagree on plurality
    ("peanuts" vs "peanut"), which would otherwise store the same fact twice
    because the unique index keys on (uid, kind, subject). Folding simple
    plurals to a stable stem makes both paths collide and overwrite instead.
    """
    text = re.sub(r"\s+", " ", (subject or "").strip().lower())[:60]
    return _singularize(text)[:60]


def _singularize(text: str) -> str:
    """Conservative English plural folding; leaves non-trivial words alone."""
    if len(text) <= 3 or not text.endswith("s"):
        return text
    if text.endswith(("ss", "us", "is")):  # class, status, analysis
        return text
    if text.endswith("ies") and len(text) > 4:  # allergies -> allergy
        return text[:-3] + "y"
    if text.endswith(("ches", "shes", "xes", "zes")):  # beaches -> beach
        return text[:-2]
    return text[:-1]  # peanuts -> peanut, dogs -> dog


def _norm_date(value: Any) -> str | None:
    if not value:
        return None
    text = str(value).strip()
    for fmt in ("%Y-%m-%d", "%Y/%m/%d", "%d %b %Y", "%b %d %Y", "%d-%m-%Y", "%Y%m%d"):
        try:
            return datetime.strptime(text[:20], fmt).date().isoformat()
        except ValueError:
            continue
    try:
        return date.fromisoformat(text).isoformat()
    except ValueError:
        return None


def _expiry_for(kind: str, date_str: str | None) -> str | None:
    """A plan expires the day after its date (design §4); everything else persists."""
    if kind == "plan" and date_str:
        try:
            return (date.fromisoformat(date_str) + timedelta(days=1)).isoformat() + "T00:00:00+00:00"
        except ValueError:
            return None
    return None


def _fact_date(fact: dict[str, Any]) -> date | None:
    for key in ("date",):
        val = fact.get(key)
        if val:
            try:
                return date.fromisoformat(str(val)[:10])
            except ValueError:
                pass
    return None


def _is_today_or_tomorrow(fact: dict[str, Any], today: date) -> bool:
    d = _fact_date(fact)
    if d is None:
        return False
    return d in (today, today + timedelta(days=1))


def _birthday_within(fact: dict[str, Any], today: date, days: int) -> bool:
    d = _fact_date(fact)
    if d is None:
        return False
    target = d.replace(year=today.year)
    if target < today - timedelta(days=1):
        target = target.replace(year=today.year + 1)
    return 0 <= (target - today).days <= days


def describe_fact(fact: dict[str, Any]) -> str:
    """Short human line for the recall list and the 'Used from memory' section."""
    kind = fact["kind"]
    value = fact["value"]
    when = ""
    d = _fact_date(fact)
    if d:
        when = f" ({d.strftime('%a %d %b')})"
    label = {
        "home_city": "home city",
        "current_city": "current city",
        "plan": "plan",
        "allergy_health": "health",
        "preference": "preference",
        "interest": "interest",
        "person": "person",
        "routine": "routine",
        "pet": "pet",
    }.get(kind, kind)
    return f"{label}: {value}{when}"


def _now_ms() -> int:
    return int(time.time() * 1000)
