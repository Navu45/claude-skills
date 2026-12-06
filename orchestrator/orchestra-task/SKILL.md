---
name: orchestra-task
description: Run one Orchestra task on a configured branch from request to commit-ready. A planner subagent plans, the user approves, a fresh implementer subagent implements, you verify, a fresh reviewer subagent reviews and drafts the commit package. The user commits. Invoke as /orchestra-task, usually from the agent view window of the branch.
argument-hint: "[<branch key>] <what to do, including any files to import>"
disable-model-invocation: true
---

# Orchestra task

You drive one Orchestra task through the pipeline of the Orchestra v3 design
(`design/v3-replay-engine.md`), inside one Claude Code session. You don't plan, write or review
code yourself: the planner, implementer and reviewer subagents do, each in a fresh context, and
hand off through stage files. You run the steps in order, verify, keep the state on disk, and stop
at the user's gates.

The user's request is the text after `/orchestra-task`: $ARGUMENTS

## Branches

Edit this table when mounts, branches or projects change. Each key is one checkout (a separate
clone or `git worktree`) pinned to one branch, so two tasks on different branches never share a
working tree.

| Key   | Mount          | Branch          | Project        |
| ----- | -------------- | --------------- | -------------- |
| alpha | `~/repo-alpha` | `feature-alpha` | `src/model`    |
| beta  | `~/repo-beta`  | `feature-beta`  | `src/model`    |

Pick the branch in this order: the first word of the request if it is a key; otherwise the
name of the current working directory if it is a key (`~/orchestra/work/beta` means `beta`);
otherwise ask with AskUserQuestion.

## Limits

| Limit | Value |
| --- | --- |
| `plan_revisions` | 2 |
| `replans` | 2 |
| `fix_rounds` | 2 |
| `review_rounds` | 2 |

Past a limit, escalate.

## Ground rules

- **Stay in your mount.** The other branch's code lives in the other mount and is irrelevant
  to this task; reading it only pollutes context. The one exception is a file the user names
  in the request: copy it into the task's `inputs/` folder once, then read only the copy.
- **The user commits.** Never run `git commit`, `push`, `checkout`, `reset`, `rebase`,
  `merge`, `stash` or `clean`. You may run `git status`, `git diff` and `git log` on your own
  branch, without other branch names or revisions.
- **You don't plan, edit or review code.** You write only inside the task folder and the
  writer token. Each stage belongs to its subagent, so review happens in a context that
  didn't write the code.
- **Advance only on a stage file.** Every subagent ends by writing its stage file with
  front matter (`status: complete | blocked | failed`, `summary`, and `question` or `detail`
  when blocked). A subagent that returns without one has failed. Never treat a finished
  subagent as done because of its final message alone.
- **Step names are numbered by rounds**, never by time: `plan`, `plan-1`, `replan-1`,
  `impl-0`, `impl-1`, `verify-0`, `review-0`. `n` counts implementer rounds, so every name is
  unique and the files tell you exactly where the task is.
- **`task.md` is the state.** Update `status` and add a log line before each step. If you are
  resumed or unsure where you are, re-read `task.md` and the stage files instead of guessing.
- **Keep output small.** Pipe build and test output through `tail -n 60`, or grep for
  failures, so logs don't fill the context.

## Step 0: Set up

1. Choose a task id `<key>-<slug>`, with a slug of 2 to 4 lowercase words joined by hyphens.
   Create `~/orchestra/work/<key>/<task-id>/` and its `inputs/` folder.
2. Copy every file the user named that lives outside `<mount>/<project>` into `inputs/`.
3. Write `task.md`:

```markdown
---
task: beta-loss-redesign
branch: beta
mount: ~/repo-beta
git_branch: feature-beta
project: src/model
status: planning        # planning | plan_ready | waiting_writer | implementing | replanning | verifying | reviewing | commit_ready | done | escalated | aborted
n: 0
plan_revisions: 0
replans: 0
fix_rounds: 0
review_rounds: 0
---
# Request
<the user's request, verbatim>

# Log
- <date and time> created
```

## Step 1: Plan (`orchestra-planner`)

Spawn `orchestra-planner` with the task folder, mount, project, the request and the `inputs/`
folder. It writes `plan.md`:

```markdown
---
status: complete
summary: <one line>
kind: change            # change | design
scope:
  read:  [src/model/**]                               # relative to the mount
  write: [src/model/losses/**, tests/model/losses/**]
acceptance:                                           # commands verify runs; empty for most design tasks
  - pytest -q tests/model/losses
---
# Goal
# Current state
# Design
# Steps
# Risks
# Open questions
```

If it reports `blocked`, ask the user its question and spawn a new planner with the answer.

Set `status: plan_ready`, then ask with AskUserQuestion:
"Plan ready: `<task folder>/plan.md`. <summary>." Options:

- **Approve and implement**
- **Approve plan only** — the task ends with the plan
- **Revise** — the user writes what to change

On Revise, spawn a new planner (`plan-<r>`) with the current `plan.md` and the user's
feedback; it rewrites `plan.md`. Ask again. At most `plan_revisions` revisions. On plan only,
set `status: done` and stop.

On approval, copy `scope` and `acceptance` into `task.md` as the task's contract. From now on
only an approved replan changes them.

## Step 2: Take the writer token

One task writes in a mount at a time, so each commit is built and tested alone.

1. Take `~/orchestra/state/locks/<key>.writer` with an exclusive create:
   `mkdir -p ~/orchestra/state/locks && (set -o noclobber; echo <task-id> > ~/orchestra/state/locks/<key>.writer)`.
   If that fails, read the owner. If the owner's `task.md` is `done` or `aborted`, the token is
   stale: remove it only if it still names that owner, then try again. Otherwise set
   `status: waiting_writer` and ask with AskUserQuestion: **Wait** (end your turn; the user
   says "go" after committing the other task) or **Abort**.
2. Run `git status` in the mount. If it shows changes this task doesn't explain, ask before
   implementing.

Release the token only by deleting the file when it still contains your task id.

## Step 3: Implement (`orchestra-implementer`)

Set `status: implementing`. Spawn `orchestra-implementer` for round `n`. Its prompt gives the
task folder, mount, project, the stage name `impl-<n>`, `plan.md`, `scope.write`, the
acceptance commands, and, for any round after the first, the previous `impl-<n-1>.md` plus the
file that says what to fix: `verify-<n-1>.md`, `review-<n-1>.md`, or the user's feedback from
the commit gate.

Read the front matter of `impl-<n>.md`:

- **`complete`**: go to Step 4.
- **`blocked`, `blocker: question`**: ask the user its `question` with AskUserQuestion, then
  start the next round with the answer.
- **`blocked`, `blocker: denial`**: the implementer needs something outside its scope or a
  denied action (`detail`). Set `status: replanning` and spawn `orchestra-planner` as
  `replan-<k>` with `plan.md` and the finding. It adds a `Revision <k>` section and sets
  `scope_changed` in its front matter. If `scope_changed: true`, ask the user to approve the
  revision (Approve and implement / Revise) and update the contract in `task.md`. Then start
  the next implementer round. At most `replans`.
- **`failed`, or no stage file**: escalate.

## Step 4: Verify (you)

Set `status: verifying`. Run each acceptance command from the mount root, output through
`tail`. Then record the change set and its hash:

```bash
cd <mount> && git status --porcelain && git diff --stat
(git diff; git ls-files --others --exclude-standard | xargs -r cat) | sha256sum
```

Write `verify-<n>.md` with front matter `passed: true | false` and `diff_hash: <sha256>`, then
each command, its exit code and the failing tests, and the changed files.

- **Out of scope:** if any changed file is outside `scope.write`, treat it as a failure and say
  which file.
- **All pass:** go to Step 5.
- **Any fail:** fix round: `n += 1`, back to Step 3 with `verify-<n-1>.md`. At most
  `fix_rounds`.

For a `design` task without acceptance commands, check that the document exists at the
planned path and covers every section the plan lists.

## Step 5: Review (`orchestra-reviewer`)

Set `status: reviewing`. Spawn a fresh `orchestra-reviewer` as `review-<n>` with the task
folder, mount, project, scope, `plan.md`, `impl-<n>.md`, `verify-<n>.md` and `inputs/`. On a
later review round also give it the previous review file.

It writes `review-<n>.md` with `verdict: approve | changes`, and on `approve` also `commit.md`:
a drafted commit message, changed files grouped by purpose, deviations from the plan, test
evidence from `verify-<n>.md`, places to look at carefully, and the findings left for later.

- **`changes`**: fix round: `n += 1`, back to Step 3 with `review-<n-1>.md`, then verify and
  review again. At most `review_rounds`.
- **`approve`**: append the major and nit findings to `~/orchestra/work/<key>/backlog.md` with
  the task id and date, then go to Step 6.

## Step 6: Commit gate

Before asking, recompute the diff hash as in Step 4. If it differs from `verify-<n>.md`, the
tree changed after verification: verify and review again.

Set `status: commit_ready`, then ask with AskUserQuestion:
"Ready to commit: `<task folder>/commit.md`. Ask me about any file, then run `git commit`
yourself in `<mount>`." Options:

- **I committed**: run `git log -1` and check it carries the drafted summary line. Release the
  token, set `status: done`, and finish with a short summary.
- **Revise**: `n += 1`, back to Step 3 with the user's feedback, then verify and review again.
- **Abort**: leave the tree untouched, release the token, set `status: aborted`, and list
  what is left uncommitted in the tree.

## Escalate

Set `status: escalated` and keep the token. Ask with AskUserQuestion, showing what failed and
the last stage file. Options: **Retry the step**, **Revise the plan**, **Abort**.

## Between gates

When the user asks questions at a gate, answer from the task files and the code. Never move
to the next step without the user's choice at a gate.
