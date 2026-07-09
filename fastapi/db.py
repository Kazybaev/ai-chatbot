import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator, Optional


SCHEMA = """
CREATE TABLE IF NOT EXISTS conversation_map (
    chatwoot_conversation_id INTEGER PRIMARY KEY,
    dify_conversation_id     TEXT,
    last_user_message        TEXT,
    repeat_count             INTEGER NOT NULL DEFAULT 0,
    escalated_at             TEXT,
    -- Unix timestamp of the last incoming customer message. Distinct
    -- from `updated_at` (TEXT, bumped on every internal write incl.
    -- clear_escalation): we need a stable signal of "when did the
    -- customer last write" for the hybrid context loader to decide
    -- between hot/warm/cold Dify session reuse.
    last_message_at          REAL,
    created_at               TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at               TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS message_log (
    contact_id INTEGER NOT NULL,
    ts         REAL    NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_message_log_contact_ts
    ON message_log(contact_id, ts);

-- Webhook dedup: Chatwoot retries on our 5xx and occasionally double-fires
-- on its own. Without this, the bot would double-reply and double-bump the
-- repeat counter. Keyed by Chatwoot's message id.
CREATE TABLE IF NOT EXISTS processed_events (
    event_key TEXT PRIMARY KEY,
    ts        REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_processed_events_ts ON processed_events(ts);

-- Debouncer crash safety. Each incoming message is persisted before the
-- in-memory timer starts; rows are deleted only after the flush callback
-- successfully delivers the combined turn. On startup, leftover rows are
-- replayed so a container restart inside the debounce window doesn't lose
-- the user's message.
CREATE TABLE IF NOT EXISTS pending_messages (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    conv_id     INTEGER NOT NULL,
    contact_id  INTEGER NOT NULL,
    text        TEXT NOT NULL,
    ts          REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_pending_messages_conv_ts
    ON pending_messages(conv_id, ts);

-- Sliding-window log of Dify failures (anything that produces
-- reason=bot_timeout: 5xx, timeout, transport error). Powers the
-- DifyFailureMonitor's "Dify is down" Telegram alert.
CREATE TABLE IF NOT EXISTS dify_failure_log (
    ts REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_dify_failure_log_ts ON dify_failure_log(ts);
"""


class Store:
    def __init__(self, path: str) -> None:
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._path = path
        with self._conn() as c:
            # WAL gives us non-blocking readers during writes — critical
            # for the webhook hot path while janitor / pending-replay run
            # concurrently. journal_mode is persistent per-file, so this
            # only takes effect once. (synchronous=NORMAL is set per-
            # connection in _conn() because that PRAGMA isn't persistent.)
            c.execute("PRAGMA journal_mode=WAL")
            c.executescript(SCHEMA)
            # Backfill columns for stores created before they existed.
            # SQLite raises OperationalError if the column is already present.
            for ddl in (
                "ALTER TABLE conversation_map ADD COLUMN escalated_at TEXT",
                "ALTER TABLE conversation_map ADD COLUMN last_message_at REAL",
            ):
                try:
                    c.execute(ddl)
                except sqlite3.OperationalError:
                    pass

    @contextmanager
    def _conn(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self._path, isolation_level=None)
        conn.row_factory = sqlite3.Row
        # synchronous is per-connection (not persistent like journal_mode),
        # so set it here so every connection uses the WAL-paired NORMAL
        # mode instead of the SQLite default (FULL).
        conn.execute("PRAGMA synchronous=NORMAL")
        try:
            yield conn
        finally:
            conn.close()

    def get_dify_conversation_id(self, chatwoot_conv_id: int) -> Optional[str]:
        with self._conn() as c:
            row = c.execute(
                "SELECT dify_conversation_id FROM conversation_map WHERE chatwoot_conversation_id = ?",
                (chatwoot_conv_id,),
            ).fetchone()
        return row["dify_conversation_id"] if row else None

    def set_dify_conversation_id(self, chatwoot_conv_id: int, dify_conv_id: str) -> None:
        with self._conn() as c:
            c.execute(
                """
                INSERT INTO conversation_map (chatwoot_conversation_id, dify_conversation_id)
                VALUES (?, ?)
                ON CONFLICT(chatwoot_conversation_id) DO UPDATE SET
                    dify_conversation_id = excluded.dify_conversation_id,
                    updated_at = datetime('now')
                """,
                (chatwoot_conv_id, dify_conv_id),
            )

    def bump_repeat_counter(self, chatwoot_conv_id: int, message: str) -> int:
        """Increment counter if message matches last one (case-insensitive), else reset to 1.

        Also stamps `last_message_at` so the hybrid context loader can
        compute age since the customer's last message. Returns the new
        repeat count.
        """
        normalized = message.strip().lower()
        now_ts = time.time()
        with self._conn() as c:
            row = c.execute(
                "SELECT last_user_message, repeat_count FROM conversation_map WHERE chatwoot_conversation_id = ?",
                (chatwoot_conv_id,),
            ).fetchone()
            if row and (row["last_user_message"] or "") == normalized:
                new_count = (row["repeat_count"] or 0) + 1
            else:
                new_count = 1
            c.execute(
                """
                INSERT INTO conversation_map (chatwoot_conversation_id, last_user_message, repeat_count, last_message_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(chatwoot_conversation_id) DO UPDATE SET
                    last_user_message = excluded.last_user_message,
                    repeat_count = excluded.repeat_count,
                    last_message_at = excluded.last_message_at,
                    updated_at = datetime('now')
                """,
                (chatwoot_conv_id, normalized, new_count, now_ts),
            )
        return new_count

    def get_last_message_at(self, chatwoot_conv_id: int) -> Optional[float]:
        """Unix timestamp of the customer's last message, or None if never seen."""
        with self._conn() as c:
            row = c.execute(
                "SELECT last_message_at FROM conversation_map WHERE chatwoot_conversation_id = ?",
                (chatwoot_conv_id,),
            ).fetchone()
        if row is None or row["last_message_at"] is None:
            return None
        return float(row["last_message_at"])

    def mark_escalated(self, chatwoot_conv_id: int) -> None:
        """Remember that this conversation has been handed to a human.

        While the flag is set, the bot will not process incoming messages
        on this conversation — Chatwoot's resume-after-resolve behaviour
        (which reopens conversations as `pending` when no human assignee
        exists) would otherwise cause repeated re-escalations.
        """
        with self._conn() as c:
            c.execute(
                """
                INSERT INTO conversation_map (chatwoot_conversation_id, escalated_at)
                VALUES (?, datetime('now'))
                ON CONFLICT(chatwoot_conversation_id) DO UPDATE SET
                    escalated_at = datetime('now'),
                    updated_at = datetime('now')
                """,
                (chatwoot_conv_id,),
            )

    def is_escalated(self, chatwoot_conv_id: int) -> bool:
        with self._conn() as c:
            row = c.execute(
                "SELECT escalated_at FROM conversation_map WHERE chatwoot_conversation_id = ?",
                (chatwoot_conv_id,),
            ).fetchone()
        return bool(row and row["escalated_at"])

    def record_message_and_count(self, contact_id: int, window_sec: int) -> int:
        """Append a timestamp for this contact, prune older entries, return current count.

        Used by the per-contact rate limiter. The prune is scoped to the
        contact in question so a single hot user doesn't sweep the whole
        table on every check.
        """
        now = time.time()
        cutoff = now - window_sec
        with self._conn() as c:
            c.execute(
                "DELETE FROM message_log WHERE contact_id = ? AND ts < ?",
                (contact_id, cutoff),
            )
            c.execute(
                "INSERT INTO message_log (contact_id, ts) VALUES (?, ?)",
                (contact_id, now),
            )
            row = c.execute(
                "SELECT COUNT(*) FROM message_log WHERE contact_id = ?",
                (contact_id,),
            ).fetchone()
        return int(row[0]) if row else 0

    # ------------------------------------------------------------------
    # Webhook idempotency.
    # ------------------------------------------------------------------

    def try_mark_event(self, event_key: str) -> bool:
        """Atomically claim an event_key. Returns True if fresh, False if dup.

        The unique-primary-key INSERT is the deduplication primitive — no
        race window between SELECT and INSERT. Old rows are pruned by the
        janitor, not here, so the webhook hot path stays O(1).
        """
        with self._conn() as c:
            try:
                c.execute(
                    "INSERT INTO processed_events (event_key, ts) VALUES (?, ?)",
                    (event_key, time.time()),
                )
                return True
            except sqlite3.IntegrityError:
                return False

    def unmark_event(self, event_key: str) -> None:
        """Release a previously claimed event_key after processing failed.

        Without this, a crash after `try_mark_event` makes Chatwoot's
        retry of the same webhook look like a duplicate — the message
        would be dropped silently instead of reprocessed.
        """
        with self._conn() as c:
            c.execute("DELETE FROM processed_events WHERE event_key = ?", (event_key,))

    def prune_processed_events(self, older_than_sec: int) -> int:
        cutoff = time.time() - older_than_sec
        with self._conn() as c:
            cur = c.execute("DELETE FROM processed_events WHERE ts < ?", (cutoff,))
            return cur.rowcount or 0

    # ------------------------------------------------------------------
    # Pending-messages buffer (debouncer crash safety).
    # ------------------------------------------------------------------

    def persist_pending_message(self, conv_id: int, contact_id: int, text: str) -> int:
        with self._conn() as c:
            cur = c.execute(
                "INSERT INTO pending_messages (conv_id, contact_id, text, ts) VALUES (?, ?, ?, ?)",
                (conv_id, contact_id, text, time.time()),
            )
            return int(cur.lastrowid)

    def delete_pending_messages(self, ids: list[int]) -> None:
        if not ids:
            return
        placeholders = ",".join("?" for _ in ids)
        with self._conn() as c:
            c.execute(
                f"DELETE FROM pending_messages WHERE id IN ({placeholders})",
                ids,
            )

    def prune_pending_messages(self, older_than_sec: int) -> int:
        """Drop orphan pending rows that no replay will ever want.

        Rows normally live milliseconds (debounce window) and are deleted
        after a successful flush. A row older than the cutoff survived at
        least one failed flush AND was not delivered by a startup replay —
        feeding a day-old message into Dify at the next restart would only
        confuse the customer. Called by the janitor.
        """
        cutoff = time.time() - older_than_sec
        with self._conn() as c:
            cur = c.execute("DELETE FROM pending_messages WHERE ts < ?", (cutoff,))
            return cur.rowcount or 0

    def load_pending_messages(self) -> list[tuple[int, int, int, str]]:
        """All persisted pending rows, ordered by ts.

        Returns tuples of (row_id, conv_id, contact_id, text). Used by the
        debouncer at app startup to recover from a crash that happened
        before the previous flush callback completed.
        """
        with self._conn() as c:
            rows = c.execute(
                "SELECT id, conv_id, contact_id, text FROM pending_messages ORDER BY ts"
            ).fetchall()
        return [(r["id"], r["conv_id"], r["contact_id"], r["text"]) for r in rows]

    # ------------------------------------------------------------------
    # Dify failure log (sliding window for Telegram alert threshold).
    # ------------------------------------------------------------------

    def record_dify_failure(self) -> None:
        with self._conn() as c:
            c.execute("INSERT INTO dify_failure_log (ts) VALUES (?)", (time.time(),))

    def count_recent_dify_failures(self, window_sec: int) -> int:
        cutoff = time.time() - window_sec
        with self._conn() as c:
            row = c.execute(
                "SELECT COUNT(*) FROM dify_failure_log WHERE ts >= ?",
                (cutoff,),
            ).fetchone()
        return int(row[0]) if row else 0

    def prune_dify_failures(self, older_than_sec: int) -> int:
        cutoff = time.time() - older_than_sec
        with self._conn() as c:
            cur = c.execute("DELETE FROM dify_failure_log WHERE ts < ?", (cutoff,))
            return cur.rowcount or 0

    def clear_escalation(self, chatwoot_conv_id: int) -> None:
        """Drop the escalation flag and reset the repeat counter.

        Called on operator-resolves, mark-as-pending handovers, and by
        the janitor's auto-close path. Intentionally preserves:
          * `dify_conversation_id` — the hybrid context loader in
            main._process_message decides per-message whether to reuse
            it (hot path), drop it but inject Chatwoot history (warm
            path), or fully reset (cold path). This is what lets a
            customer writing 15h after auto-close continue with their
            existing Dify memory.
          * `last_message_at` — needed for the same age calculation; if
            we wiped it on close, every just-closed conversation would
            look "fresh" on the next message and the warm/cold path
            could never trigger.
        """
        with self._conn() as c:
            c.execute(
                """
                UPDATE conversation_map
                SET escalated_at = NULL,
                    last_user_message = NULL,
                    repeat_count = 0,
                    updated_at = datetime('now')
                WHERE chatwoot_conversation_id = ?
                """,
                (chatwoot_conv_id,),
            )
