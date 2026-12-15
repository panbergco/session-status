---
name: session-status
description: Full transcript-backed status report for the current coding-agent session across all compactions and parent sessions (Pi, Claude Code, Codex, oh-my-pi, Gemini CLI, Antigravity), formatted as reconciled outcomes with progress bars, live-verified checks, superseded rulings, and remaining gaps (human-expectations style). Use whenever the user asks for the status of this session, "where are we in this session", "what was done in this session", "session status", "update session status", "full status from transcript", or wants an audit of everything asked and delivered across compactions rather than relying on in-context memory.
---

# Session status

Recover everything the human asked for across the **entire** session lineage — every pre-compaction era and every parent, forked, or moved ancestor session — verify what actually holds right now against real files, git, and live systems, and report reconciled outcomes with honest progress bars (following the `human-expectations` model).

Works across **Pi**, **oh-my-pi (`omp`)**, **Claude Code**, **Codex CLI**, **Gemini CLI**, and **Antigravity CLI**.

**Never answer a session status request from working context alone.** Compaction drops earlier exchanges and flattens reversals; reading the raw transcript lineage is mandatory.

## Workflow

Run steps 1–4 in order before writing the report.

### 1. Walk the entire transcript lineage

Run the bundled walker script (resolve `scripts/walk_session.py` relative to this skill directory):

```bash
python3 scripts/walk_session.py --follow-refs
```

- Auto-detects the running CLI from environment markers (`PI_SESSION_FILE` / `PI_SESSION_ID`, `OMP_SESSION_FILE`, `CLAUDECODE` / `CLAUDE_SESSION_ID`, `CODEX_THREAD_ID`, `ANTIGRAVITY_CONVERSATION_ID`, `GEMINI_CLI`) or picks the freshest transcript matching `$PWD` across all supported CLIs.
- **One authoritative transcript per outer CLI (ACP/backend rule):** When running Pi or `omp` with an ACP model backend (for example, Antigravity), the outer Pi session `.jsonl` ALREADY holds 100% of human prompts, assistant replies, and compactions. Backend ACP conversation IDs rotate on every compaction/turn — do **not** enumerate or read backend ACP conversation folders as missing session history (only inspect a backend log if you need a raw tool trace absent from Pi's log).
- **Mandatory 100% era coverage (never stop at the last few compactions):** For long sessions (e.g., 10–50+ compactions) whose digest exceeds 24 KB, `walk_session.py` automatically writes the full untruncated digest to disk and prints a **Coverage Index** with exact bounded `--eras <start>-<end>` chunk commands covering `Era 0..N`. You MUST read **every chunk from `Era 0` through `Era N`** (or read the entire spilled digest file to EOF) before synthesizing outcomes — never read only the last 5 compactions or ask the user whether to redo the report with the rest.
- Pass `--harness <pi|omp|claude|codex|gemini|antigravity>` or `--session <path-or-uuid>` to target a specific session or resolve ambiguity when multiple sessions exist in the same folder.
- Walks every compaction boundary back to turn 1:
  - **Pi / omp:** follows `parentSession` (and `.moved` fallbacks) and the active `id`/`parentId` tree across all `compaction` and `branch_summary` entries.
  - **Claude Code:** walks `parentUuid`, bridges `compact_boundary` via `logicalParentUuid`, chases unresolved cross-file parent UUIDs in the same project directory, attaches `isCompactSummary` summaries, and skips `isMeta` / `isSidechain` noise.
  - **Codex:** streams `rollout-*.jsonl` across `compacted` / `context_compacted` markers.
  - **Gemini / Antigravity:** walks full chat JSON / `transcript.jsonl` (using `transcript_full.jsonl` for untruncated `--entry` lookup).
- Separates `human` turns from `automation` (wakeups, scheduled triggers, `<system-reminder>`, `<task-notification>`, local-command wrappers; add custom prefixes via `--automation-prefix` or `SESSION_STATUS_AUTOMATION_PREFIXES`).
- When a truncated exchange matters for exact wording or resolving `"go"` / `"yes"` / numbered picks, inspect the full entry:

```bash
python3 scripts/walk_session.py --entry <session8>:<entryId>
```

### 2. Reconcile human intent into MECE outcomes

From the full chronological exchange log:

1. **Resolve every steering/approval turn** (`"go"`, `"yes"`, `"confirmed"`, `"1"`, `"do 2 and 3"`) against the exact preceding assistant proposal.
2. **Group active human asks into 3–7 MECE outcomes** — described as observable real-world results, never internal task checklists or activity counts.
3. **Apply later human rulings and reversals.** When the human changed direction, narrowed scope, or rejected an option later in the session, move the earlier ask to **Superseded / Reversed** with both the original and overriding turn citations (`<session8>:<entryId>`). Never leave superseded asks in the active denominator and never drop them silently.
4. **Decompose each active outcome into atomic, checkable obligations.** One verdict must answer each obligation; if half holds and half doesn't, split it.
5. **Keep automation separate.** Wakeups, peer-agent messages, and system reminders provide context only; they never create human obligations unless the human explicitly adopted them.

### 3. Live-verify before awarding progress

**A transcript claim ("done", "committed", "deployed", "fixed") is NEVER proof of `passed`.**

For each active atomic obligation, run fast, read-only checks against the actual workspace or live system (`git log`/`git status`, files, live hosts/services/quotas/tests where safe and fast) and assign:

- **Verdict:** `passed` · `failed` · `blocked` (external owner / waiting on third party) · `unverified` (not checked live)
- **Freshness:**
  - `current` — verified live in this turn against the current state (counts toward the progress bar)
  - `historical` — measured in an earlier turn, not re-checked now (show explicitly; do **not** silently count as current if state may have drifted)
  - `stale` — superseded by later code/config changes or a later human correction
  - `needs-review` — human reported it broken or contradictory evidence exists

**Progress bar arithmetic (`human-expectations` standard):**
- `percentage = passed current active checks ÷ total active atomic checks` (10-block bar using `█` and `░`).
- `60% · 3/5` means **3 of 5 defined checks verified passing** — never "60% of effort" or "60% of the product."
- Blocked and unverified checks earn **0** progress credit.

### 4. Emit the report

Use this exact structure (UPPERCASE headers, TWO spaces after each icon, concise scannable lines):

```markdown
🎯  SESSION STATUS (<harness> · <start UTC> → <now UTC> · <N> human turns · <M> compactions)

<1–2 sentence bottom line stating where the work actually stands right now.>

📊  OUTCOMES & VERIFIED PROGRESS

| What you want | Verified checks | What remains |
|---|---|---|
| <Outcome 1> | ██████████ 100% · 4/4 | Nothing — verified live |
| <Outcome 2> | ██████░░░░ 60% · 3/5 | <Concrete remaining gap> |
| <Outcome 3> | ░░░░░░░░░░ 0% · 0/2 | <Blocked / unverified reason> |

*Percentages measure active atomic checks verified passing (`current`), not effort or unverified transcript claims.*

🔍  OUTCOME BREAKDOWN

- **<Outcome 1>** — `4/4 passed`
  - ✅  <Check> (`current`) — <measured evidence + scope/timestamp> · `<sess8>:<entryId>`
- **<Outcome 2>** — `3/5 passed · 1 blocked · 1 unverified`
  - ✅  <Check> (`current`) — <measured evidence> · `<sess8>:<entryId>`
  - ⏳  <Check> (`blocked`) — <who/what blocks it> · `<sess8>:<entryId>`
  - ❓  <Check> (`unverified` / `historical`) — <what was last seen and why not re-checked> · `<sess8>:<entryId>`

🔄  SUPERSEDED / REVERSED DECISIONS

- <Earlier ask (`<sess8>:<entryId>`)> → **superseded by** <later human ruling (`<sess8>:<entryId>`)>.

⏭️  WHAT'S NEXT

1. <Highest-impact remaining action, owner, cost/time, what it settles.>

🙋  WHAT NEEDS YOU

- <Only genuine human rulings/actions — or "Nothing awaits your decision.">

📜  TRANSCRIPT LINEAGE & BLIND SPOTS

- **Sessions traversed:** `<full-session-uuid>` (`<harness>`, `<start>` → `<end>`, `<N>` human turns, `<M>` compactions: `<comp-id-1>`, `<comp-id-2>`, …) [plus any `parentSession` / referenced ancestor IDs].
- **Era coverage:** `0..N` (`100%` of `<M>` compactions read).
- **Blind spots:** <checks not re-verified live, off-branch entries skipped, or external systems not queried.>
```

## Boundaries

- **Read-only by default:** checking status never modifies project code, commits, deploys, or sends external messages.
- **Keep transcripts private:** never paste secrets or copy raw session logs into tracked project files.
- **No flattery or narration:** report verified position, gaps, and exact turn citations directly.
