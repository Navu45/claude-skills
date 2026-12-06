"""Paths, rules, task records and small file helpers shared by every module."""
from __future__ import annotations

import fcntl
import json
import os
import re
import time
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import yaml


def home() -> Path:
    return Path(os.environ.get("ORCH_HOME", Path.home() / "orchestra")).expanduser()


def rules_dir() -> Path:
    return home() / "rules"


def state_root() -> Path:
    return home() / "state"


def locks_dir() -> Path:
    return state_root() / "locks"


def now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime()) + f".{time.time_ns() % 10**9:09d}"


def atomic_write(path: Path, text: str) -> None:
    """Write to a temp file and rename it into place: readers see the old file or the new one."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".tmp{os.getpid()}")
    tmp.write_text(text)
    tmp.replace(path)


def write_json(path: Path, obj) -> None:
    atomic_write(path, json.dumps(obj, indent=2, sort_keys=True) + "\n")


def read_json(path: Path, default=None):
    try:
        return json.loads(path.read_text())
    except FileNotFoundError:
        return default


@contextmanager
def flock(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


# --------------------------------------------------------------------------- rules

def _yaml(path: Path):
    return yaml.safe_load(path.read_text()) or {}


def load_rules() -> SimpleNamespace:
    r = rules_dir()
    return SimpleNamespace(
        limits=SimpleNamespace(**_yaml(r / "limits.yaml")),
        stages=_yaml(r / "stages.yaml"),
        commands=_yaml(r / "commands.yaml"),
        branches=_yaml(r / "branches.yaml"),
        dir=r,
    )


def branch(key: str) -> dict:
    b = load_rules().branches.get(key)
    if b is None:
        raise SystemExit(f"unknown branch key {key!r}; see rules/branches.yaml")
    b = dict(b)
    b["key"] = key
    b["mount"] = str(Path(b["mount"]).expanduser())
    return b


# --------------------------------------------------------------------------- tasks

def key_of(task_id: str) -> str:
    return task_id.split("-", 1)[0]


def task_state_dir(task_id: str) -> Path:
    return state_root() / task_id


def work_dir(task_id: str) -> Path:
    return home() / "work" / key_of(task_id) / task_id


def load_task(d: Path) -> SimpleNamespace:
    t = read_json(d / "task.json")
    if t is None:
        raise SystemExit(f"no task at {d}")
    b = branch(t["branch"])
    return SimpleNamespace(id=t["id"], branch=t["branch"], goal=t["goal"], created=t["created"],
                           mount=b["mount"], b=b, work=work_dir(t["id"]), state=d)


def contract(task) -> dict:
    return yaml.safe_load((task.work / "contract.yaml").read_text()) or {}


def write_contract(task, c: dict) -> None:
    atomic_write(task.work / "contract.yaml", yaml.safe_dump(c, sort_keys=False))


def write_status(d: Path, **fields) -> None:
    old = read_json(d / "status.json", {}) or {}
    fields["at"] = now()
    write_json(d / "status.json", fields)
    return old


# --------------------------------------------------------------------------- stage files

FRONT = re.compile(r"\A---\s*\n(.*?)\n---\s*(?:\n|\Z)", re.S)


def front_matter(path: Path) -> dict | None:
    """The YAML front matter of a stage file, or None when the file or its front matter is missing."""
    try:
        text = path.read_text()
    except FileNotFoundError:
        return None
    m = FRONT.match(text)
    if not m:
        return None
    try:
        fm = yaml.safe_load(m.group(1)) or {}
    except yaml.YAMLError:
        return None
    return fm if isinstance(fm, dict) else None


def section(path: Path, heading: str) -> str:
    """Text under a '# heading' in a markdown file, up to the next '# '."""
    try:
        text = path.read_text()
    except FileNotFoundError:
        return ""
    m = re.search(rf"^# {re.escape(heading)}\s*\n(.*?)(?=^# |\Z)", text, re.S | re.M)
    return m.group(1).strip() if m else ""
