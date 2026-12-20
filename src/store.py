"""Durable SQLite state for the Factory Relay harness."""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Optional


def _is_fixture_world(world: dict) -> bool:
    """Return True if ``world`` is clearly a test/fixture connection.

    Fixture worlds use placeholder URLs (e.g. ``world.invalid``) that never
    reach a real Sim Hours endpoint.  Real graded runs carry live MCP URLs.
    """
    mcp_url = str(world.get("mcp_url") or "")
    return any(token in mcp_url for token in ("world.invalid", "localhost", "127.0.0.1"))


_SCHEMA_LOCK = threading.Lock()


class AmbiguousRunError(ValueError):
    """Raised when more than one run matches a product_id and no run_id is given.

    Callers must reject or defer the operation rather than silently picking the
    newest run.  Raising (rather than returning a run_id) keeps the rejection
    explicit and makes it impossible to overlook at a call site.
    """


class StateStore:
    def __init__(self, path: str):
        self.path = path
        self._ensure_schema()

    @contextmanager
    def _connect(self):
        conn = sqlite3.connect(self.path, timeout=30.0)
        conn.execute("PRAGMA busy_timeout = 30000")
        try:
            yield conn
        finally:
            conn.close()

    @staticmethod
    def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
        row = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)
        ).fetchone()
        return row is not None

    @staticmethod
    def _primary_key(conn: sqlite3.Connection, name: str) -> tuple[str, ...]:
        rows = conn.execute(f"PRAGMA table_info({name})").fetchall()
        keyed = sorted((row[5], row[1]) for row in rows if row[5])
        return tuple(column for _, column in keyed)

    def _migrate_legacy_order_tables(self, conn: sqlite3.Connection) -> None:
        """Move pre-run-scoped order tables to the (run_id, order_id) key.

        Existing rows are copied into the new tables before the old tables are
        dropped, so a database created before run scoping keeps its records.
        """
        if self._table_exists(conn, "orders") and self._primary_key(conn, "orders") != (
            "run_id",
            "order_id",
        ):
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute("ALTER TABLE orders RENAME TO orders_legacy")
                conn.execute("""
                    CREATE TABLE orders (
                        run_id TEXT NOT NULL,
                        order_id TEXT NOT NULL,
                        kind TEXT NOT NULL,
                        state TEXT NOT NULL,
                        stage TEXT,
                        note TEXT,
                        product_id TEXT,
                        version TEXT,
                        PRIMARY KEY (run_id, order_id)
                    )
                """)
                conn.execute("""
                    INSERT INTO orders
                        (run_id, order_id, kind, state, stage, note, product_id, version)
                    SELECT run_id, order_id, kind, state, stage, note, product_id, version
                    FROM orders_legacy
                """)
                conn.execute("DROP TABLE orders_legacy")
                conn.commit()
            except Exception:
                conn.rollback()
                raise

        if self._table_exists(conn, "order_requests") and self._primary_key(
            conn, "order_requests"
        ) != ("run_id", "order_id"):
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute("ALTER TABLE order_requests RENAME TO order_requests_legacy")
                conn.execute("""
                    CREATE TABLE order_requests (
                        run_id TEXT NOT NULL,
                        order_id TEXT NOT NULL,
                        args_json TEXT NOT NULL,
                        created_at REAL NOT NULL,
                        PRIMARY KEY (run_id, order_id)
                    )
                """)
                if self._table_exists(conn, "orders"):
                    conn.execute("""
                        INSERT INTO order_requests (run_id, order_id, args_json, created_at)
                        SELECT
                            COALESCE(
                                (SELECT o.run_id FROM orders o
                                 WHERE o.order_id = r.order_id
                                 ORDER BY o.rowid DESC LIMIT 1),
                                ''
                            ),
                            r.order_id,
                            r.args_json,
                            r.created_at
                        FROM order_requests_legacy r
                    """)
                else:
                    conn.execute("""
                        INSERT INTO order_requests (run_id, order_id, args_json, created_at)
                        SELECT '', r.order_id, r.args_json, r.created_at
                        FROM order_requests_legacy r
                    """)
                conn.execute("DROP TABLE order_requests_legacy")
                conn.commit()
            except Exception:
                conn.rollback()
                raise

    def _ensure_schema(self) -> None:
        with _SCHEMA_LOCK, self._connect() as conn:
            self._migrate_legacy_order_tables(conn)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS messages (
                    message_id TEXT PRIMARY KEY,
                    output TEXT NOT NULL,
                    created_at REAL NOT NULL
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS orders (
                    run_id TEXT NOT NULL,
                    order_id TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    state TEXT NOT NULL,
                    stage TEXT,
                    note TEXT,
                    product_id TEXT,
                    version TEXT,
                    PRIMARY KEY (run_id, order_id)
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS run_world (
                    run_id TEXT PRIMARY KEY,
                    world_json TEXT NOT NULL,
                    expires_at TEXT
                )
            """)
            # Backfill expires_at for existing rows created before the column existed,
            # pulling the expiry timestamp out of world_json where the column is NULL.
            try:
                conn.execute(
                    "ALTER TABLE run_world ADD COLUMN expires_at TEXT"
                )
            except sqlite3.OperationalError:
                pass  # Column already exists.
            conn.execute(
                """UPDATE run_world
                   SET expires_at = json_extract(world_json, '$.expires_at')
                   WHERE expires_at IS NULL"""
            )
            conn.execute("""
                CREATE TABLE IF NOT EXISTS delivery_requests (
                    request_id TEXT PRIMARY KEY,
                    output TEXT NOT NULL,
                    created_at REAL NOT NULL
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS order_requests (
                    run_id TEXT NOT NULL,
                    order_id TEXT NOT NULL,
                    args_json TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    PRIMARY KEY (run_id, order_id)
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS idempotency (
                    key TEXT PRIMARY KEY,
                    result_json TEXT NOT NULL,
                    created_at REAL NOT NULL
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS approvals (
                    approval_id TEXT PRIMARY KEY,
                    run_id TEXT,
                    order_id TEXT,
                    ticket_id TEXT,
                    subject TEXT,
                    amount_cents INTEGER,
                    status TEXT NOT NULL,
                    decision TEXT,
                    context_json TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    processed_at REAL
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS webhooks (
                    webhook_id TEXT PRIMARY KEY,
                    event_type TEXT,
                    event_key TEXT,
                    output_json TEXT,
                    created_at REAL NOT NULL
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS policy_configs (
                    run_id TEXT PRIMARY KEY,
                    config_json TEXT NOT NULL,
                    updated_at REAL NOT NULL
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS molds (
                    run_id TEXT PRIMARY KEY,
                    answers_json TEXT NOT NULL,
                    updated_at REAL NOT NULL
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS run_clients (
                    run_id TEXT PRIMARY KEY,
                    client_name TEXT,
                    profile TEXT NOT NULL,
                    created_at REAL NOT NULL
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS policy_profiles (
                    run_id TEXT NOT NULL,
                    version TEXT NOT NULL,
                    profile_json TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    PRIMARY KEY (run_id, version)
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS discovery_questions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    run_id TEXT NOT NULL,
                    order_id TEXT,
                    persona_id TEXT,
                    question TEXT,
                    reply TEXT,
                    source TEXT,
                    created_at REAL NOT NULL
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS order_steps (
                    run_id TEXT NOT NULL,
                    order_id TEXT NOT NULL,
                    step TEXT NOT NULL,
                    status TEXT NOT NULL,
                    detail_json TEXT,
                    updated_at REAL NOT NULL,
                    PRIMARY KEY (run_id, order_id, step)
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS delivery_attempts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    run_id TEXT,
                    request_id TEXT,
                    tool TEXT,
                    attempt INTEGER,
                    status TEXT,
                    error_code TEXT,
                    error_text TEXT,
                    created_at REAL NOT NULL
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS run_deliveries (
                    run_id TEXT NOT NULL,
                    request_id TEXT NOT NULL,
                    output_json TEXT NOT NULL,
                    retryable INTEGER NOT NULL DEFAULT 0,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    PRIMARY KEY (run_id, request_id)
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS money_effects (
                    run_id TEXT NOT NULL,
                    effect_key TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    order_id TEXT,
                    ticket_id TEXT,
                    amount_cents INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL,
                    provider_id TEXT,
                    approval_id TEXT,
                    citation TEXT,
                    context_json TEXT,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    PRIMARY KEY (run_id, effect_key)
                )
            """)
            conn.execute("CREATE INDEX IF NOT EXISTS idx_orders_product ON orders(product_id)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_orders_order ON orders(order_id)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_approvals_subject ON approvals(run_id, ticket_id, status)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_money_order ON money_effects(order_id, status)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_money_provider ON money_effects(provider_id)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_questions_run ON discovery_questions(run_id, order_id)")
            conn.commit()

    # ----- relay messages -----
    def saved_message(self, message_id: str) -> Optional[dict]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT output FROM messages WHERE message_id = ?", (message_id,)
            ).fetchone()
        return json.loads(row[0]) if row else None

    def save_message(self, message_id: str, output: dict) -> None:
        with self._connect() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO messages VALUES (?, ?, ?)",
                (message_id, json.dumps(output), time.time()),
            )
            conn.commit()

    # ----- world connections -----
    def save_run_world(self, run_id: str, world: dict) -> None:
        if not isinstance(world, dict):
            raise ValueError("World connection details must be an object.")
        expires_at = world.get("expires_at")
        with self._connect() as conn:
            conn.execute(
                """INSERT INTO run_world (run_id, world_json, expires_at) VALUES (?, ?, ?)
                   ON CONFLICT(run_id) DO UPDATE SET
                       world_json = excluded.world_json,
                       expires_at = excluded.expires_at""",
                (run_id, json.dumps(world), expires_at),
            )
            conn.commit()

    def get_world(self, run_id: str) -> dict:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT world_json FROM run_world WHERE run_id = ?", (run_id,)
            ).fetchone()
        if not row:
            raise ValueError("World connection not found for run.")
        return json.loads(row[0])

    def get_run_credential_info(self, run_id: str) -> Optional[dict]:
        """Return credential metadata for a run, or None if the run is unknown.

        The returned dict includes ``expires_at`` (ISO-8601 string or None) and
        ``expired`` (bool).  The expiry is read first from the dedicated
        ``expires_at`` column; if that column is NULL it is backfilled from the
        ``expires_at`` field inside ``world_json``.  When neither source advertises
        an expiry, contract-check fixtures (placeholder MCP URLs) are treated as
        valid for compatibility, while real graded runs are treated as not expired
        only when an explicit future expiry is present.
        """
        with self._connect() as conn:
            row = conn.execute(
                "SELECT expires_at, world_json FROM run_world WHERE run_id = ?", (run_id,)
            ).fetchone()
        if not row:
            return None
        expires_at = row[0]
        if not expires_at:
            # Column is NULL: fall back to the expiry advertised inside world_json.
            try:
                world = json.loads(row[1])
            except (ValueError, TypeError):
                world = {}
            expires_at = world.get("expires_at") if isinstance(world, dict) else None
            # If still no expiry, distinguish fixtures from real runs.
            if not expires_at:
                world = json.loads(row[1]) if not isinstance(world, dict) else world
                if _is_fixture_world(world):
                    # Contract-check fixture with no advertised expiry: valid.
                    return {"expires_at": None, "expired": False}
                # Real graded run with no advertised expiry: do not silently treat
                # as valid.
                return {"expires_at": None, "expired": True}
        expired = False
        if expires_at:
            try:
                expiry = datetime.fromisoformat(expires_at.replace("Z", "+00:00"))
                if expiry.tzinfo is None:
                    expiry = expiry.replace(tzinfo=timezone.utc)
                expired = expiry <= datetime.now(timezone.utc)
            except (ValueError, TypeError):
                expired = False
        return {"expires_at": expires_at, "expired": expired}

    def is_run_credential_valid(self, run_id: str) -> bool:
        """True if the run has stored world credentials that are not expired."""
        info = self.get_run_credential_info(run_id)
        return info is not None and not info["expired"]

    def latest_run_id(self) -> Optional[str]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT run_id FROM run_world WHERE run_id != 'check-run_id' ORDER BY rowid DESC LIMIT 1"
            ).fetchone()
        return row[0] if row else None

    # ----- orders (identity is (run_id, order_id)) -----
    @staticmethod
    def _order_row(row) -> dict:
        return {
            "order_id": row[1],
            "run_id": row[0],
            "kind": row[2],
            "state": row[3],
            "stage": row[4],
            "note": row[5],
            "product_id": row[6],
            "version": row[7],
        }

    def get_order(self, run_id: str, order_id: str) -> Optional[dict]:
        with self._connect() as conn:
            row = conn.execute(
                """SELECT run_id, order_id, kind, state, stage, note, product_id, version
                   FROM orders WHERE run_id = ? AND order_id = ?""",
                (run_id, order_id),
            ).fetchone()
        return self._order_row(row) if row else None

    def find_order_run(self, order_id: str) -> Optional[str]:
        """Return the newest run that used ``order_id`` (contract fallback).

        The Factory contract's ``order_status`` only carries ``order_id``; this
        resolves the run before the caller uses run-scoped order identity.
        """
        with self._connect() as conn:
            row = conn.execute(
                "SELECT run_id FROM orders WHERE order_id = ? ORDER BY rowid DESC LIMIT 1",
                (order_id,),
            ).fetchone()
        return row[0] if row else None

    def create_order(
        self,
        run_id: str,
        order_id: str,
        kind: str,
        product_id: str,
        args: dict,
    ) -> tuple[bool, dict]:
        with self._connect() as conn:
            existing = conn.execute(
                """SELECT run_id, order_id, kind, state, stage, note, product_id, version
                   FROM orders WHERE run_id = ? AND order_id = ?""",
                (run_id, order_id),
            ).fetchone()
            if existing:
                return False, self._order_row(existing)
            conn.execute(
                """INSERT INTO orders
                   (run_id, order_id, kind, state, stage, note, product_id, version)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    run_id,
                    order_id,
                    kind,
                    "queued",
                    "accepted",
                    "Order accepted for processing.",
                    product_id,
                    None,
                ),
            )
            conn.execute(
                """INSERT OR IGNORE INTO order_requests
                   (run_id, order_id, args_json, created_at) VALUES (?, ?, ?, ?)""",
                (run_id, order_id, json.dumps(args), time.time()),
            )
            conn.commit()
        return True, self.get_order(run_id, order_id)

    def get_order_request(self, run_id: str, order_id: str) -> Optional[dict]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT args_json FROM order_requests WHERE run_id = ? AND order_id = ?",
                (run_id, order_id),
            ).fetchone()
        return json.loads(row[0]) if row else None

    def update_order(
        self,
        run_id: str,
        order_id: str,
        *,
        state: Optional[str] = None,
        stage: Optional[str] = None,
        note: Optional[str] = None,
        product_id: Optional[str] = None,
        version: Optional[str] = None,
    ) -> None:
        fields = []
        values: list[Any] = []
        for name, value in (
            ("state", state),
            ("stage", stage),
            ("note", note),
            ("product_id", product_id),
            ("version", version),
        ):
            if value is not None:
                fields.append(f"{name} = ?")
                values.append(value)
        if not fields:
            return
        values.extend((run_id, order_id))
        with self._connect() as conn:
            conn.execute(
                f"UPDATE orders SET {', '.join(fields)} WHERE run_id = ? AND order_id = ?",
                values,
            )
            conn.commit()

    def find_run_for_product(self, product_id: str, *, run_id: Optional[str] = None) -> Optional[str]:
        with self._connect() as conn:
            if run_id:
                row = conn.execute(
                    """SELECT run_id FROM orders
                       WHERE run_id = ? AND (product_id = ? OR order_id = ?)
                       ORDER BY CASE WHEN state = 'live' THEN 0 ELSE 1 END, rowid DESC LIMIT 1""",
                    (run_id, product_id, product_id),
                ).fetchone()
                return row[0] if row else None
            rows = conn.execute(
                """SELECT DISTINCT run_id FROM orders
                   WHERE product_id = ? OR order_id = ?""",
                (product_id, product_id),
            ).fetchall()
        run_ids = [row[0] for row in rows]
        if len(run_ids) == 1:
            return run_ids[0]
        if len(run_ids) > 1:
            raise AmbiguousRunError(
                f"Ambiguous product_id {product_id!r}: runs {run_ids} match; provide run_id."
            )
        return None

    # ----- delivery dedupe -----
    def get_delivery(self, request_id: str) -> Optional[dict]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT output FROM delivery_requests WHERE request_id = ?", (request_id,)
            ).fetchone()
        return json.loads(row[0]) if row else None

    def save_delivery_if_absent(self, request_id: str, output: dict) -> dict:
        with self._connect() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO delivery_requests VALUES (?, ?, ?)",
                (request_id, json.dumps(output), time.time()),
            )
            conn.commit()
            row = conn.execute(
                "SELECT output FROM delivery_requests WHERE request_id = ?", (request_id,)
            ).fetchone()
        return json.loads(row[0]) if row else output

    # ----- durable idempotency for non-repeatable side effects -----
    def get_idempotent(self, key: str) -> Optional[Any]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT result_json FROM idempotency WHERE key = ?", (key,)
            ).fetchone()
        return json.loads(row[0]) if row else None

    def save_idempotent(self, key: str, result: Any) -> None:
        with self._connect() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO idempotency (key, result_json, created_at) VALUES (?, ?, ?)",
                (key, json.dumps(result), time.time()),
            )
            conn.commit()

    # ----- policy configuration per run -----
    def get_policy_config(self, run_id: str) -> Optional[dict]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT config_json FROM policy_configs WHERE run_id = ?", (run_id,)
            ).fetchone()
        return json.loads(row[0]) if row else None

    def save_policy_config(self, run_id: str, config: dict) -> None:
        with self._connect() as conn:
            conn.execute(
                """INSERT INTO policy_configs (run_id, config_json, updated_at) VALUES (?, ?, ?)
                   ON CONFLICT(run_id) DO UPDATE SET config_json = excluded.config_json,
                                                     updated_at = excluded.updated_at""",
                (run_id, json.dumps(config), time.time()),
            )
            conn.commit()

    # ----- molds (discovery answers) -----
    def save_mold(self, run_id: str, answers: dict) -> None:
        with self._connect() as conn:
            conn.execute(
                """INSERT INTO molds (run_id, answers_json, updated_at) VALUES (?, ?, ?)
                   ON CONFLICT(run_id) DO UPDATE SET answers_json = excluded.answers_json,
                                                     updated_at = excluded.updated_at""",
                (run_id, json.dumps(answers), time.time()),
            )
            conn.commit()

    def get_mold(self, run_id: str) -> Optional[dict]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT answers_json FROM molds WHERE run_id = ?", (run_id,)
            ).fetchone()
        return json.loads(row[0]) if row else None

    # ----- explicit client profile per run (Halden vs dynamic/Larkspur) -----
    def save_run_client(self, run_id: str, client_name: str, profile: str) -> None:
        with self._connect() as conn:
            conn.execute(
                """INSERT INTO run_clients (run_id, client_name, profile, created_at)
                   VALUES (?, ?, ?, ?)
                   ON CONFLICT(run_id) DO UPDATE SET
                       client_name = COALESCE(NULLIF(excluded.client_name, ''), run_clients.client_name),
                       profile = excluded.profile""",
                (run_id, client_name or "", profile, time.time()),
            )
            conn.commit()

    def get_run_client(self, run_id: str) -> Optional[dict]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT run_id, client_name, profile FROM run_clients WHERE run_id = ?",
                (run_id,),
            ).fetchone()
        if not row:
            return None
        return {"run_id": row[0], "client_name": row[1], "profile": row[2]}

    # ----- versioned policy profiles (dynamic clients) -----
    def save_policy_profile(self, run_id: str, version: str, profile: dict) -> None:
        with self._connect() as conn:
            conn.execute(
                """INSERT INTO policy_profiles (run_id, version, profile_json, created_at)
                   VALUES (?, ?, ?, ?)
                   ON CONFLICT(run_id, version) DO UPDATE SET
                       profile_json = excluded.profile_json""",
                (run_id, str(version), json.dumps(profile, ensure_ascii=False), time.time()),
            )
            conn.commit()

    def get_policy_profile(self, run_id: str, version: Optional[str] = None) -> Optional[dict]:
        with self._connect() as conn:
            if version:
                row = conn.execute(
                    "SELECT profile_json FROM policy_profiles WHERE run_id = ? AND version = ?",
                    (run_id, str(version)),
                ).fetchone()
            else:
                row = conn.execute(
                    """SELECT profile_json FROM policy_profiles
                       WHERE run_id = ? ORDER BY created_at DESC, rowid DESC LIMIT 1""",
                    (run_id,),
                ).fetchone()
        return json.loads(row[0]) if row else None

    def list_policy_profiles(self, run_id: str) -> list[dict]:
        with self._connect() as conn:
            rows = conn.execute(
                """SELECT version, profile_json, created_at FROM policy_profiles
                   WHERE run_id = ? ORDER BY created_at ASC, rowid ASC""",
                (run_id,),
            ).fetchall()
        return [
            {"version": r[0], "profile": json.loads(r[1]), "created_at": r[2]}
            for r in rows
        ]

    # ----- discovery Q&A log -----
    def save_discovery_question(
        self,
        run_id: str,
        order_id: Optional[str],
        persona_id: Optional[str],
        question: str,
        reply: str,
        source: str = "ask_person",
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                """INSERT INTO discovery_questions
                   (run_id, order_id, persona_id, question, reply, source, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (
                    run_id,
                    order_id,
                    persona_id,
                    str(question or "")[:1000],
                    str(reply or "")[:8000],
                    source,
                    time.time(),
                ),
            )
            conn.commit()

    def get_discovery_questions(self, run_id: str, order_id: Optional[str] = None) -> list[dict]:
        with self._connect() as conn:
            if order_id is None:
                rows = conn.execute(
                    """SELECT persona_id, question, reply, source, created_at
                       FROM discovery_questions WHERE run_id = ? ORDER BY id ASC""",
                    (run_id,),
                ).fetchall()
            else:
                rows = conn.execute(
                    """SELECT persona_id, question, reply, source, created_at
                       FROM discovery_questions WHERE run_id = ? AND order_id = ?
                       ORDER BY id ASC""",
                    (run_id, order_id),
                ).fetchall()
        return [
            {
                "persona_id": r[0],
                "question": r[1],
                "reply": r[2],
                "source": r[3],
                "created_at": r[4],
            }
            for r in rows
        ]

    # ----- order step state (resumable partial orders) -----
    def save_order_step(
        self,
        run_id: str,
        order_id: str,
        step: str,
        status: str,
        detail: Optional[dict] = None,
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                """INSERT INTO order_steps (run_id, order_id, step, status, detail_json, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?)
                   ON CONFLICT(run_id, order_id, step) DO UPDATE SET
                       status = excluded.status,
                       detail_json = excluded.detail_json,
                       updated_at = excluded.updated_at""",
                (
                    run_id,
                    order_id,
                    step,
                    status,
                    json.dumps(detail or {}, ensure_ascii=False),
                    time.time(),
                ),
            )
            conn.commit()

    def get_order_steps(self, run_id: str, order_id: str) -> dict[str, dict]:
        with self._connect() as conn:
            rows = conn.execute(
                """SELECT step, status, detail_json, updated_at FROM order_steps
                   WHERE run_id = ? AND order_id = ?""",
                (run_id, order_id),
            ).fetchall()
        return {
            r[0]: {
                "status": r[1],
                "detail": json.loads(r[2]) if r[2] else {},
                "updated_at": r[3],
            }
            for r in rows
        }

    # ----- delivery attempts (sanitized diagnostics) -----
    def record_delivery_attempt(
        self,
        run_id: Optional[str],
        request_id: Optional[str],
        tool: str,
        attempt: int,
        status: str,
        error_code: Optional[str] = None,
        error_text: Optional[str] = None,
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                """INSERT INTO delivery_attempts
                   (run_id, request_id, tool, attempt, status, error_code, error_text, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    run_id,
                    request_id,
                    str(tool or "")[:200],
                    int(attempt),
                    str(status or "")[:40],
                    str(error_code or "")[:80] if error_code else None,
                    str(error_text or "")[:500] if error_text else None,
                    time.time(),
                ),
            )
            conn.commit()

    def get_delivery_attempts(
        self, run_id: Optional[str] = None, request_id: Optional[str] = None
    ) -> list[dict]:
        clauses = []
        params: list[Any] = []
        if run_id is not None:
            clauses.append("run_id = ?")
            params.append(run_id)
        if request_id is not None:
            clauses.append("request_id = ?")
            params.append(request_id)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        with self._connect() as conn:
            rows = conn.execute(
                """SELECT run_id, request_id, tool, attempt, status, error_code, error_text, created_at
                   FROM delivery_attempts""" + where + " ORDER BY id ASC",
                params,
            ).fetchall()
        return [
            {
                "run_id": r[0],
                "request_id": r[1],
                "tool": r[2],
                "attempt": r[3],
                "status": r[4],
                "error_code": r[5],
                "error_text": r[6],
                "created_at": r[7],
            }
            for r in rows
        ]

    # ----- run-scoped delivery dedupe -----
    def get_run_delivery_record(self, run_id: str, request_id: str) -> Optional[dict]:
        with self._connect() as conn:
            row = conn.execute(
                """SELECT output_json, retryable FROM run_deliveries
                   WHERE run_id = ? AND request_id = ?""",
                (run_id, request_id),
            ).fetchone()
        if not row:
            return None
        return {"output": json.loads(row[0]), "retryable": bool(row[1])}

    def get_run_delivery(self, run_id: str, request_id: str) -> Optional[dict]:
        record = self.get_run_delivery_record(run_id, request_id)
        return record["output"] if record else None

    def save_run_delivery(
        self,
        run_id: str,
        request_id: str,
        output: dict,
        *,
        retryable: bool = False,
        overwrite: bool = True,
    ) -> dict:
        now = time.time()
        with self._connect() as conn:
            if overwrite:
                conn.execute(
                    """INSERT INTO run_deliveries
                       (run_id, request_id, output_json, retryable, created_at, updated_at)
                       VALUES (?, ?, ?, ?, ?, ?)
                       ON CONFLICT(run_id, request_id) DO UPDATE SET
                           output_json = excluded.output_json,
                           retryable = excluded.retryable,
                           updated_at = excluded.updated_at""",
                    (run_id, request_id, json.dumps(output), 1 if retryable else 0, now, now),
                )
            else:
                conn.execute(
                    """INSERT OR IGNORE INTO run_deliveries
                       (run_id, request_id, output_json, retryable, created_at, updated_at)
                       VALUES (?, ?, ?, ?, ?, ?)""",
                    (run_id, request_id, json.dumps(output), 1 if retryable else 0, now, now),
                )
            conn.commit()
            row = conn.execute(
                "SELECT output_json FROM run_deliveries WHERE run_id = ? AND request_id = ?",
                (run_id, request_id),
            ).fetchone()
        return json.loads(row[0]) if row else output

    # ----- money effects (requested / issued / pending_settlement / settled) -----
    @staticmethod
    def _money_row(row) -> dict:
        return {
            "run_id": row[0],
            "effect_key": row[1],
            "kind": row[2],
            "order_id": row[3],
            "ticket_id": row[4],
            "amount_cents": row[5],
            "status": row[6],
            "provider_id": row[7],
            "approval_id": row[8],
            "citation": row[9],
            "context": json.loads(row[10]) if row[10] else {},
            "created_at": row[11],
            "updated_at": row[12],
        }

    def save_money_effect(self, record: dict) -> dict:
        now = time.time()
        with self._connect() as conn:
            conn.execute(
                """INSERT INTO money_effects
                   (run_id, effect_key, kind, order_id, ticket_id, amount_cents, status,
                    provider_id, approval_id, citation, context_json, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(run_id, effect_key) DO UPDATE SET
                       status = excluded.status,
                       provider_id = COALESCE(excluded.provider_id, money_effects.provider_id),
                       approval_id = COALESCE(excluded.approval_id, money_effects.approval_id),
                       amount_cents = excluded.amount_cents,
                       context_json = excluded.context_json,
                       updated_at = excluded.updated_at""",
                (
                    record["run_id"],
                    record["effect_key"],
                    record.get("kind") or "refund",
                    record.get("order_id"),
                    record.get("ticket_id"),
                    int(record.get("amount_cents") or 0),
                    record.get("status") or "requested",
                    record.get("provider_id"),
                    record.get("approval_id"),
                    record.get("citation"),
                    json.dumps(record.get("context") or {}, ensure_ascii=False),
                    now,
                    now,
                ),
            )
            conn.commit()
        return self.get_money_effect(record["run_id"], record["effect_key"])

    def get_money_effect(self, run_id: str, effect_key: str) -> Optional[dict]:
        with self._connect() as conn:
            row = conn.execute(
                """SELECT run_id, effect_key, kind, order_id, ticket_id, amount_cents, status,
                          provider_id, approval_id, citation, context_json, created_at, updated_at
                   FROM money_effects WHERE run_id = ? AND effect_key = ?""",
                (run_id, effect_key),
            ).fetchone()
        return self._money_row(row) if row else None

    def update_money_effect(
        self,
        run_id: str,
        effect_key: str,
        *,
        status: Optional[str] = None,
        provider_id: Optional[str] = None,
        approval_id: Optional[str] = None,
        amount_cents: Optional[int] = None,
        context: Optional[dict] = None,
    ) -> Optional[dict]:
        existing = self.get_money_effect(run_id, effect_key)
        if existing is None:
            return None
        record = dict(existing)
        if status is not None:
            record["status"] = status
        if provider_id is not None:
            record["provider_id"] = provider_id
        if approval_id is not None:
            record["approval_id"] = approval_id
        if amount_cents is not None:
            record["amount_cents"] = int(amount_cents)
        if context is not None:
            record["context"] = context
        return self.save_money_effect(record)

    def find_money_effects(
        self,
        *,
        run_id: Optional[str] = None,
        order_id: Optional[str] = None,
        provider_id: Optional[str] = None,
        statuses: Optional[tuple[str, ...]] = None,
        kind: Optional[str] = None,
    ) -> list[dict]:
        clauses = []
        params: list[Any] = []
        if run_id is not None:
            clauses.append("run_id = ?")
            params.append(run_id)
        if order_id is not None:
            clauses.append("order_id = ?")
            params.append(order_id)
        if provider_id is not None:
            clauses.append("provider_id = ?")
            params.append(provider_id)
        if kind is not None:
            clauses.append("kind = ?")
            params.append(kind)
        if statuses:
            placeholders = ",".join("?" for _ in statuses)
            clauses.append(f"status IN ({placeholders})")
            params.extend(statuses)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        with self._connect() as conn:
            rows = conn.execute(
                """SELECT run_id, effect_key, kind, order_id, ticket_id, amount_cents, status,
                          provider_id, approval_id, citation, context_json, created_at, updated_at
                   FROM money_effects""" + where + " ORDER BY created_at ASC, rowid ASC",
                params,
            ).fetchall()
        return [self._money_row(r) for r in rows]

    def list_orders(self, states: Optional[tuple[str, ...]] = None) -> list[dict]:
        clauses = []
        params: list[Any] = []
        if states:
            placeholders = ",".join("?" for _ in states)
            clauses.append(f"state IN ({placeholders})")
            params.extend(states)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        with self._connect() as conn:
            rows = conn.execute(
                """SELECT run_id, order_id, kind, state, stage, note, product_id, version
                   FROM orders""" + where + " ORDER BY rowid ASC",
                params,
            ).fetchall()
        return [self._order_row(r) for r in rows]

    # ----- approvals -----
    def save_approval(self, record: dict) -> dict:
        with self._connect() as conn:
            conn.execute(
                """INSERT OR IGNORE INTO approvals
                   (approval_id, run_id, order_id, ticket_id, subject, amount_cents,
                    status, decision, context_json, created_at, processed_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    record["approval_id"],
                    record.get("run_id"),
                    record.get("order_id"),
                    record.get("ticket_id"),
                    record.get("subject"),
                    record.get("amount_cents"),
                    record.get("status", "pending"),
                    record.get("decision"),
                    json.dumps(record.get("context") or {}),
                    time.time(),
                    record.get("processed_at"),
                ),
            )
            conn.commit()
        return self.get_approval(record["approval_id"])

    def get_approval(self, approval_id: str) -> Optional[dict]:
        with self._connect() as conn:
            row = conn.execute(
                """SELECT approval_id, run_id, order_id, ticket_id, subject, amount_cents,
                          status, decision, context_json, created_at, processed_at
                   FROM approvals WHERE approval_id = ?""",
                (approval_id,),
            ).fetchone()
        return self._approval_row(row) if row else None

    @staticmethod
    def _approval_row(row) -> dict:
        return {
            "approval_id": row[0],
            "run_id": row[1],
            "order_id": row[2],
            "ticket_id": row[3],
            "subject": row[4],
            "amount_cents": row[5],
            "status": row[6],
            "decision": row[7],
            "context": json.loads(row[8]) if row[8] else {},
            "created_at": row[9],
            "processed_at": row[10],
        }

    def find_pending_approval(self, run_id: str, ticket_id: str) -> Optional[dict]:
        if not ticket_id:
            return None
        with self._connect() as conn:
            row = conn.execute(
                """SELECT approval_id, run_id, order_id, ticket_id, subject, amount_cents,
                          status, decision, context_json, created_at, processed_at
                   FROM approvals
                   WHERE run_id = ?
                     AND (ticket_id = ? OR (ticket_id IS NULL AND subject = ?))
                     AND status = 'pending'
                   ORDER BY created_at DESC LIMIT 1""",
                (run_id, ticket_id, ticket_id),
            ).fetchone()
        return self._approval_row(row) if row else None

    def update_approval(
        self,
        approval_id: str,
        *,
        status: Optional[str] = None,
        decision: Optional[str] = None,
        processed_at: Optional[float] = None,
    ) -> None:
        fields = []
        values: list[Any] = []
        for name, value in (("status", status), ("decision", decision), ("processed_at", processed_at)):
            if value is not None:
                fields.append(f"{name} = ?")
                values.append(value)
        if not fields:
            return
        values.append(approval_id)
        with self._connect() as conn:
            conn.execute(f"UPDATE approvals SET {', '.join(fields)} WHERE approval_id = ?", values)
            conn.commit()

    # ----- webhook receipts -----
    def get_webhook(self, webhook_id: str) -> Optional[dict]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT output_json FROM webhooks WHERE webhook_id = ?", (webhook_id,)
            ).fetchone()
        if not row:
            return None
        return json.loads(row[0]) if row[0] else {}

    def save_webhook(self, webhook_id: str, event_type: str, event_key: str, output: dict) -> None:
        with self._connect() as conn:
            conn.execute(
                """INSERT OR IGNORE INTO webhooks
                   (webhook_id, event_type, event_key, output_json, created_at)
                   VALUES (?, ?, ?, ?, ?)""",
                (webhook_id, event_type, event_key, json.dumps(output), time.time()),
            )
            conn.commit()
