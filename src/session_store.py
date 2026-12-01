"""session_store.py -- Pure SQLite storage for pipeline sessions.
Owns all SQL, transaction boundaries, lead reconstruction, and session-file lifecycle.
Knows NO actor semantics; contains NO stage-key literals.
"""
from __future__ import annotations

import json
import logging
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Optional, Sequence, Union

from contracts import Call, Lead, Outcome
from session_schema import SCHEMA_VERSION, init_connection

logger = logging.getLogger(__name__)


def _utc_now_str() -> str:
    return datetime.now(timezone.utc).isoformat()


class SessionStore:
    """SQLite-backed store implementing the Session Protocol required by Runner."""

    def __init__(self, db_path: Union[str, Path]):
        self.db_path = Path(db_path)
        self.conn = init_connection(self.db_path)

    @classmethod
    def create(
        cls,
        db_path: Union[str, Path],
        session_id: str,
        config_snapshot: Mapping[str, Any],
        fingerprints: Optional[Mapping[str, str]] = None,
    ) -> SessionStore:
        """Create a fresh session database and initialize meta."""
        store = cls(db_path)
        with store.conn:
            store.conn.execute(
                """
                INSERT OR REPLACE INTO meta (
                    session_id, created_at, status, config_snapshot_json, fingerprints_json
                ) VALUES (?, ?, 'in_progress', ?, ?)
                """,
                (
                    session_id,
                    _utc_now_str(),
                    json.dumps(config_snapshot, sort_keys=True, default=str) if config_snapshot is not None else None,
                    json.dumps(fingerprints, sort_keys=True, default=str) if fingerprints else None,
                ),
            )
        return store

    # -------------------------------------------------------------------------
    # Metadata & Session Lifecycle
    # -------------------------------------------------------------------------
    def get_meta(self, key: str) -> Any:
        cur = self.conn.cursor()
        if key == "snapshot":
            cur.execute("SELECT config_snapshot_json FROM meta LIMIT 1")
            row = cur.fetchone()
            return json.loads(row[0]) if row and row[0] else None
        elif key == "fingerprints":
            cur.execute("SELECT fingerprints_json FROM meta LIMIT 1")
            row = cur.fetchone()
            if row and row[0]:
                data = json.loads(row[0])
                return data if data else None
            return None
        elif key in ("session_id", "status", "output_csv_filename", "completed_at", "created_at"):
            cur.execute(f"SELECT {key} FROM meta LIMIT 1")
            row = cur.fetchone()
            return row[0] if row else None
        return None

    def set_meta(self, key: str, value: Any) -> None:
        with self.conn:
            if key == "snapshot":
                self.conn.execute(
                    "UPDATE meta SET config_snapshot_json = ?",
                    (json.dumps(value, sort_keys=True, default=str),),
                )
            elif key == "fingerprints":
                self.conn.execute(
                    "UPDATE meta SET fingerprints_json = ?",
                    (json.dumps(value, sort_keys=True, default=str),),
                )
            elif key in ("status", "output_csv_filename", "completed_at"):
                self.conn.execute(f"UPDATE meta SET {key} = ?", (value,))

    def has_progress(self, stage_key: str) -> bool:
        """True if the stage has any completed/started call or settled lead."""
        cur = self.conn.cursor()
        cur.execute("SELECT 1 FROM calls WHERE stage_key = ? LIMIT 1", (stage_key,))
        if cur.fetchone():
            return True
        cur.execute("SELECT 1 FROM lead_stage WHERE stage_key = ? LIMIT 1", (stage_key,))
        return cur.fetchone() is not None

    def log_execution(self, started_at: str, log_filename: str, mode: str) -> int:
        with self.conn:
            cur = self.conn.cursor()
            cur.execute(
                "INSERT INTO execution_log (started_at, log_filename, mode) VALUES (?, ?, ?)",
                (started_at, log_filename, mode),
            )
            if cur.lastrowid is None:
                raise RuntimeError("SQLite did not return an execution-log row id")
            return cur.lastrowid

    def finish_execution(self, log_id: int, ended_at: str, reason: str) -> None:
        with self.conn:
            self.conn.execute(
                "UPDATE execution_log SET ended_at = ?, ended_reason = ? WHERE id = ?",
                (ended_at, reason, log_id),
            )

    # -------------------------------------------------------------------------
    # Leads & Lead Reconstruction
    # -------------------------------------------------------------------------
    def _reconstruct_lead(self, place_id: str, source_dict: dict[str, Any]) -> Lead:
        """Reconstruct unified lead dict by overlaying all settled stage fields."""
        cur = self.conn.cursor()
        cur.execute(
            "SELECT stage_key, fields_json FROM lead_stage WHERE place_id = ? AND status = 'settled'",
            (place_id,),
        )
        lead = dict(source_dict)
        lead["place_id"] = place_id
        for row in cur.fetchall():
            fields = json.loads(row["fields_json"]) if row["fields_json"] else {}
            lead.update(fields)
        return lead

    @property
    def leads(self) -> dict[str, Lead]:
        """Dictionary of all known leads, reconstructed with all settled stage fields."""
        cur = self.conn.cursor()
        cur.execute("SELECT place_id, source_json FROM leads ORDER BY place_id ASC")
        result = {}
        for row in cur.fetchall():
            pid = row["place_id"]
            src = json.loads(row["source_json"]) if row["source_json"] else {}
            result[pid] = self._reconstruct_lead(pid, src)
        return result

    def count_leads(self) -> int:
        cur = self.conn.cursor()
        cur.execute("SELECT COUNT(*) FROM leads")
        row = cur.fetchone()
        return int(row[0]) if row else 0

    def all_leads(self) -> list[Lead]:
        return list(self.leads.values())

    def get_leads(self, place_ids: Sequence[str]) -> list[Lead]:
        """Fetch and reconstruct only the specified leads by place_id (Gap 1)."""
        if not place_ids:
            return []
        placeholders = ",".join("?" for _ in place_ids)
        cur = self.conn.cursor()
        cur.execute(
            f"SELECT place_id, source_json FROM leads WHERE place_id IN ({placeholders})",
            list(place_ids),
        )
        leads = []
        for row in cur.fetchall():
            pid = row["place_id"]
            src = json.loads(row["source_json"]) if row["source_json"] else {}
            leads.append(self._reconstruct_lead(pid, src))
        return leads

    def kinds_by_lead(self) -> dict[str, dict[str, str]]:
        """Return {place_id: {stage_key: outcome_kind}} for all settled stages."""
        cur = self.conn.cursor()
        cur.execute("SELECT place_id, stage_key, outcome_kind FROM lead_stage WHERE status = 'settled'")
        res: dict[str, dict[str, str]] = {}
        for row in cur.fetchall():
            pid, st, kind = row["place_id"], row["stage_key"], row["outcome_kind"]
            if pid not in res:
                res[pid] = {}
            res[pid][st] = kind
        return res

    def pending_for(self, stage_key: str, upstream_keys: list[str]) -> list[Lead]:
        """Return leads eligible for stage_key whose upstream stages are all settled."""
        if not upstream_keys:
            # Source stage spawns leads; pending leads list is empty
            return []

        placeholders = ",".join("?" for _ in upstream_keys)
        upstream_count = len(upstream_keys)
        sql = f"""
            SELECT leads.place_id, leads.source_json
            FROM leads
            WHERE NOT EXISTS (
                SELECT 1 FROM lead_stage ls
                WHERE ls.place_id = leads.place_id AND ls.stage_key = ? AND ls.status = 'settled'
            )
            AND (
                SELECT COUNT(DISTINCT ls.stage_key) FROM lead_stage ls
                WHERE ls.place_id = leads.place_id AND ls.stage_key IN ({placeholders}) AND ls.status = 'settled'
            ) = ?
            ORDER BY leads.place_id ASC
        """
        params = [stage_key, *upstream_keys, upstream_count]
        cur = self.conn.cursor()
        cur.execute(sql, params)
        ready = []
        for row in cur.fetchall():
            pid = row["place_id"]
            src = json.loads(row["source_json"]) if row["source_json"] else {}
            ready.append(self._reconstruct_lead(pid, src))
        return ready

    def pending_anywhere(self, stage_keys: list[str]) -> bool:
        """True if any lead has an unsettled stage among stage_keys."""
        if not stage_keys:
            return False
        placeholders = ",".join("?" for _ in stage_keys)
        cur = self.conn.cursor()
        cur.execute(
            f"""
            SELECT 1 FROM leads
            WHERE (
                SELECT COUNT(DISTINCT ls.stage_key) FROM lead_stage ls
                WHERE ls.place_id = leads.place_id
                  AND ls.stage_key IN ({placeholders})
                  AND ls.status = 'settled'
            ) < ?
            LIMIT 1
            """,
            [*stage_keys, len(stage_keys)],
        )
        return cur.fetchone() is not None

    def settle(
        self,
        stage_key: str,
        fields_list: Sequence[str],
        place_id: str,
        outcome: Outcome,
    ) -> None:
        """Directly settle a lead (e.g. on skip) without an execution call (Invariant 6)."""
        extra = set(outcome.fields.keys()) - set(fields_list)
        if extra:
            raise ValueError(f"Stage {stage_key!r} emitted undeclared fields: {extra}")

        with self.conn:
            self.conn.execute(
                """
                INSERT OR REPLACE INTO lead_stage (
                    place_id, stage_key, status, outcome_kind, fields_json, completed_at
                ) VALUES (?, ?, 'settled', ?, ?, ?)
                """,
                (
                    place_id,
                    stage_key,
                    outcome.kind.value,
                    json.dumps(outcome.fields, sort_keys=True, default=str),
                    _utc_now_str(),
                ),
            )

    # -------------------------------------------------------------------------
    # Calls & Atomic Resolutions
    # -------------------------------------------------------------------------
    def calls_for(self, stage_key: str, statuses: tuple[str, ...]) -> list[dict[str, Any]]:
        placeholders = ",".join("?" for _ in statuses)
        cur = self.conn.cursor()
        cur.execute(
            f"""
            SELECT id, stage_key, scope, covers_json, request_json, run_id, run_status,
                   status, attempt, raw_response_json, error_reason, started_at, completed_at
            FROM calls
            WHERE stage_key = ? AND status IN ({placeholders})
            ORDER BY id ASC
            """,
            [stage_key, *statuses],
        )
        recs = []
        for r in cur.fetchall():
            recs.append(
                {
                    "id": r["id"],
                    "stage_key": r["stage_key"],
                    "scope": r["scope"],
                    "call": Call(
                        scope=r["scope"],
                        request=json.loads(r["request_json"]) if r["request_json"] else {},
                        covers=tuple(json.loads(r["covers_json"])),
                    ),
                    "run_id": r["run_id"],
                    "run_status": r["run_status"],
                    "status": r["status"],
                    "attempt": r["attempt"],
                    "raw": json.loads(r["raw_response_json"]) if r["raw_response_json"] is not None else None,
                    "error_reason": r["error_reason"],
                }
            )
        return recs

    def new_call(self, stage_key: str, call: Call, attempt: int) -> dict[str, Any]:
        """Record planned call in SQLite."""
        with self.conn:
            cur = self.conn.cursor()
            cur.execute(
                """
                INSERT INTO calls (
                    stage_key, scope, covers_json, request_json, status, attempt, started_at
                ) VALUES (?, ?, ?, ?, 'planned', ?, ?)
                """,
                (
                    stage_key,
                    call.scope,
                    json.dumps(list(call.covers)),
                    json.dumps(dict(call.request), sort_keys=True, default=str),
                    attempt,
                    _utc_now_str(),
                ),
            )
            call_id = cur.lastrowid
        return {
            "id": call_id,
            "stage_key": stage_key,
            "scope": call.scope,
            "call": call,
            "run_id": None,
            "run_status": None,
            "status": "planned",
            "attempt": attempt,
            "raw": None,
        }

    def set_run_id(self, call_rec: dict[str, Any], run_id: str) -> None:
        """Persist external run ID before waiting (Invariant 1)."""
        with self.conn:
            self.conn.execute(
                "UPDATE calls SET run_id = ?, status = 'started' WHERE id = ?",
                (run_id, call_rec["id"]),
            )
        call_rec["run_id"] = run_id
        call_rec["status"] = "started"

    def save_raw(self, call_rec: dict[str, Any], run_status: str, items: Any) -> None:
        """Commit raw actor response before resolve runs (Invariant 2)."""
        raw_json = json.dumps(items, sort_keys=True, default=str)
        with self.conn:
            self.conn.execute(
                "UPDATE calls SET raw_response_json = ?, run_status = ?, status = 'data_received' WHERE id = ?",
                (raw_json, run_status, call_rec["id"]),
            )
        call_rec["raw"] = items
        call_rec["run_status"] = run_status
        call_rec["status"] = "data_received"

    def apply_call(
        self,
        call_rec: dict[str, Any],
        stage_key: str,
        fields_list: Sequence[str],
        outcomes: Mapping[str, Outcome],
        spawn: tuple[Lead, ...],
    ) -> None:
        """One atomic transaction applying spawned leads, settled outcomes, and call completion."""
        # 1. Declared fields guard
        for pid, outcome in outcomes.items():
            extra = set(outcome.fields.keys()) - set(fields_list)
            if extra:
                raise ValueError(f"Stage {stage_key!r} emitted undeclared fields: {extra}")

        now_str = _utc_now_str()
        with self.conn:
            # 2. Append newly spawned leads (union-only: IGNORE duplicates)
            for lead in spawn:
                pid = lead["place_id"]
                src_json = json.dumps(lead, sort_keys=True, default=str)
                self.conn.execute(
                    "INSERT OR IGNORE INTO leads (place_id, source_json, created_at) VALUES (?, ?, ?)",
                    (pid, src_json, now_str),
                )

            # 3. Apply resolved outcomes
            for pid, outcome in outcomes.items():
                fields_json = json.dumps(outcome.fields, sort_keys=True, default=str)
                self.conn.execute(
                    """
                    INSERT OR REPLACE INTO lead_stage (
                        place_id, stage_key, status, outcome_kind, fields_json, completed_at
                    ) VALUES (?, ?, 'settled', ?, ?, ?)
                    """,
                    (pid, stage_key, outcome.kind.value, fields_json, now_str),
                )

            # 4. Mark call completed
            self.conn.execute(
                "UPDATE calls SET status = 'completed', completed_at = ? WHERE id = ?",
                (now_str, call_rec["id"]),
            )
        call_rec["status"] = "completed"

    def mark(self, call_rec: dict[str, Any], status: str, reason: str) -> None:
        """Mark call status (e.g. aborted or abandoned). Raw response kept as evidence."""
        with self.conn:
            self.conn.execute(
                "UPDATE calls SET status = ?, error_reason = ?, completed_at = ? WHERE id = ?",
                (status, reason, _utc_now_str(), call_rec["id"]),
            )
        call_rec["status"] = status
        call_rec["error_reason"] = reason

    def archive(self, archive_dir: Union[str, Path]) -> Path:
        """Checkpoint WAL, close DB connection, and move DB file and sidecars to archive_dir."""
        import shutil

        dest_dir = Path(archive_dir)
        dest_dir.mkdir(parents=True, exist_ok=True)
        try:
            self.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        except Exception as e:
            logger.warning(f"[SESSION] WAL checkpoint before archiving failed ({e}) -- continuing anyway.")
        self.conn.close()

        archive_path = dest_dir / self.db_path.name
        shutil.move(str(self.db_path), str(archive_path))
        for suffix in ("-wal", "-shm"):
            sidecar = Path(str(self.db_path) + suffix)
            if sidecar.exists():
                sidecar_archive_path = Path(str(archive_path) + suffix)
                try:
                    shutil.move(str(sidecar), str(sidecar_archive_path))
                except Exception as e:
                    logger.warning(f"[SESSION] Could not relocate sidecar {sidecar}: {e}")
        logger.info(f"[SESSION] Run complete -- archived {self.db_path} -> {archive_path}")
        self.db_path = archive_path
        return archive_path

    def close(self) -> None:
        self.conn.close()
