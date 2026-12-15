#!/usr/bin/env python3
"""Walk a coding-agent session's full transcript lineage across compactions and parent sessions.

Stdlib-only. Supports Pi, oh-my-pi (omp), Claude Code, Codex CLI, Gemini CLI, and
Antigravity CLI. Never stops at the latest compaction boundary: resolves the active
session file (via harness env vars or newest cwd match), walks all parent/ancestor
links and every compaction/branch boundary back to turn 1, separates human turns from
automation/wakeups/system messages, and emits a compact chronological exchange digest
for human-expectations-style status reporting.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

PI_ROOT = Path.home() / ".pi" / "agent" / "sessions"
OMP_ROOT = Path.home() / ".omp" / "agent" / "sessions"
CLAUDE_ROOT = Path.home() / ".claude" / "projects"
CODEX_ROOT = Path.home() / ".codex" / "sessions"
GEMINI_ROOT = Path.home() / ".gemini" / "tmp"
GEMINI_PROJECTS = Path.home() / ".gemini" / "projects.json"
ANTIGRAVITY_ROOT = Path.home() / ".gemini" / "antigravity-cli" / "brain"

UUID_RE = re.compile(
    r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b",
    re.IGNORECASE,
)

# Deterministic markers for non-human `role: "user"` entries (aligned with human-expectations).
AUTOMATION_PREFIXES = (
    "<system-reminder>",
    "<task-notification>",
    "<local-command-caveat>",
    "<local-command-stdout>",
    "<command-name>",
    "[Wakeup]",
    "[Scheduled wakeup]",
    "[Background task",
    "(woken by ",
    "The following is a <SYSTEM_MESSAGE>",
)


@dataclass
class CompactionRecord:
    session_id: str
    entry_id: str
    kind: str  # "compaction" | "branch_summary" | "compact_boundary" | "context_compacted"
    timestamp: str
    first_kept_entry_id: str | None
    tokens_before: int | None
    reason: str
    summary_head: str


@dataclass
class TurnRecord:
    session_id: str
    entry_id: str
    line_no: int
    timestamp: str
    origin: str  # "human" | "automation"
    origin_reason: str
    user_text: str
    prior_proposal: str
    reply_text: str
    compaction_era: int


@dataclass
class SessionDigest:
    harness: str
    session_id: str
    file_path: str
    cwd: str
    started_at: str
    ended_at: str
    parent_session: str | None
    total_lines: int
    active_entries: int
    off_branch_entries: int
    compactions: list[CompactionRecord] = field(default_factory=list)
    turns: list[TurnRecord] = field(default_factory=list)
    referenced_sessions: list[str] = field(default_factory=list)
    extra_session_ids: list[str] = field(default_factory=list)


def encode_pi_cwd(cwd: str) -> str:
    clean = cwd.strip("/")
    for ch in ("/", "\\", ":"):
        clean = clean.replace(ch, "-")
    return f"--{clean}--"


def encode_claude_cwd(cwd: str) -> str:
    return re.sub(r"[^A-Za-z0-9-]", "-", cwd)


def extract_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                t = item.get("type")
                if t in ("text", "input_text", "output_text") or (t is None and "text" in item):
                    parts.append(str(item.get("text", "")))
        return "\n".join(p for p in parts if p)
    return ""


def squish(text: str, limit: int) -> str:
    flat = " ".join(text.split())
    if len(flat) <= limit:
        return flat
    return flat[: max(0, limit - 1)].rstrip() + "…"


def get_automation_prefixes() -> tuple[str, ...]:
    env_raw = os.environ.get("SESSION_STATUS_AUTOMATION_PREFIXES", "").strip()
    env_items = tuple(p.strip() for p in env_raw.split(",") if p.strip()) if env_raw else ()
    return AUTOMATION_PREFIXES + env_items


def classify_user_origin(text: str, prev_custom_types: set[str] | None = None) -> tuple[str, str]:
    stripped = text.lstrip()
    for prefix in get_automation_prefixes():
        if stripped.startswith(prefix):
            return "automation", f"prefix:{prefix}"
    if prev_custom_types and "wakeup_fired" in prev_custom_types:
        return "automation", "wakeup_fired"
    return "human", "direct"


def strip_antigravity_wrapper(text: str) -> str:
    """Strip host-injected XML wrappers from Antigravity USER_INPUT steps."""
    m = re.search(r"<USER_REQUEST>(.*?)</USER_REQUEST>", text, re.DOTALL)
    body = m.group(1) if m else text
    body = re.sub(r"<system-instructions>.*?(?:</system-instructions>|$)", "", body, flags=re.DOTALL)
    body = re.sub(r"<conversation-history>.*?(?:</conversation-history>|$)", "", body, flags=re.DOTALL)
    body = body.replace("<USER_REQUEST>", "").replace("</USER_REQUEST>", "")
    return body.strip()


def detect_harness_from_env() -> str | None:
    if os.environ.get("PI_SESSION_FILE") or os.environ.get("PI_SESSION_ID") or os.environ.get("PI_CODING_AGENT") == "true" or os.environ.get("AI_AGENT") == "pi":
        return "pi"
    if os.environ.get("OMP_SESSION_FILE") or os.environ.get("OMP_SESSION_ID") or os.environ.get("AI_AGENT") == "omp":
        return "omp"
    if os.environ.get("CLAUDECODE") or os.environ.get("CLAUDE_CODE_ENTRYPOINT") or os.environ.get("CLAUDE_SESSION_ID"):
        return "claude"
    if os.environ.get("CODEX_THREAD_ID") or os.environ.get("CODEX_CI") or os.environ.get("CODEX_SANDBOX") or os.environ.get("CODEX_MANAGED_BY_NPM"):
        return "codex"
    if os.environ.get("ANTIGRAVITY_CONVERSATION_ID"):
        return "antigravity"
    if os.environ.get("GEMINI_CLI"):
        return "gemini"
    return None


def detect_file_harness(path: Path) -> str:
    s = str(path)
    if path.suffix == ".json":
        return "gemini"
    if ".omp/agent/sessions" in s:
        return "omp"
    if ".pi/agent/sessions" in s:
        return "pi"
    if ".claude/projects" in s:
        return "claude"
    if ".codex/sessions" in s or ".codex/archived_sessions" in s:
        return "codex"
    if "antigravity-cli/brain" in s:
        return "antigravity"
    # Sniff first non-empty JSON line
    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            for _ in range(10):
                line = fh.readline()
                if not line:
                    break
                line = line.strip()
                if not line:
                    continue
                obj = json.loads(line)
                t = obj.get("type")
                if t == "session" and "version" in obj:
                    return "pi"
                if t == "session_meta":
                    return "codex"
                if "step_index" in obj and t in ("USER_INPUT", "PLANNER_RESPONSE", "GENERIC"):
                    return "antigravity"
                if "sessionId" in obj or "parentUuid" in obj or t in ("file-history-snapshot", "permission-mode", "queue-operation"):
                    return "claude"
    except Exception:
        pass
    return "pi"


# ---------------------------------------------------------------------------
# Discovery & resolution across all supported CLIs
# ---------------------------------------------------------------------------

def _search_roots_for_id(session_id: str, roots: list[tuple[str, Path]]) -> tuple[str, Path] | None:
    needle = session_id.lower()
    matches: list[tuple[bool, float, str, Path]] = []
    for harness, root in roots:
        if not root.exists():
            continue
        if harness in ("pi", "omp"):
            patterns = ("*/*.jsonl", "*/*.jsonl.moved")
        elif harness == "claude":
            patterns = ("*/*.jsonl",)
        elif harness == "codex":
            patterns = ("*/*/*/*.jsonl", "*.jsonl")
        elif harness == "gemini":
            patterns = ("*/chats/*.json",)
        elif harness == "antigravity":
            patterns = ("*/.system_generated/logs/transcript.jsonl",)
        else:
            patterns = ("*.jsonl",)
        for pat in patterns:
            for p in root.glob(pat):
                if needle in str(p).lower():
                    try:
                        mt = p.stat().st_mtime
                    except OSError:
                        continue
                    matches.append((p.name.endswith(".moved"), -mt, harness, p))
    if not matches:
        return None
    matches.sort()
    return matches[0][2], matches[0][3]


def _candidates_pi(target_cwd: str, root: Path) -> list[Path]:
    if not root.is_dir():
        return []
    encoded_dir = root / encode_pi_cwd(target_cwd)
    if encoded_dir.is_dir():
        cands = sorted(encoded_dir.glob("*.jsonl"), key=lambda p: p.stat().st_mtime, reverse=True)
        if cands:
            return cands
    cands = []
    for p in root.glob("*/*.jsonl"):
        try:
            with p.open("r", encoding="utf-8", errors="replace") as fh:
                hdr = json.loads(fh.readline())
            if hdr.get("type") == "session" and os.path.realpath(hdr.get("cwd", "")) == target_cwd:
                cands.append(p)
        except Exception:
            continue
    cands.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    return cands


def _candidates_claude(target_cwd: str, root: Path) -> list[Path]:
    if not root.is_dir():
        return []
    enc = root / encode_claude_cwd(target_cwd)
    if enc.is_dir():
        cands = sorted(enc.glob("*.jsonl"), key=lambda p: p.stat().st_mtime, reverse=True)
        if cands:
            return cands
    cands = []
    for p in sorted(root.glob("*/*.jsonl"), key=lambda x: x.stat().st_mtime, reverse=True)[:120]:
        try:
            with p.open("r", encoding="utf-8", errors="replace") as fh:
                for _ in range(15):
                    raw = fh.readline()
                    if not raw:
                        break
                    obj = json.loads(raw)
                    c = obj.get("cwd")
                    if c:
                        if os.path.realpath(c) == target_cwd:
                            cands.append(p)
                        break
        except Exception:
            continue
    return cands


def _candidates_codex(target_cwd: str, root: Path) -> list[Path]:
    if not root.is_dir():
        return []
    files = sorted(root.glob("*/*/*/*.jsonl"), key=lambda p: p.stat().st_mtime, reverse=True)
    cands: list[Path] = []
    for p in files[:200]:
        try:
            with p.open("r", encoding="utf-8", errors="replace") as fh:
                first = fh.readline()
            if not first:
                continue
            obj = json.loads(first)
            if obj.get("type") == "session_meta":
                c = (obj.get("payload") or {}).get("cwd", "")
                if c and os.path.realpath(c) == target_cwd:
                    cands.append(p)
        except Exception:
            continue
    return cands


def _candidates_gemini(target_cwd: str, root: Path, projects_file: Path = GEMINI_PROJECTS) -> list[Path]:
    if not root.is_dir():
        return []
    slugs: list[str] = []
    if projects_file.is_file():
        try:
            pmap = json.loads(projects_file.read_text(encoding="utf-8")).get("projects") or {}
            for k, v in pmap.items():
                if os.path.realpath(k) == target_cwd:
                    slugs.append(str(v))
        except Exception:
            pass
    slugs.append(hashlib.sha256(target_cwd.encode("utf-8")).hexdigest())
    cands: list[Path] = []
    for slug in slugs:
        chats = root / slug / "chats"
        if chats.is_dir():
            cands.extend(chats.glob("*.json"))
    cands.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    return cands


def _is_pi_acp_antigravity(path: Path) -> bool:
    """True when an Antigravity brain is an ACP child spawned by Pi rather than a standalone session."""
    try:
        return "Instructions from Pi, the host application" in path.read_text(encoding="utf-8", errors="replace")[:2048]
    except Exception:
        return False


def _candidates_antigravity(target_cwd: str, root: Path) -> list[Path]:
    if not root.is_dir():
        return []
    files = sorted(
        root.glob("*/.system_generated/logs/transcript.jsonl"),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    cands: list[Path] = []
    for p in files[:50]:
        try:
            head = p.read_text(encoding="utf-8", errors="replace")[:8192]
            if target_cwd in head:
                cands.append(p)
        except Exception:
            continue
    return cands


def default_roots() -> list[tuple[str, Path]]:
    return [
        ("pi", PI_ROOT),
        ("omp", OMP_ROOT),
        ("claude", CLAUDE_ROOT),
        ("codex", CODEX_ROOT),
        ("gemini", GEMINI_ROOT),
        ("antigravity", ANTIGRAVITY_ROOT),
    ]


def resolve_session(
    explicit: str | None,
    cwd: str | None,
    harness_opt: str = "auto",
    roots: list[tuple[str, Path]] | None = None,
) -> tuple[str, Path, list[str]]:
    notes: list[str] = []
    all_roots = roots if roots is not None else default_roots()

    if explicit:
        p = Path(explicit).expanduser()
        if p.exists():
            h = harness_opt if harness_opt != "auto" else detect_file_harness(p)
            return h, p, notes
        moved = Path(f"{p}.moved")
        if moved.exists():
            h = harness_opt if harness_opt != "auto" else detect_file_harness(moved)
            notes.append(f"Resolved moved session file: {moved}")
            return h, moved, notes
        search_roots = [r for r in all_roots if harness_opt == "auto" or r[0] == harness_opt]
        found = _search_roots_for_id(explicit, search_roots)
        if found:
            return found[0], found[1], notes
        raise FileNotFoundError(f"Session not found: {explicit}")

    harness = harness_opt if harness_opt != "auto" else detect_harness_from_env()

    # Fast env-var resolution when running inside a CLI
    env_file = os.environ.get("PI_SESSION_FILE", "").strip() or os.environ.get("OMP_SESSION_FILE", "").strip()
    if env_file and harness in (None, "pi", "omp"):
        p = Path(env_file).expanduser()
        if p.exists():
            return (harness or detect_file_harness(p)), p, notes
        notes.append(f"Session file env var set to missing path ({env_file}); falling back.")

    for env_key, env_harness in (
        ("PI_SESSION_ID", "pi"),
        ("OMP_SESSION_ID", "omp"),
        ("CLAUDE_SESSION_ID", "claude"),
        ("CODEX_THREAD_ID", "codex"),
        ("ANTIGRAVITY_CONVERSATION_ID", "antigravity"),
    ):
        val = os.environ.get(env_key, "").strip()
        if val and harness in (None, env_harness):
            found = _search_roots_for_id(val, [r for r in all_roots if r[0] == env_harness])
            if found:
                return found[0], found[1], notes
            notes.append(f"{env_key}={val} not found on disk; falling back to cwd lookup.")

    target_cwd = os.path.realpath(cwd or os.getcwd())
    root_map = dict(all_roots)
    finders = {
        "pi": lambda: _candidates_pi(target_cwd, root_map.get("pi", PI_ROOT)),
        "omp": lambda: _candidates_pi(target_cwd, root_map.get("omp", OMP_ROOT)),
        "claude": lambda: _candidates_claude(target_cwd, root_map.get("claude", CLAUDE_ROOT)),
        "codex": lambda: _candidates_codex(target_cwd, root_map.get("codex", CODEX_ROOT)),
        "gemini": lambda: _candidates_gemini(target_cwd, root_map.get("gemini", GEMINI_ROOT)),
        "antigravity": lambda: _candidates_antigravity(target_cwd, root_map.get("antigravity", ANTIGRAVITY_ROOT)),
    }

    if harness in finders:
        cands = finders[harness]()
        if cands:
            if len(cands) > 1:
                newest_m = cands[0].stat().st_mtime
                peers = [c.name for c in cands[1:4] if newest_m - c.stat().st_mtime < 600]
                if peers:
                    notes.append(
                        f"Selected newest {harness} session {cands[0].name} "
                        f"(active sibling(s) within 10m: {', '.join(peers)} — pass --session to override)."
                    )
            return harness, cands[0], notes
        if harness_opt != "auto":
            raise FileNotFoundError(f"No {harness} session found for cwd={target_cwd}. Pass --session <path-or-id>.")

    # Auto across every supported CLI: pick the freshest session matching target_cwd.
    # Ignore Antigravity ACP child brains spawned by Pi when Pi's own master session exists.
    ranked: list[tuple[float, str, Path]] = []
    by_harness: dict[str, list[Path]] = {}
    for h_name, fn in finders.items():
        cands = fn()
        if cands:
            by_harness[h_name] = cands
    has_pi = "pi" in by_harness or "omp" in by_harness
    for h_name, cands in by_harness.items():
        if h_name == "antigravity" and has_pi:
            cands = [p for p in cands if not _is_pi_acp_antigravity(p)]
            if not cands:
                continue
        ranked.append((cands[0].stat().st_mtime, h_name, cands[0]))
    if not ranked:
        raise FileNotFoundError(
            f"No session transcript found for cwd={target_cwd} across Pi/omp/Claude/Codex/Gemini/Antigravity. "
            "Pass --session <path-or-id>."
        )
    ranked.sort(reverse=True)
    best_m, best_h, best_p = ranked[0]
    other_recent = [f"{h}:{p.name}" for m, h, p in ranked[1:] if best_m - m < 600]
    if other_recent:
        notes.append(
            f"Auto-selected freshest transcript ({best_h}: {best_p.name}); "
            f"other CLI session(s) active within 10m: {', '.join(other_recent)} — pass --harness or --session to switch."
        )
    return best_h, best_p, notes


# ---------------------------------------------------------------------------
# Per-CLI transcript parsers (all normalize to SessionDigest)
# ---------------------------------------------------------------------------

def parse_pi_session(
    path: Path,
    harness: str = "pi",
    max_user_chars: int = 240,
    max_reply_chars: int = 240,
    max_proposal_chars: int = 160,
) -> SessionDigest:
    header: dict[str, Any] = {}
    entries: list[tuple[int, dict[str, Any]]] = []
    by_id: dict[str, tuple[int, dict[str, Any]]] = {}
    compaction_attr: dict[str, str] = {}

    with path.open("r", encoding="utf-8", errors="replace") as fh:
        for line_no, raw in enumerate(fh, 1):
            raw = raw.strip()
            if not raw:
                continue
            try:
                obj = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if line_no == 1 and obj.get("type") == "session":
                header = obj
                continue
            eid = obj.get("id")
            entries.append((line_no, obj))
            if isinstance(eid, str):
                by_id[eid] = (line_no, obj)
            if obj.get("type") == "custom" and obj.get("customType") == "compaction-attribution":
                pid = obj.get("parentId")
                data = obj.get("data") or {}
                reason = data.get("by") or data.get("reason") or "compaction"
                if isinstance(pid, str):
                    compaction_attr[pid] = str(reason)

    active_ids: set[str] = set()
    active_chain: list[tuple[int, dict[str, Any]]] = []
    if by_id:
        leaf_id: str | None = None
        for _, obj in reversed(entries):
            if isinstance(obj.get("id"), str) and obj.get("type") != "usage":
                leaf_id = obj["id"]
                break
        seen: set[str] = set()
        cur = leaf_id
        while cur and cur not in seen and cur in by_id:
            seen.add(cur)
            active_chain.append(by_id[cur])
            cur = by_id[cur][1].get("parentId")
        active_chain.reverse()
        active_ids = seen
    else:
        active_chain = entries

    session_id = str(header.get("id") or path.stem)
    started_at = str(header.get("timestamp") or (active_chain[0][1].get("timestamp", "") if active_chain else ""))
    ended_at = str(active_chain[-1][1].get("timestamp", "") if active_chain else started_at)
    off_branch = sum(1 for _, o in entries if isinstance(o.get("id"), str) and o["id"] not in active_ids and o.get("type") != "usage")

    compactions: list[CompactionRecord] = []
    turns: list[TurnRecord] = []
    referenced: set[str] = set()
    era = 0
    last_assistant_text = ""
    pending_custom_types: set[str] = set()
    current_turn: TurnRecord | None = None

    for line_no, obj in active_chain:
        etype = obj.get("type")
        eid = str(obj.get("id") or f"L{line_no}")
        ts = str(obj.get("timestamp") or "")[:19]

        if etype == "custom":
            ct = obj.get("customType")
            if isinstance(ct, str):
                pending_custom_types.add(ct)
            continue

        if etype in ("compaction", "branch_summary"):
            era += 1
            summary = str(obj.get("summary") or "")
            for m in UUID_RE.findall(summary):
                if m.lower() != session_id.lower():
                    referenced.add(m.lower())
            compactions.append(
                CompactionRecord(
                    session_id=session_id,
                    entry_id=eid,
                    kind=etype,
                    timestamp=ts,
                    first_kept_entry_id=obj.get("firstKeptEntryId") or obj.get("fromId"),
                    tokens_before=obj.get("tokensBefore"),
                    reason=compaction_attr.get(eid, "branch" if etype == "branch_summary" else "compaction"),
                    summary_head=squish(summary, 220),
                )
            )
            pending_custom_types.clear()
            continue

        if etype != "message":
            continue

        msg = obj.get("message") or {}
        role = msg.get("role")
        text = extract_text(msg.get("content"))
        if role == "user":
            if not text.strip():
                continue
            origin, origin_reason = classify_user_origin(text, pending_custom_types)
            pending_custom_types.clear()
            for m in UUID_RE.findall(text):
                if m.lower() != session_id.lower():
                    referenced.add(m.lower())
            turn = TurnRecord(
                session_id=session_id,
                entry_id=eid,
                line_no=line_no,
                timestamp=ts,
                origin=origin,
                origin_reason=origin_reason,
                user_text=squish(text, max_user_chars),
                prior_proposal=squish(last_assistant_text, max_proposal_chars) if origin == "human" else "",
                reply_text="",
                compaction_era=era,
            )
            turns.append(turn)
            current_turn = turn
        elif role == "assistant":
            clean = text.strip()
            if clean:
                last_assistant_text = clean
                if current_turn is not None:
                    current_turn.reply_text = squish(clean, max_reply_chars)

    return SessionDigest(
        harness=harness,
        session_id=session_id,
        file_path=str(path),
        cwd=str(header.get("cwd") or ""),
        started_at=started_at[:19],
        ended_at=ended_at[:19],
        parent_session=header.get("parentSession"),
        total_lines=len(entries) + (1 if header else 0),
        active_entries=len(active_chain),
        off_branch_entries=off_branch,
        compactions=compactions,
        turns=turns,
        referenced_sessions=sorted(referenced),
    )


def parse_claude_session(
    path: Path,
    max_user_chars: int = 240,
    max_reply_chars: int = 240,
    max_proposal_chars: int = 160,
) -> SessionDigest:
    entries: list[tuple[int, dict[str, Any]]] = []
    by_uuid: dict[str, tuple[int, dict[str, Any]]] = {}
    session_ids: list[str] = []
    cwd = ""
    total_lines = 0

    with path.open("r", encoding="utf-8", errors="replace") as fh:
        for line_no, raw in enumerate(fh, 1):
            total_lines += 1
            raw = raw.strip()
            if not raw:
                continue
            try:
                obj = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if obj.get("isSidechain"):
                continue
            sid = obj.get("sessionId")
            if isinstance(sid, str) and sid not in session_ids:
                session_ids.append(sid)
            if not cwd and isinstance(obj.get("cwd"), str):
                cwd = obj["cwd"]
            u = obj.get("uuid")
            if isinstance(u, str):
                entries.append((line_no, obj))
                by_uuid[u] = (line_no, obj)

    # Walk active branch from latest uuid back to turn 1.
    # Bridge compact_boundary via logicalParentUuid; if Claude Code points logicalParentUuid
    # at an unwritten/pruned UUID, resume from the latest entry immediately before the boundary.
    active_ids: set[str] = set()
    active_chain: list[tuple[int, dict[str, Any]]] = []
    if by_uuid:
        pos_by_uuid = {o["uuid"]: idx for idx, (_, o) in enumerate(entries)}
        leaf_uuid = entries[-1][1]["uuid"]
        seen: set[str] = set()
        cur: str | None = leaf_uuid
        while cur and cur not in seen and cur in by_uuid:
            seen.add(cur)
            ln, o = by_uuid[cur]
            active_chain.append((ln, o))
            nxt = o.get("parentUuid") or o.get("logicalParentUuid")
            if nxt and nxt in by_uuid:
                cur = nxt
            elif o.get("type") == "system" and o.get("subtype") == "compact_boundary":
                idx = pos_by_uuid[cur]
                cur = entries[idx - 1][1]["uuid"] if idx > 0 else None
            else:
                cur = None
        active_chain.reverse()
        active_ids = seen
    else:
        active_chain = entries

    session_id = session_ids[-1] if session_ids else path.stem
    extra_sids = [s for s in session_ids if s != session_id]
    started_at = str(active_chain[0][1].get("timestamp", "") if active_chain else "")
    ended_at = str(active_chain[-1][1].get("timestamp", "") if active_chain else started_at)
    off_branch = sum(1 for _, o in entries if o.get("uuid") not in active_ids)

    compactions: list[CompactionRecord] = []
    turns: list[TurnRecord] = []
    referenced: set[str] = set()
    era = 0
    last_assistant_text = ""
    current_turn: TurnRecord | None = None

    for line_no, obj in active_chain:
        etype = obj.get("type")
        uid = str(obj.get("uuid") or f"L{line_no}")
        ts = str(obj.get("timestamp") or "")[:19]

        if etype == "system" and obj.get("subtype") == "compact_boundary":
            era += 1
            meta = obj.get("compactMetadata") or {}
            compactions.append(
                CompactionRecord(
                    session_id=session_id,
                    entry_id=uid[:8],
                    kind="compact_boundary",
                    timestamp=ts,
                    first_kept_entry_id=(meta.get("preservedSegment") or {}).get("headUuid"),
                    tokens_before=meta.get("preTokens"),
                    reason=str(meta.get("trigger") or "compact"),
                    summary_head="",
                )
            )
            continue

        if etype == "user" and obj.get("isCompactSummary"):
            summary = extract_text((obj.get("message") or {}).get("content"))
            for m in UUID_RE.findall(summary):
                if m.lower() != session_id.lower():
                    referenced.add(m.lower())
            if compactions and not compactions[-1].summary_head:
                compactions[-1].summary_head = squish(summary, 220)
            else:
                era += 1
                compactions.append(
                    CompactionRecord(
                        session_id=session_id,
                        entry_id=uid[:8],
                        kind="compact_boundary",
                        timestamp=ts,
                        first_kept_entry_id=None,
                        tokens_before=None,
                        reason="compact_summary",
                        summary_head=squish(summary, 220),
                    )
                )
            continue

        if etype == "user":
            if obj.get("isMeta"):
                continue
            text = extract_text((obj.get("message") or {}).get("content"))
            if not text.strip():
                continue
            origin, origin_reason = classify_user_origin(text)
            for m in UUID_RE.findall(text):
                if m.lower() != session_id.lower():
                    referenced.add(m.lower())
            turn = TurnRecord(
                session_id=session_id,
                entry_id=uid[:8],
                line_no=line_no,
                timestamp=ts,
                origin=origin,
                origin_reason=origin_reason,
                user_text=squish(text, max_user_chars),
                prior_proposal=squish(last_assistant_text, max_proposal_chars) if origin == "human" else "",
                reply_text="",
                compaction_era=era,
            )
            turns.append(turn)
            current_turn = turn
        elif etype == "assistant":
            clean = extract_text((obj.get("message") or {}).get("content")).strip()
            if clean:
                last_assistant_text = clean
                if current_turn is not None:
                    current_turn.reply_text = squish(clean, max_reply_chars)

    # If the oldest active entry points to a parent UUID not in this file, look up the sibling session file.
    claude_parent: str | None = None
    if active_chain:
        root_obj = active_chain[0][1]
        root_parent = root_obj.get("parentUuid") or root_obj.get("logicalParentUuid")
        if isinstance(root_parent, str) and root_parent not in by_uuid and path.parent.is_dir():
            needle_a = f'"uuid":"{root_parent}"'
            needle_b = f'"uuid": "{root_parent}"'
            for sib in sorted(path.parent.glob("*.jsonl"), key=lambda p: p.stat().st_mtime, reverse=True):
                if sib.resolve() == path.resolve():
                    continue
                try:
                    with sib.open("r", encoding="utf-8", errors="replace") as sf:
                        for raw in sf:
                            if needle_a in raw or needle_b in raw:
                                claude_parent = str(sib)
                                break
                except OSError:
                    continue
                if claude_parent:
                    break

    return SessionDigest(
        harness="claude",
        session_id=session_id,
        file_path=str(path),
        cwd=cwd,
        started_at=started_at[:19],
        ended_at=ended_at[:19],
        parent_session=claude_parent,
        total_lines=total_lines,
        active_entries=len(active_chain),
        off_branch_entries=off_branch,
        compactions=compactions,
        turns=turns,
        referenced_sessions=sorted(referenced),
        extra_session_ids=extra_sids,
    )


def parse_codex_session(
    path: Path,
    max_user_chars: int = 240,
    max_reply_chars: int = 240,
    max_proposal_chars: int = 160,
) -> SessionDigest:
    session_id = path.stem
    cwd = ""
    started_at = ""
    ended_at = ""
    total_lines = 0
    compactions: list[CompactionRecord] = []
    turns: list[TurnRecord] = []
    fallback_turns: list[TurnRecord] = []
    referenced: set[str] = set()

    era = 0
    last_assistant_text = ""
    current_turn: TurnRecord | None = None
    last_fb_assistant = ""
    current_fb_turn: TurnRecord | None = None
    last_compaction_line = -99

    # Stream line-by-line (Codex rollouts can be hundreds of MB).
    with path.open("r", encoding="utf-8", errors="replace") as fh:
        for line_no, raw in enumerate(fh, 1):
            total_lines += 1
            raw = raw.strip()
            if not raw:
                continue
            try:
                obj = json.loads(raw)
            except json.JSONDecodeError:
                continue
            ts = str(obj.get("timestamp") or "")[:19]
            if ts:
                if not started_at:
                    started_at = ts
                ended_at = ts
            etype = obj.get("type")
            payload = obj.get("payload") if isinstance(obj.get("payload"), dict) else {}

            if etype == "session_meta":
                session_id = str(payload.get("id") or payload.get("session_id") or session_id)
                cwd = str(payload.get("cwd") or cwd)
                if payload.get("timestamp"):
                    started_at = str(payload["timestamp"])[:19]
                continue

            if etype == "compacted":
                era += 1
                last_compaction_line = line_no
                msg = str(payload.get("message") or "")
                if not msg and isinstance(payload.get("replacement_history"), list):
                    msg = f"replacement_history ({len(payload['replacement_history'])} items)"
                compactions.append(
                    CompactionRecord(
                        session_id=session_id,
                        entry_id=f"L{line_no}",
                        kind="compacted",
                        timestamp=ts,
                        first_kept_entry_id=None,
                        tokens_before=None,
                        reason="codex-compacted",
                        summary_head=squish(msg, 220),
                    )
                )
                continue

            if etype == "event_msg":
                pt = payload.get("type")
                if pt == "context_compacted":
                    if line_no - last_compaction_line > 5:
                        era += 1
                        compactions.append(
                            CompactionRecord(
                                session_id=session_id,
                                entry_id=f"L{line_no}",
                                kind="context_compacted",
                                timestamp=ts,
                                first_kept_entry_id=None,
                                tokens_before=None,
                                reason="context_compacted",
                                summary_head="",
                            )
                        )
                    continue
                if pt == "user_message":
                    text = str(payload.get("message") or "")
                    if not text.strip():
                        continue
                    origin, origin_reason = classify_user_origin(text)
                    for m in UUID_RE.findall(text):
                        if m.lower() != session_id.lower():
                            referenced.add(m.lower())
                    turn = TurnRecord(
                        session_id=session_id,
                        entry_id=f"L{line_no}",
                        line_no=line_no,
                        timestamp=ts,
                        origin=origin,
                        origin_reason=origin_reason,
                        user_text=squish(text, max_user_chars),
                        prior_proposal=squish(last_assistant_text, max_proposal_chars) if origin == "human" else "",
                        reply_text="",
                        compaction_era=era,
                    )
                    turns.append(turn)
                    current_turn = turn
                elif pt == "agent_message":
                    clean = str(payload.get("message") or "").strip()
                    if clean:
                        last_assistant_text = clean
                        if current_turn is not None:
                            current_turn.reply_text = squish(clean, max_reply_chars)
                continue

            if etype == "response_item" and payload.get("type") == "message" and not turns:
                role = payload.get("role")
                text = extract_text(payload.get("content"))
                if role == "user" and text.strip():
                    origin, origin_reason = classify_user_origin(text)
                    t = TurnRecord(
                        session_id=session_id,
                        entry_id=f"L{line_no}",
                        line_no=line_no,
                        timestamp=ts,
                        origin=origin,
                        origin_reason=origin_reason,
                        user_text=squish(text, max_user_chars),
                        prior_proposal=squish(last_fb_assistant, max_proposal_chars) if origin == "human" else "",
                        reply_text="",
                        compaction_era=era,
                    )
                    fallback_turns.append(t)
                    current_fb_turn = t
                elif role == "assistant" and text.strip():
                    last_fb_assistant = text.strip()
                    if current_fb_turn is not None:
                        current_fb_turn.reply_text = squish(last_fb_assistant, max_reply_chars)

    chosen_turns = turns if turns else fallback_turns
    return SessionDigest(
        harness="codex",
        session_id=session_id,
        file_path=str(path),
        cwd=cwd,
        started_at=started_at,
        ended_at=ended_at or started_at,
        parent_session=None,
        total_lines=total_lines,
        active_entries=total_lines,
        off_branch_entries=0,
        compactions=compactions,
        turns=chosen_turns,
        referenced_sessions=sorted(referenced),
    )


def parse_gemini_session(
    path: Path,
    max_user_chars: int = 240,
    max_reply_chars: int = 240,
    max_proposal_chars: int = 160,
) -> SessionDigest:
    data = json.loads(path.read_text(encoding="utf-8", errors="replace"))
    session_id = str(data.get("sessionId") or path.stem)
    started_at = str(data.get("startTime") or "")[:19]
    ended_at = str(data.get("lastUpdated") or started_at)[:19]
    msgs = data.get("messages") or []

    turns: list[TurnRecord] = []
    referenced: set[str] = set()
    last_assistant_text = ""
    current_turn: TurnRecord | None = None

    for idx, m in enumerate(msgs, 1):
        mtype = m.get("type")
        eid = str(m.get("id") or f"M{idx}")[:8]
        ts = str(m.get("timestamp") or "")[:19]
        text = extract_text(m.get("content"))
        if mtype == "user" and text.strip():
            origin, origin_reason = classify_user_origin(text)
            for u in UUID_RE.findall(text):
                if u.lower() != session_id.lower():
                    referenced.add(u.lower())
            turn = TurnRecord(
                session_id=session_id,
                entry_id=eid,
                line_no=idx,
                timestamp=ts,
                origin=origin,
                origin_reason=origin_reason,
                user_text=squish(text, max_user_chars),
                prior_proposal=squish(last_assistant_text, max_proposal_chars) if origin == "human" else "",
                reply_text="",
                compaction_era=0,
            )
            turns.append(turn)
            current_turn = turn
        elif mtype == "gemini" and text.strip():
            last_assistant_text = text.strip()
            if current_turn is not None:
                current_turn.reply_text = squish(last_assistant_text, max_reply_chars)

    return SessionDigest(
        harness="gemini",
        session_id=session_id,
        file_path=str(path),
        cwd="",
        started_at=started_at,
        ended_at=ended_at,
        parent_session=None,
        total_lines=len(msgs),
        active_entries=len(msgs),
        off_branch_entries=0,
        compactions=[],
        turns=turns,
        referenced_sessions=sorted(referenced),
    )


def parse_antigravity_session(
    path: Path,
    max_user_chars: int = 240,
    max_reply_chars: int = 240,
    max_proposal_chars: int = 160,
) -> SessionDigest:
    conv_id = path.parent.parent.parent.name if path.parent.name == "logs" else path.stem
    started_at = ""
    ended_at = ""
    total_lines = 0
    turns: list[TurnRecord] = []
    compactions: list[CompactionRecord] = []
    referenced: set[str] = set()
    era = 0
    last_assistant_text = ""
    current_turn: TurnRecord | None = None

    with path.open("r", encoding="utf-8", errors="replace") as fh:
        for line_no, raw in enumerate(fh, 1):
            total_lines += 1
            raw = raw.strip()
            if not raw:
                continue
            try:
                obj = json.loads(raw)
            except json.JSONDecodeError:
                continue
            ts = str(obj.get("created_at") or "")[:19]
            if ts:
                if not started_at:
                    started_at = ts
                ended_at = ts
            etype = obj.get("type")
            eid = f"S{obj.get('step_index', line_no)}"

            if etype in ("CHECKPOINT", "COMPACTION"):
                era += 1
                compactions.append(
                    CompactionRecord(
                        session_id=conv_id,
                        entry_id=eid,
                        kind=str(etype).lower(),
                        timestamp=ts,
                        first_kept_entry_id=None,
                        tokens_before=None,
                        reason=str(etype).lower(),
                        summary_head=squish(str(obj.get("content") or obj.get("summary") or ""), 220),
                    )
                )
                continue

            if etype == "USER_INPUT":
                raw_content = str(obj.get("content") or "")
                # If transcript.jsonl truncated USER_INPUT mid-wrapper, pull that single line from transcript_full.jsonl.
                if "content" in str(obj.get("truncated_fields") or ""):
                    full_p = path.with_name("transcript_full.jsonl")
                    if full_p.exists():
                        with full_p.open("r", encoding="utf-8", errors="replace") as ff:
                            for fln, fraw in enumerate(ff, 1):
                                if fln == line_no:
                                    try:
                                        raw_content = str(json.loads(fraw).get("content") or raw_content)
                                    except json.JSONDecodeError:
                                        pass
                                    break
                text = strip_antigravity_wrapper(raw_content)
                if not text:
                    continue
                origin, origin_reason = classify_user_origin(text)
                for u in UUID_RE.findall(text):
                    if u.lower() != conv_id.lower():
                        referenced.add(u.lower())
                turn = TurnRecord(
                    session_id=conv_id,
                    entry_id=eid,
                    line_no=line_no,
                    timestamp=ts,
                    origin=origin,
                    origin_reason=origin_reason,
                    user_text=squish(text, max_user_chars),
                    prior_proposal=squish(last_assistant_text, max_proposal_chars) if origin == "human" else "",
                    reply_text="",
                    compaction_era=era,
                )
                turns.append(turn)
                current_turn = turn
            elif etype == "PLANNER_RESPONSE":
                clean = str(obj.get("response") or obj.get("content") or "").strip()
                if clean:
                    last_assistant_text = clean
                    if current_turn is not None:
                        current_turn.reply_text = squish(clean, max_reply_chars)

    return SessionDigest(
        harness="antigravity",
        session_id=conv_id,
        file_path=str(path),
        cwd="",
        started_at=started_at,
        ended_at=ended_at or started_at,
        parent_session=None,
        total_lines=total_lines,
        active_entries=total_lines,
        off_branch_entries=0,
        compactions=compactions,
        turns=turns,
        referenced_sessions=sorted(referenced),
    )


def parse_session(
    harness: str,
    path: Path,
    max_user_chars: int = 240,
    max_reply_chars: int = 240,
) -> SessionDigest:
    if harness in ("pi", "omp"):
        return parse_pi_session(path, harness=harness, max_user_chars=max_user_chars, max_reply_chars=max_reply_chars)
    if harness == "claude":
        return parse_claude_session(path, max_user_chars=max_user_chars, max_reply_chars=max_reply_chars)
    if harness == "codex":
        return parse_codex_session(path, max_user_chars=max_user_chars, max_reply_chars=max_reply_chars)
    if harness == "gemini":
        return parse_gemini_session(path, max_user_chars=max_user_chars, max_reply_chars=max_reply_chars)
    if harness == "antigravity":
        return parse_antigravity_session(path, max_user_chars=max_user_chars, max_reply_chars=max_reply_chars)
    raise ValueError(f"Unsupported harness: {harness}")


def resolve_parent_path(parent_ref: str, harness: str, roots: list[tuple[str, Path]]) -> tuple[str, Path] | None:
    p = Path(parent_ref).expanduser()
    if p.exists():
        return detect_file_harness(p), p
    moved = Path(f"{p}.moved")
    if moved.exists():
        return detect_file_harness(moved), moved
    m = UUID_RE.search(parent_ref)
    if m:
        same = [r for r in roots if r[0] == harness]
        return _search_roots_for_id(m.group(0), same) or _search_roots_for_id(m.group(0), roots)
    return None


def walk_lineage(
    harness: str,
    start_path: Path,
    roots: list[tuple[str, Path]] | None = None,
    follow_refs: bool = False,
    max_user_chars: int = 240,
    max_reply_chars: int = 240,
) -> tuple[list[SessionDigest], list[str]]:
    all_roots = roots if roots is not None else default_roots()
    visited: set[str] = set()
    chain: list[SessionDigest] = []
    warnings: list[str] = []

    cur: tuple[str, Path] | None = (harness, start_path)
    while cur is not None:
        cur_h, cur_p = cur
        key = str(cur_p.resolve())
        if key in visited:
            warnings.append(f"Cycle detected at {cur_p}; stopping parent walk.")
            break
        visited.add(key)
        digest = parse_session(cur_h, cur_p, max_user_chars=max_user_chars, max_reply_chars=max_reply_chars)
        chain.append(digest)
        if digest.parent_session:
            nxt = resolve_parent_path(digest.parent_session, cur_h, all_roots)
            if nxt is None:
                warnings.append(f"Missing parentSession file: {digest.parent_session}")
                break
            cur = nxt
        else:
            cur = None

    chain.reverse()  # oldest ancestor -> current session

    if follow_refs:
        extra: list[SessionDigest] = []
        known_ids = {s.session_id.lower() for s in chain}
        for s in list(chain):
            for ref in s.referenced_sessions:
                if ref in known_ids:
                    continue
                found = _search_roots_for_id(ref, all_roots)
                if found and str(found[1].resolve()) not in visited:
                    visited.add(str(found[1].resolve()))
                    known_ids.add(ref)
                    extra.append(
                        parse_session(found[0], found[1], max_user_chars=max_user_chars, max_reply_chars=max_reply_chars)
                    )
        if extra:
            extra.sort(key=lambda d: d.started_at)
            chain = extra + chain

    return chain, warnings


def lookup_entry(chain: list[SessionDigest], ref: str) -> str:
    if ":" in ref:
        sess_pref, eid = ref.split(":", 1)
    else:
        sess_pref, eid = "", ref
    for d in chain:
        if sess_pref and not d.session_id.lower().startswith(sess_pref.lower()):
            continue
        p = Path(d.file_path)
        if d.harness == "gemini":
            data = json.loads(p.read_text(encoding="utf-8", errors="replace"))
            for idx, m in enumerate(data.get("messages") or [], 1):
                mid = str(m.get("id") or f"M{idx}")
                if mid == eid or mid.startswith(eid) or f"M{idx}" == eid:
                    return json.dumps(
                        {
                            "harness": d.harness,
                            "session_id": d.session_id,
                            "file": d.file_path,
                            "index": idx,
                            "type": m.get("type"),
                            "timestamp": m.get("timestamp"),
                            "text": extract_text(m.get("content")),
                        },
                        indent=2,
                        ensure_ascii=False,
                    )
            continue

        # Antigravity: prefer transcript_full.jsonl when available for untruncated drill-down.
        read_path = p
        if d.harness == "antigravity":
            full_p = p.with_name("transcript_full.jsonl")
            if full_p.exists():
                read_path = full_p

        with read_path.open("r", encoding="utf-8", errors="replace") as fh:
            for line_no, raw in enumerate(fh, 1):
                try:
                    obj = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                uid = str(obj.get("id") or obj.get("uuid") or "")
                step_id = f"S{obj.get('step_index')}" if "step_index" in obj else ""
                if uid == eid or (uid and uid.startswith(eid) and len(eid) >= 6) or f"L{line_no}" == eid or (step_id and step_id == eid):
                    payload = obj.get("payload") if isinstance(obj.get("payload"), dict) else {}
                    text = (
                        extract_text((obj.get("message") or {}).get("content"))
                        or str(payload.get("message") or "")
                        or extract_text(payload.get("content"))
                        or str(obj.get("summary") or "")
                        or str(obj.get("response") or "")
                        or (strip_antigravity_wrapper(str(obj.get("content") or "")) if d.harness == "antigravity" else str(obj.get("content") or ""))
                    )
                    return json.dumps(
                        {
                            "harness": d.harness,
                            "session_id": d.session_id,
                            "file": str(read_path),
                            "line": line_no,
                            "type": obj.get("type"),
                            "timestamp": obj.get("timestamp") or obj.get("created_at"),
                            "role": (obj.get("message") or {}).get("role") or payload.get("role"),
                            "text": text,
                        },
                        indent=2,
                        ensure_ascii=False,
                    )
    raise LookupError(f"Entry {ref!r} not found in session lineage.")


def _build_era_blocks(
    chain: list[SessionDigest],
    include_automation: bool = False,
) -> list[tuple[int, str, str, int, list[str]]]:
    """Group turns across the whole lineage into global era blocks: (era_idx, sid8, harness, human_cnt, lines)."""
    blocks: list[tuple[int, str, str, int, list[str]]] = []
    era_idx = 0
    for s in chain:
        sid8 = s.session_id[:8]
        grouped: dict[int, list[TurnRecord]] = {}
        for t in s.turns:
            if t.origin != "human" and not include_automation:
                continue
            grouped.setdefault(t.compaction_era, []).append(t)
        for local_era in sorted(grouped):
            turns = grouped[local_era]
            lines = [f"\n### Era {era_idx} — Session `{sid8}` ({s.harness}, local era {local_era})"]
            h_cnt = 0
            for t in turns:
                if t.origin == "human":
                    h_cnt += 1
                tag = "" if t.origin == "human" else f" [{t.origin}:{t.origin_reason}]"
                lines.append(f"- `{sid8}:{t.entry_id}` [{t.timestamp}]{tag} **U:** {t.user_text}")
                if t.prior_proposal and len(t.user_text) <= 40:
                    lines.append(f"  - *Prior assistant context:* {t.prior_proposal}")
                if t.reply_text:
                    lines.append(f"  - **A:** {t.reply_text}")
            blocks.append((era_idx, sid8, s.harness, h_cnt, lines))
            era_idx += 1
    return blocks


def _parse_era_spec(spec: str) -> set[int]:
    wanted: set[int] = set()
    for part in spec.split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            a, b = part.split("-", 1)
            lo, hi = int(a.strip()), int(b.strip())
            wanted.update(range(lo, hi + 1))
        else:
            wanted.add(int(part))
    return wanted


def _default_spill_path(chain: list[SessionDigest]) -> Path:
    sid8 = chain[-1].session_id[:8] if chain else "session"
    base_dir = Path(os.environ.get("TMPDIR") or ("/var/tmp" if Path("/var/tmp").is_dir() else tempfile.gettempdir()))
    return base_dir / f"session-status-{sid8}.md"


def format_lineage_header(
    chain: list[SessionDigest],
    notes: list[str],
    compact_compactions: bool = False,
) -> list[str]:
    out: list[str] = []
    total_human = sum(sum(1 for t in s.turns if t.origin == "human") for s in chain)
    total_auto = sum(sum(1 for t in s.turns if t.origin != "human") for s in chain)
    total_comp = sum(len(s.compactions) for s in chain)
    span_start = chain[0].started_at if chain else ""
    span_end = chain[-1].ended_at if chain else ""
    harnesses = sorted({s.harness for s in chain})

    out.append("# Session Lineage Digest")
    out.append(
        f"- **Harness:** {', '.join(harnesses)} · **Span:** `{span_start}` → `{span_end}` · "
        f"**Sessions:** {len(chain)} · **Compactions/Branches:** {total_comp} · "
        f"**Human turns:** {total_human} · **Automation/system turns:** {total_auto}"
    )
    for n in notes:
        out.append(f"- **Note:** {n}")

    out.append("\n## 1. Transcript Lineage (All Session & Compaction IDs)")
    for idx, s in enumerate(chain, 1):
        h_cnt = sum(1 for t in s.turns if t.origin == "human")
        a_cnt = sum(1 for t in s.turns if t.origin != "human")
        cwd_part = f" · cwd `{s.cwd}`" if s.cwd else ""
        off_part = f" · {s.off_branch_entries} off-branch entries" if s.off_branch_entries else ""
        out.append(
            f"- **Session {idx} ({s.harness}):** `{s.session_id}` (`{s.started_at}` → `{s.ended_at}`) · "
            f"`{s.file_path}`{cwd_part} · {h_cnt} human / {a_cnt} auto turns · "
            f"{len(s.compactions)} compaction(s){off_part}"
        )
        if s.parent_session:
            out.append(f"  - `parentSession`: `{s.parent_session}`")
        if s.extra_session_ids:
            out.append(f"  - Earlier in-file session IDs: {', '.join(f'`{x}`' for x in s.extra_session_ids)}")
        if compact_compactions and len(s.compactions) > 40:
            ids = ", ".join(f"`{c.entry_id}`" for c in s.compactions)
            out.append(f"  - **All {len(s.compactions)} compaction IDs:** {ids}")
        else:
            for c_idx, c in enumerate(s.compactions, 1):
                tok = f", {c.tokens_before:,} tok" if c.tokens_before else ""
                kept = f"firstKept=`{c.first_kept_entry_id}`, " if c.first_kept_entry_id else ""
                head = "" if compact_compactions else (f": {c.summary_head}" if c.summary_head else "")
                out.append(
                    f"  - **{c.kind} #{c_idx}** `{c.entry_id}` @ `{c.timestamp}` ({kept}{c.reason}{tok}){head}"
                )
        if s.referenced_sessions:
            out.append(f"  - Referenced UUIDs in text: {', '.join(f'`{u}`' for u in s.referenced_sessions[:8])}")
    return out


def format_markdown(
    chain: list[SessionDigest],
    notes: list[str],
    include_automation: bool = False,
    era_filter: set[int] | None = None,
) -> str:
    blocks = _build_era_blocks(chain, include_automation=include_automation)
    if era_filter is not None:
        total_eras = len(blocks)
        chosen = [b for b in blocks if b[0] in era_filter]
        out = [
            f"# Session Lineage Digest — Eras {min(era_filter)}..{max(era_filter)} (of 0..{max(0, total_eras - 1)})"
            if era_filter
            else "# Session Lineage Digest — Selected Eras"
        ]
        for _, _, _, _, lines in chosen:
            out.extend(lines)
        return "\n".join(out)

    out = format_lineage_header(chain, notes, compact_compactions=False)
    out.append("\n## 2. Chronological Human Exchanges (Across All Compactions)")
    for _, _, _, _, lines in blocks:
        out.extend(lines)
    return "\n".join(out)


def format_coverage_index(
    chain: list[SessionDigest],
    notes: list[str],
    full_text: str,
    spill_path: Path | None,
    include_automation: bool = False,
    chunk_budget: int = 18000,
) -> str:
    blocks = _build_era_blocks(chain, include_automation=include_automation)
    total_eras = len(blocks)
    total_lines = full_text.count("\n") + 1
    out = format_lineage_header(chain, notes, compact_compactions=True)

    # Compute chunk plan where each --eras range stays under chunk_budget bytes.
    chunks: list[tuple[int, int, int, int]] = []  # (start_era, end_era, human_turns, bytes)
    cur_start: int | None = None
    cur_end = 0
    cur_h = 0
    cur_b = 0
    for era_idx, _, _, h_cnt, lines in blocks:
        b_len = sum(len(ln) + 1 for ln in lines)
        if cur_start is not None and cur_b + b_len > chunk_budget:
            chunks.append((cur_start, cur_end, cur_h, cur_b))
            cur_start = None
            cur_h = 0
            cur_b = 0
        if cur_start is None:
            cur_start = era_idx
        cur_end = era_idx
        cur_h += h_cnt
        cur_b += b_len
    if cur_start is not None:
        chunks.append((cur_start, cur_end, cur_h, cur_b))

    out.append("\n## 2. Full-Coverage Read Plan (MANDATORY — Read ALL Eras 0.." + str(max(0, total_eras - 1)) + ")")
    if spill_path is not None:
        out.append(
            f"- **Full untruncated digest written to:** `{spill_path}` "
            f"({len(full_text):,} bytes, {total_lines:,} lines — exceeded stdout cap so nothing was silently truncated)."
        )
    out.append(
        f"- **Total eras with turns:** {total_eras} (`0..{max(0, total_eras - 1)}`) split into **{len(chunks)} bounded chunk(s)** (each ≤ {chunk_budget:,} bytes):"
    )
    sess_arg = chain[-1].file_path if chain else ""
    script_path = Path(__file__).resolve()
    for idx, (lo, hi, h_cnt, b_len) in enumerate(chunks, 1):
        spec = f"{lo}" if lo == hi else f"{lo}-{hi}"
        out.append(
            f"  - **Chunk {idx}/{len(chunks)}** (eras `{spec}`, {h_cnt} human turns, ~{b_len:,} B): "
            f"`python3 '{script_path}' --session '{sess_arg}' --eras {spec}`"
        )
    out.append("- Or read the full spilled file sequentially in line ranges until EOF; do NOT stop at the last few compactions.")
    return "\n".join(out)


def run_self_test() -> None:
    """Verify Pi, Claude Code, Codex, Gemini, and Antigravity parsing & compaction traversal."""
    with tempfile.TemporaryDirectory() as td:
        base = Path(td)

        # 1. Pi: parentSession + .moved + compaction + off-branch + automation separation
        pi_root = base / "pi"
        pi_proj = pi_root / "--tmp-demo--"
        pi_proj.mkdir(parents=True)
        parent = pi_proj / "2026-12-01T00-00-00Z_11111111-1111-1111-1111-111111111111.jsonl"
        Path(f"{parent}.moved").write_text(
            "\n".join(json.dumps(x) for x in [
                {"type": "session", "version": 3, "id": "11111111-1111-1111-1111-111111111111", "timestamp": "2026-12-01T00:00:00Z", "cwd": "/tmp/demo"},
                {"type": "message", "id": "p1", "parentId": None, "timestamp": "2026-12-01T00:01:00Z", "message": {"role": "user", "content": "Ship feature A"}},
                {"type": "message", "id": "p2", "parentId": "p1", "timestamp": "2026-12-01T00:02:00Z", "message": {"role": "assistant", "content": [{"type": "text", "text": "Plan A ready."}]}},
            ]) + "\n",
            encoding="utf-8",
        )
        child = pi_proj / "2026-12-02T00-00-00Z_22222222-2222-2222-2222-222222222222.jsonl"
        child.write_text(
            "\n".join(json.dumps(x) for x in [
                {"type": "session", "version": 3, "id": "22222222-2222-2222-2222-222222222222", "timestamp": "2026-12-02T00:00:00Z", "cwd": "/tmp/demo", "parentSession": str(parent)},
                {"type": "message", "id": "c1", "parentId": None, "timestamp": "2026-12-02T00:01:00Z", "message": {"role": "user", "content": "go"}},
                {"type": "message", "id": "ab1", "parentId": "c1", "timestamp": "2026-12-02T00:01:30Z", "message": {"role": "user", "content": "abandoned branch"}},
                {"type": "message", "id": "c2", "parentId": "c1", "timestamp": "2026-12-02T00:02:00Z", "message": {"role": "assistant", "content": [{"type": "text", "text": "Feature A shipped."}]}},
                {"type": "compaction", "id": "cmp1", "parentId": "c2", "timestamp": "2026-12-02T01:00:00Z", "summary": "Feature A shipped", "firstKeptEntryId": "c2", "tokensBefore": 120000},
                {"type": "custom", "customType": "wakeup_fired", "id": "wk1", "parentId": "cmp1", "timestamp": "2026-12-02T01:30:00Z", "data": {}},
                {"type": "message", "id": "c3", "parentId": "wk1", "timestamp": "2026-12-02T01:30:01Z", "message": {"role": "user", "content": "Check health"}},
                {"type": "message", "id": "c4", "parentId": "c3", "timestamp": "2026-12-02T02:00:00Z", "message": {"role": "user", "content": "[Scheduled wakeup] ping"}},
                {"type": "message", "id": "c5", "parentId": "c4", "timestamp": "2026-12-02T02:05:00Z", "message": {"role": "user", "content": "Drop A, do B"}},
                {"type": "message", "id": "c6", "parentId": "c5", "timestamp": "2026-12-02T02:06:00Z", "message": {"role": "assistant", "content": [{"type": "text", "text": "Switched to B."}]}},
            ]) + "\n",
            encoding="utf-8",
        )
        chain, warnings = walk_lineage("pi", child, roots=[("pi", pi_root)])
        assert not warnings and len(chain) == 2 and len(chain[1].compactions) == 1 and chain[1].off_branch_entries == 1
        assert [t.entry_id for s in chain for t in s.turns if t.origin == "human"] == ["p1", "c1", "c5"]
        assert json.loads(lookup_entry(chain, "22222222:c5"))["text"] == "Drop A, do B"

        # 2. Claude Code: cross-file parentUuid chase + logicalParentUuid bridge + isCompactSummary + isMeta/isSidechain skip
        cc_dir = base / "claude" / "-tmp-demo"
        cc_dir.mkdir(parents=True)
        cc_parent = cc_dir / "30000000-0000-0000-0000-000000000000.jsonl"
        cc_parent.write_text(
            "\n".join(json.dumps(x) for x in [
                {"type": "user", "uuid": "u0000000", "parentUuid": None, "sessionId": "30000000-0000-0000-0000-000000000000", "cwd": "/tmp/demo", "timestamp": "2026-11-30T23:00:00Z", "message": {"role": "user", "content": "Init repo"}},
                {"type": "assistant", "uuid": "a0000000", "parentUuid": "u0000000", "sessionId": "30000000-0000-0000-0000-000000000000", "timestamp": "2026-11-30T23:05:00Z", "message": {"role": "assistant", "content": [{"type": "text", "text": "Repo ready."}]}},
            ]) + "\n",
            encoding="utf-8",
        )
        cc_file = cc_dir / "33333333-3333-3333-3333-333333333333.jsonl"
        cc_file.write_text(
            "\n".join(json.dumps(x) for x in [
                {"type": "user", "uuid": "u1111111", "parentUuid": "a0000000", "sessionId": "33333333-3333-3333-3333-333333333333", "cwd": "/tmp/demo", "timestamp": "2026-12-01T00:00:00Z", "message": {"role": "user", "content": "Build X"}},
                {"type": "user", "uuid": "m1111111", "parentUuid": "u1111111", "isMeta": True, "sessionId": "33333333-3333-3333-3333-333333333333", "timestamp": "2026-12-01T00:00:01Z", "message": {"role": "user", "content": "injected skill text"}},
                {"type": "assistant", "uuid": "a1111111", "parentUuid": "m1111111", "sessionId": "33333333-3333-3333-3333-333333333333", "timestamp": "2026-12-01T00:01:00Z", "message": {"role": "assistant", "content": [{"type": "text", "text": "Built X."}]}},
                {"type": "user", "uuid": "side1111", "parentUuid": "a1111111", "isSidechain": True, "sessionId": "33333333-3333-3333-3333-333333333333", "timestamp": "2026-12-01T00:01:30Z", "message": {"role": "user", "content": "subagent"}},
                {"type": "system", "subtype": "compact_boundary", "uuid": "cb111111", "parentUuid": None, "logicalParentUuid": "missing-pruned-uuid", "sessionId": "33333333-3333-3333-3333-333333333333", "timestamp": "2026-12-01T01:00:00Z", "compactMetadata": {"trigger": "auto", "preTokens": 300000}},
                {"type": "user", "uuid": "cs111111", "parentUuid": "cb111111", "isCompactSummary": True, "sessionId": "33333333-3333-3333-3333-333333333333", "timestamp": "2026-12-01T01:00:01Z", "message": {"role": "user", "content": "Summary: Built X."}},
                {"type": "user", "uuid": "u2222222", "parentUuid": "cs111111", "sessionId": "33333333-3333-3333-3333-333333333333", "timestamp": "2026-12-01T02:00:00Z", "message": {"role": "user", "content": "Now ship Y"}},
            ]) + "\n",
            encoding="utf-8",
        )
        cc_chain, _ = walk_lineage("claude", cc_file, roots=[])
        assert len(cc_chain) == 2 and cc_chain[0].session_id == "30000000-0000-0000-0000-000000000000"
        assert len(cc_chain[1].compactions) == 1 and "Built X" in cc_chain[1].compactions[0].summary_head
        assert [t.user_text for s in cc_chain for t in s.turns if t.origin == "human"] == ["Init repo", "Build X", "Now ship Y"]

        # 3. Codex: session_meta + event_msg user/agent + compacted/context_compacted dedup
        cx_file = base / "rollout-2026-12-01T00-00-00-44444444-4444-4444-4444-444444444444.jsonl"
        cx_file.write_text(
            "\n".join(json.dumps(x) for x in [
                {"type": "session_meta", "timestamp": "2026-12-01T00:00:00Z", "payload": {"id": "44444444-4444-4444-4444-444444444444", "cwd": "/tmp/demo"}},
                {"type": "event_msg", "timestamp": "2026-12-01T00:01:00Z", "payload": {"type": "user_message", "message": "Audit repo"}},
                {"type": "event_msg", "timestamp": "2026-12-01T00:02:00Z", "payload": {"type": "agent_message", "message": "Audit done."}},
                {"type": "compacted", "timestamp": "2026-12-01T01:00:00Z", "payload": {"message": "Compacted audit"}},
                {"type": "event_msg", "timestamp": "2026-12-01T01:00:01Z", "payload": {"type": "context_compacted"}},
                {"type": "event_msg", "timestamp": "2026-12-01T02:00:00Z", "payload": {"type": "user_message", "message": "Fix finding 1"}},
            ]) + "\n",
            encoding="utf-8",
        )
        cx_chain, _ = walk_lineage("codex", cx_file, roots=[])
        assert len(cx_chain[0].compactions) == 1
        assert [t.user_text for t in cx_chain[0].turns] == ["Audit repo", "Fix finding 1"]
        assert cx_chain[0].turns[1].compaction_era == 1

        # 4. Gemini CLI JSON chat
        gm_file = base / "session-2026-12-01T00-00-55555555.json"
        gm_file.write_text(
            json.dumps({
                "sessionId": "55555555-5555-5555-5555-555555555555",
                "startTime": "2026-12-01T00:00:00Z",
                "lastUpdated": "2026-12-01T00:05:00Z",
                "messages": [
                    {"id": "g1", "timestamp": "2026-12-01T00:01:00Z", "type": "user", "content": [{"text": "Check tests"}]},
                    {"id": "g2", "timestamp": "2026-12-01T00:02:00Z", "type": "gemini", "content": "All 10 tests pass."},
                ],
            }),
            encoding="utf-8",
        )
        gm_chain, _ = walk_lineage("gemini", gm_file, roots=[])
        assert [t.user_text for t in gm_chain[0].turns] == ["Check tests"]
        assert gm_chain[0].turns[0].reply_text == "All 10 tests pass."

        # 5. Antigravity CLI JSONL + Pi-ACP child suppression in auto mode
        ag_root = base / "ag"
        ag_dir = ag_root / "66666666-6666-6666-6666-666666666666" / ".system_generated" / "logs"
        ag_dir.mkdir(parents=True)
        ag_file = ag_dir / "transcript.jsonl"
        ag_file.write_text(
            "\n".join(json.dumps(x) for x in [
                {"step_index": "0", "type": "USER_INPUT", "created_at": "2026-12-01T00:00:00Z", "content": "<USER_REQUEST><system-instructions>Instructions from Pi, the host application you run in. /tmp/demo</system-instructions>Deploy v2</USER_REQUEST>"},
                {"step_index": "1", "type": "PLANNER_RESPONSE", "created_at": "2026-12-01T00:01:00Z", "response": "Deployed v2."},
            ]) + "\n",
            encoding="utf-8",
        )
        ag_chain, _ = walk_lineage("antigravity", ag_file, roots=[])
        assert ag_chain[0].session_id == "66666666-6666-6666-6666-666666666666"
        assert [t.user_text for t in ag_chain[0].turns] == ["Deploy v2"]
        # Even though ag_file was written after Pi's child file, auto mode must prefer Pi's master session over a Pi-ACP child brain.
        saved_env = {k: os.environ.pop(k, None) for k in ("PI_SESSION_FILE", "PI_SESSION_ID", "PI_CODING_AGENT", "AI_AGENT", "CLAUDECODE", "CODEX_THREAD_ID", "ANTIGRAVITY_CONVERSATION_ID")}
        try:
            picked_h, picked_p, _ = resolve_session(None, "/tmp/demo", harness_opt="auto", roots=[("pi", pi_root), ("antigravity", ag_root)])
            assert picked_h == "pi" and picked_p == child, (picked_h, picked_p)
        finally:
            for k, v in saved_env.items():
                if v is not None:
                    os.environ[k] = v

    print("self-test OK (pi + claude + codex + gemini + antigravity)")


def main() -> int:
    ap = argparse.ArgumentParser(
        description="Walk a coding-agent session's full transcript lineage across compactions (Pi, omp, Claude Code, Codex, Gemini, Antigravity)."
    )
    ap.add_argument(
        "--harness",
        default="auto",
        choices=("auto", "pi", "omp", "claude", "codex", "gemini", "antigravity"),
        help="Transcript format / CLI harness (default: auto-detect from env or newest cwd match)",
    )
    ap.add_argument("--session", help="Explicit transcript path or session UUID prefix")
    ap.add_argument("--cwd", help="Working directory for fallback lookup (defaults to current directory)")
    ap.add_argument("--follow-refs", action="store_true", help="Also include prior session UUIDs explicitly referenced in turns/summaries")
    ap.add_argument("--include-automation", action="store_true", help="Include wakeup/system/automation turns in the exchange list")
    ap.add_argument("--automation-prefix", action="append", default=[], help="Extra prefix marking automated user-role turns (also reads SESSION_STATUS_AUTOMATION_PREFIXES)")
    ap.add_argument("--entry", help="Print the full raw text of one entry (<session-prefix>:<entry-id>)")
    ap.add_argument("--eras", help="Print only specific global era indices/ranges (e.g. '0-5' or '0,2,4-6') to page long sessions without truncation")
    ap.add_argument("--index", action="store_true", help="Print only the compact Coverage Index and bounded --eras chunk plan")
    ap.add_argument("--out", help="Write full untruncated Markdown digest to this path")
    ap.add_argument("--max-bytes", type=int, default=24000, help="Auto-spill full digest to file and print Coverage Index when stdout exceeds this byte limit (0 = disable)")
    ap.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON instead of Markdown")
    ap.add_argument("--max-user-chars", type=int, default=240)
    ap.add_argument("--max-reply-chars", type=int, default=240)
    ap.add_argument("--self-test", action="store_true", help="Run built-in multi-CLI unit self-test and exit")
    args = ap.parse_args()

    if args.self_test:
        run_self_test()
        return 0

    if args.automation_prefix:
        existing = os.environ.get("SESSION_STATUS_AUTOMATION_PREFIXES", "")
        combined = [p for p in (existing.split(",") if existing else []) if p.strip()] + list(args.automation_prefix)
        os.environ["SESSION_STATUS_AUTOMATION_PREFIXES"] = ",".join(combined)

    try:
        harness, path, notes = resolve_session(args.session, args.cwd, harness_opt=args.harness)
        chain, warnings = walk_lineage(
            harness,
            path,
            follow_refs=args.follow_refs,
            max_user_chars=args.max_user_chars,
            max_reply_chars=args.max_reply_chars,
        )
        notes.extend(warnings)
        if args.entry:
            print(lookup_entry(chain, args.entry))
            return 0
        if args.as_json:
            payload = {
                "notes": notes,
                "sessions": [
                    {
                        **s.__dict__,
                        "compactions": [c.__dict__ for c in s.compactions],
                        "turns": [t.__dict__ for t in s.turns],
                    }
                    for s in chain
                ],
            }
            print(json.dumps(payload, indent=2, ensure_ascii=False))
        else:
            if args.eras:
                wanted = _parse_era_spec(args.eras)
                print(format_markdown(chain, notes, include_automation=args.include_automation, era_filter=wanted))
            else:
                full_md = format_markdown(chain, notes, include_automation=args.include_automation)
                spill_path = Path(args.out).expanduser() if args.out else None
                if args.index or (args.max_bytes > 0 and len(full_md.encode("utf-8")) > args.max_bytes):
                    if spill_path is None:
                        spill_path = _default_spill_path(chain)
                    spill_path.parent.mkdir(parents=True, exist_ok=True)
                    spill_path.write_text(full_md, encoding="utf-8")
                    print(
                        format_coverage_index(
                            chain,
                            notes,
                            full_md,
                            spill_path,
                            include_automation=args.include_automation,
                        )
                    )
                else:
                    if spill_path is not None:
                        spill_path.parent.mkdir(parents=True, exist_ok=True)
                        spill_path.write_text(full_md, encoding="utf-8")
                    print(full_md)
        return 0
    except BrokenPipeError:
        return 0
    except Exception as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
