# session-status

Skill: `skills/session-status/SKILL.md`. Walker script: `skills/session-status/scripts/walk_session.py` (Python 3 stdlib only).

Reach for it whenever the user asks for the status of the current session, what has been done across compactions, or an audit of delivered vs. remaining asks.

**The rule it enforces:** never report session status from working context alone — walk the full raw transcript lineage across all compactions and ancestor sessions, live-verify every active obligation, and report honest `human-expectations`-style progress bars with exact turn citations.
