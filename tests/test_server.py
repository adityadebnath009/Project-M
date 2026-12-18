"""
Unit tests for the Project-M FastMCP Server.
Verifies all 7 MCP tools exposed over the protocol.
"""

from pathlib import Path
import pytest

from project_m.server import create_server
from project_m.storage.db import get_board, get_decisions, get_tasks, insert_turn


@pytest.fixture
def test_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Fixture providing an isolated SQLite database path for the MCP server."""
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    return tmp_path / "test_mcp.db"


@pytest.mark.asyncio
async def test_server_tool_registration(test_db: Path):
    """Verifies that all 7 required MCP tools are registered on the server."""
    server = create_server(db_path=test_db)
    tools = await server.list_tools()
    tool_names = {t.name for t in tools}

    expected_tools = {
        "get_project_board",
        "get_project_summary",
        "record_decision",
        "list_decisions",
        "publish_context",
        "update_task",
        "get_task_history",
        "get_recent_context",
        "get_turn",
        "search_historical_context",
    }
    assert expected_tools.issubset(tool_names)
    assert len(tools) == 10


@pytest.mark.asyncio
async def test_publish_context_tool(test_db: Path):
    """Verifies publishing metadata and constraints to the project board."""
    server = create_server(db_path=test_db)
    result = await server.call_tool("publish_context", {"key": "goal", "value": "Test Project Goal"})
    assert result.is_error is False
    assert "Successfully updated project board key 'goal'" in result.content[0].text

    # Verify state in SQLite
    board = get_board(db_path=test_db)
    assert board["goal"] == "Test Project Goal"


@pytest.mark.asyncio
async def test_record_decision_tool(test_db: Path):
    """Verifies recording an Architectural Decision Record (ADR) into Tier 2."""
    server = create_server(db_path=test_db)
    result = await server.call_tool(
        "record_decision",
        {
            "decision_id": "ADR-001",
            "title": "SQLite WAL Concurrency",
            "rationale": "PRAGMA journal_mode=WAL and busy_timeout=5000",
            "decided_by": "claude",
            "status": "accepted",
        },
    )
    assert result.is_error is False
    assert "[ADR-001]" in result.content[0].text
    assert "accepted" in result.content[0].text

    # Verify in SQLite
    decisions = get_decisions(db_path=test_db)
    assert len(decisions) == 1
    assert decisions[0]["id"] == "ADR-001"
    assert decisions[0]["decided_by"] == "claude"


@pytest.mark.asyncio
async def test_update_task_tool_lifecycle(test_db: Path):
    """Verifies task creation, owner handoff baton, and verified completion."""
    server = create_server(db_path=test_db)

    # 1. Start task with owner baton
    r1 = await server.call_tool(
        "update_task",
        {
            "task_id": "task-01",
            "title": "Implement FastMCP server",
            "status": "in_progress",
            "assigned_to": "codex",
            "notes": "Writing routes",
        },
    )
    assert r1.is_error is False
    assert "in_progress" in r1.content[0].text
    assert "@codex" in r1.content[0].text

    # 2. Hand off task to Antigravity (intentional CAS handoff from v1 -> v2)
    r2 = await server.call_tool(
        "update_task",
        {
            "task_id": "task-01",
            "status": "in_progress",
            "assigned_to": "antigravity",
            "expected_version": 1,
            "notes": "Running unit tests",
        },
    )
    assert r2.is_error is False
    assert "@antigravity" in r2.content[0].text

    # 3. Mark completed with validation notes
    r3 = await server.call_tool(
        "update_task",
        {
            "task_id": "task-01",
            "status": "completed",
            "expected_version": 2,
            "notes": "All tests passed in 0.25s",
        },
    )
    assert r3.is_error is False
    assert "completed" in r3.content[0].text

    tasks = get_tasks(db_path=test_db)
    assert len(tasks) == 1
    assert tasks[0]["status"] == "completed"
    assert tasks[0]["assigned_to"] == "antigravity"
    assert tasks[0]["notes"] == "All tests passed in 0.25s"


@pytest.mark.asyncio
async def test_get_project_board_tool(test_db: Path):
    """Verifies compiling and retrieving the Tier 1 State Card."""
    server = create_server(db_path=test_db)
    await server.call_tool("publish_context", {"key": "goal", "value": "Verify Board Compiler"})
    await server.call_tool(
        "record_decision",
        {
            "decision_id": "ADR-002",
            "title": "Strict Typing",
            "rationale": "Python 3.14 strict types",
            "decided_by": "antigravity",
        },
    )

    result = await server.call_tool("get_project_board", {"target_tokens": 450})
    assert result.is_error is False
    card_text = result.content[0].text
    assert "# Project-M: Living Project Board" in card_text
    assert "Verify Board Compiler" in card_text
    assert "[ADR-002] Strict Typing" in card_text


@pytest.mark.asyncio
async def test_get_project_summary_tool(test_db: Path):
    """Verifies programmatic health diagnostics dictionary."""
    server = create_server(db_path=test_db)
    await server.call_tool("publish_context", {"key": "goal", "value": "Health Check Goal"})
    await server.call_tool("publish_context", {"key": "current_milestone", "value": "Phase 4"})

    result = await server.call_tool("get_project_summary", {})
    assert result.is_error is False
    summary = result.structured_content
    assert summary["goal"] == "Health Check Goal"
    assert summary["current_milestone"] == "Phase 4"
    assert summary["is_healthy"] is True


@pytest.mark.asyncio
async def test_get_recent_context_tool(test_db: Path):
    """Verifies fetching ambient conversation turns across clients."""
    insert_turn("turn-1", "antigravity", "sess-1", None, "user", "Hello server", None, db_path=test_db)
    insert_turn("turn-2", "codex", "sess-2", None, "assistant", "Hi there", None, db_path=test_db)

    server = create_server(db_path=test_db)
    result = await server.call_tool("get_recent_context", {"limit": 5})
    assert result.is_error is False
    turns = result.structured_content["result"]
    assert len(turns) == 2
    assert turns[0]["id"] == "turn-1"
    assert turns[1]["id"] == "turn-2"


@pytest.mark.asyncio
async def test_get_turn_tool_lossless(test_db: Path):
    """Verifies retrieving an exact uncompressed raw turn by its ID."""
    insert_turn(
        "turn-lossless",
        "antigravity",
        "session-xyz",
        "/path/to/repo",
        "user",
        "Exact verbatim content with flags: --verbose --force",
        "2026-11-16T10:00:00",
        db_path=test_db,
    )

    server = create_server(db_path=test_db)

    # 1. Lookup existing turn
    result = await server.call_tool("get_turn", {"turn_id": "turn-lossless"})
    assert result.is_error is False
    turn_data = result.structured_content["result"]
    assert turn_data["id"] == "turn-lossless"
    assert turn_data["content"] == "Exact verbatim content with flags: --verbose --force"
    assert turn_data["source"] == "antigravity"

    # 2. Lookup non-existent turn
    not_found = await server.call_tool("get_turn", {"turn_id": "nonexistent-id"})
    assert not_found.is_error is False
    assert "not found" in not_found.content[0].text


@pytest.mark.asyncio
async def test_search_historical_context_tool(test_db: Path):
    """Verifies lexical FTS5 search tool across historical client turns."""
    insert_turn(
        "turn-fts-1",
        "claude_code",
        "session-101",
        "/path/to/repo",
        "user",
        "Let us use Decimal arithmetic for currency calculations.",
        "2026-11-17T11:00:00",
        db_path=test_db,
    )

    server = create_server(db_path=test_db)

    # 1. Search with matching term (Porter stemming: 'calculate' matches 'calculations')
    result = await server.call_tool("search_historical_context", {"query": "calculate"})
    assert result.is_error is False
    output_text = result.content[0].text
    assert "Found 1 historical turn(s)" in output_text
    assert "[CLAUDE_CODE | USER]" in output_text
    assert "Decimal arithmetic" in output_text
    assert "Turn ID: turn-fts-1" in output_text

    # 2. Search with non-matching term
    no_match = await server.call_tool("search_historical_context", {"query": "nonexistentterm"})
    assert no_match.is_error is False
    assert "No historical turns matched" in no_match.content[0].text


@pytest.mark.asyncio
async def test_update_task_conflict_rejects_silent_steal(test_db: Path):
    """Verifies that another agent cannot silently overwrite an active baton."""
    server = create_server(db_path=test_db)

    await server.call_tool(
        "update_task",
        {
            "task_id": "task-lock",
            "title": "Database Migration",
            "status": "in_progress",
            "assigned_to": "claude",
            "notes": "Writing schema",
        },
    )

    conflict = await server.call_tool(
        "update_task",
        {
            "task_id": "task-lock",
            "status": "in_progress",
            "assigned_to": "codex",
            "notes": "Trying to take over without reading version",
        },
    )
    assert conflict.is_error is False
    text = conflict.content[0].text
    assert text.startswith("CONFLICT:")
    assert "@claude" in text
    assert "v1" in text

    tasks = get_tasks(db_path=test_db)
    assert tasks[0]["assigned_to"] == "claude"
    assert tasks[0]["version"] == 1


@pytest.mark.asyncio
async def test_sequential_handoff_and_task_history_tool(test_db: Path):
    """Verifies sequential multi-agent handoffs preserve every event in task_events."""
    server = create_server(db_path=test_db)

    await server.call_tool(
        "update_task",
        {
            "task_id": "task-seq",
            "title": "Implement Auth",
            "status": "pending",
            "notes": "Backlog ready",
        },
    )
    await server.call_tool(
        "update_task",
        {
            "task_id": "task-seq",
            "status": "in_progress",
            "assigned_to": "claude",
            "expected_version": 1,
            "notes": "Designed token schema",
        },
    )
    await server.call_tool(
        "update_task",
        {
            "task_id": "task-seq",
            "status": "in_progress",
            "assigned_to": "antigravity",
            "expected_version": 2,
            "updated_by": "claude",
            "notes": "Handoff: write pytest suite",
        },
    )
    await server.call_tool(
        "update_task",
        {
            "task_id": "task-seq",
            "status": "completed",
            "assigned_to": "antigravity",
            "expected_version": 3,
            "notes": "12/12 tests passed",
        },
    )

    hist_res = await server.call_tool("get_task_history", {"task_id": "task-seq"})
    assert hist_res.is_error is False
    events = hist_res.structured_content["result"]
    assert len(events) == 4
    assert [e["version"] for e in events] == [1, 2, 3, 4]
    assert [e["event_type"] for e in events] == ["created", "claimed", "handed_off", "completed"]
    assert events[1]["notes"] == "Designed token schema"
    assert events[2]["notes"] == "Handoff: write pytest suite"
    assert events[3]["notes"] == "12/12 tests passed"


@pytest.mark.asyncio
async def test_record_decision_pinned_exports_md_and_list_decisions(test_db: Path):
    """Verifies record_decision(pinned=True), auto-export of DECISIONS.md, and list_decisions tool."""
    server = create_server(db_path=test_db)

    r1 = await server.call_tool(
        "record_decision",
        {
            "decision_id": "ADR-001",
            "title": "Use SQLite WAL",
            "rationale": "Concurrent multi-agent reads",
            "decided_by": "claude",
            "pinned": True,
        },
    )
    assert r1.is_error is False
    assert "[PINNED]" in r1.content[0].text

    # Editing without passing pinned preserves pinned=1
    await server.call_tool(
        "record_decision",
        {
            "decision_id": "ADR-001",
            "title": "Use SQLite WAL",
            "rationale": "Concurrent multi-agent reads + busy_timeout",
            "decided_by": "claude",
        },
    )
    await server.call_tool(
        "record_decision",
        {
            "decision_id": "ADR-002",
            "title": "Use FastMCP",
            "rationale": "Stdio JSON-RPC 2.0",
            "decided_by": "antigravity",
        },
    )

    decisions_md = test_db.parent / "DECISIONS.md"
    assert decisions_md.exists()
    md_text = decisions_md.read_text(encoding="utf-8")
    assert "### [ADR-001] Use SQLite WAL `[PINNED]`" in md_text
    assert "### [ADR-002] Use FastMCP" in md_text

    listed = await server.call_tool("list_decisions", {"status": "accepted", "limit": 10})
    assert listed.is_error is False
    rows = listed.structured_content["result"]
    assert len(rows) == 2
    assert rows[0]["id"] == "ADR-001"
    assert rows[0]["pinned"] == 1


@pytest.mark.asyncio
async def test_list_decisions_filtering_and_progressive_disclosure_e2e(test_db: Path):
    """Tests empty status filter, all-status listing, and Tier 1 overflow -> list_decisions drilldown."""
    server = create_server(db_path=test_db)

    empty_prop = await server.call_tool("list_decisions", {"status": "proposed"})
    assert empty_prop.is_error is False
    assert "No decisions found (status='proposed')." in empty_prop.content[0].text

    await server.call_tool("publish_context", {"key": "current_milestone", "value": "M-ADR"})
    await server.call_tool(
        "record_decision",
        {
            "decision_id": "ADR-CORE",
            "title": "Zero Cloud Lock-in",
            "rationale": "Local SQLite WAL only",
            "decided_by": "human",
            "pinned": True,
        },
    )
    for i in range(1, 9):
        await server.call_tool(
            "record_decision",
            {
                "decision_id": f"ADR-T{i}",
                "title": f"Tactical Rule {i}",
                "rationale": f"Detail #{i}",
                "decided_by": "claude",
            },
        )
    await server.call_tool(
        "record_decision",
        {
            "decision_id": "ADR-PROP",
            "title": "Future Option",
            "rationale": "Consider later",
            "status": "proposed",
            "decided_by": "codex",
        },
    )

    board_res = await server.call_tool("get_project_board", {"target_tokens": 450})
    board_text = board_res.content[0].text
    assert "[ADR-CORE]" in board_text
    assert "[PINNED]" in board_text
    assert "call list_decisions()" in board_text
    assert "[ADR-PROP]" not in board_text

    all_res = await server.call_tool("list_decisions", {"status": None, "limit": 20})
    all_rows = all_res.structured_content["result"]
    assert len(all_rows) == 10
    assert all_rows[0]["id"] == "ADR-CORE"


@pytest.mark.asyncio
async def test_update_task_missing_with_stale_expected_version_and_explicit_unpin(test_db: Path):
    """Covers conflict on missing task + nonzero expected_version, and explicit unpin via record_decision."""
    server = create_server(db_path=test_db)

    res = await server.call_tool(
        "update_task",
        {
            "task_id": "task-ghost",
            "status": "in_progress",
            "assigned_to": "codex",
            "expected_version": 3,
        },
    )
    assert res.is_error is False
    assert "CONFLICT: Task [task-ghost] was NOT updated" in res.content[0].text
    assert "does not exist" in res.content[0].text

    await server.call_tool(
        "record_decision",
        {
            "decision_id": "ADR-PIN-EDGE",
            "title": "Toggle Pin",
            "rationale": "Initial pinned rule",
            "pinned": True,
        },
    )
    assert "`[PINNED]`" in (test_db.parent / "DECISIONS.md").read_text(encoding="utf-8")

    await server.call_tool(
        "record_decision",
        {
            "decision_id": "ADR-PIN-EDGE",
            "title": "Toggle Pin",
            "rationale": "Explicitly unpinned rule",
            "pinned": False,
        },
    )
    md_after = (test_db.parent / "DECISIONS.md").read_text(encoding="utf-8")
    assert "### [ADR-PIN-EDGE] Toggle Pin\n" in md_after
    assert "`[PINNED]`" not in md_after
