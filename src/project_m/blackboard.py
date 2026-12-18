"""
The Living Blackboard & Context Compiler for Project-M.

Compiles project state, binding architectural constraints, active task handoffs,
and recent ambient turns into a dense, verified Tier 1 briefing card (< 500 tokens).
Zero fuzzy paraphrasing: preserves exact parameters, file paths, and provenance IDs.
Uses tiktoken (cl100k_base) for exact token budgeting.
"""

import functools
from pathlib import Path
from typing import Any

import tiktoken

from project_m.adapters.antigravity import harvest_antigravity
from project_m.adapters.claude_code import harvest_claude_code
from project_m.adapters.codex import harvest_codex
from project_m.storage.db import (
    count_decisions,
    get_board,
    get_decisions,
    get_recent_turns,
    get_staleness_metrics,
    get_tasks,
    resolve_db_path,
)


@functools.lru_cache(maxsize=1)
def _get_encoding() -> tiktoken.Encoding:
    """Caches the BPE tokenizer for sub-millisecond reuse across compiler runs."""
    return tiktoken.get_encoding("cl100k_base")


def count_tokens(text: str) -> int:
    """
    Accurately counts tokens using the cl100k_base BPE tokenizer.
    Falls back gracefully to heuristic if tokenizer initialization fails.
    """
    if not text:
        return 0
    try:
        encoding = _get_encoding()
        return len(encoding.encode(text))
    except Exception:
        return max(1, int(len(text) / 3.8))

def _fit_section_lines(
    header: str,
    lines: list[str],
    existing_sections: list[str],
    max_tokens: int,
    overflow_msg: str | None = None,
    total_count: int | None = None,
) -> str | None:
    """
    Appends as many `lines` under `header` as fit within `max_tokens`.
    Always reserves room for `overflow_msg` if items are trimmed (pass `{n}` in `overflow_msg`).
    """
    if not lines:
        return None

    actual_total = total_count if total_count is not None else len(lines)
    prefix = "\n\n".join(existing_sections)
    sep = "\n\n" if prefix else ""
    kept: list[str] = []

    for idx, line in enumerate(lines):
        remaining = actual_total - (idx + 1)
        tail = f"\n{overflow_msg.format(n=remaining)}" if (overflow_msg and remaining > 0) else ""
        candidate = f"{prefix}{sep}{header}\n" + "\n".join(kept + [line]) + tail
        if count_tokens(candidate) <= max_tokens:
            kept.append(line)
        else:
            break

    if not kept:
        if overflow_msg:
            fallback = f"{header}\n{overflow_msg.format(n=actual_total)}"
            if count_tokens(f"{prefix}{sep}{fallback}") <= max_tokens:
                return fallback
        return None

    trimmed = actual_total - len(kept)
    block = [header, *kept]
    if overflow_msg and trimmed > 0:
        block.append(overflow_msg.format(n=trimmed))
    return "\n".join(block)


def compile_briefing_card(
    db_path: Path | None = None,
    max_turns: int = 2,
    max_decisions: int = 5,
    target_tokens: int | None = None,
) -> str:
    """
    Compiles the deterministic Tier 1 State Card.

    Structure:
    - 🎯 Goal & Binding Invariants (Lossless constraints)
    - 🏛️ Accepted Decisions (Pinned first -> newest, with Tier 2 overflow pointer)
    - 📋 Active Tasks & Handoff Baton (Owners + version + completed summary)
    - ⚠️ Attention Required (Health alerts + state drift check)
    - 🔄 Ambient Context (Recent turns, budget-permitting)
    """
    board = get_board(db_path)

    if target_tokens is None:
        raw_override = board.get("target_tokens")
        try:
            parsed = int(raw_override) if raw_override is not None else 450
            effective_target = parsed if parsed > 0 else 450
        except (TypeError, ValueError):
            effective_target = 450
    else:
        effective_target = target_tokens

    total_accepted = count_decisions(status="accepted", db_path=db_path)
    decisions = get_decisions(
        limit=max_decisions,
        status="accepted",
        newest_first=True,
        pinned_first=True,
        db_path=db_path,
    )
    in_progress_tasks = get_tasks(status="in_progress", db_path=db_path)
    pending_tasks = get_tasks(status="pending", db_path=db_path)
    completed_tasks = get_tasks(status="completed", db_path=db_path)

    sections: list[str] = []

    # 1. Header & Project Goal (always included)
    sections.append("# Project-M: Living Project Board")
    goal = board.get("goal", "Define project goals in project_board ('goal').")
    sections.append(f"**Goal**: {goal}")

    has_tasks = bool(in_progress_tasks or pending_tasks or completed_tasks)
    has_decisions = total_accepted > 0

    # 2. Binding Constraints (parsed verbatim; reserve modest headroom if decisions/tasks exist)
    constraints_raw = board.get("constraints", "")
    if constraints_raw:
        c_items: list[str] = []
        for line in constraints_raw.split("\n"):
            line = line.strip()
            if line:
                c_items.append(line if line.startswith(("-", "*")) else f"- {line}")
        if c_items:
            reserve = (90 if has_decisions else 0) + (90 if has_tasks else 0)
            c_cap = max(count_tokens("\n\n".join(sections)), effective_target - reserve)
            c_section = _fit_section_lines(
                "### 🔒 Binding Constraints",
                c_items,
                sections,
                max_tokens=c_cap,
                overflow_msg="- *... and {n} more constraint(s)*",
            )
            if c_section:
                sections.append(c_section)

    # 3. Accepted Decisions (Pinned First -> Newest, with Tier 2 overflow pointer)
    if decisions:
        d_items: list[str] = []
        for d in decisions:
            decided_by = d.get("decided_by", "unknown")
            created_at = str(d.get("created_at", ""))[:10]
            pin_badge = " `[PINNED]`" if d.get("pinned") else ""
            rationale = d["rationale"]
            if len(rationale) > 100:
                rationale = rationale[:97] + "..."
            d_items.append(
                f"- **[{d['id']}] {d['title']}**{pin_badge}: {rationale} "
                f"*(Recorded by {decided_by}, {created_at})*"
            )
        reserve = 90 if has_tasks else 0
        d_cap = max(count_tokens("\n\n".join(sections)), effective_target - reserve)
        d_section = _fit_section_lines(
            "### 🏛️ Active Decisions (Accepted)",
            d_items,
            sections,
            max_tokens=d_cap,
            overflow_msg="- *... and {n} more accepted ADR(s) in Tier 2 — call list_decisions()*",
            total_count=total_accepted,
        )
        if d_section:
            sections.append(d_section)

    # 4. Active Tasks & Handoff Baton
    if has_tasks:
        t_items: list[str] = []
        for t in in_progress_tasks:
            ver = t.get("version", 1)
            owner = t.get("assigned_to") or "UNASSIGNED"
            notes = f" — *{t['notes']}*" if t.get("notes") else ""
            t_items.append(
                f"- **[IN PROGRESS]** `{t['id']}` [v{ver}]: {t['title']} (Owner: @{owner}){notes}"
            )
        for t in pending_tasks:
            ver = t.get("version", 1)
            owner = f" (Assigned: @{t['assigned_to']})" if t.get("assigned_to") else ""
            t_items.append(f"- **[PENDING]** `{t['id']}` [v{ver}]: {t['title']}{owner}")
        if completed_tasks:
            t_items.append(f"- *Completed ({len(completed_tasks)} tasks)*")

        t_section = _fit_section_lines(
            "### 📋 Active Tasks",
            t_items,
            sections,
            max_tokens=effective_target,
            overflow_msg="- *... and {n} more task item(s)*",
        )
        if t_section:
            sections.append(t_section)

    # 5. State Health & Governance Warnings (⚠️ Attention Required)
    warnings: list[str] = []
    for t in in_progress_tasks:
        if not t.get("assigned_to"):
            warnings.append(f"Unowned active task: `{t['id']}` has no assigned owner.")

    for t in completed_tasks:
        if not t.get("notes") or not t["notes"].strip():
            warnings.append(f"Unverified completion: `{t['id']}` completed without validation notes.")

    if not board.get("current_milestone"):
        warnings.append("No active milestone defined on project board ('current_milestone').")

    stale_turns = get_staleness_metrics(db_path=db_path)
    if stale_turns >= 6:
        warnings.append(
            f"Possible state drift: {stale_turns} conversation turns recorded after the last board/ADR/task update."
        )

    if warnings and effective_target > 50:
        w_section = _fit_section_lines(
            "### ⚠️ Attention Required",
            [f"- {w}" for w in warnings],
            sections,
            max_tokens=effective_target,
            overflow_msg="- *... and {n} additional warning(s)*",
        )
        if w_section:
            sections.append(w_section)

    card_text = "\n\n".join(sections)
    current_tokens = count_tokens(card_text)

    # 6. Ambient Recent Turns (Tier 4 Snippets - strict budget permitting)
    if current_tokens < effective_target and max_turns > 0:
        recent_turns = get_recent_turns(limit=max_turns, db_path=db_path)
        if recent_turns:
            turn_items: list[str] = []
            for turn in recent_turns:
                source = turn.get("source", "agent")
                role = turn.get("role", "message")
                content = turn.get("content", "").replace("\n", " ").strip()
                if len(content) > 120:
                    content = content[:117] + "..."
                turn_items.append(f"- **{source}** ({role}): {content}")

            r_section = _fit_section_lines(
                "### 🔄 Recent Activity",
                turn_items,
                sections,
                max_tokens=effective_target,
            )
            if r_section:
                card_text = f"{card_text}\n\n{r_section}"

    return card_text


def get_project_summary(db_path: Path | None = None) -> dict[str, Any]:
    """
    Returns a structured health and diagnostics snapshot of the project.
    Used by MCP tools and terminal dashboards for fast status verification.
    """
    board = get_board(db_path)
    decisions = get_decisions(limit=100, db_path=db_path)
    in_progress = get_tasks(status="in_progress", db_path=db_path)
    pending = get_tasks(status="pending", db_path=db_path)
    completed = get_tasks(status="completed", db_path=db_path)
    recent_turns = get_recent_turns(limit=1000, db_path=db_path)

    unowned = [t["id"] for t in in_progress if not t.get("assigned_to")]
    unverified = [t["id"] for t in completed if not (t.get("notes") or "").strip()]

    warnings: list[str] = []
    if unowned:
        warnings.append(f"{len(unowned)} in-progress task(s) unassigned.")
    if unverified:
        warnings.append(f"{len(unverified)} completed task(s) missing validation notes.")
    if not board.get("current_milestone"):
        warnings.append("No active milestone defined.")

    return {
        "goal": board.get("goal", ""),
        "current_milestone": board.get("current_milestone", ""),
        "total_decisions": len(decisions),
        "in_progress_tasks": len(in_progress),
        "pending_tasks": len(pending),
        "completed_tasks": len(completed),
        "total_turns": len(recent_turns),
        "is_healthy": len(unowned) == 0 and len(unverified) == 0,
        "warnings": warnings,
        "unowned_active_tasks": unowned,
        "unverified_completions": unverified,
    }


def sync_and_compile(
    project_cwd: Path | str | None = None,
    db_path: Path | None = None,
    target_tokens: int | None = None,
) -> str:
    """
    Synchronizes fresh turns from local client transcripts (Antigravity & Codex)
    and returns the freshly compiled Tier 1 State Card.
    """
    harvest_antigravity(db_path=db_path)
    harvest_claude_code(db_path=db_path, project_cwd=project_cwd)
    harvest_codex(project_cwd=project_cwd, db_path=db_path)
    return compile_briefing_card(db_path=db_path, target_tokens=target_tokens)


def export_project_state_md(
    output_path: Path,
    db_path: Path | None = None,
) -> Path:
    """
    Opt-in utility to export the compiled briefing card to a static Markdown file
    (e.g., PROJECT_STATE.md or .project-m/STATE.md).
    """
    card = compile_briefing_card(db_path=db_path)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(card, encoding="utf-8")
    return output_path


def export_decisions_md(
    output_path: Path | None = None,
    db_path: Path | None = None,
) -> Path:
    """
    Deterministically exports the Tier 2 ADR ledger to Markdown (default: `<db_dir>/DECISIONS.md`)
    for Git tracking and PR diffs without non-deterministic timestamps.
    """
    target_db = db_path or resolve_db_path()
    target_out = output_path or (target_db.parent / "DECISIONS.md")

    decisions = get_decisions(
        limit=10000,
        status=None,
        newest_first=False,
        pinned_first=True,
        db_path=target_db,
    )

    lines: list[str] = [
        "# Architectural Decision Records (DECISIONS)",
        "",
        "<!-- Auto-generated by Project-M from local SQLite ledger. Do not edit manually. -->",
        "",
    ]

    if not decisions:
        lines.append("*No architectural decisions recorded yet.*")
    else:
        grouped: dict[str, list[dict[str, Any]]] = {}
        for d in decisions:
            status = str(d.get("status", "accepted")).lower()
            grouped.setdefault(status, []).append(d)

        ordered_statuses = ["accepted", "proposed", "superseded", "rejected"]
        for extra in sorted(grouped.keys()):
            if extra not in ordered_statuses:
                ordered_statuses.append(extra)

        for status in ordered_statuses:
            items = grouped.get(status)
            if not items:
                continue
            lines.append(f"## {status.title()}")
            lines.append("")
            for d in items:
                pin_badge = " `[PINNED]`" if d.get("pinned") else ""
                decided_by = d.get("decided_by", "unknown")
                created_at = str(d.get("created_at", ""))[:10]
                lines.append(f"### [{d['id']}] {d['title']}{pin_badge}")
                lines.append(f"- **Decided by**: `{decided_by}` | **Date**: {created_at}")
                lines.append(f"- **Rationale**: {d['rationale']}")
                lines.append("")

    target_out.parent.mkdir(parents=True, exist_ok=True)
    target_out.write_text("\n".join(lines).rstrip() + "\n", encoding="utf-8")
    return target_out