# Review interaction implementation plan

**Goal:** Implement the approved structured pause/resume and rich result contract without Agent navigation.
**Architecture:** Explicit waiting state, SQLite checkpoint with atomic claim, typed public blocks. Resume reopens resources, preserves budget and task context; answers never bypass evidence or version checks.
**Tech Stack:** Python unittest, Pydantic, existing SQLite history, React, Node tests, Playwright.
**Spec:** User-approved design in this chat, 2026-11-22.

## Constraints
- One question, 2–3 options plus custom input; 30 minute expiry.
- No tool/model calls while waiting. Cancel is a host action.
- Current actor/plan/conversation/run/version scope and real commit validation remain required.
- Existing dirty workspace preserved; baseline in .uv-cache/review-interaction-baseline. No automatic commits.

## Tasks
- [x] 1. Add failing unittest cases for pause, queued tool suppression, answer context, restart recovery, replay, scope/version rejection, cancellation/expiry.
- [x] 2. Implement question and response schemas, pause signal, checkpoint serialization and atomic claims; wire workflow and HTTP status/cancel.
- [x] 3. Remove Agent navigation and replace refresh with commit receipts; project evidence-backed POI media and typed blocks.
- [x] 4. Connect frontend answer/custom input, status restoration, cancellation and POI cards; test browser flow.
- [ ] 5. Run relevant/full regressions, build, Verify browser main flow; collect task-only diff, fresh read-only reviewer, update project notes.

## Review focus
- Duplicate and concurrent answers must not execute twice.
- Restart must preserve remaining budget and prior committed results.
- A question in a tool batch must stop subsequent calls.
- Old versions and cross-session answers must be rejected.
- Invalid media/numeric values cannot reach public cards.

Ruling: work in the existing codex/redesign_agent branch because its substantial uncommitted runtime is the actual requested baseline; copying a clean HEAD worktree would omit the code being changed.

Verification so far: 11 interaction tests, 39 core regression tests, 31 Node tests, frontend build, Verify main browser flow (8 isolated MySQL tests), and dedicated interaction browser flow passed. Full suite has historical failures; baseline comparison and independent review pending.

Round 1: reviewer identified missing commit refresh in GET restoration/polling. Both paths now process verified receipts; browser aborts a successful save response, restores running, polls into a new question and verifies the page budget is refreshed. Answers re-resolve remaining intent, with completed commit summaries and refreshed parent context; a read-only answer no longer inherits the old edit requirement. Atomic checkpoint save prevents a late old run from replacing a newer run. Latest targeted suite: 35 tests. Baseline/full comparison: 397 vs 411 tests, same 31 failing test identities, 9 skipped; existing failures remain. Fresh review pending.
