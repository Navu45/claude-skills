"""The engine: three primitives (step, wait, gate) and one entry point (advance).

The pipeline is an ordinary function that is re-run from the top on every event. Every step it
takes is memoized to a JSON file, so completed steps return their saved result at once. A step
that can't finish yet raises Waiting; the next event runs the function again.
"""
from __future__ import annotations

import json
import time
from pathlib import Path

from . import util


class Waiting(Exception):
    """Can't go further yet. advance() exits; the next event retries."""


class Escalate(Exception):
    """A limit was hit or a stage failed. The task stops until you act."""


class Checkpoint:
    def __init__(self, task_dir: Path):
        self.dir = task_dir
        (task_dir / "steps").mkdir(parents=True, exist_ok=True)

    def path(self, name: str) -> Path:
        return self.dir / "steps" / f"{name}.json"

    def step(self, name, fn, *args):
        """Run fn once, ever. On replay, return the saved result instead."""
        path = self.path(name)
        if path.exists():
            return json.loads(path.read_text())["result"]
        result = fn(*args)
        util.write_json(path, {"step": name, "at": util.now(), "seq": time.time_ns(), "result": result})
        return result

    def wait(self, name, ready):
        """ready() returns a result, or None meaning 'not yet'."""
        path = self.path(name)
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
            return None
        return self.wait(name, ready)


def advance(task_id: str) -> dict:
    from .pipeline import notify, task_pipeline  # late import: pipeline imports this module

    d = util.task_state_dir(task_id)
    with util.flock(d / ".lock"):  # one advance per task at a time
        old = util.read_json(d / "status.json", {}) or {}
        task = util.load_task(d)
        try:
            result = task_pipeline(Checkpoint(d), task, util.load_rules())
            util.write_status(d, state="done", result=result)
        except Waiting as w:
            util.write_status(d, state="waiting", on=w.args[0])
        except Escalate as e:
            util.write_status(d, state="escalated", why=str(e))
            if old.get("state") != "escalated":
                notify(task, f"escalated: {e}")
        return util.read_json(d / "status.json")
