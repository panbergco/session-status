# session-status

**Full transcript-backed status reports across every compaction and ancestor session — never from working context alone.**

Long agent sessions compact away earlier asks, flatten reversals, and blur what was claimed vs. what actually holds now. `session-status` walks the raw transcript lineage from turn 1 across every compaction boundary and parent session, separates human intent from automation/wakeups, requires live read-only verification before awarding progress, and emits a reconciled [`human-expectations`](https://github.com/panbergco/human-expectations)-style report with progress bars and exact turn citations.

Bundled script (`skills/session-status/scripts/walk_session.py`) is Python 3 standard library only — zero external dependencies.

## Supported CLIs

| CLI | Transcript source | Compaction & lineage handling |
|---|---|---|
| **Pi** | `~/.pi/agent/sessions/` (`$PI_SESSION_FILE`, `$PI_SESSION_ID`) | Follows `parentSession` (+ `.moved`) and active `id`/`parentId` tree across `compaction` & `branch_summary` |
| **oh-my-pi (`omp`)** | `~/.omp/agent/sessions/` (`$OMP_SESSION_FILE`, `$OMP_SESSION_ID`) | Same JSONL v1–v3 tree & `parentSession` traversal |
| **Claude Code** | `~/.claude/projects/` (`$CLAUDE_SESSION_ID`, `$CLAUDECODE`) | Walks `parentUuid` and bridges `compact_boundary` via `logicalParentUuid`; attaches `isCompactSummary`; skips `isMeta` / `isSidechain` |
| **Codex CLI** | `~/.codex/sessions/` (`$CODEX_THREAD_ID`) | Streams `rollout-*.jsonl` across `compacted` / `context_compacted` markers |
| **Gemini CLI** | `~/.gemini/tmp/<project>/chats/*.json` | Resolves `~/.gemini/projects.json` + SHA-256 project hash |
| **Antigravity CLI** | `~/.gemini/antigravity-cli/brain/<id>/.system_generated/logs/` | Strips host wrappers; reads `transcript_full.jsonl` on `--entry` drill-down |

## Install

The skill is one folder in the open [Agent Skills](https://agentskills.io) format: `skills/session-status/`.

**Pi**

```bash
pi install git:github.com/panbergco/session-status
```

**Claude Code**

```bash
/plugin marketplace add panbergco/session-status
/plugin install session-status@session-status
```

Or link directly:

```bash
git clone https://github.com/panbergco/session-status ~/.local/share/session-status
ln -s ~/.local/share/session-status/skills/session-status ~/.claude/skills/session-status
```

**Codex / oh-my-pi (`omp`)**

```bash
ln -s ~/.local/share/session-status/skills/session-status ~/.agents/skills/session-status
ln -s ~/.local/share/session-status/skills/session-status ~/.codex/skills/session-status
```

**Gemini CLI / Antigravity**

```bash
ln -s ~/.local/share/session-status/skills/session-status ~/.gemini/skills/session-status
```

## CLI usage

```bash
# Auto-detect running CLI or newest cwd transcript, walking all compactions & referenced UUIDs
python3 skills/session-status/scripts/walk_session.py --follow-refs

# Target a specific harness or explicit transcript path / UUID prefix
python3 skills/session-status/scripts/walk_session.py --harness claude --cwd /path/to/repo
python3 skills/session-status/scripts/walk_session.py --session <path-or-uuid>

# Drill into the full untruncated text of one cited entry
python3 skills/session-status/scripts/walk_session.py --entry <session8>:<entryId>

# Run built-in multi-CLI self-test
python3 skills/session-status/scripts/walk_session.py --self-test
```

## License

MIT
