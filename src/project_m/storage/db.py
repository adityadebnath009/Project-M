import re
import sqlite3
import time
from pathlib import Path
from typing import Any

_INITIALIZED_DBS: dict[Path, int] = {}

SCHEMA_PATH = Path(__file__).resolve().parent / "schema.sql"


def resolve_db_path(custom_path: str | None = None) -> Path:
    """
    Resolves the SQLite database path with project-first priority.
    
    1. If custom_path is provided, use it directly.
    2. If in a project folder, use <current_dir>/.project-m/state.db.
    3. Fallback to ~/.project-m/global.db.
    """
    if custom_path:
        p = Path(custom_path).expanduser().resolve()
        p.parent.mkdir(parents=True, exist_ok=True)
        return p

    cwd = Path.cwd().resolve()
    target_dir = cwd / ".project-m"
    try:
        target_dir.mkdir(parents=True, exist_ok=True)
        return target_dir / "state.db"
    except OSError:
        home_target = Path.home() / ".project-m"
        home_target.mkdir(parents=True, exist_ok=True)
        return home_target / "global.db"


def get_connection(db_path: Path | None = None) -> sqlite3.Connection:
    """Creates an SQLite connection with WAL mode and row factory enabled."""
    target = db_path or resolve_db_path()
    conn = sqlite3.connect(str(target), timeout=10.0)
    conn.row_factory = sqlite3.Row

    with conn:
        conn.execute("PRAGMA busy_timeout = 10000;")
        conn.execute("PRAGMA synchronous = NORMAL;")

    return conn


def init_db(db_path: Path | None = None) -> None:
    """Idempotently initializes database tables from schema.sql."""
    target = (db_path or resolve_db_path()).resolve()
    if target.exists() and _INITIALIZED_DBS.get(target) == target.stat().st_ino:
        return
    
    conn = get_connection(target)
    try:
        with conn:
            conn.execute("PRAGMA journal_mode = WAL;")
        
        with open(SCHEMA_PATH, "r", encoding="utf-8") as f:
            conn.executescript(f.read())

        # Migrate legacy databases that lack versioning/provenance columns on tasks
        with conn:
            cols = {
                row["name"]
                for row in conn.execute("PRAGMA table_info(tasks);").fetchall()
            }
            decision_cols = {
                row["name"]
                for row in conn.execute("PRAGMA table_info(decisions);").fetchall()
            }
            if "pinned" not in decision_cols:
                conn.execute(
                    "ALTER TABLE decisions ADD COLUMN pinned INTEGER NOT NULL DEFAULT 0;"
                )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_decisions_status_pinned ON decisions(status, pinned DESC, created_at DESC);"
            )
            if "version" not in cols:
                conn.execute(
                    "ALTER TABLE tasks ADD COLUMN version INTEGER NOT NULL DEFAULT 1;"
                )
            if "updated_by" not in cols:
                conn.execute(
                    "ALTER TABLE tasks ADD COLUMN updated_by TEXT DEFAULT NULL;"
                )
        if target.exists():
            _INITIALIZED_DBS[target] = target.stat().st_ino
    finally:
        conn.close()


# --- Project Board Operations ---

def set_board_value(key: str, value: str, db_path: Path | None = None) -> None:
    """Sets or updates a key-value pair on the living project board."""
    init_db(db_path)
    conn = get_connection(db_path)
    query = """
    INSERT INTO project_board (key, value, updated_at)
    VALUES (?, ?, CURRENT_TIMESTAMP)
    ON CONFLICT(key) DO UPDATE SET
        value = excluded.value,
        updated_at = CURRENT_TIMESTAMP;
    """
    with conn:
        conn.execute(query, (key, value))
    conn.close()


def get_board(db_path: Path | None = None) -> dict[str, str]:
    """Retrieves all key-value pairs from the project board."""
    init_db(db_path)
    conn = get_connection(db_path)
    rows = conn.execute("SELECT key, value FROM project_board;").fetchall()
    conn.close()
    return {row["key"]: row["value"] for row in rows}


# --- Architectural Decisions Operations ---

def add_decision(
    decision_id: str,
    title: str,
    rationale: str,
    decided_by: str,
  
    status: str = "accepted",
    pinned: bool | None = None,
    db_path: Path | None = None,
) -> None:
    """Records an architectural decision using an atomic upsert."""
    init_db(db_path)
    conn = get_connection(db_path)
    pin_Val = 1 if pinned else 0
    pin_update = "pinned = excluded.pinned," if pinned is not None else ""
    query = f"""
    INSERT INTO decisions (id, title, rationale, status, decided_by, pinned, created_at)
    VALUES (?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
    ON CONFLICT(id) DO UPDATE SET
        title = excluded.title,
        rationale = excluded.rationale,
        decided_by = excluded.decided_by,
        {pin_update}
        status = excluded.status;
    """
    with conn:
        conn.execute(query, (decision_id, title, rationale, status, decided_by, pin_Val))
    conn.close()

def pin_decision(
        decision_id: str,
        pinned: bool = True,
        db_path: Path | None = None,
) -> bool:

    """Pins or unpins an existing ADR. Returns True if found and updated."""
    init_db(db_path)
    conn = get_connection(db_path)

    try:
        with conn:
            cur = conn.execute(
                "UPDATE decisions SET pinned = ? WHERE id=?;",
                (1 if pinned else 0, decision_id),
            )

            return cur.rowcount > 0

    finally:
        conn.close()


def count_decisions(
        status: str | None = None,
        db_path: Path | None = None
) -> int:
    """Counts decisions, optionally filtered by status"""
    init_db(db_path)
    conn = get_connection(db_path)

    try:
       
            if status:

                row = conn.execute(
                    "SELECT COUNT(*) FROM decisions WHERE status=?;", (status,)
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT COUNT(*) FROM decisions"
                ).fetchone()
            return int(row[0]) if row else 0


    
    finally:
        conn.close()


def get_decisions(
    limit: int = 10, 
    status:str | None = None,
    newest_first: bool = False,
    pinned_first: bool = False,
    db_path: Path | None = None
) -> list[dict[str, Any]]:

    """
    Retrieves decisions from the ADR ledger.
    
    - If status is provided, filters by that status (e.g. 'accepted').
    - If newest_first is True, orders by created_at DESC (latest first).
    - If newest_first is False (default), orders chronologically (oldest first).
    """
    init_db(db_path)
    conn = get_connection(db_path)

    order = "DESC" if newest_first else "ASC"

    order_by = (
        f"pinned DESC, created_at {order}, id {order}"
        if pinned_first
        else f"created_at {order}, id {order}"
    )

    if status:
        query = f" SELECT * FROM decisions WHERE status = ? ORDER BY {order_by} LIMIT ?;"
        rows = conn.execute(query, (status, limit)).fetchall()
    else:
        query = f"SELECT * FROM decisions ORDER BY {order_by} LIMIT ?;"
        rows = conn.execute(query, (limit,)).fetchall()

    conn.close()
    return [dict(r) for r in rows]


def get_staleness_metrics(db_path: Path | None = None) -> int:
    """Counts conversation turns ingested after the latest board, decision, or task update."""
    init_db(db_path)
    conn = get_connection(db_path)
    try:
        row = conn.execute(
            """
            SELECT MAX(ts) AS last_ts FROM (
                SELECT MAX(updated_at) AS ts FROM project_board
                UNION ALL
                SELECT MAX(created_at) AS ts FROM decisions
                UNION ALL
                SELECT MAX(updated_at) AS ts FROM tasks
            );
            """
        ).fetchone()
        last_ts = row["last_ts"] if row else None
        if not last_ts:
            cnt = conn.execute("SELECT COUNT(*) FROM conversation_turns;").fetchone()
        else:
            cnt = conn.execute(
                "SELECT COUNT(*) FROM conversation_turns WHERE created_at > ?;",
                (last_ts,),
            ).fetchone()
        return int(cnt[0]) if cnt else 0
    finally:
        conn.close()

# --- Tasks Operations ---

def add_task(
    task_id: str,
    title: str,
    status: str = "pending",
    assigned_to: str | None = None,
    notes: str = "",
    db_path: Path | None = None,
) -> None:
    """Adds or updates a task on the living project board."""
    init_db(db_path)
    conn = get_connection(db_path)

    try: 
        conn.execute("BEGIN IMMEDIATE;")
        existing = conn.execute(
            "SELECT version, assigned_to FROM tasks WHERE id = ?;", (task_id,)
        ).fetchone()



        query = """
        INSERT INTO tasks (id, title, status, assigned_to, notes, version, updated_by, updated_at)
        VALUES (?, ?, ?, ?, ?, 1, ?, CURRENT_TIMESTAMP)
        ON CONFLICT(id) DO UPDATE SET
            title = excluded.title,
            status = excluded.status,
            assigned_to = excluded.assigned_to,
            notes = excluded.notes,
            updated_by = excluded.updated_by,
            version = tasks.version + 1,
            updated_at = CURRENT_TIMESTAMP;
        """

        conn.execute(query, (task_id, title, status, assigned_to, notes, assigned_to))
        row = conn.execute(
            "SELECT version FROM tasks WHERE id=?;", (task_id,)
        ).fetchone()

        new_ver = row["version"] if row else 1

        if existing is None:
            event_type = "claimed" if status == "in_progress" and assigned_to else "created"
        elif status == "completed":
            event_type = "completed"
        elif existing["assigned_to"] and assigned_to and assigned_to != existing["assigned_to"]:
            event_type = "handed_off"
        else:
            event_type = "updated"

        _record_task_event(
            conn, task_id, new_ver, event_type, status, assigned_to, assigned_to, notes
        )
        conn.commit()

    except Exception:
        if conn.in_transaction:
            conn.rollback()
        raise
    finally:
        conn.close()


def update_task_status(
    task_id: str,
    status: str,
    notes: str | None = None,
    db_path: Path | None = None,
) -> bool:
    """
    Updates the status and optional notes of an existing task.
    Returns True if the task was found and updated, False otherwise.
    """
    init_db(db_path)
    conn = get_connection(db_path)
    try:
        conn.execute("BEGIN IMMEDIATE;")
        if notes is not None:
            query = """
            UPDATE tasks
            SET status = ?, notes = ?, version = version + 1, updated_at = CURRENT_TIMESTAMP
            WHERE id = ?;
            """
            params = (status, notes, task_id)
        else:
            query = """
            UPDATE tasks
            SET status = ?, version = version + 1, updated_at = CURRENT_TIMESTAMP
            WHERE id = ?;
            """
            params = (status, task_id)

        cursor = conn.execute(query, params)
        updated = cursor.rowcount > 0
        if updated:
            row = conn.execute(
                "SELECT version, assigned_to, notes FROM tasks WHERE id = ?;",
                (task_id,),
            ).fetchone()
            event_type = "completed" if status == "completed" else "updated"
            _record_task_event(
                conn,
                task_id,
                row["version"],
                event_type,
                status,
                row["assigned_to"],
                row["assigned_to"],
                row["notes"] or "",
            )
        conn.commit()
        return updated
    except Exception:
        if conn.in_transaction:
            conn.rollback()
        raise
    finally:
        conn.close()


def get_tasks(
    status: str | None = None, db_path: Path | None = None
) -> list[dict[str, Any]]:
    """Retrieves tasks, optionally filtered by status ('pending', 'in_progress', 'completed')."""
    init_db(db_path)
    conn = get_connection(db_path)
    if status:
        query = "SELECT * FROM tasks WHERE status = ? ORDER BY updated_at DESC;"
        rows = conn.execute(query, (status,)).fetchall()
    else:
        query = "SELECT * FROM tasks ORDER BY updated_at DESC;"
        rows = conn.execute(query).fetchall()
    conn.close()
    return [dict(r) for r in rows]

def _record_task_event(
        conn: sqlite3.Connection,
        task_id:str,
        version:int,
        event_type:str,
        status:str,
        assigned_to:str | None,
        actor: str | None,
        notes: str,
) -> None:
    """Appends an immutable task lifecycle event inside an active transaction."""

    conn.execute(
        """
    INSERT INTO task_events(task_id, version, event_type, status, assigned_to, actor, notes)
    values (?,?,?,?,?,?,?);

     """,
    (task_id, version, event_type, status, assigned_to, actor, notes),
    )

def mutate_task_cas(
    task_id: str,
    status: str,
    title: str | None = None,
    assigned_to: str | None = None,
    notes: str | None = None,
    expected_version: int | None = None,
    updated_by: str | None = None,
    db_path: Path | None = None,
) -> dict[str, Any]:
    """
    Atomically creates or updates a task using BEGIN IMMEDIATE and optimistic CAS.
    Returns {"ok": bool, "conflict": bool, "event_type": str | None, "reason": str, "task": dict | None}.
    """
    init_db(db_path)

    for attempt in range(3):
        conn = get_connection(db_path)
        try:
            conn.execute("BEGIN IMMEDIATE;")
            current = conn.execute(
                "SELECT * FROM tasks WHERE id = ?;", (task_id,)
            ).fetchone()

            # Case 1: New task
            if current is None:
                if expected_version is not None and expected_version != 0:
                    conn.rollback()
                    return {
                        "ok": False,
                        "conflict": True,
                        "event_type": None,
                        "reason": f"Task '{task_id}' does not exist (expected v{expected_version}).",
                        "task": None,
                    }

                new_title = title or task_id
                new_notes = notes or ""
                actor = updated_by or assigned_to
                event_type = "claimed" if status == "in_progress" and assigned_to else "created"

                conn.execute(
                    """
                    INSERT INTO tasks (id, title, status, assigned_to, notes, version, updated_by, updated_at)
                    VALUES (?, ?, ?, ?, ?, 1, ?, CURRENT_TIMESTAMP);
                    """,
                    (task_id, new_title, status, assigned_to, new_notes, actor),
                )
                _record_task_event(
                    conn, task_id, 1, event_type, status, assigned_to, actor, new_notes
                )
                created = conn.execute(
                    "SELECT * FROM tasks WHERE id = ?;", (task_id,)
                ).fetchone()
                conn.commit()
                return {
                    "ok": True,
                    "conflict": False,
                    "event_type": event_type,
                    "reason": "",
                    "task": dict(created),
                }

            # Case 2: Existing task — check conflicts
            current_dict = dict(current)
            curr_ver = current_dict["version"]
            curr_owner = current_dict.get("assigned_to")

            if expected_version is not None and curr_ver != expected_version:
                conn.rollback()
                return {
                    "ok": False,
                    "conflict": True,
                    "event_type": None,
                    "reason": f"Version mismatch: expected v{expected_version}, current is v{curr_ver}.",
                    "task": current_dict,
                }

            if (
                expected_version is None
                and current_dict["status"] == "in_progress"
                and curr_owner
                and assigned_to is not None
                and assigned_to != curr_owner
            ):
                conn.rollback()
                return {
                    "ok": False,
                    "conflict": True,
                    "event_type": None,
                    "reason": (
                        f"Task is already in_progress by @{curr_owner} (v{curr_ver}). "
                        f"Pass expected_version={curr_ver} for an intentional handoff."
                    ),
                    "task": current_dict,
                }

            # Merge only supplied fields inside the lock
            new_title = title if title is not None else current_dict["title"]
            new_owner = assigned_to if assigned_to is not None else curr_owner
            new_notes = notes if notes is not None else current_dict.get("notes", "")
            actor = updated_by if updated_by is not None else new_owner
            new_ver = curr_ver + 1

            cursor = conn.execute(
                """
                UPDATE tasks
                SET title = ?, status = ?, assigned_to = ?, notes = ?, updated_by = ?,
                    version = version + 1, updated_at = CURRENT_TIMESTAMP
                WHERE id = ? AND version = ?;
                """,
                (new_title, status, new_owner, new_notes, actor, task_id, curr_ver),
            )
            if cursor.rowcount == 0:
                conn.rollback()
                latest = conn.execute(
                    "SELECT * FROM tasks WHERE id = ?;", (task_id,)
                ).fetchone()
                return {
                    "ok": False,
                    "conflict": True,
                    "event_type": None,
                    "reason": "Concurrent modification detected.",
                    "task": dict(latest) if latest else None,
                }

            if status == "completed":
                event_type = "completed"
            elif curr_owner and new_owner and new_owner != curr_owner:
                event_type = "handed_off"
            elif status == "in_progress" and not curr_owner and new_owner:
                event_type = "claimed"
            else:
                event_type = "updated"

            _record_task_event(
                conn, task_id, new_ver, event_type, status, new_owner, actor, new_notes
            )
            updated = conn.execute(
                "SELECT * FROM tasks WHERE id = ?;", (task_id,)
            ).fetchone()
            conn.commit()
            return {
                "ok": True,
                "conflict": False,
                "event_type": event_type,
                "reason": "",
                "task": dict(updated),
            }

        except sqlite3.OperationalError as e:
            if conn.in_transaction:
                conn.rollback()
            if ("locked" in str(e).lower() or "busy" in str(e).lower()) and attempt < 2:
                time.sleep(0.02 * (attempt + 1))
                continue
            if "locked" in str(e).lower() or "busy" in str(e).lower():
                return {
                    "ok": False,
                    "conflict": True,
                    "event_type": None,
                    "reason": "Database busy; please retry.",
                    "task": None,
                }
            raise
        except Exception:
            if conn.in_transaction:
                conn.rollback()
            raise
        finally:
            conn.close()

    return {
        "ok": False,
        "conflict": True,
        "event_type": None,
        "reason": "Database busy; please retry.",
        "task": None,
    }
def get_task_history(
    task_id: str,
    limit: int = 20,
    db_path: Path | None = None,
) -> list[dict[str, Any]]:
    """Retrieves the chronological event trail for a given task."""
    init_db(db_path)
    conn = get_connection(db_path)
    try:
        rows = conn.execute(
            """
            SELECT id, task_id, version, event_type, status, assigned_to, actor, notes, created_at
            FROM task_events
            WHERE task_id = ?
            ORDER BY version ASC, id ASC
            LIMIT ?;
            """,
            (task_id, limit),
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


    
# --- Conversation Turns Operations ---

def insert_turn(
    turn_id: str,
    source: str,
    session_id: str,
    project_path: str | None = None,
    role: str = "user",
    content: str = "",
    timestamp: str | None = None,
    db_path: Path | None = None,
) -> bool:
    """
    Inserts a raw conversation turn.
    Returns True if inserted, False if it was a duplicate (deduplication).
    """
    init_db(db_path)
    conn = get_connection(db_path)
    query = """
    INSERT OR IGNORE INTO conversation_turns (
        id, source, session_id, project_path, role, content, timestamp
    ) VALUES (?, ?, ?, ?, ?, ?, ?);
    """
    with conn:
        cursor = conn.execute(
            query,
            (turn_id, source, session_id, project_path, role, content, timestamp),
        )
        inserted = cursor.rowcount > 0
    conn.close()
    return inserted


def get_recent_turns(
    source: str | None = None,
    limit: int = 10,
    db_path: Path | None = None,
) -> list[dict[str, Any]]:
    """
    Fetches recent conversation turns across all clients or filtered by source.
    Returns them in chronological order.
    """
    init_db(db_path)
    conn = get_connection(db_path)
    if source and source != "all":
        query = """
        SELECT id, source, session_id, project_path, role, content, timestamp, created_at
        FROM conversation_turns
        WHERE source = ?
        ORDER BY created_at DESC, rowid DESC
        LIMIT ?;
        """
        rows = conn.execute(query, (source, limit)).fetchall()
    else:
        query = """
        SELECT id, source, session_id, project_path, role, content, timestamp, created_at
        FROM conversation_turns
        ORDER BY created_at DESC, rowid DESC
        LIMIT ?;
        """
        rows = conn.execute(query, (limit,)).fetchall()
    conn.close()
    return [dict(r) for r in reversed(rows)]


def get_turn(
    turn_id: str,
    db_path: Path | None = None,
) -> dict[str, Any] | None:
    """
    Retrieves a single uncompressed conversation turn by its deterministic turn_id.
    Guarantees zero loss of detail for Progressive Disclosure (Tier 4).
    """
    init_db(db_path)
    conn = get_connection(db_path)
    query = "SELECT * FROM conversation_turns WHERE id = ?;"
    row = conn.execute(query, (turn_id,)).fetchone()
    conn.close()
    return dict(row) if row else None

def search_transcripts(
    query: str,
    limit: int = 5,
    role: str | None = None,
    source: str | None = None,
    db_path: Path | None = None,
) -> list[dict[str, Any]]:
    """
    Sub-3ms lexical search using SQLite FTS5 with Porter stemming and BM25 ranking.
    Searches across turns from Antigravity, Codex, and Claude Code.
    """
    # Sanitize query: strip punctuation and quote tokens so FTS5 keywords (AND/OR/NOT/NEAR) never cause syntax errors
    tokens = re.sub(r"[^\w\s]", " ", query).split()
    if not tokens:
        return []
    safe_query = " ".join(f'"{tok}"' for tok in tokens)

    init_db(db_path)
    conn = get_connection(db_path)

    conditions = ["conversation_turns_fts MATCH ?"]
    params: list[Any] = [safe_query]

    if role:
        conditions.append("role = ?")
        params.append(role)
    if source:
        conditions.append("source = ?")
        params.append(source)

    params.append(limit)
    where_clause = " AND ".join(conditions)

    sql = f"""
    SELECT id, source, session_id, role, content, timestamp, rank
    FROM conversation_turns_fts
    WHERE {where_clause}
    ORDER BY rank
    LIMIT ?;
    """

    try:
        with conn:
            cursor = conn.execute(sql, tuple(params))
            return [dict(row) for row in cursor.fetchall()]
    finally:
        conn.close()