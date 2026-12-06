"""Full-pipeline scenarios, driven by repeated `orch advance` and the gate commands, asserting the
final state, the mount, and the exact sequence of `claude` calls."""
import random
import subprocess
import sys
import time

import pytest

from harness import FAILING, PASSING, ROOT, SCRATCH, Env

T = "alpha-scratch"


@pytest.fixture
def env(tmp_path):
    return Env(tmp_path)


def test_happy_path(env):
    env.orch("new", T, "add the scratch check")
    env.orch("approve", T)
    env.orch("commit", T, "--yes")
    assert env.launches() == [("dispatch", "plan"), ("dispatch", "impl-0"), ("dispatch", "review-0")]
    assert env.status(T)["state"] == "done"
    assert env.git(env.mounts["alpha"], "log", "-1", "--format=%s").strip() == "Add scratch check"
    assert [n.split(": ", 1)[1] for n in env.notifications()] == ["plan_ready", "commit_ready"]


def test_one_verify_failure_then_pass(env):
    env.scenario({"impl-0": {"edits": [{"path": SCRATCH, "content": FAILING}], "stage": {"status": "complete"}}})
    env.orch("new", T, "g")
    env.orch("approve", T)
    env.orch("commit", T, "--yes")
    assert env.launches() == [("dispatch", "plan"), ("dispatch", "impl-0"), ("resume", "impl-1"),
                              ("dispatch", "review-1")]
    assert env.status(T)["state"] == "done"


def test_review_round_then_approve(env):
    env.scenario({"review-0": {"stage": {"status": "complete", "verdict": "changes"}}})
    env.orch("new", T, "g")
    env.orch("approve", T)
    env.orch("commit", T, "--yes")
    assert env.launches() == [("dispatch", "plan"), ("dispatch", "impl-0"), ("dispatch", "review-0"),
                              ("resume", "impl-1"), ("resume", "review-1")]


def test_denial_replan_scope_change_approval_new_implementer(env):
    env.scenario({"impl-0": {"stage": {"status": "blocked", "blocker": "denial", "detail": "needs libs"}},
                  "replan-*": {"stage": {"status": "complete", "scope_changed": True,
                                         "scope": {"write": ["src/alpha/orch_test/**", "libs/common/**"]},
                                         "acceptance": ["python3 src/alpha/orch_test/check.py"]}},
                  "impl-1": {"edits": [{"path": SCRATCH, "content": PASSING},
                                       {"path": "libs/common/util.py", "content": "X = 2\n"}],
                             "stage": {"status": "complete"}}})
    env.orch("new", T, "g")
    env.orch("approve", T)
    env.orch("approve", T)
    env.orch("commit", T, "--yes")
    assert env.launches() == [("dispatch", "plan"), ("dispatch", "impl-0"), ("resume", "replan-1"),
                              ("dispatch", "impl-1"), ("dispatch", "review-1")]
    assert "libs/common/util.py" in env.git(env.mounts["alpha"], "show", "--stat", "HEAD")


@pytest.mark.parametrize("over,why", [
    ({"impl-*": {"edits": [{"path": SCRATCH, "content": FAILING}], "stage": {"status": "complete"}}}, "verify"),
    ({"review-*": {"stage": {"status": "complete", "verdict": "changes"}}}, "review"),
    ({"impl-*": {"stage": {"status": "blocked", "blocker": "denial", "detail": "x"}}}, "replans"),
])
def test_every_limit(env, over, why):
    env.scenario(over)
    env.orch("new", T, "g")
    env.orch("approve", T)
    assert env.status(T)["state"] == "escalated" and env.status(T)["why"] == why
    assert env.token("alpha") == T  # escalation keeps the token


def test_two_tasks_serialize_while_other_branch_runs(env):
    env.orch("new", "alpha-one", "g")
    env.orch("new", "alpha-two", "g")
    env.orch("new", "beta-one", "g")
    env.orch("approve", "alpha-one")
    env.orch("approve", "alpha-two")
    env.orch("approve", "beta-one")
    assert env.status("alpha-two")["on"] == "writer_token"
    assert env.status("beta-one")["on"] == "commit_gate-0"
    env.orch("commit", "alpha-one", "--yes")
    assert env.status("alpha-two")["on"] == "commit_gate-0" and env.token("alpha") == "alpha-two"
    impl = [c["task"] for c in env.calls("dispatch") if c["step"] == "impl-0"]
    assert impl.index("alpha-one") < impl.index("alpha-two")


def test_restart_after_random_kills_matches_uninterrupted_run(env, tmp_path):
    ref = Env(tmp_path / "ref")
    for e in (env, ref):
        e.scenario({"impl-0": {"edits": [{"path": SCRATCH, "content": "import sys,time\ntime.sleep(0.3)\nsys.exit(1)\n"}],
                               "stage": {"status": "complete"}},
                    "review-1": {"stage": {"status": "complete", "verdict": "changes"}}})
    ref.orch("new", T, "g"); ref.orch("approve", T)
    rng = random.Random(7)
    env.orch("new", T, "g")
    (env.home / "state" / T / "gates").mkdir(exist_ok=True)
    (env.home / "state" / T / "gates" / "plan_gate-0.approve").write_text("")
    for _ in range(40):
        if env.status(T).get("on", "").startswith("commit_gate"):
            break
        p = subprocess.Popen([sys.executable, str(ROOT / "bin/orch"), "advance", T], env=env.env,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        time.sleep(rng.uniform(0.05, 0.6))
        p.kill(); p.wait()
    env.orch("advance", T)
    assert env.status(T)["on"] == ref.status(T)["on"] == "commit_gate-2"
    assert env.launches() == ref.launches()
    assert env.steps(T) == ref.steps(T)


def test_timer_only(env):
    """No hooks and no gate-triggered advance: just `orch advance --all` in a loop."""
    env.scenario({"plan": {"stage": None, "state": "running"}})
    env.orch("new", T, "g")
    env.orch("advance", "--all")
    assert env.status(T)["on"] == "plan.done"
    # the planner finishes on its own
    (env.work(T) / "plan.md").write_text("---\nstatus: complete\nscope: {write: ['src/alpha/orch_test/**']}\n"
                                         "acceptance: ['python3 src/alpha/orch_test/check.py']\n---\n")
    env.orch("advance", "--all")
    assert env.status(T)["on"] == "plan_gate-0"
    (env.home / "state" / T / "gates" / "plan_gate-0.approve").parent.mkdir(exist_ok=True)
    (env.home / "state" / T / "gates" / "plan_gate-0.approve").write_text("")
    for _ in range(3):
        env.orch("advance", "--all")
    assert env.status(T)["on"] == "commit_gate-0"
