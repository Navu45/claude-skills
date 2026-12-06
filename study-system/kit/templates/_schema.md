# Vault schema

Every skill reads this file. `tracker.py reindex`-style checks rely on it.

## Note types

| Type | Path | Born when | Fields (frontmatter) | Body |
|---|---|---|---|---|
| concept | `<course>/concepts/c-*.md` | stub at setup; core filled the first time it matters | id, type, course, block, title, aliases, prereqs, sources (+ stage, of for an interpretation stage) | **Core (you)** · Black box · Pointers (links) · Micro-example · Watch out |
| mistake | `<course>/mistakes/m-*.md` | wrong answer, or hint rung 2+ | id, type, course, title, concepts, seen_in (task ids), count | **Why it went wrong (you)** · Diverging step · Twin task |
| structure | `<course>/_map.md` | setup | id, type, course, exam | blocks in order, concept links, exam tasks in the bank |

## Rules

- The **core** and the mistake **why** keep the learner's meaning. The learner types them in chat; Claude fixes spelling, grammar and word choice, shows them the fixed line, and files it with `tracker.py file-note ... --confirmed` only after their ok. Claude never adds content they didn't give: wrong content gets one separate remark, never a silent rewrite.
- Notes are born only from task events. At most 3 new notes per session. Never from reading.
- Review state (due dates, status, level) lives in `tracker/state.json`; `_index.md` shows it. Notes keep only slow fields.
- Tasks are not notes. The bank is `tracker/tasks.json`; drills are generated with code-computed answers.
- Formulas are LaTeX math (`$...$`).
- Exam twists (how an examiner changes a task, plus the missing piece) are course data in `tracker/course.json` (per concept) or `tracker/tasks.json` (per task), never notes. Each names the tasks it varies in `applies_to` (generator names or bank task ids, optional `when` on the task data); `tracker.py twist` serves one only after a solved task it applies to, and its follow-up can reuse that task's data. Which ones the learner has seen lives in `state.json` (`twists_seen`).
- Every pointer (concept `pointers` in `course.json`, the note's Pointers line, a twist's `pointer`) is a clickable link to the reference file: `[07_PositionOrientation, slide 4](<Drive link>)`. `verify-tasks` reports a pointer without a link.
- An **interpretation stage** is a concept with `stage: interpret` and `of: <base concept>`: tasks on what the computation means, opened once the base concept is mastered. `status` lists mastered concepts that have none yet (`interpretation_missing`).

## Files

- `tracker/state.json` concepts, mistakes, FSRS cards, session · `tracker/tasks.json` verified exam tasks · `tracker/course.json` concepts, blocks and exam twists · `tracker/logs/*.jsonl` one file per session (append-only)
- `playbook/<skill>.md` active lessons · `playbook/candidates.md` probation · `playbook/retired.md` · `playbook/WEEKLY.md` one-line summary + at most one approval
- `_config.yaml` every number (changes need approval) · `_changelog.md` · `_index.md` (generated) · `inbox.md` quick captures · `system/tracker.py` installed code · `MANIFEST.json` file list for syncing
