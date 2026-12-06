# Orchestra v3 — replay design

One Python function per pipeline, re-run on every event; every step memoized to a JSON file in `state/`. No daemon, no event log, no transition table. Supersedes the v2 scheduler ([v2-pipeline.md](v2-pipeline.md)); everything you see and touch from v2 stays.

## Summary and what changes

v3 keeps everything you see and touch from v2: one background session per stage, grouped by task in agent view; one writer per mount; your two gates, plan approval and commit; rules and prompts in YAML and Markdown. It replaces the engine underneath.

The engine is one idea. The pipeline is an ordinary Python function that is re-run from the top on every event, and every step it takes is memoized to a JSON file. Completed steps return their saved result at once, so re-running is free. A step that can't finish yet raises `Waiting`; the function exits, and the next event runs it again. Crash recovery, resume after sleep, and redo all follow from that: delete a step file and the step runs again.

| Area | v2 | v3 |
| --- | --- | --- |
| Pipeline definition | `pipeline.yaml` transition table interpreted by `engine.py` | `task_pipeline()` in `pipeline.py`, about 90 lines of linear Python |
| State | Append-only `events.jsonl`, state rebuilt by replay | `state/<task>/steps/*.json`, one file per completed step, plus `status.json` |
| Process model | `orch run` daemon with a reconcile loop | No daemon; `orch advance <task>` called by hooks, your commands, and a one-minute timer |
| Stop hook | Emits an event | Writes the stage file, then calls `orch advance` detached |
| Human gates | `gates.yaml` mapping typed words to events | `orch approve / revise / commit / abort` write a gate file; typed words can return as a hook later |
| Writer token and queue | Engine state | An atomic token file; the queue is derived from `status.json` files, in approval order |
| Action verbs | Vocabulary in `vocab.py` and `actions.py` | Plain functions: `claude.start`, `claude.result`, `run_verify`, `take_token` |
| `orch check` | 234 lines validating the state machine | About 40 lines: rules files exist, placeholders can be filled |
| `compile.py` | Layered profile compiler | `claude.settings(task, role)`, one function |
| Tests | Replay unit tests of the engine | Black-box integration tests through the CLI against a fake `claude`, with real `git` and `make` on a real mount |
| Code | 1,055 lines for 3 of 7 build steps | About 400 lines in total |

Unchanged from v2: the hygiene settings and Git deny rules, the `work/<task>/` stage files and their front matter, the review rubric and backlog, the commit package and the hash-checked `orch commit`, and the sandbox checks from Phase 0.

## The engine

`durable.py` is the whole engine: three primitives and one entry point.

```python
class Waiting(Exception):   """Can't go further yet. advance() exits; the next event retries."""
class Escalate(Exception):  """A limit was hit or a stage failed. The task stops until you act."""

class Checkpoint:
    def __init__(self, task_dir):
        self.dir = task_dir
        (task_dir / "steps").mkdir(parents=True, exist_ok=True)

    def step(self, name, fn, *args):
        """Run fn once, ever. On replay, return the saved result instead."""
        path = self.dir / "steps" / f"{name}.json"
        if path.exists():
            return json.loads(path.read_text())["result"]
        result = fn(*args)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"step": name, "at": now(), "result": result}, indent=2))
        tmp.replace(path)                 # atomic rename: a crash never leaves a half-written step
        return result

    def wait(self, name, ready):
        """ready() returns a result, or None meaning 'not yet'."""
        path = self.dir / "steps" / f"{name}.json"
        if path.exists():
            return json.loads(path.read_text())["result"]
        result = ready()
        if result is None:
            raise Waiting(name)
        return self.step(name, lambda: result)

    def gate(self, name, *choices):
        """A human gate: waits until gates/<name>.<choice> exists."""
        def ready():
            for c in choices:
                p = self.dir / "gates" / f"{name}.{c}"
                if p.exists():
                    return {"choice": c, "text": p.read_text().strip()}
        return self.wait(name, ready)


def advance(task_id):
    d = STATE / task_id
    with flock(d / ".lock"):              # one advance per task at a time
        try:
            result = task_pipeline(Checkpoint(d), load_task(d), load_rules())
            write_status(d, state="done", result=result)
        except Waiting as w:
            write_status(d, state="waiting", on=w.args[0])
        except Escalate as e:
            write_status(d, state="escalated", why=str(e))
```

Two rules keep replay correct:

1. **Replay is deterministic.** Step names come from loop counters only, never from time or randomness, and the pipeline reads nothing but checkpoints and rules.
2. **Side effects live in steps and are idempotent.** Launching a session, taking the token and committing each check for their own prior effect before acting. If a crash lands between the effect and its step file, the replay repeats the check, not the effect.

Step results are dicts saved as JSON, not pickles. Nothing a stage returns is a Python object, and JSON stays readable in the editor and diffable in tests.

## Layout

```
~/orchestra/
  rules/                          you tune these; no code
    limits.yaml                   plan_revisions, fix_rounds, review_rounds, replans, planners_per_branch, stall_minutes
    stages.yaml                   per role: model, profile, prompt, output file
    commands.yaml                 claude / git / notify command templates
    branches.yaml                 alpha, beta: mount, Git branch, subpath, denies
    profiles/*.yaml               permissions per role
    prompts/*.md                  first prompt, fix_round, review_feedback, re_review, replan, your_feedback
    roles/*.md                    planner, implementer, reviewer
  work/<key>/<task-id>/           session working directory: contract.yaml, plan.md, impl-N.md, review-N.md, commit.md
  state/<task-id>/
    task.json                     request, branch, created
    steps/                        plan.start.json, plan.done.json, plan_gate-0.json, impl-0.start.json, ...
    gates/                        plan_gate-0.approve, commit_gate-2.commit   (written by your commands)
    settings/<role>.json          compiled Claude settings for this task's sessions
    status.json                   waiting | done | escalated, and what it waits on
    .lock                         flock for advance
  state/locks/<key>.writer        the writer token; contains the owning task id

~/src/orchestra/orch/             git repo with tests
  durable.py    step, wait, gate, advance                     ~60 lines
  pipeline.py   run_stage, task_pipeline                      ~90
  claude.py     start, result, stop, settings                 ~120
  verify.py     acceptance commands through orch-worker       ~40
  cli.py        new, approve, revise, commit, abort, advance, status, redo, doctor   ~80
  hooks/stop    writes the stage-file event, calls advance    ~15
```

The code repo stays outside `~/orchestra`, so its CLAUDE.md never loads into task sessions as an ancestor file.

## The pipeline

A Claude stage is two steps, start and done, so a crash between launching a session and its finish never launches twice:

```python
def run_stage(cp, task, role, name, resume=None, prompt=None, **fill):
    sid = cp.step(f"{name}.start", claude.start, task, role, name, resume, prompt, fill)
    return cp.wait(f"{name}.done", lambda: claude.result(task, name, sid))
```

The function below is the v2 state diagram written as control flow. Counters are the retry limits; `n` numbers implementer rounds so every step name is unique.

```python
def task_pipeline(cp, task, rules):
    lim = rules.limits

    # Plan, then your gate. Revise resumes the same planner.
    plan = run_stage(cp, task, "planner", "plan")
    for r in range(lim.plan_revisions + 1):
        g = cp.gate(f"plan_gate-{r}", "approve", "revise")
        if g["choice"] == "approve": break
        plan = run_stage(cp, task, "planner", f"plan-{r+1}",
                         resume=plan["session"], prompt="your_feedback", feedback=g["text"])
    else:
        raise Escalate("plan revisions")
    cp.step("apply_plan", apply_plan, task, plan)              # scope and acceptance into the contract

    cp.wait("writer_token", lambda: take_token(task) or None)  # one writer per mount

    n = fixes = reviews = replans = 0
    rev_session = None
    impl = run_stage(cp, task, "implementer", "impl-0")
    while True:
        if impl["status"] == "blocked" and impl["blocker"] == "denial":
            replans += 1
            if replans > lim.replans: raise Escalate("replans")
            plan = run_stage(cp, task, "planner", f"replan-{replans}",
                             resume=plan["session"], prompt="replan", finding=impl["detail"])
            if plan["scope_changed"]:
                cp.gate(f"replan_gate-{replans}", "approve")
                cp.step(f"apply_plan-{replans}", apply_plan, task, plan)
            n += 1; impl = run_stage(cp, task, "implementer", f"impl-{n}"); continue
        if impl["status"] != "complete":
            raise Escalate(impl["summary"])

        v = cp.step(f"verify-{n}", run_verify, task)
        if not v["passed"]:
            fixes += 1
            if fixes > lim.fix_rounds: raise Escalate("verify")
            n += 1; impl = run_stage(cp, task, "implementer", f"impl-{n}",
                                     resume=impl["session"], prompt="fix_round", failures=v); continue

        rev = run_stage(cp, task, "reviewer", f"review-{n}",
                        resume=rev_session, prompt="re_review" if rev_session else None)
        rev_session = rev["session"]                            # later reviews resume the first reviewer
        if rev["verdict"] != "approve":
            reviews += 1
            if reviews > lim.review_rounds: raise Escalate("review")
            n += 1; impl = run_stage(cp, task, "implementer", f"impl-{n}",
                                     resume=impl["session"], prompt="review_feedback", review=rev); continue

        cp.step(f"backlog-{n}", append_backlog, task, rev)
        cp.step(f"notify-{n}", notify, task, "commit_ready")
        g = cp.gate(f"commit_gate-{n}", "commit", "revise", "abort")
        if g["choice"] == "revise":
            n += 1; impl = run_stage(cp, task, "implementer", f"impl-{n}",
                                     resume=impl["session"], prompt="your_feedback", feedback=g["text"]); continue
        cp.step("release_token", release_token, task)
        if g["choice"] == "commit": return "done"
        raise Escalate("aborted")
```

Adding a stage is one more `run_stage` line. Changing a limit is `limits.yaml`. Changing the order of stages is an edit to this function, which is the trade for dropping the transition table: the function is kept short and linear so that edit stays easy.

`run_verify` reads the acceptance commands from the task's contract and runs them through `orch-worker`, so worker-written code runs under the same sandbox profile the implementer had. It returns `{"passed": bool, "failures": ..., "diff_hash": ...}`; the hash is what `orch commit` checks against.

## Claude adapter

`claude.py` is the only module that knows the `claude` binary. Four functions, all running the templates in `commands.yaml`, so every stage stays a row in agent view.

| Function | Contract |
| --- | --- |
| `start(task, role, name, resume, prompt, fill) -> session_id` | Names the session `<task> · <name>`. If `claude agents --json --all` already lists that name, returns its id without launching; this is what makes a replayed start safe. Otherwise writes the role's settings if missing, fills the `dispatch` or `resume` template with the prompt, settings path and add-dirs, runs it from `work/<key>/<task>/`, and returns the id. |
| `result(task, name, sid) -> dict or None` | Reads `work/<key>/<task>/<name>.md`. If its front matter has a `status`, returns it plus `session`. Otherwise looks the session up: missing, failed, or exited without a stage file gives `{"status": "failed", "summary": ...}`; still running or waiting for input gives `None`. |
| `stop(sid)` | Runs the `stop` template. Used by `orch redo`. |
| `settings(task, role) -> path` | Writes `state/<task>/settings/<role>.json` from the role profile and the branch entry: absolute paths, denies, sandbox, hooks. The v2 compiler as one function. |

Swapping in the Agent SDK later means replacing these four functions and losing the agent-view rows, since SDK sessions run inside the calling process. The CLI stays.

## Events, queue and atomicity

The design is event-driven without a listener: every event ends by calling `orch advance`, and advance works out what the event unlocked by replaying the task.

| Event | What calls advance |
| --- | --- |
| A stage finished | The session's Stop hook writes the stage file, then runs `setsid orch advance <task> &` so the hook returns at once |
| You decided | `orch approve / revise / commit / abort <task>` write `gates/<gate>.<choice>` (the gate name comes from `status.json`), then advance |
| A task released its mount | `orch commit` and `orch abort` release the token, then run `orch advance --branch <key>` |
| Timer | A systemd user timer runs `orch advance --all` every minute: the safety net for missed hooks, sleep, and dead sessions; it also sends stall notifications |

**Starting the next task when one finishes.** There is no task list to keep in sync with the logs. A task waiting for its mount has `status.json` saying `waiting: writer_token`. `orch advance --branch alpha` advances those tasks in approval order, taken from the timestamp in each task's approve step file. The first whose `take_token` succeeds goes on to its implementer; the rest raise `Waiting` again and stay queued. The queue is a function of the state files, so it can't go stale.

**Atomicity.** Three primitives, each atomic on POSIX, cover every shared write:

- Step, status and gate files are written to a temp file and renamed into place. A reader sees the old file or the new one, never a partial one.
- The writer token is taken with an exclusive create (`O_CREAT | O_EXCL`) of `state/locks/<key>.writer` containing the task id, and released by unlinking it only when the content matches. Two tasks can't both take it.
- `advance` holds an `flock` on the task's `.lock`, so a hook-triggered and a timer-triggered advance never interleave.

No transaction across files is needed, because a step's effect on state is exactly one file and every side effect is idempotent: `start` looks the session up by name before launching, `take_token` checks the owner, and `orch commit` checks `git log -1` against the drafted message before committing again. A crash between the effect and its step file makes the replay repeat the check, not the effect.

**Stalls and dead sessions.** A session that stops without a stage file, or disappears from `claude agents`, makes `result` return `failed` and the task escalates; `orch redo` restarts the stage. A session that is still running but whose transcript hasn't changed for `stall_minutes` only triggers a notification from the timer; you attach to see why.

**Concurrency caps.** `orch new` refuses a task when `planners_per_branch` tasks on that branch are still planning. Everything else is serialized by the token.

## Your commands

| Command | What it does |
| --- | --- |
| `orch new <id> "<goal>" [--input <path>...]` | Creates `state/<id>` and `work/<key>/<id>`, copies inputs into the task folder, advances, which launches the planner |
| `orch approve <id>` / `orch revise <id> "<text>"` | Write the gate file for the gate the task waits on, then advance |
| `orch commit <id>` | Shows `git status`, the diff stat and the drafted message from `commit.md`; on your confirmation checks the tree's hash against `verify-N.json`, runs `git commit`, writes the gate file, advances the task and then the branch |
| `orch abort <id>` | Writes `commit_gate-N.abort`; the tree is left untouched |
| `orch status [key]` | A table from the `status.json` files: task, state, what it waits on, token owner, round counters read from step names |
| `orch redo <id> <step>` | Stops that step's session if it has one, deletes its step file and every later one, advances |
| `orch advance <id>` / `--branch <key>` / `--all` | The engine entry point; called by hooks and the timer, rarely by you |
| `orch doctor` | Checks the `claude` binary and its flags, the mounts, the sandbox, and that the Stop hook and timer are installed |

## What stays declarative

Everything you tune stays in `rules/`, unchanged from v2 except for two files that no longer exist.

| File | Holds |
| --- | --- |
| `limits.yaml` | Every round and retry limit, the planner cap, stall minutes |
| `stages.yaml` | Model, profile, prompt and output file per role |
| `commands.yaml` | The literal `claude`, `git` and `notify` templates |
| `branches.yaml` | Mounts, Git branches, subpaths, denies |
| `profiles/`, `prompts/`, `roles/` | Permissions, messages sent to sessions, role instructions |

Gone: `pipeline.yaml`, because the transition table is now `task_pipeline()`, and `gates.yaml`, because gates are your commands. `orch check` shrinks to confirming the rules files exist and that every placeholder in `commands.yaml` and `prompts/` can be filled from a task.

## Tests

Only black-box integration tests, with one fake: `claude`. `git` and `make` are real and run on a real mount from `branches.yaml`. A test touches what a user or a hook touches: the CLI, `rules/`, `state/`, `work/`, the mount, and the binaries on `PATH`. It asserts on files in `state/`, `work/` and the mount, on `orch status` output, and on what the fake `claude` was called with. No test imports an `orch` module or checks a function.

**Harness.** `tests/harness.py` builds a temp `ORCH_HOME` with small limits and a `PATH` starting with `tests/bin/`, which holds the fake `claude`. It appends every invocation to `calls.jsonl`, prints a session id for `--bg`, answers `agents --json --all` from what it launched, and on each launch does what its scenario says: applies `edits` (files to write or append inside the write scope, which is what a real implementer leaves behind) and writes the stage file (`complete`, `blocked` with a question or a denial, `failed`, a review verdict, or nothing, to stand for a session still running or dead). Scenarios are YAML files under `tests/scenarios/`, so most new tests are one scenario plus an assertion.

**The mount.** Tests run on the real mounts and stay safe next to real work by behaving like a task:

- The harness takes the mount's writer token before the first test and releases it after the last, so tests can't overlap a real implementer. Tests are serialized for the same reason.
- The fake `claude`'s edits land in a scratch directory `<subpath>/orch_test/` that the harness creates with a tiny test target (one test that passes or fails as the scenario says) and deletes afterwards, which leaves `git status` clean. `scope.write` in test contracts points at that directory.
- Only the commit tests move the mount: `git checkout -b orch-test-<timestamp>`, `orch commit`, `git checkout` back, delete the branch. If a test dies half way, the mount is left on the test branch, and `orch doctor` reports that.
- The first `make` on the scratch target is the slow part; the harness runs it once at setup, so each test pays for a cached rebuild.

**One test per step.** Each starts from a state directory the harness prepares with the step files that would exist at that point, runs `orch advance` once, and checks the contract:

| Step | Given | Then |
| --- | --- | --- |
| `plan.start` | fresh task | one `claude` launch with role planner and name `<task> · plan`; `plan.start.json` holds the session; status `waiting: plan.done` |
| `plan.done` | scenario writes `plan.md` | `plan.done.json` holds its front matter; status `waiting: plan_gate-0` |
| `plan_gate` | approve / revise | approve: `apply_plan.json` and the contract updated; revise: one resume call carrying the feedback, status `waiting: plan-1.done` |
| `writer_token` | held by another task / free | no implementer launched, status `waiting: writer_token` / `impl-0.start.json` and the token names this task |
| `impl.done` | complete / blocked question / blocked denial / failed | verify ran / escalated with the question / replan launched / escalated |
| `replan` | scope unchanged / changed | `impl-1.start.json` with no gate / status `waiting: replan_gate-1` |
| `verify` | scratch test passes / fails / fails past limit | `orch-worker` runs `make test` on the scratch target under its own sandbox profile and `verify-N.json` names the failing test; reviewer launched / `impl-1` resumed with the failures / escalated |
| change set | edits in the scenario | `git status` and `git diff --stat` in `commit.md` list exactly those files |
| `review` | approve / changes / changes past limit | backlog appended and commit gate waits / `impl-1` resumed with the review / escalated. A second review resumes the first reviewer's session |
| `commit_gate` | commit / revise / abort | commit: one commit on the throwaway branch with the drafted message, token released, done / `impl-N` resumed / token released and escalated |
| diff hash | a file edited after verify | `orch commit` refuses |
| out of scope | an edit outside `scope.write` | `orch commit` refuses |
| read-only git | `orch-worker git` with a revision argument or a write command | rejected |
| idempotent start | `impl-0.start.json` deleted while the fake still lists the session | no second launch; the step file returns with the same session |
| crash | `advance` killed while `make test` runs, then rerun | verify runs again; no stage relaunched; `calls.jsonl` has the same prefix |
| `redo` | `orch redo <task> review-0` | a stop call for that session; later step files gone; a fresh reviewer launched |
| dead session | the fake lists the session as failed, no stage file | status escalated |

**Full-pipeline scenarios.** Each is a scenario file driven by repeated `orch advance` and the gate commands, asserting the final state directory, the mount, and the exact sequence in `calls.jsonl`:

- happy path: plan, approve, implement, verify, review, commit;
- one verify failure, then pass;
- one review round with blocking findings, then approve, with the same reviewer session resumed;
- a denial, a replan with a scope change, your approval, a new implementer;
- every limit reached: plan revisions, fix rounds, review rounds, replans;
- two tasks on one mount serialize in approval order while a task on the other mount runs alongside;
- restart: the harness kills `advance` at a random step and reruns until done; the end state and `calls.jsonl` equal the uninterrupted run;
- timer only: no hook calls, just `orch advance --all` in a loop, reaching the same end.

Not covered, on purpose: the real `claude`, and the sandbox Claude Code puts around a session's own commands, which the fake doesn't run inside. Those are `orch doctor`, the open checks, and the one real task at the end of the build order.

## Build order

Tests come first, because the harness is what makes everything else checkable.

1. The fake `claude`, the harness on the `beta` mount with its scratch target, and the `plan.start` test. It fails because nothing exists yet.
2. `durable.py`, `advance`, and `orch new / advance / status`. The `plan.start` and `plan.done` tests pass.
3. `pipeline.py` on the happy path with `claude.py`, and `verify.py` with `orch-worker` on the scratch target. The happy-path scenario passes up to the commit gate.
4. Loops, limits, replan, escalate, redo, then the crash and restart tests.
5. `orch commit` with the hash check, and the commit tests on the throwaway branch.
6. The real adapter: `orch doctor` checks every `claude` flag and the `agents --json` fields; `commands.yaml` is corrected where the binary differs.
7. The Stop hook, the timer unit, notifications.
8. One real task on the `beta` mount in step mode, with you approving every gate.

From `~/temp/orchestra-dev`, keep `rules/` minus `pipeline.yaml`, `gates.yaml` and the vocabulary, plus the role files and prompts. Delete `engine.py`, `events.py`, `runner.py`, `vocab.py`, `actions.py` and `hooks.py`; shrink `check.py`; fold `compile.py` into `claude.settings`. Its replay tests are not carried over.

## Open checks

The v2 engine questions are gone. What remains is about the real binaries, checked by hand with `orch doctor` and one real task.

- Does `claude --bg` print a session id, or must `start` find it through `claude agents --json --all` by name?
- The fields of `claude agents --json --all`: name, id, state, and how a dead or failed session shows.
- `claude --resume <id> --bg "<prompt>"` continues an idle background session in place.
- A Stop hook can run a detached command and return without the session waiting for it.
- Role delivery: `--append-system-prompt` versus a SessionStart hook, and which survives a background restart.
- `dontAsk` keeps stages running, and a blocking denial ends in a `blocked` stage file.
- `git` and `make` inside the worker sandbox, from v2 Phase 0 rows 1 to 3.
- Workspace trust when a session starts in a fresh task folder.
