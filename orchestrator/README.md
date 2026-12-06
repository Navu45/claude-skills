# Orchestra

**What it solves:** one agent that plans, writes and reviews its own code produces unchecked changes, and a long-running agent loses work when it crashes. Orchestra splits each coding task between a planner, an implementer and a reviewer, each in a fresh context, runs tasks on two branches in parallel, and stops for you at two points: approving the plan and making the commit.

**How it works**

```mermaid
flowchart LR
    P[Planner] --> A{You approve}
    A --> I[Implementer]
    I --> V[Verify by code]
    V --> R[Reviewer]
    R -- changes --> I
    R -- approve --> C{You commit}
```

- Stages hand off through files (`plan.md`, `impl-N.md`, `review-N.md`); the next stage starts only when a file says `status: complete`.
- Failed verifies, review rounds and replans are capped; past a limit the task escalates to you.
- `orch/` is the scheduler: a Python function re-run on every event, with every finished step saved to a file, so crashes and restarts lose nothing. It refuses a commit if the code changed after verify or touches files outside the plan. 44 tests run against a fake `claude`.
- `orchestra-task/` runs the same pipeline from one Claude Code session, without `orch`. Role files are in `agents/` and `orch/rules/roles/`; the designs are in `design/`.

**Agents at once:** up to 6 with `orch`. On each of the two branches, one implementer or reviewer writes while up to two planners work ahead on the next tasks. The single-session `orchestra-task` runs one subagent at a time.
