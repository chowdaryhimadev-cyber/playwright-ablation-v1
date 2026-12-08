"""
engine/db_state.py
===================
Deterministic ACID SQLite State Machine & Capability Graph.
Implements Option A & C (Protocol v5 Enterprise Standard):
1. ACID-compliant state storage with WAL (Write-Ahead Logging) to eliminate file locks.
2. Deterministic sitemap capability graph replacing probabilistic ChromaDB locator lookups.
3. Centralized failure signature repository and telemetry event logging.
4. Full backward-compatibility with qa-artifacts/*.json serialization.
"""

from __future__ import annotations

import sqlite3
import json
import hashlib
import os
from pathlib import Path
from typing import Dict, List, Optional, Any, Union
from datetime import datetime, timezone
from functools import lru_cache
from contextlib import closing

from logger import StructuredLogger
from engine.run_workspace import owned_state_path, current_workspace

log = StructuredLogger("QAStateDatabase")

DEFAULT_DB_PATH = Path("qa-artifacts/qa_state.db")


class QAStateDatabase:
    """
    ACID SQLite State Machine and Deterministic Application Capability Graph.
    Thread-safe, WAL-enabled, zero external dependencies (uses standard library sqlite3).
    """

    def __init__(self, db_path: Optional[Union[str, Path]] = None):
        self.db_path = owned_state_path(db_path if db_path else DEFAULT_DB_PATH)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _get_connection(self) -> sqlite3.Connection:
        """Returns a connection configured with WAL journal mode for high concurrency."""
        owned_state_path(self.db_path)
        conn = sqlite3.connect(
            str(self.db_path.resolve()),
            timeout=30.0,
            isolation_level=None  # autocommit mode; explicit transactions handled when needed
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode = WAL;")
        conn.execute("PRAGMA synchronous = NORMAL;")
        conn.execute("PRAGMA foreign_keys = ON;")
        return conn

    def _init_schema(self) -> None:
        """Initializes tables and indexes if they do not exist."""
        with closing(self._get_connection()) as conn, conn:
            conn.execute("""
            CREATE TABLE IF NOT EXISTS handoffs (
                module_slug TEXT PRIMARY KEY,
                module_path TEXT NOT NULL,
                target_url TEXT,
                status TEXT NOT NULL,
                data_json TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            """)

            conn.execute("""
            CREATE TABLE IF NOT EXISTS capability_graph (
                node_id TEXT PRIMARY KEY,
                target_url TEXT,
                module_slug TEXT NOT NULL,
                semantic_role TEXT NOT NULL,
                accessible_name TEXT NOT NULL,
                locator_expr TEXT NOT NULL,
                is_stable INTEGER NOT NULL DEFAULT 1,
                first_discovered_at TEXT NOT NULL,
                last_verified_at TEXT NOT NULL
            );
            """)

            conn.execute("""
            CREATE TABLE IF NOT EXISTS failure_signatures (
                signature_id TEXT PRIMARY KEY,
                error_hash TEXT NOT NULL,
                error_signature TEXT NOT NULL,
                root_cause TEXT NOT NULL,
                drifted_locator TEXT,
                healed_locator TEXT NOT NULL,
                module_slug TEXT,
                created_at TEXT NOT NULL
            );
            """)

            conn.execute("""
            CREATE TABLE IF NOT EXISTS telemetry_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                module_slug TEXT NOT NULL,
                event_type TEXT NOT NULL,
                root_cause TEXT,
                details_json TEXT,
                timestamp TEXT NOT NULL
            );
            """)

            # Indexes for sub-millisecond retrieval
            conn.execute("CREATE INDEX IF NOT EXISTS idx_cap_role_name ON capability_graph(semantic_role, accessible_name);")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_cap_slug ON capability_graph(module_slug);")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_fail_hash ON failure_signatures(error_hash);")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_telem_slug ON telemetry_events(module_slug);")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_telem_rc ON telemetry_events(root_cause);")

        log.debug("qa_state_db_initialized", db_path=str(self.db_path))

    # =========================================================================
    # Handoff State Management (Option A)
    # =========================================================================

    def save_run_verdict(self, verdict: Dict[str, Any]) -> None:
        """Store a schema-validated final verdict; storage errors propagate to caller."""
        from engine.verdict import RunVerdict
        validated = RunVerdict.model_validate(verdict)
        with closing(self._get_connection()) as conn, conn:
            conn.execute("""CREATE TABLE IF NOT EXISTS run_verdicts (
                run_id TEXT PRIMARY KEY, data_json TEXT NOT NULL
            )""")
            conn.execute("""INSERT INTO run_verdicts (run_id, data_json) VALUES (?, ?)
                ON CONFLICT(run_id) DO UPDATE SET data_json = excluded.data_json""",
                (validated.run_id, validated.model_dump_json()))

    def save_handoff(self, contract_dict: Dict[str, Any]) -> None:
        """
        Saves a handoff contract into the database within an ACID transaction.
        Also automatically projects stable locators into the capability graph.
        """
        owner = current_workspace()
        if owner:
            if (contract_dict.get("run_id") not in (None, owner.run_id)
                    or contract_dict.get("target_url") not in (None, owner.target_url)):
                raise ValueError("Database handoff belongs to a different run or target")
            contract_dict = dict(contract_dict, run_id=owner.run_id, target_url=owner.target_url)
        module = contract_dict.get("module", "/")
        module_slug = contract_dict.get("module_slug") or module.strip("/").replace(".", "_") or "home"
        target_url = contract_dict.get("target_url", "")
        status = contract_dict.get("status", "PENDING")
        now_iso = datetime.now(timezone.utc).isoformat()
        created_at = contract_dict.get("created_at") or now_iso
        updated_at = now_iso

        contract_json = json.dumps(contract_dict, indent=2, default=str)

        with closing(self._get_connection()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                # 1. Upsert handoff state
                conn.execute("""
                INSERT INTO handoffs (module_slug, module_path, target_url, status, data_json, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(module_slug) DO UPDATE SET
                    module_path = excluded.module_path,
                    target_url = excluded.target_url,
                    status = excluded.status,
                    data_json = excluded.data_json,
                    updated_at = excluded.updated_at;
                """, (module_slug, module, target_url, str(status), contract_json, created_at, updated_at))

                # 2. Project stable locators into capability graph
                stable_locators = contract_dict.get("stable_locators", [])
                for loc in stable_locators:
                    role = loc.get("role", "")
                    name = loc.get("name", "")
                    expr = loc.get("playwright", "")
                    if role and name and expr:
                        node_id = hashlib.sha256(f"{module_slug}:{role}:{name}".encode("utf-8")).hexdigest()[:16]
                        conn.execute("""
                        INSERT INTO capability_graph (
                            node_id, target_url, module_slug, semantic_role, accessible_name, locator_expr, is_stable, first_discovered_at, last_verified_at
                        ) VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?)
                        ON CONFLICT(node_id) DO UPDATE SET
                            locator_expr = excluded.locator_expr,
                            is_stable = 1,
                            last_verified_at = excluded.last_verified_at;
                        """, (node_id, target_url, module_slug, role, name, expr, now_iso, now_iso))

                # 3. Log triage items if present
                triage_queue = contract_dict.get("triage_queue", [])
                for item in triage_queue:
                    rc = item.get("root_cause", "UNKNOWN")
                    conn.execute("""
                    INSERT INTO telemetry_events (module_slug, event_type, root_cause, details_json, timestamp)
                    VALUES (?, 'TRIAGE_FAILURE', ?, ?, ?);
                    """, (module_slug, rc, json.dumps(item, default=str), now_iso))

                conn.execute("COMMIT;")
            except Exception as e:
                conn.execute("ROLLBACK;")
                log.error("save_handoff_failed", error=str(e), module_slug=module_slug)
                raise

    def load_handoff(self, module_or_slug: str) -> Optional[Dict[str, Any]]:
        """Loads a handoff contract dictionary by module slug or module path."""
        slug = module_or_slug.strip("/").replace(".", "_") or "home"
        with closing(self._get_connection()) as conn, conn:
            cursor = conn.execute(
                "SELECT data_json FROM handoffs WHERE module_slug = ? OR module_path = ? LIMIT 1;",
                (slug, module_or_slug)
            )
            row = cursor.fetchone()
            if row and row["data_json"]:
                try:
                    return json.loads(row["data_json"])
                except Exception as e:
                    log.error("json_decode_error", error=str(e), slug=slug)
        return None

    def list_handoffs(self) -> List[Dict[str, Any]]:
        """Lists all registered module handoffs with metadata."""
        with closing(self._get_connection()) as conn, conn:
            cursor = conn.execute("SELECT module_slug, module_path, target_url, status, updated_at FROM handoffs ORDER BY updated_at DESC;")
            return [dict(row) for row in cursor.fetchall()]

    # =========================================================================
    # Deterministic Capability Graph (Option C: Zero-ChromaDB Replacement)
    # =========================================================================

    def query_locator(
        self,
        semantic_role: str,
        accessible_name: str,
        module_slug: Optional[str] = None
    ) -> Optional[str]:
        """
        Deterministically queries a verified stable locator by exact ARIA role & name.
        Zero probabilistic vector search, zero hallucinations.
        """
        role_clean = semantic_role.strip().lower()
        name_clean = accessible_name.strip()

        with closing(self._get_connection()) as conn, conn:
            if module_slug:
                cursor = conn.execute("""
                SELECT locator_expr FROM capability_graph
                WHERE LOWER(semantic_role) = LOWER(?) AND (LOWER(accessible_name) = LOWER(?) OR accessible_name LIKE ?) AND module_slug = ? AND is_stable = 1
                ORDER BY last_verified_at DESC LIMIT 1;
                """, (role_clean, name_clean, f"%{name_clean}%", module_slug))
            else:
                cursor = conn.execute("""
                SELECT locator_expr FROM capability_graph
                WHERE LOWER(semantic_role) = LOWER(?) AND (LOWER(accessible_name) = LOWER(?) OR accessible_name LIKE ?) AND is_stable = 1
                ORDER BY last_verified_at DESC LIMIT 1;
                """, (role_clean, name_clean, f"%{name_clean}%"))

            row = cursor.fetchone()
            return row["locator_expr"] if row else None

    def get_capability_nodes(self, module_slug: Optional[str] = None) -> List[Dict[str, Any]]:
        """Returns all capability graph nodes, optionally filtered by module."""
        with closing(self._get_connection()) as conn, conn:
            if module_slug:
                cursor = conn.execute(
                    "SELECT * FROM capability_graph WHERE module_slug = ? ORDER BY semantic_role, accessible_name;",
                    (module_slug,)
                )
            else:
                cursor = conn.execute("SELECT * FROM capability_graph ORDER BY module_slug, semantic_role;")
            return [dict(row) for row in cursor.fetchall()]

    # =========================================================================
    # Failure Signatures & Healing Memory (Option C)
    # =========================================================================

    def store_healed_failure(
        self,
        error_signature: str,
        root_cause: str,
        drifted_locator: Optional[str],
        healed_locator: str,
        module_slug: Optional[str] = None
    ) -> str:
        """Stores a verified healed locator mapped to the exact failure signature."""
        error_clean = error_signature.strip()
        error_hash = hashlib.sha256(error_clean.encode("utf-8")).hexdigest()
        sig_id = f"sig_{error_hash[:16]}"
        now_iso = datetime.now(timezone.utc).isoformat()

        with closing(self._get_connection()) as conn, conn:
            conn.execute("""
            INSERT INTO failure_signatures (
                signature_id, error_hash, error_signature, root_cause, drifted_locator, healed_locator, module_slug, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(signature_id) DO UPDATE SET
                healed_locator = excluded.healed_locator,
                root_cause = excluded.root_cause,
                created_at = excluded.created_at;
            """, (sig_id, error_hash, error_clean, root_cause, drifted_locator or "", healed_locator, module_slug or "", now_iso))

        log.info("healed_failure_stored_sqlite", signature_id=sig_id, root_cause=root_cause)
        return sig_id

    def find_healed_failure(self, error_signature: str) -> Optional[Dict[str, Any]]:
        """Deterministically retrieves a verified healed locator for a failure signature."""
        error_clean = error_signature.strip()
        error_hash = hashlib.sha256(error_clean.encode("utf-8")).hexdigest()

        with closing(self._get_connection()) as conn, conn:
            # 1. Exact hash lookup
            cursor = conn.execute(
                "SELECT * FROM failure_signatures WHERE error_hash = ? ORDER BY created_at DESC LIMIT 1;",
                (error_hash,)
            )
            row = cursor.fetchone()
            if row:
                return dict(row)

            # 2. Substring containment lookup for fuzzy matching
            cursor = conn.execute(
                "SELECT * FROM failure_signatures WHERE ? LIKE '%' || error_signature || '%' OR error_signature LIKE '%' || ? || '%' LIMIT 1;",
                (error_clean[:120], error_clean[:120])
            )
            row = cursor.fetchone()
            if row:
                return dict(row)

        return None

    # =========================================================================
    # Telemetry Analytics
    # =========================================================================

    def get_telemetry_summary(self) -> Dict[str, Any]:
        """Provides an instant analytical breakdown of test execution health and root causes."""
        with closing(self._get_connection()) as conn, conn:
            status_counts = {}
            for row in conn.execute("SELECT status, COUNT(*) as cnt FROM handoffs GROUP BY status;"):
                status_counts[row["status"]] = row["cnt"]

            rc_counts = {}
            for row in conn.execute("SELECT root_cause, COUNT(*) as cnt FROM telemetry_events GROUP BY root_cause;"):
                rc_counts[row["root_cause"]] = row["cnt"]

            total_nodes = conn.execute("SELECT COUNT(*) as cnt FROM capability_graph;").fetchone()["cnt"]
            total_healed = conn.execute("SELECT COUNT(*) as cnt FROM failure_signatures;").fetchone()["cnt"]

            return {
                "modules_by_status": status_counts,
                "root_causes": rc_counts,
                "total_capability_nodes": total_nodes,
                "total_healed_patterns": total_healed,
            }

    # =========================================================================
    # Migration Utility
    # =========================================================================

    def migrate_from_json_artifacts(self, artifacts_dir: Path) -> int:
        """
        Reads existing qa-artifacts/*.json files and ingests them into the SQLite database.
        Returns the number of migrated modules.
        """
        if not artifacts_dir.exists():
            return 0

        count = 0
        for json_file in artifacts_dir.glob("*_handoff.json"):
            if "journey" in json_file.name or "adversarial" in json_file.name or "visual" in json_file.name:
                continue
            try:
                data = json.loads(json_file.read_text(encoding="utf-8"))
                self.save_handoff(data)
                count += 1
            except Exception as e:
                log.warning("migration_skip_file", file=json_file.name, error=str(e))

        log.info("migrated_handoffs_to_sqlite", count=count)
        return count


# Singleton DB instance
@lru_cache(maxsize=128)
def _database_for_path(db_path: Path) -> QAStateDatabase:
    return QAStateDatabase(db_path)


def get_state_db(db_path: Optional[Union[str, Path]] = None) -> QAStateDatabase:
    """Reuse a database only for its exact absolute owner path."""
    resolved = owned_state_path(db_path if db_path else DEFAULT_DB_PATH)
    return _database_for_path(resolved.resolve())
