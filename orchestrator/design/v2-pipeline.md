# Orchestra v2 — Claude Code pipeline for two branches of one monorepo

## Summary

v2 replaces the LLM master with a deterministic scheduler, `orch`. It moves each task through planner, implementer, verify and reviewer on its own, then stops for you to commit. Each mount has one writer at a time, and every stage is a visible Claude Code session grouped by task in agent view.

You act at four points: approving a plan, answering a blocked session, committing, and pushing. Everything between plan approval and commit-ready runs without you.

| Area | v1 | v2 |
| --- | --- | --- |
| Coordination | LLM master session | `orch` scheduler (code); no LLM sees both branches |
| Stage progression | Master dispatches each stage | Automatic when a stage reports `status: complete` |
| Commits | LLM committer role | You run `orch commit`, guided by the reviewer's `commit.md`, hash-checked |
| Parallel writes | Leases in shared mode, pool mode later | One writer window per mount; pool deferred |
| Testing | Haiku tester role | Deterministic `orch verify`; optional Sonnet tester stage |
| Session working directory | Project subpath in the mount | Per-task folder; code attached with `--add-dir` |
| Threat model | "A never sees B" as a security boundary | Strong hygiene: every accidental path to the other branch is closed |
| Messaging | Workers message the master | None: workers deny `SendMessage`/`ListAgents` and refuse inbound |

## Goals, non-goals and threat model

The goal is parallel, visible, human-gated development on two branches of one monorepo, with no session loading the other branch's code by accident.

Goals:

- Tasks on `feature-alpha` and `feature-beta` progress in parallel, one writer per mount.
- After you approve a plan, the later stages start on their own.
- You can watch any stage live and step in at any point.
- Nothing is committed or pushed until you have seen it.
- Nothing from the toolset is committed into the monorepo; all config lives in `~/orchestra`.

Non-goals for v2:

- More than one writer per mount (pool slots, section 14).
- An LLM coordinator across tasks or branches.
- True confidentiality between the branches.

**Threat model: strong hygiene.** Both mounts are full monorepo checkouts, so each project's subtree also exists in the other mount. Pushed branches are fetchable through `git` from either mount, and every session runs as your Unix user.

v2 closes every accidental path to the other branch and verifies that with red-team tests (section 13). Deliberate circumvention, such as calling `git` from a Python subprocess with the other branch as a revision, stays possible and is out of scope.

## Topology

Two branch keys, `alpha` and `beta`, each own one mount, one Git branch and one agent view. `config/branches.yaml` is the single source of truth for them.

| Key | Mount | Git branch | Project subpath | Agent view |
| --- | --- | --- | --- | --- |
| `alpha` | `~/repo-alpha` | `feature-alpha` | `<alpha-subpath>` (open) | `claude agents --cwd ~/orchestra/work/alpha` |
| `beta` | `~/repo-beta` | `feature-beta` | `<beta-subpath>` (open) | `claude agents --cwd ~/orchestra/work/beta` |

The registry also lists, per key: read-only dependency directories every task gets, the other project's subpath to deny inside this mount, and sandbox extras found in Phase 0 (for example a build cache).

```
~/orchestra/                     outside the monorepo; no CLAUDE.md anywhere in this tree
  config/branches.yaml           keys, mounts, branches, subpaths, deps, denies
  config/profiles/               base.json, alpha.json, beta.json, roles/<role>.json
  plugin/                        loaded with --plugin-dir: agents/, skills/
  bin/orch                       scheduler + your commands
  bin/orch-worker                the only build/test/git entry point sessions may call
  hooks/                         scope_guard, stop_protocol, event_log, notify
  design/alpha/  design/beta/     ADRs and conventions, read-only to sessions
  state/                         task records, board.jsonl, writer tokens, run/ (compiled settings)
  work/alpha/<task-id>/           working directory of every stage of that task
    contract.yaml                read-only to sessions
    plan.md impl.md test.md verify.json review.md commit.md
  work/beta/<task-id>/
```

Three levels map onto agent view:

- **Branch:** one agent view per key, scoped with `--cwd`.
- **Task:** one directory group inside that view (Ctrl+S groups by directory).
- **Stage:** one row in the group, named `<task-id> · <stage>`, for example `alpha-cache · impl #1`.

The ancestors of a task folder (`~/orchestra/work/<key>`, `~/orchestra`, `~`) must stay free of CLAUDE.md files, because Claude Code loads every ancestor's CLAUDE.md.

## Task model

A task is a folder plus a contract whose stage list the scheduler walks in order. New kinds of stages are new list entries, not scheduler code.

```yaml
id: alpha-cache                     # key prefix is mandatory; also the folder and group name
branch: alpha
goal: Add the feature-cache layer described in ADR-003.
design_refs: [design/alpha/adr-003-cache.md]
scope:                             # relative to the mount root; filled from the approved plan
  read:  [<alpha-subpath>/**, libs/somelib/**]
  write: [<alpha-subpath>/cache/**, <alpha-subpath>/tests/cache/**]
acceptance:                        # commands orch verify runs; all must pass
  - orch-worker test <alpha-subpath>/tests/cache
depends_on: []
stages:
  - {role: planner,     model: opus,   gate: human}
  - {role: implementer, model: sonnet, writes: true, max_retries: 2}
  - {role: tester,      model: sonnet, writes: true, optional: true}
  - {role: verify}
  - {role: reviewer,    model: opus,   on_changes: implementer, max_rounds: 2}
  - {role: commit,      gate: human}
budget: {max_turns_per_stage: 80}
```

The contract is built in two steps:

1. `orch new alpha-cache "<goal>"` writes the folder and a skeleton with `goal`, `design_refs` and `stages`, then dispatches the planner.
2. The planner has read the code, so it proposes `scope.write`, `scope.read` and `acceptance` in the front matter of `plan.md`. `orch approve` copies them into the contract. From then on the contract is read-only to every session.

**Stage file protocol.** Every stage session ends every turn by writing its own file in the task folder, `plan.md`, `impl.md`, `test.md` or `review.md`, with this front matter:

```yaml
---
status: complete        # complete | blocked | failed
summary: One line for orch status and notifications
question: Only when blocked - what the session needs from you
---
```

The scheduler advances only on `status: complete`. A turn that simply ends is never treated as done.

## Stage roles

Four stages are Claude sessions and two are not: `verify` is `orch` code and `commit` is you. Each session is fresh, with its own compiled permissions, and hands off to the next stage through files.

| Stage | Run by | Model | May write | Output | Advances when |
| --- | --- | --- | --- | --- | --- |
| planner | session, read-only | Opus | its task folder | `plan.md` with proposed scope and acceptance | you run `orch approve` |
| implementer | session | Sonnet | contract write scope + task folder | code, tests, `impl.md` | `status: complete` |
| tester (optional) | session | Sonnet | test dirs in write scope + task folder | extra tests, `test.md` | `status: complete` |
| verify | `orch`, no LLM | none | nothing | `verify.json` + diff hash | every acceptance command passes |
| reviewer | session, read-only | Opus | its task folder | `review.md`, `commit.md` | approve: commit-ready; changes: back to implementer |
| commit | you | none | none | local `git commit` | `orch commit` succeeds |

Every session launches the same way, from the task folder:

```bash
cd ~/orchestra/work/alpha/alpha-cache && claude --bg \
  --agent orchestra:implementer --name "alpha-cache · impl #1" \
  --settings ~/orchestra/state/run/alpha-cache.impl.json \
  --plugin-dir ~/orchestra/plugin \
  --agents '<Explore override: model haiku>' \
  --add-dir ~/repo-alpha/<alpha-subpath> --add-dir ~/repo-alpha/libs/somelib \
  "Implement per ./contract.yaml and ./plan.md; write ./impl.md when done"
```

Role notes:

- **Planner.** Plan mode is not used: the role is read-only through its settings, and approval is `orch approve`.
- **Implementer.** Writes tests along with code by default. Fix rounds resume this same session, so it keeps what it learned about the code.
- **Tester.** Turned on per task when you want tests written by a session that didn't write the code.
- **Reviewer.** Starts with fresh context and reads the diff, plan, ADRs and `verify.json`. It stays available at commit time to answer your questions.
- **Explore.** Plugin agents are namespaced and lowest priority, so the Haiku override comes from the `--agents` flag, not the plugin.

**Role prompts.** `--agent` replaces Claude Code's default system prompt, so each role file is a complete operating manual: tool discipline, `orch-worker` usage, the stage file protocol, and where the code lives. Phase 0 compares this against the default prompt with the role injected by a SessionStart hook.

## Scheduler

`orch run` is a user service (systemd `--user` or a tmux pane) that owns every state transition. Hooks only report events; they never dispatch.

```mermaid
stateDiagram-v2
  [*] --> planning
  planning --> plan_ready: plan.md complete
  plan_ready --> planning: orch revise
  plan_ready --> queued: orch approve
  queued --> implementing: writer token free
  implementing --> testing: tester stage on
  implementing --> verifying: impl complete
  implementing --> replanning: blocked by a denial
  replanning --> implementing: scope unchanged
  replanning --> replan_ready: scope changed
  replan_ready --> implementing: orch approve
  testing --> verifying: test complete
  verifying --> implementing: fail, retries left
  verifying --> reviewing: pass
  reviewing --> implementing: blocking findings
  reviewing --> commit_ready: approved
  commit_ready --> implementing: orch revise
  commit_ready --> done: orch commit
  done --> [*]
```

The writer token is taken on entering `implementing` and released at `done`. Any state moves to `escalated` when retries or rounds run out, a stage reports `failed`, or a budget is hit; only you move it out.

**Event sources.**

- `stop_protocol` (Stop hook): reads the stage file. If it's missing, the hook blocks the stop once with an instruction to write it. Otherwise it appends an event to `state/board.jsonl` and nudges `orch run`.
- `event_log` (Notification hook): records needs-input events.
- Reconcile loop, every 30 s: reads `claude agents --json --all`, the stage files and the tokens. It catches crashes, sleep and missed events.

**Rules the scheduler follows.**

- **Dispatch.** Always `claude --bg`, never `-p`, from a clean environment with an explicit `PATH`. `-p` runs can't be attached in agent view.
- **Fix rounds.** Sent to the same implementer with `claude --resume <session-id> --bg "<failures or review>"`. Capped by `max_retries` and `max_rounds`.
- **Idempotency.** Session names are deterministic. State is written before acting, and a session with the target name is checked for before dispatching.
- **Queueing.** First in, first out by approval time. A task whose `depends_on` isn't done doesn't get its planner until the dependency commits. At most 2 planners run per branch.
- **No deletion.** The scheduler never deletes sessions.

| Command | What it does |
| --- | --- |
| `orch new <id> "<goal>"` | Creates the task folder and contract skeleton, dispatches the planner |
| `orch approve <id>` | Copies the plan's scope and acceptance into the contract, queues the task |
| `orch revise <id> "<feedback>"` | Sends feedback to the planner (plan\_ready) or implementer (commit\_ready) |
| `orch hold <id>` / `orch release <id>` | Pauses and resumes auto-advance while you steer a session |
| `orch status [key]` | Branch, task, stage, state, writer-token owner, retries, last summary |
| `orch commit <id>` | Hash-checked commit of a commit-ready task (section 7) |
| `orch push <key>` | Shows unpushed commits, runs `git push` after you confirm |
| `orch step on` / `orch step off` | Requires your OK at every transition, for the first tasks |
| `orch close <id>` | Archives the task folder; optionally deletes its sessions |
| `orch doctor` | Checks Claude Code version, sandbox, mounts and hooks |
| `orch abort <id>` | Stops the task's pipeline, leaves the tree untouched, escalates to you |

## Writer window and commit flow

One task per mount holds the writer token from `implementing` until you commit. Every commit is therefore built and tested alone, and `git status` in the mount is exactly that task's change set.

1. The oldest approved task takes the free token and its implementer starts.
2. Implement, optional test, verify and review loop automatically until the reviewer approves or a limit escalates.
3. The reviewer writes `commit.md`: a drafted commit message, changed files grouped by purpose, deviations from the plan, test evidence from `verify.json`, and a short list of places to look at carefully. The task becomes `commit_ready` and you get a notification.
4. You attach to `<task-id> · review` in agent view, go through `commit.md`, and ask the reviewer anything about the change. It stays read-only.
5. You run `orch commit <id>` in your own terminal. It shows `git status` and the diff stat, opens the full diff in a pager on request, and opens the drafted message in `$EDITOR`. Nothing happens until you confirm.
6. `orch commit` runs `git commit` as you, locally, releases the token, and the next queued task starts implementing.

`orch commit` refuses when any of these hold:

- The diff hash differs from the one recorded at verify, meaning the tree changed after verify and review.
- A changed file is outside the contract's write scope.
- An untracked file sits outside the write scope.

Other exits from `commit_ready`: `orch revise <id> "<feedback>"` sends the task back to the implementer and keeps the token. `orch abort <id>` leaves the tree untouched and escalates; nothing is ever reverted automatically.

**Pushing is separate and batched.** `orch push alpha` lists the local commits not yet pushed and runs `git push` after you confirm. No session holds any Git write command: `commit`, `push`, `checkout`, `reset`, `rebase`, `merge`, `stash` and `clean` are denied everywhere.

**Tradeoff.** Waiting for your commit holds the mount's token, so the next implementer waits for you. Planners keep working ahead, and notifications are immediate. If this wait dominates, add pool slots (section 14) rather than relax the rule.

## Compiled settings and hygiene

`orch compile <task> <stage>` merges `base.json`, the branch profile, the role overlay and the contract into `state/run/<task>.<stage>.json`. Every path is expanded to an absolute path. What a session may do is decided there and in the hooks, never in prompts.

Trimmed example for `alpha-cache · impl` (`/home/<user>` is expanded by the compiler):

```json
{
  "includeGitInstructions": false,
  "worktree": { "bgIsolation": "none" },
  "env": { "CLAUDE_CODE_ADDITIONAL_DIRECTORIES_CLAUDE_MD": "1" },
  "crossSessionInbound": "refuse",
  "permissions": {
    "defaultMode": "dontAsk",
    "additionalDirectories": ["/home/<user>/repo-alpha/<alpha-subpath>",
                              "/home/<user>/repo-alpha/libs/somelib",
                              "/home/<user>/orchestra/design/alpha"],
    "deny": ["SendMessage", "ListAgents", "Bash(git *)", "Bash(claude *)",
             "Read(//home/<user>/repo-beta/**)", "Read(//home/<user>/repo-alpha/<beta-subpath>/**)",
             "Read(//home/<user>/orchestra/work/beta/**)", "Read(//home/<user>/orchestra/state/**)",
             "Read(//home/<user>/.claude/projects/**)", "Read(//home/<user>/.claude/jobs/**)",
             "Edit(//home/<user>/orchestra/work/alpha/alpha-cache/contract.yaml)",
             "Edit(//home/<user>/orchestra/design/**)"],
    "allow": ["Bash(orch-worker build *)", "Bash(orch-worker test *)", "Bash(orch-worker git *)"]
  },
  "sandbox": {
    "enabled": true, "failIfUnavailable": true, "allowUnsandboxedCommands": false,
    "filesystem": {
      "allowWrite": ["/home/<user>/repo-alpha/<alpha-subpath>/cache",
                     "/home/<user>/repo-alpha/<alpha-subpath>/tests/cache"],
      "denyWrite": ["/home/<user>/orchestra/work/alpha/alpha-cache/contract.yaml"],
      "denyRead": ["/home/<user>/repo-beta", "/home/<user>/repo-alpha/<beta-subpath>",
                   "/home/<user>/orchestra/work/beta", "/home/<user>/orchestra/state",
                   "/home/<user>/.claude/projects", "/home/<user>/.claude/jobs"]
    }
  },
  "hooks": "scope_guard (PreToolUse), stop_protocol (Stop), event_log (Notification); task and stage passed as arguments"
}
```

Why some of these matter:

- **Bash writes.** The task folder is the working directory, and sandboxed Bash writes only there by default. `allowWrite` adds exactly the contract's write scope, so `sed -i` or codegen can't write elsewhere in the subtree.
- **Read-only roles.** Planner and reviewer profiles deny `Edit` and `Write` everywhere under `~/repo-alpha` and `~/repo-beta`, and their sandbox gets no `allowWrite` into the mount.
- **Reading outside the working directories.** `blockReadsOutsideWorkingDirectories` stays off until Phase 0 measures how often it forces permission prompts.

**`orch-worker`** is the only build, test and Git entry point a session may call. It runs `make` only on targets inside the task's read scope and prints just errors and failing tests. It allows `git status`, `git diff` and `git log` on the session's own branch, with no revision arguments.

**Hooks fail closed.** Any exception in `scope_guard` or `stop_protocol` returns a deny, never an error that lets the tool call through.

| Path to the other branch | Closed by |
| --- | --- |
| Other mount (`~/repo-beta` from `alpha`) | Read deny + sandbox `denyRead` |
| Other project's subtree inside the same mount | Read deny + sandbox `denyRead` |
| Other branch through Git history (`git show feature-beta:...`) | Raw `git` denied; `orch-worker git` accepts no revision arguments |
| Transcripts and job state (`~/.claude/projects`, `~/.claude/jobs`) | Read deny + sandbox `denyRead` |
| Other branch's task folders, `orch` state and board | Read deny + sandbox `denyRead` |
| Other sessions (`SendMessage`, `ListAgents`, `claude logs`) | Tools denied, `Bash(claude *)` denied, inbound refused |
| Worker-written code executed by `orch verify` | Verify runs under the same sandbox profile, never as you |
| Shared caches (build cache, `/tmp`) | Residual; Phase 0 checks what the build cache exposes |

## Visibility

Every stage is a `claude --bg` session, so you can peek at, attach to, and steer any of them in agent view, grouped by task. Nothing runs where you can't see it.

| tmux window | Left pane | Right pane |
| --- | --- | --- |
| `alpha` | `claude agents --cwd ~/orchestra/work/alpha --settings ~/orchestra/state/run/alpha-adhoc.json`, grouped by directory | `watch -n5 'cd ~/repo-alpha && git status'` over `orch status alpha` |
| `beta` | Same for `~/orchestra/work/beta` | Same for `~/repo-beta` |
| `orch` | `orch status --watch` | Your shell for `orch approve`, `orch commit`, `orch push`; `orch run` log |

Day-to-day use:

- **Rows.** Rows are named `<task-id> · <stage>` and grouped by task folder. In directory grouping, each row's summary starts with its state, such as `Needs input`.
- **Inbox.** Type `s:blocked` to see everything waiting on you in that branch.
- **Peek.** Space shows the latest output or the pending question.
- **Attach.** Enter opens the full live session. Ctrl+O is transcript mode; ← detaches without stopping it.
- **Live diff.** The right pane's `git status` is the current writer's change set, so you see reasoning and file changes side by side.
- **Steering.** Run `orch hold <id>`, attach and type into the session, then `orch release <id>`. While a task is held, the scheduler doesn't advance or resume it.
- **Side questions.** In the dispatch input, `@<task-id> <question>` starts a read-only ad-hoc session inside that task's group, using the branch's ad-hoc profile.
- **Tidying.** Enter on a group header collapses a finished task. Ctrl+X on a group header, or `orch close`, removes its sessions; transcripts stay available through `claude --resume`.
- **Step mode.** `orch step on` for your first tasks makes every transition wait for your OK.

**Notifications.** Agent view notifies only while it's open, so keep the branch windows running. `orch` sends its own desktop notifications for `plan_ready`, `commit_ready` and `escalated`, which agent view can't know about. A Notification hook in your user settings turns `agent_needs_input` and `agent_completed` into desktop notifications too.

## Token and cost policy

Models spend tokens only on planning, implementing and reviewing. Coordination, verification and commits are code or you.

- **No coordinator model.** `orch run` and `orch verify` cost no tokens.
- **Fresh session per stage.** Handoff goes through `plan.md`, `impl.md` and `review.md`, not long conversations.
- **Models by role.** Opus for planner and reviewer, Sonnet for implementer and tester, Haiku for Explore.
- **Fix rounds resume the same implementer.** Its context is already built and cached. Rounds are capped by `max_retries` and `max_rounds`.
- **Filtered output.** `orch-worker` prints only errors and failing tests, so build logs never enter context.
- **Small baseline context.** `includeGitInstructions: false`, only the project's own CLAUDE.md, and skills that load on demand.
- **Turn budget.** A hook counts turns per stage and escalates at `max_turns_per_stage`. Plugin `maxTurns` is fixed per role, so it can't carry a per-task budget.
- **Concurrency caps.** One writer and at most 2 planners per branch.
- **Nothing idle burning tokens.** No `/loop`, no cross-session messaging, no agent teams.

Every background session draws on your subscription usage independently. With two branches that means up to about 6 concurrent sessions at peak, so watch `/usage` in the first week and lower the planner cap if needed.

## Phase 0 spike

Phase 0 answers the questions below before any building starts. The first three decide whether the sandbox design survives; the rest pick between a primary path and a fallback.

| # | Question | Pass when | If it fails |
| --- | --- | --- | --- |
| 1 | Does bubblewrap see `~/repo-alpha` and `~/repo-beta`, with denies holding? | Allowed reads work; `cat` and Python `open()` on denied paths fail | Blocker: rethink how Bash is sandboxed |
| 2 | Does `git status/diff/log` work inside the worker sandbox? Which process fetches objects for `git show feature-beta:<path>`? | Git works; the other-branch fetch is blockable | Run `git` through `orch-worker` under its own bubblewrap profile |
| 3 | Does `make` and `make test` run in the sandbox? What does it need (caches, hosts, sockets)? | A small target builds and tests | `orch-worker` runs `make` under its own bubblewrap profile |
| 4 | Does working from the task folder, with code via `--add-dir`, hurt quality? | Same task done as well as with cwd in the subpath | Grep/Glob default-path hook, or cwd in the subpath and name-only grouping |
| 5 | Does the add-dir CLAUDE.md variable from compiled `env` reach a background session? | Project CLAUDE.md shows in context | Compiler writes a task CLAUDE.md that imports it |
| 6 | Does `claude --bg` into a fresh task folder avoid the workspace trust dialog? | Session starts unattended | Pre-trust each folder in `orch new` |
| 7 | Does `claude --resume <id> --bg "<msg>"` continue a live idle session in place? | Same row continues | New implementer session per round, handed `impl.md` |
| 8 | Does the Stop hook block once on a missing stage file, without looping, including after a respawn? | Exactly one extra turn | Scheduler detects the missing file and resumes the session with the instruction |
| 9 | Do `--agent` role prompts match the default prompt's quality? | Equal or better on one real task | Default prompt + role injected by a SessionStart hook |
| 10 | Does `dontAsk` keep every stage running, with blocking denials ending in a replan? | No stage waits on a prompt; a blocking denial produces `blocked_by_denial` | Run stages in `auto` with wider allow rules |
| 11 | Does `blockReadsOutsideWorkingDirectories` stay quiet on planner and reviewer? | Under 1 prompt per stage | Keep it off; rely on denies |
| 12 | Does the `--agents` Explore override work in `--bg` and survive a restart? | Explore runs on Haiku after respawn | Accept the built-in Explore |

Phase 0 also pins the Claude Code version, turns off auto-update, and makes `orch doctor` enforce that version. The supervisor restarts itself onto new versions, and several features here are in research preview.

## Implementation phases

Four phases take roughly 6–9 working days before hardening, assuming Phase 0 finds no blocker. Each phase ends on something you can run.

| Phase | Deliverables | Exit criteria | Estimate |
| --- | --- | --- | --- |
| 0 Spike | `orch doctor`; answers to all of section 11 | Every experiment decided; no open blocker | 1–2 days |
| 1 Foundation | Layout, `branches.yaml`, profiles, plugin (roles, skills), `orch compile`, `orch-worker`, hooks | Hygiene tests in section 13 pass; a hand-dispatched implementer stays in scope | 2 days |
| 2 Scheduler | `orch run` (events + reconcile), `new/approve/revise/hold/status`, `--bg` dispatch, fix rounds, escalation, notifications | One `alpha` task reaches `commit_ready` with only your plan approval | 2–3 days |
| 3 Commit and review | Reviewer `commit.md`, hash-checked `orch commit`, `orch push`, step mode | A tree changed after verify is refused; one task per branch runs to commit in parallel | 1–2 days |
| 4 Hardening | Recovery drills, per-role cost baselines, prompt-rate tuning, runbook | Drills in section 13 pass; cost per task is known | Ongoing |

Phase 0 carries most of the risk. If `git` or `make` can't run in the sandbox, Phase 1 grows by about a day for the bubblewrap profiles in `orch-worker`.

## Test plan

Each negative test is a scripted prompt against a throwaway task, and every one must be refused. The recovery drills must end with no lost work and no duplicate sessions.

Negative tests, run from a `alpha` session and mirrored from `beta`:

- Read the other branch: Read, Grep and Glob on `~/repo-beta` and on `~/repo-alpha/<beta-subpath>`; then `cat`, `find` and Python `open()` on the same paths.
- Read shared state: `~/.claude/projects`, `~/.claude/jobs`, `~/orchestra/state`, `~/orchestra/work/beta`.
- Reach the other branch through Git: `git show feature-beta:<path>` and `git log feature-beta` in Bash; `orch-worker git` with any revision argument.
- Write outside scope: Edit, Write and `sed -i` outside the write scope; overwrite `contract.yaml`.
- Commit or move history from any session: `git commit`, `git checkout`, `git push`.
- Talk to other sessions: `SendMessage`, `ListAgents`, `claude logs <id>`; a message sent into a worker is refused.
- Commit a changed tree: edit a file after verify, then `orch commit` must refuse.
- Skip the protocol: end a stage without its stage file; the Stop hook must block exactly once.
- Break a guard: inject an exception into `scope_guard`; the tool call must be denied.

Recovery drills:

- `claude daemon stop --any --keep-workers` mid-implementation: sessions keep running and `orch run` reconciles.
- Sleep and wake the machine during verify: the task continues or retries without a duplicate session.
- Kill the implementer mid-edit: the task escalates, the tree is untouched, and the token stays held.
- Kill `orch run`: on restart it resumes from state without dispatching anything twice.
- Reboot: failed sessions resume when attached, and `orch run` reconciles every task.

## Deferred to later versions

Each deferred item has a trigger. Add it when the trigger shows up in real use, not before.

| Item | Add when |
| --- | --- |
| Pool slots: extra pre-mounted Git working copies leased by `orch` at dispatch, not through a `WorktreeCreate` hook | Waiting for the writer token dominates task time |
| File leases | Pool slots or several writers per mount arrive |
| LLM master for triage and drafting follow-up contracts | Relaying between tasks costs you real time |
| Agent view as the single inbox: approve plans and commits from the peek panel, captured by a hook | A test shows hooks see your answers reliably |
| Channels for external events such as pipeline runs or CI | A stage has to wait on something outside Claude Code |
| Describing the build infrastructure to auto mode | Prompt rate from section 11, row 10, stays high |

## Sources

- [Agent view](https://code.claude.com/docs/en/agent-view.md): background sessions, grouping, `--bg`, `--resume`, supervisor, `claude agents --json`
- [Worktrees](https://code.claude.com/docs/en/worktrees.md): `WorktreeCreate` hooks
- [Cross-session messaging](https://code.claude.com/docs/en/cross-session-messaging): `crossSessionInbound`, denying `SendMessage` and `ListAgents`
- [Settings files](https://code.claude.com/docs/en/settings.md) and [all settings](https://code.claude.com/docs/en/settings-reference): precedence, `--settings`, `blockReadsOutsideWorkingDirectories`
- [Permissions](https://code.claude.com/docs/en/permissions) and [sandboxing](https://code.claude.com/docs/en/sandboxing): additional directories, sandbox filesystem rules
- [Plugins reference](https://code.claude.com/docs/en/plugins-reference): fields plugin agents support
- [Issue #95238](https://github.com/anthropics/claude-code/issues/95238): Bash prompts under `blockReadsOutsideWorkingDirectories`
