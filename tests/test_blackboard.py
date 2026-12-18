"""
Unit tests for the Living Blackboard & Context Compiler (Tier 1).
"""

from pathlib import Path
import pytest

from project_m.blackboard import (
    compile_briefing_card,
    count_tokens,
    export_decisions_md,
    export_project_state_md,
    get_project_summary,
)
from project_m.storage.db import (
    add_decision,
    add_task,
    get_connection,
    init_db,
    insert_turn,
    set_board_value,
    update_task_status,
)


@pytest.fixture
def test_db(tmp_path: Path) -> Path:
    """Fixture providing an isolated SQLite database path."""
    return tmp_path / "test_blackboard.db"


def test_count_tokens():
    """Validates the BPE token counter."""
    assert count_tokens("") == 0
    tokens = count_tokens("PRAGMA journal_mode=WAL; PRAGMA busy_timeout=5000;")
    assert tokens > 0
    assert isinstance(tokens, int)


def test_compile_briefing_card_empty_db(test_db: Path):
    """Verifies that compiling an uninitialized database produces a clean default card."""
    card = compile_briefing_card(db_path=test_db)
    assert "# Project-M: Living Project Board" in card
    assert "Define project goals" in card
    assert "⚠️ Attention Required" in card
    assert "No active milestone defined" in card


def test_compile_briefing_card_constraints_formatting(test_db: Path):
    """Verifies that binding constraints are parsed verbatim as bullet items."""
    set_board_value(
        "constraints",
        "SQLite WAL mode only\n- Python >= 3.11\n* Zero external cloud services",
        db_path=test_db,
    )
    card = compile_briefing_card(db_path=test_db)
    assert "### 🔒 Binding Constraints" in card
    assert "- SQLite WAL mode only" in card
    assert "- Python >= 3.11" in card
    assert "* Zero external cloud services" in card


def test_compile_briefing_card_accepted_decisions_provenance(test_db: Path):
    """Verifies that accepted ADRs are rendered with provenance and technical rationale."""
    add_decision(
        decision_id="ADR-001",
        title="SQLite WAL Concurrency",
        rationale="PRAGMA journal_mode=WAL and busy_timeout=5000",
        decided_by="claude",
        status="accepted",
        db_path=test_db,
    )
    card = compile_briefing_card(db_path=test_db)
    assert "### 🏛️ Active Decisions (Accepted)" in card
    assert "**[ADR-001] SQLite WAL Concurrency**: PRAGMA journal_mode=WAL and busy_timeout=5000" in card
    assert "*(Recorded by claude," in card


def test_compile_briefing_card_superseded_decisions_excluded(test_db: Path):
    """Verifies that superseded or proposed decisions do not leak into Tier 1 active decisions."""
    add_decision(
        decision_id="ADR-OLD",
        title="Use JSON files",
        rationale="Plain text JSON",
        decided_by="human",
        status="superseded",
        db_path=test_db,
    )
    add_decision(
        decision_id="ADR-NEW",
        title="Use SQLite",
        rationale="WAL mode",
        decided_by="claude",
        status="accepted",
        db_path=test_db,
    )
    card = compile_briefing_card(db_path=test_db)
    assert "[ADR-NEW]" in card
    assert "[ADR-OLD]" not in card


def test_compile_briefing_card_tasks_lifecycle_and_baton(test_db: Path):
    """Verifies task handoff owners, pending tasks, and compacted completed counts."""
    add_task("task-1", "Implement storage", status="completed", notes="All 36 tests passed", db_path=test_db)
    add_task("task-2", "Build blackboard", status="in_progress", assigned_to="antigravity", notes="Writing tests", db_path=test_db)
    add_task("task-3", "FastMCP server", status="pending", assigned_to="codex", db_path=test_db)

    card = compile_briefing_card(db_path=test_db)
    assert "### 📋 Active Tasks" in card
    assert "- **[IN PROGRESS]** `task-2` [v1]: Build blackboard (Owner: @antigravity) — *Writing tests*" in card
    assert "- **[PENDING]** `task-3` [v1]: FastMCP server (Assigned: @codex)" in card
    assert "- *Completed (1 tasks)*" in card


def test_compile_briefing_card_attention_warnings(test_db: Path):
    """Verifies that state health warnings are flagged under ⚠️ Attention Required."""
    # Unowned in-progress task
    add_task("task-unowned", "Orphaned work", status="in_progress", assigned_to=None, db_path=test_db)
    # Completed task without validation notes
    add_task("task-unverified", "Skipped checks", status="completed", notes="", db_path=test_db)

    card = compile_briefing_card(db_path=test_db)
    assert "### ⚠️ Attention Required" in card
    assert "Unowned active task: `task-unowned`" in card
    assert "Unverified completion: `task-unverified`" in card
    assert "No active milestone defined" in card


def test_compile_briefing_card_budget_cascade(test_db: Path):
    """Verifies that ambient turns are included when budget permits, and excluded when budget is tight."""
    insert_turn("turn-1", "antigravity", "sess-1", None, "user", "Message one", None, db_path=test_db)
    insert_turn("turn-2", "antigravity", "sess-1", None, "assistant", "Message two", None, db_path=test_db)

    # Generous budget: ambient turns should be included
    card_generous = compile_briefing_card(db_path=test_db, max_turns=2, target_tokens=1000)
    assert "### 🔄 Recent Activity" in card_generous
    assert "Message one" in card_generous

    # Strict tiny budget: ambient turns should be omitted
    card_tight = compile_briefing_card(db_path=test_db, max_turns=2, target_tokens=10)
    assert "### 🔄 Recent Activity" not in card_tight


def test_get_project_summary_diagnostics(test_db: Path):
    """Verifies that get_project_summary produces accurate health metrics."""
    set_board_value("goal", "Deliver Phase 4", db_path=test_db)
    set_board_value("current_milestone", "Milestone 4.1", db_path=test_db)
    add_task("task-1", "Owned task", status="in_progress", assigned_to="claude", db_path=test_db)
    add_task("task-2", "Completed verified", status="completed", notes="Verified ok", db_path=test_db)

    summary = get_project_summary(db_path=test_db)
    assert summary["goal"] == "Deliver Phase 4"
    assert summary["current_milestone"] == "Milestone 4.1"
    assert summary["in_progress_tasks"] == 1
    assert summary["completed_tasks"] == 1
    assert summary["is_healthy"] is True
    assert len(summary["warnings"]) == 0

    # Add an unowned task to verify health triggers
    add_task("task-3", "Unowned task", status="in_progress", assigned_to=None, db_path=test_db)
    unhealthy_summary = get_project_summary(db_path=test_db)
    assert unhealthy_summary["is_healthy"] is False
    assert "task-3" in unhealthy_summary["unowned_active_tasks"]


def test_export_project_state_md(test_db: Path, tmp_path: Path):
    """Verifies exporting the state card to a Markdown file on disk."""
    set_board_value("goal", "Export verification", db_path=test_db)
    export_file = tmp_path / "export" / "PROJECT_STATE.md"
    
    result_path = export_project_state_md(export_file, db_path=test_db)
    assert result_path.exists()
    content = result_path.read_text(encoding="utf-8")
    assert "Export verification" in content


def test_pinned_adr_survives_ledger_growth_and_shows_overflow_pointer(test_db: Path):
    """Pinned core ADRs remain visible even when many newer ADRs are accepted."""
    add_decision("ADR-001", "Core WAL Invariant", "Use SQLite WAL mode", "human", pinned=True, db_path=test_db)
    for i in range(2, 12):
        add_decision(f"ADR-{i:03d}", f"Tactical Rule {i}", f"Minor detail #{i}", "claude", db_path=test_db)

    card = compile_briefing_card(db_path=test_db, target_tokens=450)
    assert "[ADR-001]" in card
    assert "[PINNED]" in card
    assert "more accepted ADR(s) in Tier 2 — call list_decisions()" in card


def test_strict_token_budget_with_oversized_constraints_and_tasks(test_db: Path):
    """All sections respect target_tokens even with bloated constraints and tasks."""
    set_board_value("goal", "Verify Strict Budget", db_path=test_db)
    set_board_value("current_milestone", "M1", db_path=test_db)
    huge_constraints = "\n".join(f"Constraint #{i}: Always validate payload schema RFC-{9000 + i} strictly." for i in range(25))
    set_board_value("constraints", huge_constraints, db_path=test_db)

    for i in range(10):
        add_task(f"T-{i}", f"Extended task description number {i}", status="in_progress", assigned_to="claude", db_path=test_db)

    card = compile_briefing_card(db_path=test_db, target_tokens=450)
    assert count_tokens(card) <= 450


def test_staleness_warning_triggers_on_state_drift(test_db: Path):
    """Flags state drift when 6+ raw turns arrive after the last structured state update."""
    init_db(test_db)
    conn = get_connection(test_db)
    with conn:
        conn.execute(
            "INSERT INTO project_board (key, value, updated_at) VALUES ('current_milestone', 'M1', '2026-01-01 00:00:00');"
        )
        for i in range(6):
            conn.execute(
                "INSERT INTO conversation_turns (id, source, session_id, role, content, created_at) "
                "VALUES (?, 'codex', 's1', 'user', 'Discussing unrecorded design choice', '2026-01-02 00:00:00');",
                (f"stale-{i}",),
            )
    conn.close()

    card = compile_briefing_card(db_path=test_db)
    assert "Possible state drift: 6 conversation turns" in card


def test_export_decisions_md_is_deterministic_and_grouped(test_db: Path):
    """export_decisions_md writes deterministic Markdown grouped by status with [PINNED] tags."""
    add_decision("ADR-001", "Core WAL", "PRAGMA journal_mode=WAL", "human", status="accepted", pinned=True, db_path=test_db)
    add_decision("ADR-002", "Old JSON", "Legacy JSON", "claude", status="superseded", db_path=test_db)

    out1 = export_decisions_md(db_path=test_db)
    content1 = out1.read_text(encoding="utf-8")
    assert out1 == test_db.parent / "DECISIONS.md"
    assert "## Accepted" in content1
    assert "## Superseded" in content1
    assert "### [ADR-001] Core WAL `[PINNED]`" in content1

    out2 = export_decisions_md(db_path=test_db)
    assert out2.read_text(encoding="utf-8") == content1


def test_repo_level_target_tokens_override_and_invalid_fallback(test_db: Path):
    """Verifies board['target_tokens'] overrides default 450, and ignores invalid values."""
    set_board_value("goal", "Budget override verification", db_path=test_db)
    set_board_value("current_milestone", "M2", db_path=test_db)
    for i in range(6):
        add_decision(f"ADR-{i:03d}", f"Rule {i}", f"Detailed specification rule #{i} RFC-{8000 + i}", "claude", db_path=test_db)

    set_board_value("target_tokens", "220", db_path=test_db)
    card_override = compile_briefing_card(db_path=test_db)
    assert count_tokens(card_override) <= 220

    set_board_value("target_tokens", "not-a-number", db_path=test_db)
    card_fallback = compile_briefing_card(db_path=test_db)
    assert count_tokens(card_fallback) <= 450


def test_multiple_pinned_adrs_preserve_exact_overflow_count(test_db: Path):
    """All pinned ADRs stay visible and the overflow pointer reports the exact remaining count."""
    set_board_value("current_milestone", "M1", db_path=test_db)
    for i in range(1, 4):
        add_decision(f"ADR-PIN-{i}", f"Core Invariant {i}", f"Must keep rule {i}", "human", pinned=True, db_path=test_db)
    for i in range(4, 14):
        add_decision(f"ADR-{i:03d}", f"Minor Choice {i}", f"Short note {i}", "codex", db_path=test_db)

    card = compile_briefing_card(db_path=test_db, max_decisions=5, target_tokens=450)
    for i in range(1, 4):
        assert f"[ADR-PIN-{i}]" in card
    assert "more accepted ADR(s) in Tier 2 — call list_decisions()" in card


def test_export_decisions_md_empty_and_all_status_sections(test_db: Path):
    """Verifies empty export message and canonical section order across all statuses."""
    empty_out = export_decisions_md(db_path=test_db)
    assert "*No architectural decisions recorded yet.*" in empty_out.read_text(encoding="utf-8")

    add_decision("ADR-1", "Proposed Choice", "Try approach X", "claude", status="proposed", db_path=test_db)
    add_decision("ADR-2", "Rejected Idea", "Drop approach Y", "codex", status="rejected", db_path=test_db)
    add_decision("ADR-3", "Pinned Core", "WAL mode mandatory", "human", status="accepted", pinned=True, db_path=test_db)
    add_decision("ADR-4", "Old Rule", "Replaced later", "human", status="superseded", db_path=test_db)

    out = export_decisions_md(db_path=test_db)
    text = out.read_text(encoding="utf-8")
    idx_acc = text.index("## Accepted")
    idx_prop = text.index("## Proposed")
    idx_sup = text.index("## Superseded")
    idx_rej = text.index("## Rejected")
    assert idx_acc < idx_prop < idx_sup < idx_rej
    assert "### [ADR-3] Pinned Core `[PINNED]`" in text


def test_staleness_warning_clears_after_structured_state_update(test_db: Path):
    """Recording a structured update after stale turns clears the drift warning."""
    init_db(test_db)
    conn = get_connection(test_db)
    with conn:
        conn.execute(
            "INSERT INTO project_board (key, value, updated_at) VALUES ('current_milestone', 'M1', '2026-01-01 00:00:00');"
        )
        for i in range(6):
            conn.execute(
                "INSERT INTO conversation_turns (id, source, session_id, role, content, created_at) "
                "VALUES (?, 'codex', 's1', 'user', 'Stale chat turn', '2026-01-02 00:00:00');",
                (f"drift-{i}",),
            )
    conn.close()

    stale_card = compile_briefing_card(db_path=test_db)
    assert "Possible state drift: 6 conversation turns" in stale_card

    # Structured update newer than '2026-01-02 00:00:00' clears drift
    add_task("T-FRESH", "Sync state", status="in_progress", assigned_to="claude", db_path=test_db)
    fresh_card = compile_briefing_card(db_path=test_db)
    assert "Possible state drift" not in fresh_card


def test_nonpositive_target_tokens_override_and_ultra_tiny_explicit_budget(test_db: Path):
    """Non-positive board target_tokens fall back to 450; ultra-tiny explicit budgets stay safe."""
    set_board_value("goal", "Safety Bound", db_path=test_db)
    set_board_value("current_milestone", "M1", db_path=test_db)
    add_decision("ADR-1", "Rule One", "Details here", "human", db_path=test_db)
    add_task("T-1", "Active work", status="in_progress", assigned_to="claude", db_path=test_db)
    insert_turn("t-1", "codex", "s1", None, "user", "Turn message", db_path=test_db)

    for bad_val in ("0", "-50"):
        set_board_value("target_tokens", bad_val, db_path=test_db)
        card = compile_briefing_card(db_path=test_db)
        assert "[ADR-1]" in card
        assert count_tokens(card) <= 450

    tiny_card = compile_briefing_card(db_path=test_db, max_decisions=0, max_turns=0, target_tokens=1)
    assert "# Project-M: Living Project Board" in tiny_card
    assert "### ⚠️ Attention Required" not in tiny_card
    assert "### 🔄 Recent Activity" not in tiny_card


def test_export_decisions_md_custom_status_and_multiline_rationale(test_db: Path):
    """export_decisions_md handles non-standard statuses and multiline rationale cleanly."""
    add_decision(
        "ADR-CUST",
        "Custom Status",
        "Line 1 constraint\nLine 2 detail",
        "claude",
        status="archived",
        db_path=test_db,
    )
    out = export_decisions_md(db_path=test_db)
    text = out.read_text(encoding="utf-8")
    assert "## Archived" in text
    assert "### [ADR-CUST] Custom Status" in text
    assert "Line 1 constraint\nLine 2 detail" in text
