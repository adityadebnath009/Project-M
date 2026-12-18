from pathlib import Path
from typing import Any

from mcp.server.mcpserver import MCPServer

from project_m.blackboard import get_project_summary as fetch_project_summary
from project_m.blackboard import sync_and_compile, export_decisions_md
from project_m.storage.db import (
    add_decision,
    get_decisions,
    get_recent_turns,
    mutate_task_cas,
    search_transcripts,
    set_board_value,
)
from project_m.storage.db import (
    get_turn as db_get_turn,
    get_task_history as db_get_task_history
)


def create_server(db_path: Path | None = None,
                  project_cwd: Path | str | None = None) -> MCPServer:
    """
    Factory function creating an MCPServer instance with all Project-M tools registered.
    Accepts optional db_path and project_cwd for test isolation.
    """
    app = MCPServer("project_m")

    @app.tool()
    def get_project_board(target_tokens: int = 450) -> str:
        """
        Retrieves the living Tier 1 Project State Card (< 500 tokens).
        Call this tool at the beginning of a session or whenever you need situational 
        awareness of the project. It synchronizes recent turns from local client transcripts 
        (Antigravity and Codex) and compiles a high-density, deterministic markdown card.
        Contains:
          - 🎯 Project Goal & Scope
          - 🔒 Binding Invariants (lossless constraints, exact PRAGMAs, paths, versions)
          - 🏛️ Active Architectural Decisions (ADR IDs, titles, rationale, author, date)
          - 📋 Active Tasks & Handoff Baton (in-progress items with @owner, pending tasks)
          - ⚠️ Attention Required (health alerts: unowned tasks, unverified completions)
          - 🔄 Recent Ambient Activity (recent client messages, budget permitting)
        Args:
            target_tokens: Desired token budget ceiling for the briefing card (default: 450).
                           Enforced accurately via the BPE tokenizer.
        Returns:
            str: Clean Markdown-formatted Tier 1 State Card ready to be placed directly 
                 into your context window without prompt bloat.
        """
        return sync_and_compile(
            project_cwd=project_cwd,
            db_path=db_path,
            target_tokens=target_tokens,
        )
    @app.tool()
    def record_decision(
        decision_id: str,
        title: str,
        rationale: str,
        decided_by: str = "agent",
        status: str = "accepted",
        pinned: bool | None = None,
    ) -> str:
        """
        Records or updates an Architectural Decision Record (ADR) in Tier 2.

        Call this tool whenever you establish a technical rule, make an architectural 
        choice, or change an existing convention. Prevents decision drift and ensures 
        subsequent agents (Claude, Codex, Antigravity) follow the agreed specification.

        Lifecycle:
          - 'accepted': Active binding decision (automatically visible on Tier 1 State Card).
          - 'proposed': Under review or draft; not yet binding.
          - 'superseded': Replaced by a newer ADR; archived in Tier 2 history.
          - 'rejected': Proposed but explicitly abandoned with reason in rationale.

        Formatting Rule:
          Preserve exact technical tokens in 'rationale' (e.g. file paths, PRAGMA flags,
          error codes, function signatures). Avoid fuzzy narrative paraphrasing.

        Args:
            decision_id: Unique identifier string (e.g., 'ADR-001', 'ADR-STORAGE-WAL').
            title: Short, descriptive title of the decision.
            rationale: Verbatim technical justification, constraints, and parameters.
            decided_by: Name or identity of the decider (e.g., 'claude', 'codex', 'human').
            status: Decision status ('accepted', 'proposed', 'superseded', 'rejected').
            pinned: Set True for foundational invariants that must stay visible on Tier 1.

        Returns:
            str: Confirmation message with the recorded decision ID and status.
        """
        add_decision(
            decision_id=decision_id,
            title=title,
            rationale=rationale,
            decided_by=decided_by,
            status=status,
            pinned=pinned,
            db_path=db_path,
        )
        export_decisions_md(db_path=db_path)
        pin_note = " [PINNED]" if pinned else ""
        return f"Successfully recorded decision [{decision_id}]: '{title}' with status '{status}'{pin_note}."

    @app.tool()
    def publish_context(
        key: str,
        value: str,
    ) -> str:
        """
        Publishes or updates a key-value pair on the living project board.

        Call this tool to record persistent high-level metadata that all agents need 
        to see, such as project goals, active milestones, or shared environment variables.

        Standard Keys:
          - 'goal': The primary objective of the repository/project.
          - 'current_milestone': The current phase or sprint objective (e.g., 'Phase 4: FastMCP').
          - 'constraints': Line-delimited or bulleted technical invariants.

        Args:
            key: The configuration or metadata key (e.g., 'current_milestone', 'constraints').
            value: The string value to store. If storing constraints, use newline-separated 
                   bullet points with exact technical parameters.

        Returns:
            str: Confirmation message acknowledging the stored key-value pair.
        """
        set_board_value(key=key, value=value, db_path=db_path)
        return f"Successfully updated project board key '{key}'."


    @app.tool()
    def update_task(
        task_id: str,
        status: str,
        title: str | None = None,
        assigned_to: str | None = None,
        notes: str | None = None,
        expected_version: int | None = None,
        updated_by: str | None = None
    ) -> str:
        """
        Updates the status, owner, or validation notes of a task in the Tier 3 Task Graph.

        Call this tool to claim work, hand off responsibility to another agent, or mark 
        work as completed with proof of verification.

        Status Conventions:
          - 'pending': Queued task waiting to be started.
          - 'in_progress': Currently being worked on. MUST have an 'assigned_to' owner 
                           to avoid triggering '⚠️ Attention Required' health warnings.
          - 'completed': Finished work. MUST include validation notes (e.g., test results, 
                         verification commands) for audit trail compliance.

        Args:
            task_id: Unique task identifier (e.g., 'task-04', 'FEAT-BLACKBOARD').
            status: Target status ('pending', 'in_progress', 'completed').
            title: Optional updated title if creating or renaming the task.
            assigned_to: Agent or user claiming the baton (e.g., 'claude', 'antigravity', 'human').
            notes: Progress updates or verification proof (e.g., '46/46 tests passed in 0.41s').

        Returns:
            str: Confirmation message reflecting the updated task state.
        """
        # Check if the task already exists to preserve existing fields
        result = mutate_task_cas(
            task_id=task_id,
            status=status,
            title=title,
            assigned_to=assigned_to,
            notes=notes,
            expected_version=expected_version,
            updated_by=updated_by,
            db_path=db_path,
        )

        if result["conflict"]:
            current = result.get("task")
            if current:
                curr_owner = f"@{current['assigned_to']}" if current.get("assigned_to") else "UNASSIGNED"
                curr_notes = current.get("notes") or "None"
                return (
                    f"CONFLICT: Task [{task_id}] was NOT updated ({result['reason']})\n"
                    f"Current State -> Status: {current['status']} | Owner: {curr_owner} | "
                    f"Version: v{current['version']} | Notes: {curr_notes}\n"
                    f"Action Required: Do NOT perform this task. Call get_project_board() to pick "
                    f"another pending task, or pass expected_version={current['version']} only for an intentional handoff."
                )
            return f"CONFLICT: Task [{task_id}] was NOT updated ({result['reason']})"

        task = result["task"]
        owner_info = f", Owner: @{task['assigned_to']}" if task.get("assigned_to") else ""
        return (
            f"Successfully updated task [{task_id}] "
            f"(Status: {task['status']}{owner_info}, Version: v{task['version']})."
        )

    @app.tool()
    def get_task_history(
        task_id: str,
        limit: int = 20,
    ) -> list[dict[str, Any]] | str:
        """
        Retrieves the chronological event trail for a task (claims, note updates, handoffs, completions).
        Call this before taking over a task sequentially so no prior agent context is missed.
        """
        events = db_get_task_history(task_id=task_id, limit=limit, db_path=db_path)
        if not events:
            return f"No event history found for task '{task_id}'."
        return events

    
    @app.tool()
    def get_recent_context(
        limit: int = 10,
        source: str | None = None,
    ) -> list[dict[str, Any]]:
        """
        Retrieves recent conversation turns across all local AI clients.

        Call this tool when you need ambient historical context from previous chat sessions 
        without leaving the MCP workflow. Reads from the unified SQLite conversation ledger.

        Args:
            limit: Maximum number of chronological turns to return (default: 10).
            source: Optional client filter: 'antigravity', 'codex', or None (for all clients).

        Returns:
            list[dict[str, Any]]: Chronologically ordered list of turn dictionaries, each containing:
                                  - 'id': Deterministic turn ID (e.g., 'antigravity:caa4cbcc:447')
                                  - 'source': Originating client ('antigravity', 'codex')
                                  - 'session_id': Session or thread identifier
                                  - 'role': Message sender ('user', 'assistant')
                                  - 'content': Raw turn text
                                  - 'timestamp': ISO 8601 creation time
        """
        return get_recent_turns(source=source, limit=limit, db_path=db_path)

    @app.tool()
    def get_turn(
        turn_id: str,
    ) -> dict[str, Any] | str:
        """
        Retrieves a single uncompressed, un-summarized conversation turn by its exact ID (Tier 4).

        This is the core of Project-M's Lossless Provenance Engine. When an ADR or task 
        references a source anchor (e.g., 'turn:antigravity:caa4cbcc:447'), call this tool 
        to retrieve the 100% complete, unedited historical message.

        Guarantees:
          - Zero detail loss: Full terminal outputs, code snippets, and error tracebacks.
          - Zero hallucination: Exact raw payload as ingested from the local client transcript.

        Args:
            turn_id: Deterministic turn identifier (e.g., 'antigravity:caa4cbcc:447' or 'codex:msg-982').

        Returns:
            dict[str, Any]: Complete turn record with source, role, timestamp, and uncompressed content.
            str: Not-found message if the ID does not exist in the database.
        """
        turn = db_get_turn(turn_id=turn_id, db_path=db_path)
        if not turn:
            return f"Turn '{turn_id}' not found in local project ledger."
        return turn

    
    @app.tool()
    def get_project_summary() -> dict[str, Any]:
        """
        Retrieves a structured diagnostics and health summary of the project.

        Call this tool for automated programmatic verification of repository state health.
        Returns exact counts and validation warnings without requiring Markdown parsing.

        Returns:
            dict[str, Any]: Diagnostic record containing:
                - 'goal': Active project goal
                - 'current_milestone': Current milestone
                - 'total_decisions': Total recorded ADRs
                - 'in_progress_tasks': Count of active tasks
                - 'pending_tasks': Count of queued tasks
                - 'completed_tasks': Count of finished tasks
                - 'total_turns': Total recorded chat turns
                - 'is_healthy': True if zero unowned active tasks and zero unverified completions
                - 'warnings': List of active governance warnings
                - 'unowned_active_tasks': List of task IDs missing an assigned owner
                - 'unverified_completions': List of task IDs completed without notes
        """
        return fetch_project_summary(db_path=db_path)


    @app.tool()
    def search_historical_context(
        query: str,
        limit: int = 5,
        role: str | None = None,
        source: str | None = None,
    ) -> str:
        """
        Searches historical conversation turns across all local AI clients
        (Antigravity, Codex, and Claude Code) in sub-3ms using SQLite FTS5.

        Call this tool when you need to recall past architectural debates, specific
        code examples, bash commands, or requirements from earlier sessions.

        Args:
            query: Natural language or keyword search terms (e.g. 'decimal arithmetic', 'wal mode').
            limit: Maximum number of matches to return (default: 5).
            role: Optional filter: 'user' (user requests) or 'assistant' (model outputs).
            source: Optional client filter: 'antigravity', 'codex', or 'claude_code'.

        Returns:
            str: Formatted list of matches with full provenance citations (Client, Role,
                 Timestamp, Turn ID, and content excerpt).
        """
        results = search_transcripts(
            query=query,
            limit=limit,
            role=role,
            source=source,
            db_path=db_path,
        )
        if not results:
            return f"No historical turns matched query: '{query}'."

        lines = [f"Found {len(results)} historical turn(s) for query '{query}':\n"]
        for i, r in enumerate(results, 1):
            client = r.get("source", "unknown").upper()
            speaker = r.get("role", "unknown").upper()
            ts = r.get("timestamp") or "N/A"
            turn_id = r.get("id")
            content = r.get("content", "").strip()

            lines.append(
                f"{i}. [{client} | {speaker}] ({ts})\n"
                f"   Turn ID: {turn_id}\n"
                f"   Excerpt: {content}\n"
            )
        return "\n".join(lines)

    @app.tool()
    def list_decisions(
        status: str | None = "accepted",
        limit: int = 20,
    ) -> list[dict[str, Any]] | str:
        """
        Lists Tier 2 Architectural Decision Records (ADRs) on demand.

        Call this whenever the Tier 1 Living State Card indicates omitted ADRs
        ('... and N more accepted ADR(s) in Tier 2') or when auditing past decisions.

        Args:
            status: Optional filter ('accepted', 'proposed', 'superseded', 'rejected', or None for all).
            limit: Maximum number of decisions to return (default: 20).
        """
        decisions = get_decisions(
            limit=limit,
            status=status,
            newest_first=True,
            pinned_first=True,
            db_path=db_path,
        )
        if not decisions:
            return f"No decisions found (status={status!r})."
        return decisions

    return app

    



server = create_server()

def main() -> None:
    """CLI entrypoint for running the MCP server over stdio."""
    server.run()

if __name__ == "__main__":
    main()
