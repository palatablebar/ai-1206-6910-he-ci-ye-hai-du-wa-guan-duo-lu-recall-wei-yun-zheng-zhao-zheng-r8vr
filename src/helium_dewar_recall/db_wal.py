from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable


class OptimisticLockConflictError(RuntimeError):
    """Raised when a policy vault mutation arrives with a stale expected version."""


def utc_iso_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class WalDatabase:
    """Thread-safe SQLite WAL persistence layer for policy versions, cache epochs, and audit ledger."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=10.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        conn.execute("PRAGMA busy_timeout=5000;")
        return conn

    def _init_schema(self) -> None:
        with self._lock, self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS policy_vault_versions (
                    version INTEGER PRIMARY KEY,
                    config_hash TEXT NOT NULL,
                    effective_utc TEXT NOT NULL,
                    rules_json TEXT NOT NULL,
                    created_by TEXT NOT NULL,
                    note TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS policy_vault_state (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    active_version INTEGER NOT NULL,
                    active_config_hash TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS module_cache_epoch (
                    module_name TEXT PRIMARY KEY,
                    config_hash TEXT NOT NULL,
                    policy_version INTEGER NOT NULL,
                    invalidated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS dewar_inventory_snapshots (
                    dewar_id TEXT PRIMARY KEY,
                    payload_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS audit_ledger_entries (
                    seq_no INTEGER PRIMARY KEY AUTOINCREMENT,
                    entry_id TEXT UNIQUE NOT NULL,
                    request_id TEXT NOT NULL,
                    hospital_id TEXT NOT NULL,
                    dewar_id TEXT NOT NULL,
                    decision TEXT NOT NULL,
                    reason_codes_json TEXT NOT NULL,
                    boiloff_pct REAL NOT NULL,
                    permit_id TEXT NOT NULL,
                    config_hash TEXT NOT NULL,
                    prev_hash TEXT NOT NULL,
                    entry_hash TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                """
            )

    def ensure_seed_policy(
        self,
        rules: dict[str, Any],
        config_hash: str,
        effective_utc: str,
        downstream_modules: Iterable[str],
        created_by: str = "system_bootstrap",
        note: str = "initial policy seed",
    ) -> dict[str, Any]:
        now = utc_iso_now()
        rules_json = json.dumps(rules, sort_keys=True, ensure_ascii=False)
        with self._lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                row = conn.execute(
                    "SELECT active_version, active_config_hash FROM policy_vault_state WHERE id = 1;"
                ).fetchone()
                if row is not None:
                    active = self._fetch_version_row(conn, int(row["active_version"]))
                    conn.execute("COMMIT;")
                    return active
                version = int(rules.get("version", 1))
                conn.execute(
                    """
                    INSERT INTO policy_vault_versions
                        (version, config_hash, effective_utc, rules_json, created_by, note, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?);
                    """,
                    (version, config_hash, effective_utc, rules_json, created_by, note, now),
                )
                conn.execute(
                    """
                    INSERT INTO policy_vault_state (id, active_version, active_config_hash, updated_at)
                    VALUES (1, ?, ?, ?);
                    """,
                    (version, config_hash, now),
                )
                for mod_name in downstream_modules:
                    conn.execute(
                        """
                        INSERT OR REPLACE INTO module_cache_epoch
                            (module_name, config_hash, policy_version, invalidated_at)
                        VALUES (?, ?, ?, ?);
                        """,
                        (mod_name, config_hash, version, now),
                    )
                conn.execute("COMMIT;")
                return {
                    "version": version,
                    "config_hash": config_hash,
                    "effective_utc": effective_utc,
                    "rules": rules,
                    "created_by": created_by,
                    "note": note,
                    "created_at": now,
                }
            except Exception:
                conn.execute("ROLLBACK;")
                raise

    def _fetch_version_row(self, conn: sqlite3.Connection, version: int) -> dict[str, Any]:
        row = conn.execute(
            """
            SELECT version, config_hash, effective_utc, rules_json, created_by, note, created_at
            FROM policy_vault_versions WHERE version = ?;
            """,
            (version,),
        ).fetchone()
        if row is None:
            raise KeyError(f"Policy version {version} not found")
        return {
            "version": int(row["version"]),
            "config_hash": str(row["config_hash"]),
            "effective_utc": str(row["effective_utc"]),
            "rules": json.loads(str(row["rules_json"])),
            "created_by": str(row["created_by"]),
            "note": str(row["note"]),
            "created_at": str(row["created_at"]),
        }

    def get_active_policy(self) -> dict[str, Any] | None:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT active_version FROM policy_vault_state WHERE id = 1;"
            ).fetchone()
            if row is None:
                return None
            return self._fetch_version_row(conn, int(row["active_version"]))

    def get_policy_version(self, version: int) -> dict[str, Any]:
        with self._lock, self._connect() as conn:
            return self._fetch_version_row(conn, version)

    def list_policy_versions(self) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT version, config_hash, effective_utc, rules_json, created_by, note, created_at
                FROM policy_vault_versions ORDER BY version ASC;
                """
            ).fetchall()
            return [
                {
                    "version": int(r["version"]),
                    "config_hash": str(r["config_hash"]),
                    "effective_utc": str(r["effective_utc"]),
                    "rules": json.loads(str(r["rules_json"])),
                    "created_by": str(r["created_by"]),
                    "note": str(r["note"]),
                    "created_at": str(r["created_at"]),
                }
                for r in rows
            ]

    def commit_policy_with_lock(
        self,
        expected_version: int,
        rules: dict[str, Any],
        config_hash: str,
        effective_utc: str,
        downstream_modules: Iterable[str],
        created_by: str,
        note: str,
    ) -> dict[str, Any]:
        now = utc_iso_now()
        with self._lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                state_row = conn.execute(
                    "SELECT active_version FROM policy_vault_state WHERE id = 1;"
                ).fetchone()
                current_version = int(state_row["active_version"]) if state_row is not None else 0
                if current_version != expected_version:
                    conn.execute("ROLLBACK;")
                    raise OptimisticLockConflictError(
                        f"STALE_POLICY_VERSION: expected={expected_version}, active={current_version}"
                    )
                max_row = conn.execute(
                    "SELECT COALESCE(MAX(version), 0) AS max_ver FROM policy_vault_versions;"
                ).fetchone()
                next_version = max(current_version, int(max_row["max_ver"])) + 1
                stored_rules = dict(rules)
                stored_rules["version"] = next_version
                rules_json = json.dumps(stored_rules, sort_keys=True, ensure_ascii=False)
                conn.execute(
                    """
                    INSERT INTO policy_vault_versions
                        (version, config_hash, effective_utc, rules_json, created_by, note, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?);
                    """,
                    (next_version, config_hash, effective_utc, rules_json, created_by, note, now),
                )
                conn.execute(
                    """
                    INSERT INTO policy_vault_state (id, active_version, active_config_hash, updated_at)
                    VALUES (1, ?, ?, ?)
                    ON CONFLICT(id) DO UPDATE SET
                        active_version = excluded.active_version,
                        active_config_hash = excluded.active_config_hash,
                        updated_at = excluded.updated_at;
                    """,
                    (next_version, config_hash, now),
                )
                for mod_name in downstream_modules:
                    conn.execute(
                        """
                        INSERT INTO module_cache_epoch
                            (module_name, config_hash, policy_version, invalidated_at)
                        VALUES (?, ?, ?, ?)
                        ON CONFLICT(module_name) DO UPDATE SET
                            config_hash = excluded.config_hash,
                            policy_version = excluded.policy_version,
                            invalidated_at = excluded.invalidated_at;
                        """,
                        (mod_name, config_hash, next_version, now),
                    )
                conn.execute("COMMIT;")
                return {
                    "version": next_version,
                    "config_hash": config_hash,
                    "effective_utc": effective_utc,
                    "rules": stored_rules,
                    "created_by": created_by,
                    "note": note,
                    "created_at": now,
                }
            except OptimisticLockConflictError:
                raise
            except Exception:
                conn.execute("ROLLBACK;")
                raise

    def get_module_cache_epochs(self) -> dict[str, dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT module_name, config_hash, policy_version, invalidated_at FROM module_cache_epoch;"
            ).fetchall()
            return {
                str(r["module_name"]): {
                    "config_hash": str(r["config_hash"]),
                    "policy_version": int(r["policy_version"]),
                    "invalidated_at": str(r["invalidated_at"]),
                }
                for r in rows
            }

    def upsert_dewar_snapshot(self, dewar_id: str, payload: dict[str, Any]) -> None:
        now = utc_iso_now()
        encoded = json.dumps(payload, sort_keys=True, ensure_ascii=False)
        with self._lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                conn.execute(
                    """
                    INSERT INTO dewar_inventory_snapshots (dewar_id, payload_json, updated_at)
                    VALUES (?, ?, ?)
                    ON CONFLICT(dewar_id) DO UPDATE SET
                        payload_json = excluded.payload_json,
                        updated_at = excluded.updated_at;
                    """,
                    (dewar_id, encoded, now),
                )
                conn.execute("COMMIT;")
            except Exception:
                conn.execute("ROLLBACK;")
                raise

    def append_ledger_entry(self, entry: dict[str, Any]) -> dict[str, Any]:
        now = utc_iso_now()
        reasons_json = json.dumps(list(entry.get("reason_codes", [])), ensure_ascii=False)
        payload_json = json.dumps(entry.get("metadata", {}), sort_keys=True, ensure_ascii=False)
        with self._lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                last = conn.execute(
                    "SELECT entry_hash FROM audit_ledger_entries ORDER BY seq_no DESC LIMIT 1;"
                ).fetchone()
                prev_hash = str(last["entry_hash"]) if last is not None else "0" * 64
                canonical_body = json.dumps(
                    {
                        "entry_id": entry["entry_id"],
                        "request_id": entry["request_id"],
                        "hospital_id": entry["hospital_id"],
                        "dewar_id": entry["dewar_id"],
                        "decision": entry["decision"],
                        "reason_codes": list(entry.get("reason_codes", [])),
                        "boiloff_pct": round(float(entry.get("boiloff_pct", 0.0)), 6),
                        "permit_id": entry.get("permit_id", ""),
                        "config_hash": entry["config_hash"],
                        "prev_hash": prev_hash,
                    },
                    sort_keys=True,
                    ensure_ascii=False,
                )
                entry_hash = hashlib.sha256(canonical_body.encode("utf-8")).hexdigest()
                cur = conn.execute(
                    """
                    INSERT INTO audit_ledger_entries (
                        entry_id, request_id, hospital_id, dewar_id, decision,
                        reason_codes_json, boiloff_pct, permit_id, config_hash,
                        prev_hash, entry_hash, payload_json, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                    """,
                    (
                        entry["entry_id"],
                        entry["request_id"],
                        entry["hospital_id"],
                        entry["dewar_id"],
                        entry["decision"],
                        reasons_json,
                        float(entry.get("boiloff_pct", 0.0)),
                        str(entry.get("permit_id", "")),
                        entry["config_hash"],
                        prev_hash,
                        entry_hash,
                        payload_json,
                        now,
                    ),
                )
                seq_no = int(cur.lastrowid)
                conn.execute("COMMIT;")
                return {
                    "seq_no": seq_no,
                    "entry_id": entry["entry_id"],
                    "request_id": entry["request_id"],
                    "hospital_id": entry["hospital_id"],
                    "dewar_id": entry["dewar_id"],
                    "decision": entry["decision"],
                    "reason_codes": list(entry.get("reason_codes", [])),
                    "boiloff_pct": float(entry.get("boiloff_pct", 0.0)),
                    "permit_id": str(entry.get("permit_id", "")),
                    "config_hash": entry["config_hash"],
                    "prev_hash": prev_hash,
                    "entry_hash": entry_hash,
                    "metadata": entry.get("metadata", {}),
                    "created_at": now,
                }
            except Exception:
                conn.execute("ROLLBACK;")
                raise

    def fetch_ledger_entries(self, decision: str | None = None) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            if decision:
                rows = conn.execute(
                    "SELECT * FROM audit_ledger_entries WHERE decision = ? ORDER BY seq_no ASC;",
                    (decision,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM audit_ledger_entries ORDER BY seq_no ASC;"
                ).fetchall()
            return [
                {
                    "seq_no": int(r["seq_no"]),
                    "entry_id": str(r["entry_id"]),
                    "request_id": str(r["request_id"]),
                    "hospital_id": str(r["hospital_id"]),
                    "dewar_id": str(r["dewar_id"]),
                    "decision": str(r["decision"]),
                    "reason_codes": json.loads(str(r["reason_codes_json"])),
                    "boiloff_pct": float(r["boiloff_pct"]),
                    "permit_id": str(r["permit_id"]),
                    "config_hash": str(r["config_hash"]),
                    "prev_hash": str(r["prev_hash"]),
                    "entry_hash": str(r["entry_hash"]),
                    "metadata": json.loads(str(r["payload_json"])),
                    "created_at": str(r["created_at"]),
                }
                for r in rows
            ]
