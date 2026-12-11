"""
Audit log database module.
Tracks all API failures, agent remediation steps, code diffs, and PR history.
"""
import sqlite3
import json
import os
import sys
from datetime import datetime, timezone

if hasattr(sys.stdout, 'reconfigure'):
    sys.stdout.reconfigure(encoding='utf-8')

DEFAULT_DB_PATH = os.path.join(os.path.dirname(__file__), "aegis_audit.db")

# Columns added to `incidents` after the first release. Existing database
# files are upgraded in place by _migrate() (column name -> SQL type).
INCIDENT_MIGRATION_COLUMNS = {
    "drift_type":   "TEXT",   # 'syntactic' | 'semantic'
    "route":        "TEXT",   # 'auto_merge' | 'confirm'
    "route_reason": "TEXT",   # human-readable reason for the route
    "t_total_s":    "REAL",   # end-to-end remediation time (seconds)
    "t_llm_s":      "REAL",   # time spent inside LLM calls (seconds)
    "llm_is_fallback": "INTEGER",  # 1 if a canned demo patch was used instead of a live model call
    "tenant":       "TEXT",   # which tenant the incident belongs to (NULL on old rows = "default")
}

DEFAULT_TENANT = "default"
_TENANT_SQL = "COALESCE(i.tenant, 'default') = ?"

# Same idea for pr_history: PR number, merge commit and the end of the rollback window.
PR_MIGRATION_COLUMNS = {
    "pr_number":         "INTEGER",
    "merge_sha":         "TEXT",
    "rollback_deadline": "REAL",   # unix time after which rollback is refused
}


def get_db_path() -> str:
    """ Database location. AUTOHEAL_DB_PATH overrides the default (used by tests). """
    return os.environ.get("AUTOHEAL_DB_PATH") or DEFAULT_DB_PATH


def get_connection():
    """ Initialize database connection. """
    conn = sqlite3.connect(get_db_path())
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    _create_tables(conn)
    _migrate(conn)
    return conn


def _create_tables(conn: sqlite3.Connection):
    """ Create necessary tables. """
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS incidents (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            created_at      TEXT    NOT NULL DEFAULT (datetime('now')),
            target_url      TEXT    NOT NULL,
            original_payload TEXT   NOT NULL,
            error_message   TEXT    NOT NULL,
            source_file     TEXT,
            status          TEXT    NOT NULL DEFAULT 'open'
        );

        CREATE TABLE IF NOT EXISTS agent_steps (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            incident_id     INTEGER NOT NULL REFERENCES incidents(id),
            created_at      TEXT    NOT NULL DEFAULT (datetime('now')),
            step_name       TEXT    NOT NULL,
            attempt         INTEGER NOT NULL DEFAULT 1,
            reasoning       TEXT,
            old_schema      TEXT,
            new_schema      TEXT,
            old_code        TEXT,
            new_code        TEXT,
            healed_payload  TEXT,
            verification    TEXT,
            error_detail    TEXT
        );

        CREATE TABLE IF NOT EXISTS pr_history (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            incident_id     INTEGER NOT NULL REFERENCES incidents(id),
            created_at      TEXT    NOT NULL DEFAULT (datetime('now')),
            branch_name     TEXT,
            target_file     TEXT,
            pr_url          TEXT,
            status          TEXT    NOT NULL DEFAULT 'pending'
        );

        CREATE TABLE IF NOT EXISTS policy_log (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            created_at      TEXT    NOT NULL DEFAULT (datetime('now')),
            incident_id     INTEGER REFERENCES incidents(id),
            policy          TEXT    NOT NULL
        );
    """)
    conn.commit()


def _migrate(conn: sqlite3.Connection):
    """ Add any missing columns to a database created by an older version. """
    for table, columns in (("incidents", INCIDENT_MIGRATION_COLUMNS), ("pr_history", PR_MIGRATION_COLUMNS)):
        existing = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}
        for column, sql_type in columns.items():
            if column not in existing:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {sql_type}")
    conn.commit()


def create_incident(
    target_url: str,
    original_payload: dict,
    error_message: str,
    source_file: str = None,
    drift_type: str = "syntactic",
    tenant: str = DEFAULT_TENANT,
) -> int:
    """ Create a new incident. """
    conn = get_connection()
    cur = conn.execute(
        "INSERT INTO incidents (target_url, original_payload, error_message, source_file, drift_type, tenant) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (target_url, json.dumps(original_payload), error_message, source_file, drift_type, tenant)
    )
    conn.commit()
    incident_id = cur.lastrowid
    conn.close()
    print(f"[AegisDB] Incident #{incident_id} created.")
    return incident_id


def update_incident_status(incident_id: int, status: str):
    """ Update incident status. """
    conn = get_connection()
    conn.execute("UPDATE incidents SET status = ? WHERE id = ?", (status, incident_id))
    conn.commit()
    conn.close()


def log_route(incident_id: int, route: str, route_reason: str, drift_type: str = None):
    """ Record the risk-gate decision for an incident (auto_merge or confirm) and why. """
    conn = get_connection()
    if drift_type is None:
        conn.execute(
            "UPDATE incidents SET route = ?, route_reason = ? WHERE id = ?",
            (route, route_reason, incident_id)
        )
    else:
        conn.execute(
            "UPDATE incidents SET route = ?, route_reason = ?, drift_type = ? WHERE id = ?",
            (route, route_reason, drift_type, incident_id)
        )
    conn.commit()
    conn.close()


def flag_fallback(incident_id: int):
    """ Mark an incident as having used the demo fallback patch (never auto-merged). """
    conn = get_connection()
    conn.execute("UPDATE incidents SET llm_is_fallback = 1 WHERE id = ?", (incident_id,))
    conn.commit()
    conn.close()


def log_latency(incident_id: int, t_total_s: float, t_llm_s: float):
    """ Record end-to-end and LLM-only time for an incident (middleware time = total - llm). """
    conn = get_connection()
    conn.execute(
        "UPDATE incidents SET t_total_s = ?, t_llm_s = ? WHERE id = ?",
        (t_total_s, t_llm_s, incident_id)
    )
    conn.commit()
    conn.close()


def log_policy(policy: dict, incident_id: int = None):
    """ Store a snapshot of the active policy so a routing decision can be audited later. """
    conn = get_connection()
    conn.execute(
        "INSERT INTO policy_log (incident_id, policy) VALUES (?, ?)",
        (incident_id, json.dumps(policy, sort_keys=True))
    )
    conn.commit()
    conn.close()


def log_agent_step(
    incident_id: int,
    step_name: str,
    attempt: int = 1,
    reasoning: str = None,
    old_schema: dict = None,
    new_schema: dict = None,
    old_code: str = None,
    new_code: str = None,
    healed_payload: dict = None,
    verification: str = None,
    error_detail: str = None
):
    """ Log agent action steps. """
    conn = get_connection()
    conn.execute(
        """INSERT INTO agent_steps
           (incident_id, step_name, attempt, reasoning, old_schema, new_schema,
            old_code, new_code, healed_payload, verification, error_detail)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            incident_id, step_name, attempt, reasoning,
            json.dumps(old_schema) if old_schema else None,
            json.dumps(new_schema) if new_schema else None,
            old_code, new_code,
            json.dumps(healed_payload) if healed_payload else None,
            verification, error_detail
        )
    )
    conn.commit()
    conn.close()


def log_pr(
    incident_id: int,
    branch_name: str,
    target_file: str,
    pr_url: str = None,
    status: str = "pending",
    pr_number: int = None,
    merge_sha: str = None,
    rollback_deadline: float = None,
):
    """ Log PR creation. """
    conn = get_connection()
    conn.execute(
        "INSERT INTO pr_history (incident_id, branch_name, target_file, pr_url, status, "
        "pr_number, merge_sha, rollback_deadline) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (incident_id, branch_name, target_file, pr_url, status, pr_number, merge_sha, rollback_deadline)
    )
    conn.commit()
    conn.close()


def get_pr_by_number(pr_number: int, tenant: str = None) -> dict:
    """ Latest pr_history row for a GitHub PR number, or None. With a tenant, only that tenant's PRs. """
    conn = get_connection()
    if tenant is None:
        row = conn.execute(
            "SELECT * FROM pr_history WHERE pr_number = ? ORDER BY id DESC LIMIT 1", (pr_number,)
        ).fetchone()
    else:
        row = conn.execute(
            "SELECT p.* FROM pr_history p JOIN incidents i ON i.id = p.incident_id "
            f"WHERE p.pr_number = ? AND {_TENANT_SQL} ORDER BY p.id DESC LIMIT 1", (pr_number, tenant)
        ).fetchone()
    conn.close()
    return dict(row) if row else None


def update_pr_status(pr_number: int, status: str):
    """ Set the status of every pr_history row for a GitHub PR number. """
    conn = get_connection()
    conn.execute("UPDATE pr_history SET status = ? WHERE pr_number = ?", (status, pr_number))
    conn.commit()
    conn.close()


def get_all_incidents(limit: int = 50, tenant: str = None) -> list[dict]:
    """ Fetch recent incidents. With a tenant, only that tenant's incidents. """
    conn = get_connection()
    if tenant is None:
        rows = conn.execute("SELECT * FROM incidents ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    else:
        rows = conn.execute(
            f"SELECT i.* FROM incidents i WHERE {_TENANT_SQL} ORDER BY i.id DESC LIMIT ?", (tenant, limit)
        ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def get_pending_approvals(limit: int = 20, tenant: str = None) -> list[dict]:
    """ Healed incidents routed to confirm that no human has approved yet (no opened / auto-merged PR). """
    conn = get_connection()
    where, args = ("", [])
    if tenant is not None:
        where, args = (f"AND {_TENANT_SQL}", [tenant])
    rows = conn.execute(
        f"""SELECT i.* FROM incidents i
           WHERE i.route = 'confirm' AND i.status = 'healed'
             AND NOT EXISTS (SELECT 1 FROM pr_history p
                             WHERE p.incident_id = i.id AND p.status IN ('opened', 'auto_merged'))
             {where}
           ORDER BY i.id DESC LIMIT ?""", (*args, limit)
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def get_rollback_candidates(limit: int = 10, tenant: str = None) -> list[dict]:
    """ Auto-merged PRs (newest first) with their rollback deadline; the caller decides if it has passed. """
    conn = get_connection()
    if tenant is None:
        rows = conn.execute(
            "SELECT * FROM pr_history WHERE status = 'auto_merged' AND pr_number IS NOT NULL "
            "ORDER BY id DESC LIMIT ?", (limit,)
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT p.* FROM pr_history p JOIN incidents i ON i.id = p.incident_id "
            f"WHERE p.status = 'auto_merged' AND p.pr_number IS NOT NULL AND {_TENANT_SQL} "
            "ORDER BY p.id DESC LIMIT ?", (tenant, limit)
        ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def get_incident_detail(incident_id: int, tenant: str = None) -> dict:
    """ Fetch detailed incident history. With a tenant, None unless the incident belongs to it. """
    conn = get_connection()
    incident = conn.execute("SELECT * FROM incidents WHERE id = ?", (incident_id,)).fetchone()
    if incident and tenant is not None and (incident["tenant"] or DEFAULT_TENANT) != tenant:
        incident = None
    if not incident:
        conn.close()
        return None

    steps = conn.execute(
        "SELECT * FROM agent_steps WHERE incident_id = ? ORDER BY id ASC", (incident_id,)
    ).fetchall()

    prs = conn.execute(
        "SELECT * FROM pr_history WHERE incident_id = ? ORDER BY id ASC", (incident_id,)
    ).fetchall()

    conn.close()
    return {
        "incident": dict(incident),
        "steps": [dict(s) for s in steps],
        "prs": [dict(p) for p in prs],
    }

