---
name: setting-up-course
description: Install or reset a study course - archive old study files, install the study vault from the kit, build verified exam-task banks per block. Use for set up, reset, new course, next block.
---

# Setting up a course for task-first study

Skill version: **0.5.0** (released with kit 0.5.0; the three study skills share one version).

This skill does three jobs:

- **install:** set up the study vault in a course project;
- **reset:** archive a course's old study files;
- **build blocks:** add the next topic block with verified exam tasks, one block ahead of the learner.

Daily sessions belong to the **study-ladder** skill. Notes and the weekly check-up belong to **maintaining-study-vault**. Kit upgrades of an installed vault run by themselves at the start of every study session (study-ladder 1b-1d).

Every course is built on the same six questions for each important term: 1 what is it, 2 why does it exist, 3 how is it computed, 4 how does it connect, 5 how do you judge it, 6 how does it fail. Drills and exam tasks train 1 and 3; the parts below add the rest: Relations (4) and Judging questions (5, 6) in every note, interpretation stages (2, 5, 6), a judging review per block and a capstone on their own case.

The kit (code, templates and course seeds) is built from `study-system/kit/` with `python3 build_kit.py <kit dir> <skills dir> <out dir>` and published where Claude can read it; `<KIT_URL>` below is that location.

The vault lives in the course project's shared folder, `/mnt/project-files/vault/` (`vault/...` below means that folder). The tracker writes there directly, so nothing needs uploading. Run setup in a thread of the course project, never while a study session is open in another thread: threads share the folder and the last write wins.

## A. Reset and install (first run in a course project)

Do these in order. Tell them in one line what you're doing, not each step.

1. **Archive the old study files.**
   - List `/mnt/project-files/` (one level at a time; it is a network mount). For every file NOT under `vault/`, `archive/` or `uploads/` that is old study material (plans, notes, session sources, render scripts, study-ladder outputs), `mv` it to `/mnt/project-files/archive/<same path>`.
   - Never touch lecture PDFs, slides or exam texts, and never touch `uploads/`.
   - Afterwards, list in one line what moved.
2. **Memory.** Only if the learner asked for the reset, update project memory to say that study sessions run in chat as tasks (task-first loop). Keep every other line.
3. **Get the kit.**
   - Call the Artifact tool with `action: "read"`, `url: "<KIT_URL>"` and `path: "kit.json"`.
   - The result names the local file where it was saved. Unpack it (the same code as study-ladder 1c):

   ```bash
   python3 - <<'EOF'
   import json, pathlib
   k = json.load(open("<saved path>"))
   for rel, txt in k["files"].items():
       p = pathlib.Path("/home/claude/kit") / rel; p.parent.mkdir(parents=True, exist_ok=True); p.write_text(txt)
   print(k["version"], len(k["files"]))
   EOF
   pip install -q --break-system-packages numpy sympy fsrs pyyaml scipy
   ```
4. **Install.**
   - If `/home/claude/kit/seeds/<course>/` exists, run:
     `python3 /home/claude/kit/tracker.py --vault /mnt/project-files/vault init --seed /home/claude/kit/seeds/<course> --templates /home/claude/kit/templates`
   - If not, build the first blocks first (section B), then init with the seed you built. `/home/claude/kit/seeds/_example/` is a small complete course (its own generators, basics check, meaning tasks, judging reviews, capstone): copy its shape.
   - `init` prints `health`; it must be `ok`.
5. **Wrapper.** Create `/home/claude/st` as in **study-ladder** section 1 and run tracker commands through it from now on. Nothing needs uploading.
6. Tell them in two lines what is installed: the number of concepts, verified exam tasks and exam twists, and where to start. Then start the first session with the **study-ladder** skill. Its first step is the course's basics check.

## B. Building a block (stay one block ahead of the learner)

1. **Sources, in tiers.** Keep a task only if its score is ≥ 4: +3 official solution, +2 same instructor/notation, +2 on syllabus, +1 difficulty estimable, +1 code-checkable, −2 notation conflict, −3 no solution and not checkable.
   1. The instructor's exam archive with solutions. For example, the instructor's page of past exams and an index of exercises by topic.
   2. The official textbook, only where code can check the answer.
   3. Other universities' problem sets with solutions.
   4. Q&A sites: hints only, never answer keys.
   5. Numeric twins of verified tasks.
2. **Extract.** Fetch each exam PDF and take the exact data and the official final results, digit by digit. Write the statement in your own words with the data in LaTeX. Keep the source reference and URL. Never copy whole exam texts or textbook pages into anything shared.
3. **Verify by code.** Recompute every expected value from the data with numpy (`tracker.py` exposes `R_seq`, `R_axis_angle`, `axis_angle_from_R`, `euler_solutions`, `R_from_quat`, and so on). Compare with the official numbers. Tasks that don't match go in with `verified.status = "fail"` and are never served. Show them the mismatch only if the learner wants to adjudicate it; instructors' solutions have typos too.
4. **Task JSON** (append to `vault/tracker/tasks.json`):

   ```json
   {"id": "deluca-YYYY-MM-DD-exN", "kind": "exam", "tier": 1, "concepts": ["c-..."], "difficulty": 3, "est_minutes": 20,
    "source": {"ref": "<Instructor>, <Course> exam, <date>, Exercise N", "url": "...",
               "links": [{"label": "text", "url": "<Drive link>"}, {"label": "solution", "url": "<Drive link>"}]},
    "statement": "...", "solution_summary": "official results, LaTeX",
    "parts": [{"id": "a", "ask": "...", "format": "<answer format>", "check": {"type": "...", ...}, "self_test": {<official answer in the answer format>}}],
    "verified": {"status": "pass", "method": "what was recomputed", "errors": []}}
   ```

   Check types: `matrix`, `vector`, `scalar` (`angle: true` wraps angles), `bool`, `angles` (seq, mode moving|fixed, min_solutions), `axis_angle`, `quaternion`, `completion`, `path_singularity`, `angle_set` (every solution, each once), `choice` (`options`, optional `aliases`), `judge` (a rubric of points, see **Rubrics** below), and any check type a course generator file adds. `self_test` must pass its own check: run `tracker.py verify-tasks`.

   `difficulty` is the task's prior for the learner model (1-5). Estimate it from the exercise's time in the exam (about 10 min → 2, 15-20 → 3, 25 → 4, 30 or more → 5) and raise it by one step when it chains several concepts. It stays an estimate: `audit` shows when their results say otherwise.
5. **Concepts.** Add each new concept to `vault/tracker/course.json` (id, title, block, prereqs, drills, note, `goal`, `pointers`). `goal` is one line on what the learner can do once it is learned; the session opener shows it. Give it a stub note `vault/<course>/concepts/c-*.md` with:
   - frontmatter: id, type, course, block, title, aliases, prereqs, sources;
   - **Core (you):** left empty;
   - **Black box:** one line;
   - **Pointers:** exact deck and slide numbers, each as a link to the file, e.g. `[07_PositionOrientation, slide 4](https://drive.google.com/file/d/<id>/view)`. The same text goes in `pointers` in `course.json`;
   - **Micro-example:** computed by code;
   - **Watch out:** common pitfalls.

   **Relations and judging questions (questions 4-6).** Each concept in `course.json` also gets:
   - `relations`: `{"instead": "<what could replace it>"}`, plus `needs` and `used_by` only when the prerequisite graph doesn't say it well (the tracker derives both from `prereqs`);
   - `judging`: 2-3 entries `{"q": "<a question the learner will ask about every case>", "decides": "<the check or number that settles it>"}`: how you judge it (5) and how it fails (6). Check every formula or number in `decides` by code, like a twist tip.

   The tracker writes the note's **Relations** line (after Black box) and **Judging questions** line (before Watch out) from these fields: run `/home/claude/st upgrade` after editing `course.json` (with no arguments it only refreshes course data and is safe to repeat). Never write those two lines by hand.

   Add the new state entries by running a small Python edit on `tracker/state.json` (status new, level 1). Update `<course>/_map.md`.

   **Links.** Every pointer (concept, note, twist) and every exam source is a clickable link to the reference file. Find them with the Google Drive connector: `search_files` with `parentId = '<folder id>'` on their course folder and each subfolder (midterms, exercises). `course.json` → `references` keeps the map of lecture decks, exam texts and solutions, and exercises. Check slide numbers against the deck's text (`read_file_content`) before linking them. A file with no Drive copy gets the instructor's web URL. `verify-tasks` reports a pointer without a link.
6. **Exam twists.** Give each new concept 2-3 entries in its `twists` list in `course.json` (a twist for one exam task can go in that task's own `twists`). A twist is one realistic change an examiner makes to this kind of task, plus the one piece of knowledge the change needs. Take them from how the instructor actually varied the exercise across years: another sequence, the singular case, the opposite direction, "check your result", a chained follow-up question. The example course (`seeds/_example/tracker/course.json`, concept `c-ev`) has one.

   ```json
   {"id": "tw-...", "applies_to": ["<generator>", "<bank task id>"], "when": {"<data key>": ["<value>"]},
    "change": "<= 30 words, LaTeX", "tip": "<= 45 words, LaTeX: the formula or fact, plus a quick self-check",
    "pointer": "[<deck>, slide N](<link>)", "task": {"gen": "<generator>", "level": 2, "same_data": true, "vary": "mode|seq"}}
   ```

   - `applies_to`: the generators and bank task ids whose tasks this twist varies (same operation). `twist` shows it only after one of them is solved; when nothing matches, there is no twist. `when` (optional) narrows a generator's tasks by their data, e.g. `{"axis": ["X", "Z"]}`.
   - `same_data: true` builds the follow-up from the solved task's data. Use it only when that is a real new step, not a copy of the answer the learner just gave. `vary` says what changes: `mode` (fixed and current axes) or `seq` (another sequence for the same matrix).

   - `task` only when a generator (or a verified bank task: `{"bank": "<task id>"}`) exercises exactly this change. Add `"concept"` if that task belongs to another concept. Otherwise leave `task` out; the tip then rides along with the next task.
   - Check every formula and claim in a tip numerically with a short script before it goes in. A tip that fails is dropped, not reworded until it passes.
   - `verify-tasks` must report no `twist_problems` (word caps, unique ids, generators that pass their own checks).
7. **Basics check and drills (course-specific).**
   - **Basics check:** `course.json` → `diagnostic`: 5-7 generator names from the floor block, in order, and `diagnostic_what` (one line, e.g. "vectors, matrices, atan2"). Without it the first generator of each floor concept is used.
   - **Generators:** the kit's built-in library covers vectors, matrices, atan2, rotations, axis-angle, quaternions and Euler/RPY. Any other course brings its own, so the task bank never runs dry: a Python file `vault/system/generators/<course>.py` (in a kit seed: `seeds/<course>/system/generators/<course>.py`). Copy the shape of `seeds/_example/system/generators/example_ev.py`: `GENERATORS = {name: fn(rng, lvl, data=None, vary=None)}` returning statement, answer format, check, solution and data, with the answer computed in code; `DRILL_PRIOR = {name: (d1, d2, d3)}`; optional `ANSWER_FORMATS` and `CHECKS` (a new check type). The tracker loads it at every command and injects itself as `tk` (`tk.tex_num`, `tk.tex_vec`, ...). Names must not clash with built-in ones.
   - List each generator under its concept's `drills`. `verify-tasks` runs every course generator at levels 1-3 against its own check and lists them in `course_generators`; a broken file is reported, never fatal.
   - A course generator is course data: it needs no kit release. A change to the built-in library or to `tracker.py` is a kit change: make it in the kit source project (`study-system/kit/`), test it, bump the version and republish; course vaults then upgrade by themselves at their next session.
8. **Check, once steps 9-11 are done too.** Run `/home/claude/st verify-tasks`: `ok` must be true. Its `course_gaps` lists what the six-question setup still lacks (relations, judging questions, stages, reviews, capstone); build them with the block, not later. The vault is already saved.
9. **Interpretation stage for every concept (questions 2, 5, 6).** Build it with the block, for every concept that is computed (it opens only once the concept is mastered):
   - a concept `c-<base>-meaning` ("<title>: what it means") with `stage: "interpret"`, `of: "<base id>"`, `prereqs: ["<base id>"]`, a `goal`, linked `pointers`, `relations`, `judging`, and a stub note whose Black box is about meaning;
   - at least one bank task per question, each `{"kind": "meaning", "question": 2|5|6, "concepts": ["c-<base>-meaning"], ...}`: 2 why it exists (what problem it solves, what goes wrong without it), 5 how you judge it (compared with what, which number decides), 6 how it fails (assumptions, traps, when it lies). Never a calculation: checks are `choice`, `bool` or `judge` only (`verify-tasks` refuses others);
   - 2-3 twists whose `applies_to` names the base concept's generators, so the tips after those tasks are about meaning.
   Dot and cross products have one (`c-vector-meaning`). For a concept already mastered without a stage, `interpretation_missing` lists it and the weekly check-up proposes it.
10. **Judging review at the end of each block.** Add 1-2 bank tasks per block: `{"kind": "review", "block": N, "case": "<the unseen case, a few words>", "concepts": [<the block's concepts>], "difficulty": 3-4, "est_minutes": 10-15, ...}`. The statement gives a case the learner has not seen (new data, a new object, a claim to judge); the parts ask the block's judging questions about it. Make parts code-checkable where you can (`bool`, `choice`, `scalar` recomputed by code) and use `judge` for the rest. `next` serves a review once every computed concept of the block is mastered; a miss comes back after 2 days, on the other case when there is one. It doesn't move capability.
11. **Capstone: their own case.** In `course.json` → `capstones`: `{"id", "after_block", "title", "brief", "steps": [{"id", "ask", "rubric"}]}`. It opens once every block up to `after_block` is done and their reviews passed. Step 1 asks them to pick and describe their own case (its answer is stored and shown in later steps); the next steps walk the whole process and end with the block's judging questions. Hints only (no reveal), at most 2 steps per session. For a long course, put one after the middle block and one at the end.

**Rubrics (judge parts).** A list of 2-4 points: `{"id": "r1", "aspect": "<short label you may say, e.g. 'what decides it'>", "point": "<the content, never shown>"}`. The session tells them only the missing aspect. Points state substance, not wording.

Heavy extraction runs fine in a thread (web fetch reads the instructor's PDFs). Prefer exercises marked "with solution". Mark difficulty estimates as estimates until their attempts recalibrate them.
