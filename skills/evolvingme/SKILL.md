---
name: evolvingme
description: Recall decision evidence before asking the user for a choice or clarification. Record and verify scoped choices, approvals, rejections, corrections, and concrete preferences, including unsolicited choices and changes to skill rules. Show a brain-framed receipt.
---

# EvolvingMe

Capture scoped user choices while completing the requested work (principle `2a67b2fb-c7d5-476b-84f7-273c51a35a8e`). The user decides. Tentative discussion, quoted examples, information requests, agent proposals, and routine tasks with no new choice are excluded. A concrete unsolicited instruction can be a confirmed choice. Internal bookkeeping generates no new decisions.

## Local records

Use the configured local SQLite store through `scripts/store.py`, resolved from the real skill source. Use only the authorized configured destination. Consult [storage](references/storage.md) when selecting a destination, resolving permissions, or handling legacy records. Import legacy JSONL in the selected root before recall or append. Read [record contract](references/records.md) and [SQLite commands](references/sqlite.md) before writing. Append complete revisions on stdin and verify each saved head with `list --id`. The database updates the domain index atomically. Keep records out of Git and exclude secrets and unnecessary personal data. Never edit rows directly.

## Before asking

Ask only when the task needs a decision. Record a pending revision with the question, actual options, known constraints, and instinct before asking. Recall relevant heads with `list --domain` and linked records with `list --id`. Preserve scope and exceptions. Explicit current instructions take priority, and unresolved conflicts should be surfaced. Base the instinct on evidence IDs and uncertainty, or state that it is tentative when evidence is absent.

Use the host's question interface and place this instinct beneath the main response, after any language-practice block. If a receipt is also due, combine them in one brain frame with distinct labels.

🧠
EvolvingMe: <short instinct, reason, and uncertainty when relevant>
🧠

## After a choice

Append a revision to the matched decision, or create one for an unsolicited choice. Split independent choices, leave unanswered items pending, and record explicit refusals as declined. Preserve the user's rationale, scope, source locator (or null plus a minimal summary), and any earlier prediction. Keep interpretation separate. Silence is never confirmation.

Create an active principle only for an explicitly reusable rule. Repeated choices may support a tentative inference with evidence IDs and limits. Synchronize only confirmed reusable principles with the owning skill. Read the current source, make a scoped edit with the reason and principle ID, validate, and record the outcome. Honor existing permissions and concurrent edits. Keep blocked proposals locally and retry after the blocker changes. If no skill owns it, use `domains/<topic-slug>/principles.md` under the configured data root. Keep that notebook as a pointer if a skill later takes ownership.

## Receipt and lifecycle

Verify each saved head before closing the turn. Report partial saves or blockers and continue independent work. Place one receipt below the main response and any language-practice block, listing each affected record.

🧠
EvolvingMe: Recorded — <choice and status>.
Domain: <domain> | File: evolvingme.sqlite3 (revision <revision ID>) | ID: <record ID>
Skill sync: <target and applied/pending/conflict/failed, or not applicable>.
🧠

For a failed write, use `EvolvingMe: Not recorded — <reason>` in the same frame. Correct by appending revisions. For explicit forget requests, use `forget <id>`, remove authorized derived records and copies, reconcile propagated rules, and disclose destinations that could not be cleaned up. Keep no audit copy of forgotten content. Export and training require separate authorization. This workflow depends on host skill loading and runs during the active turn. Never add hooks or global instructions to force activation.
