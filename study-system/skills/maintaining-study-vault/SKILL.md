---
name: maintaining-study-vault
description: Maintain the study vault - find or file notes in their words, weekly check-up of sessions and lessons, approved config changes, kit upgrades. Use for notes, mistakes, what do I know about X, check-up.
---

# Maintaining the study vault

Skill version: **0.5.0** (released with kit 0.5.0; the three study skills share one version).

The vault is the course project's folder `/mnt/project-files/vault/` (`vault/...` below means that folder): notes, tracker data, playbooks and config. This skill keeps it useful with almost no work from the learner. The learner should see at most one line a week, plus a y/n now and then.

## Setup

The same as every study skill (study-ladder, section 1, steps a-d: wrapper, version check, automatic upgrade, stale-skill cards). Do it first, and again whenever `/home/claude/st` is missing. The wrapper part:

```bash
pip install -q --break-system-packages numpy sympy scipy fsrs pyyaml 2>/dev/null
V=/mnt/project-files/vault
printf '#!/bin/sh\nexec python3 %s/system/tracker.py --vault %s "$@"\n' "$V" "$V" > /home/claude/st && chmod +x /home/claude/st
ls "$V/MANIFEST.json"
```

Run tracker commands as `/home/claude/st <command>`. They write straight into the vault, so there is nothing to sync or upload. Don't run maintenance while a study session is open in another thread: the last write wins.

## 1. Notes on request

- **"What do I know about X?"** Read `vault/_index.md`, grep the notes, and answer from their own cores first, then the pointers. Cite note ids. If the core is empty, say so and point to the slides. Don't fill the gap with a lecture.
- **Filing.** Their meaning, with the English fixed: spelling, grammar, word choice. Show the fixed line (**Fixed:** "...", formulas as rendered math), add one separate **Content:** line if the content itself is wrong, and file only after their ok.
  - Concept: `file-note --type concept --id <c-id> --core "<fixed line>" --confirmed` (replaces an earlier core).
  - Mistake: `file-note --type mistake --concepts <ids> --title "..." --core "<fixed line>" [--existing <m-id>] --confirmed`.
  - Fixing the wording of a filed mistake line: `file-note --type mistake --existing <m-id> --replace --core "<fixed line>" --confirmed` (it doesn't count as a new occurrence).
  - Never write a core the learner didn't give, even if they ask: ask them for one line instead.
- **Tidying, as proposals the learner answers y/n:** merge two mistake notes about the same error; list cores still empty after 7 days and ask for one line or leave them.

## 2. Weekly check-up

Runs when `start` says `maintenance_due`, or when the learner asks. Keep it silent apart from the final line.

1. Run `audit --days 14` and keep its numbers. The primary metric is `primary_next_attempt_unaided_on_reviews`. The target band for `solved_with_at_most_rung1` is 70-85%. Also note `twists_shown`, `twist_followup_unaided_rate`, `calibration` (the model's predicted solve rate vs the observed one) and `miscalibrated_items`.
2. **Look only where signals point.** In `vault/tracker/logs/`, read the hint texts of tasks where the learner corrected you, re-asked, or escalated quickly. Judge only what code can't (did rung 1 leak the answer? was rung 2 checkable?). Don't sample at random. Read every `flag` signal: those are their comments on the study process.
3. **Curate `playbook/candidates.md`.**
   - Promote a candidate (`lesson-move <ID> promote`) only if the same issue shows up in 2 or more separate sessions.
   - At most 3 promotions per skill per week, and at most 25 active entries per skill. At the cap, retire before you promote.
   - Retire (`lesson-move <ID> retire --reason "..."`) active entries unused for 4 weeks, or harmful more often than helpful.
   - Never edit playbook files by hand or rewrite them whole. Only `lesson-add` and `lesson-move`.
4. **Rollback.** Take each entry promoted 2 or more weeks ago. If, since then, gate failures went up, rung-4 escalations went up, or the primary metric went down compared with the 2 weeks before, retire it with that reason and add a line to `_changelog.md`.
5. **Approvals: at most one, never applied without a yes.** Some changes would loosen a core rule, change a number in `_config.yaml`, change `tracker.py`, or change a SKILL.md. Put the single most useful one as the approval line. Don't make the change itself.
   - An item type in `miscalibrated_items` has a wrong prior difficulty. Solved more often than predicted means the prior is too high. A good approval line: "Set the prior of <gen> level <k> from <d> to <d'>: predicted <p>, observed <q> over <n> tasks."
   - A flag that asks for new behaviour (a new step, a new kind of help), not a stricter version of an existing rule, is a design change. Don't turn it into a lesson. Add to the weekly line: "Your flag '<short>' needs a design change: bring it to the kit source project."
   - `audit` lists `interpretation_missing` (concepts the learner computes well whose meaning has no stage yet). If nothing more useful is waiting, make the first one the approval line: "<concept> is mastered. Build its interpretation tasks (why it exists, how you judge it, how it fails)? (y/n)".
   - `audit` lists `course_gaps` (the six-question setup a course still lacks: relations, judging questions, stages, block reviews, a capstone) and `block_reviews` (each block that has a review: waiting, ready or passed). A block the learner is about to finish that has no judging review comes first: "Block N is almost done and has no judging review. Build one? (y/n)".
6. Write the summary: `weekly --line "Week NN: X lessons added, Y retired, Z regressions, nothing to approve." [--approve "<one-line change + why>"]`.

## 3. When the learner answers an approval

- **"y" to a config change:** `config-set <key> <value> --approved --why "<evidence>" --watch "<metric>"`.
  - A prior correction is `config-set model.difficulty_overrides.<gen>:L<k> <d'> --approved ...`, followed by `rebuild-model` (it replays every logged attempt with the corrected prior).
- **"y" to a SKILL.md change:** use skill-creator / `propose_skills` with `edits` on that skill. The learner saves it from the card.
- **"y" to interpretation tasks:** build the stage with **setting-up-course**, section B.9.
- **"y" to a judging review, relations or judging questions, or a capstone:** build it with **setting-up-course**, B.5, B.10 or B.11.
- **"y" to a `tracker.py` change:** the kit source is `study-system/kit/`. Change it there, run its tests, bump `VERSION`, republish the kit at `<KIT_URL>` with an updated `version.json`. Course vaults pick it up by themselves at their next session (section 4).
- **"n":** drop it, and don't ask again for 4 weeks.

## 4. Kit upgrades (automatic)

The learner doesn't approve kit upgrades one by one: every study session checks the kit's `version.json` at its start and upgrades the vault by itself (study-ladder 1b-1c). This skill does the same at its own start. To upgrade on request outside a session, run study-ladder 1b-1c.

- `upgrade` refuses while a session is open in another thread (U1), closes a session left open for more than 8 hours, writes a backup zip of the whole vault to `vault/.backups/` first (the last 3 are kept), merges the kit's course data (twists, relations, judging questions, meaning tasks, block reviews, capstones, basics check, course generators), keeps all progress and everything the learner wrote, and is idempotent: a second run changes nothing. It prints a one-line `report` and a `health` check.
- `/home/claude/st doctor` re-runs the health check at any time: state, manifest files, bank self-tests, course data, generators, note parts.
- **Rollback, only if the learner asks:** with no session open, unzip the newest backup over the vault (`cd /mnt/project-files/vault && python3 -m zipfile -e .backups/<file>.zip .`), then run `doctor`. Tell them what was restored.
- Saved skills can't be updated from a session. When the kit's skills are newer, a session proposes the kit's copies as skill cards (study-ladder 1d); the learner saves them with one click.
- If the kit's "New in" section names playbook lessons that the new version covers, retire each: `lesson-move <ID> retire --reason "covered by kit <version>"`.

## Rules

- Cores and mistake lines are the learner's: you only fix the English, show the fixed line and file it after their ok. You never add content the learner didn't give (no collector's fallacy).
- Lessons may only make the rules stricter or more specific.
- The tests (`self_test`, `verify-tasks`), the gate code and the core rules are never loosened to make something pass.
- Formulas in LaTeX math. One line to them per week, unless the learner asks for more.
