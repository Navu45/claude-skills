#!/usr/bin/env python3
"""tracker.py - the one door of the task-first study loop.

Every task, answer check, hint, solution reveal, note and log entry goes through
this script, so the hard rules hold even if the agent forgets them.

Usage: python3 tracker.py [--vault DIR] <command> [options]
Run `python3 tracker.py help` for the command list.
"""
from __future__ import annotations

VERSION = "0.5.0"

# What each version brought, one line (upgrade prints the line for the new version).
NEWS = {
    "0.5.0": "judging questions in notes, block reviews, a capstone, automatic upgrades",
    "0.4.0": "session plan, twists that vary the solved task, interpretation stage, links, corrected notes, active-time cap",
    "0.3.0": "learner model (difficulty prior, capability posterior), optional easy/ok/hard",
}

import argparse
import datetime as dt
import hashlib
import importlib.util
import json
import math
import os
import random
import re
import shutil
import sys
from pathlib import Path

try:
    import numpy as np
except ImportError:  # pragma: no cover
    sys.exit("numpy missing: pip install numpy sympy scipy fsrs pyyaml")
try:
    import sympy as sp
except ImportError:  # pragma: no cover
    sp = None
try:
    import yaml
except ImportError:  # pragma: no cover
    yaml = None
try:
    from scipy.spatial.transform import Rotation as _SciRot
except ImportError:  # pragma: no cover
    _SciRot = None
try:
    from fsrs import Card as _FCard, Rating as _FRating, Scheduler as _FScheduler
except ImportError:  # pragma: no cover
    _FCard = _FRating = _FScheduler = None

# --------------------------------------------------------------------------- #
# Config and paths
# --------------------------------------------------------------------------- #

DEFAULT_CFG = {
    "session": {"max_minutes": 45, "max_tasks": 5, "idle_gap_min": 10,
                "attempt_window_min": {"drill": 3, "exam": 10, "meaning": 5, "review": 15, "capstone": 20},
                "retries_after_wrong": 1},
    "hints": {"rung1_max_words": 30, "rung2_max_words": 150},
    "difficulty": {"target_unaided": [0.70, 0.85],
                   "step_up_after_unaided_wins": 2,
                   "step_down_after_rung3_plus": 2},
    "notes": {"max_new_per_session": 3, "core_max_words": 80,
              "flag_empty_core_after_days": 7},
    "reviews": {"desired_retention": 0.88, "morning_tasks": 3},
    "block_review": {"retry_after_days": 2, "per_session": 1},
    "capstone": {"steps_per_session": 2},
    "mastery": {"unaided_solves": 2, "distinct_days": True, "min_level": 3},
    "playbook": {"max_active_per_skill": 25, "max_new_per_week": 3,
                 "probation_sessions": 2, "retire_unused_weeks": 4},
    "maintenance": {"every_days": 7, "min_sessions": 3},
    "twists": {"tip_max_words": 45, "change_max_words": 30, "max_followup_tasks": 2,
               "repeat_after_days": 14},
    "model": {"discrimination": 1.5, "prior_sd": 1.5, "drift_per_day": 0.02, "drift_per_attempt": 0.1,
              "prior_from_prereqs": 0.3, "max_open_concepts": 3, "block_new_tasks": 2,
              "target_p": 0.75, "too_easy_p": 0.92, "exam_min_p": 0.55,
              "mastered_p": 0.8, "mastered_max_sd": 1.0, "mastered_min_obs": 2,
              "skip_review_p": 0.95, "skip_review_max_sd": 0.8,
              "fast_fraction": 0.4, "fast_floor_min": 1.0,
              "ask_felt_per_session": 1, "difficulty_overrides": {}},
}

RULES = {
    "S1": "No hint or solution before the attempt window ends, unless the learner says stuck (then rung 1 only)",
    "S2": "Rungs go 1 -> 2 -> 3 -> 4, one per request",
    "S3": "Rung 1 is a pointer only (with a source link when the course has one), within rung1_max_words",
    "S4": "Rung 2 within rung2_max_words, ending with a checkable example",
    "S6": "Rung 4 is the official/computed solution, via `reveal` only",
    "S7": "Tasks only from the bank or drill generators",
    "N1": "Cores and mistake lines keep the learner's meaning in corrected English, shown to the learner and filed only after their ok (--confirmed)",
    "N2": "Notes only from task events; max new notes per session",
    "T1": "Exam twists only after a solved task, one per task, only twists whose applies_to matches that task, from course data (never improvised)",
    "S8": "Answers are judged by `check`; a judge part needs the learner's text first, then the rubric points it covers",
    "C1": "Capstone steps get hints only (rungs 1-3): no reveal, there is no official solution for the learner's own case",
    "U1": "Upgrades never run while a study session is open; a backup is written first",
}


def now() -> dt.datetime:
    fake = os.environ.get("TRACKER_NOW")
    if fake:
        return dt.datetime.fromisoformat(fake)
    return dt.datetime.now(dt.timezone.utc)


def iso(t: dt.datetime) -> str:
    return t.astimezone(dt.timezone.utc).isoformat(timespec="seconds")


def parse_iso(s: str) -> dt.datetime:
    t = dt.datetime.fromisoformat(s)
    if t.tzinfo is None:
        t = t.replace(tzinfo=dt.timezone.utc)
    return t


def deep_merge(base: dict, over: dict) -> dict:
    out = json.loads(json.dumps(base))
    for k, v in (over or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = deep_merge(out[k], v)
        else:
            out[k] = v
    return out


class Vault:
    def __init__(self, root: str | Path):
        self.root = Path(root)

    # file helpers ------------------------------------------------------- #
    def p(self, rel: str) -> Path:
        return self.root / rel

    def read_json(self, rel: str, default=None):
        f = self.p(rel)
        if not f.exists():
            return default
        return json.loads(f.read_text(encoding="utf-8"))

    def write_text(self, rel: str, text: str, dirty: bool = True):
        f = self.p(rel)
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(text, encoding="utf-8")
        self._register(rel, dirty)

    def write_json(self, rel: str, obj, dirty: bool = True):
        self.write_text(rel, json.dumps(obj, indent=1, ensure_ascii=False) + "\n", dirty)

    def append_jsonl(self, rel: str, obj):
        f = self.p(rel)
        f.parent.mkdir(parents=True, exist_ok=True)
        with f.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(obj, ensure_ascii=False) + "\n")
        self._register(rel, True)

    # manifest + dirty set ------------------------------------------------ #
    def _register(self, rel: str, dirty: bool):
        if rel in ("MANIFEST.json", "tracker/.dirty.json"):
            return
        man = self.read_json("MANIFEST.json", {"files": []})
        if rel not in man["files"]:
            man["files"].append(rel)
            man["files"].sort()
            self.p("MANIFEST.json").write_text(json.dumps(man, indent=1) + "\n", encoding="utf-8")
            self._mark_dirty("MANIFEST.json")
        if dirty:
            self._mark_dirty(rel)

    def _mark_dirty(self, rel: str):
        d = self.read_json("tracker/.dirty.json", [])
        if rel not in d:
            d.append(rel)
            self.p("tracker").mkdir(parents=True, exist_ok=True)
            self.p("tracker/.dirty.json").write_text(json.dumps(d), encoding="utf-8")

    def dirty(self) -> list:
        return self.read_json("tracker/.dirty.json", [])

    def clear_dirty(self):
        f = self.p("tracker/.dirty.json")
        if f.exists():
            f.unlink()

    # config ---------------------------------------------------------------- #
    def cfg(self) -> dict:
        f = self.p("_config.yaml")
        user = {}
        if f.exists():
            txt = f.read_text(encoding="utf-8")
            if yaml:
                user = yaml.safe_load(txt) or {}
        return deep_merge(DEFAULT_CFG, user)


# --------------------------------------------------------------------------- #
# Math helpers (rotations)
# --------------------------------------------------------------------------- #

def Rx(a):
    c, s = math.cos(a), math.sin(a)
    return np.array([[1, 0, 0], [0, c, -s], [0, s, c]])


def Ry(a):
    c, s = math.cos(a), math.sin(a)
    return np.array([[c, 0, s], [0, 1, 0], [-s, 0, c]])


def Rz(a):
    c, s = math.cos(a), math.sin(a)
    return np.array([[c, -s, 0], [s, c, 0], [0, 0, 1]])


AXR = {"X": Rx, "Y": Ry, "Z": Rz}


def R_seq(seq: str, angles, mode: str = "moving"):
    """mode 'moving' (Euler, current axes): R = R1 R2 R3.
    mode 'fixed' (RPY-type, fixed axes): R = R3 R2 R1 (first rotation applied first)."""
    mats = [AXR[a.upper()](float(t)) for a, t in zip(seq, angles)]
    R = np.eye(3)
    if mode == "moving":
        for M in mats:
            R = R @ M
    else:
        for M in mats:
            R = M @ R
    return R


def skew(r):
    x, y, z = r
    return np.array([[0, -z, y], [z, 0, -x], [-y, x, 0]])


def R_axis_angle(r, th):
    r = np.asarray(r, float)
    n = np.linalg.norm(r)
    r = r / n if n > 0 else r
    return np.outer(r, r) + (np.eye(3) - np.outer(r, r)) * math.cos(th) + skew(r) * math.sin(th)


def axis_angle_from_R(R, tol=1e-9):
    """All (r, theta) pairs (theta in (-pi, pi]) with distinct axes. Returns list."""
    R = np.asarray(R, float)
    c = (np.trace(R) - 1) / 2
    c = max(-1.0, min(1.0, c))
    v = np.array([R[2, 1] - R[1, 2], R[0, 2] - R[2, 0], R[1, 0] - R[0, 1]])
    s = np.linalg.norm(v) / 2
    if s > 1e-7:
        th = math.atan2(s, c)
        r = v / (2 * s)
        return [(r, th), (-r, -th)]
    if c > 0:  # theta = 0, axis undefined
        return []
    # theta = pi: R = 2 r r^T - I
    M = (R + np.eye(3)) / 2
    i = int(np.argmax(np.diag(M)))
    r = M[:, i] / math.sqrt(M[i, i])
    return [(r, math.pi), (-r, math.pi)]


def quat_from_R(R):
    sols = axis_angle_from_R(R)
    if not sols:
        return 1.0, np.zeros(3)
    r, th = sols[0]
    eta = math.cos(th / 2)
    eps = math.sin(th / 2) * r
    if eta < 0:
        eta, eps = -eta, -eps
    return eta, eps


def R_from_quat(eta, eps):
    eps = np.asarray(eps, float)
    q = np.array([eta, *eps])
    q = q / np.linalg.norm(q)
    eta, eps = q[0], q[1:]
    return (eta ** 2 - eps @ eps) * np.eye(3) + 2 * np.outer(eps, eps) + 2 * eta * skew(eps)


def wrap(a):
    return (a + math.pi) % (2 * math.pi) - math.pi if abs(abs(a) - math.pi) > 1e-12 else a


def euler_solutions(R, seq: str, mode: str = "moving"):
    """Both solution triples (regular case) for a 3-angle sequence; [] if singular."""
    if _SciRot is None:
        raise RuntimeError("scipy needed for inverse Euler problems")
    seq_u = seq.upper()
    key = seq_u if mode == "moving" else seq_u.lower()
    import warnings
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        a, b, c = _SciRot.from_matrix(np.asarray(R, float)).as_euler(key)
    proper = seq_u[0] == seq_u[2]
    if proper:
        sing = abs(math.sin(b)) < 1e-7
        alt = (a + math.pi, -b, c + math.pi)
    else:
        sing = abs(math.cos(b)) < 1e-7
        alt = (a + math.pi, math.pi - b, c + math.pi)
    if sing:
        return []
    sols = [tuple(wrap(x) for x in (a, b, c)), tuple(wrap(x) for x in alt)]
    return [s for s in sols if np.allclose(R_seq(seq_u, s, mode), R, atol=1e-7)]


# --------------------------------------------------------------------------- #
# Number parsing and formatting
# --------------------------------------------------------------------------- #

def val(x) -> float:
    if isinstance(x, (int, float)):
        return float(x)
    if isinstance(x, str):
        s = x.strip().replace("^", "**").replace("√", "sqrt").replace("π", "pi")
        s = re.sub(r"sqrt\s*(\d+(?:\.\d+)?)", r"sqrt(\1)", s)
        try:
            return float(s)
        except ValueError:
            pass
        if sp is None:
            raise ValueError(f"cannot parse {x!r} without sympy")
        return float(sp.sympify(s, locals={"pi": sp.pi, "sqrt": sp.sqrt}).evalf())
    raise ValueError(f"cannot parse {x!r}")


def to_rad(x: float, unit: str) -> float:
    return math.radians(x) if (unit or "rad").lower().startswith("deg") else x


def tex_num(x: float) -> str:
    if abs(x) < 1e-12:
        return "0"
    if sp is not None:
        try:
            e = sp.nsimplify(x, [sp.sqrt(2), sp.sqrt(3), sp.sqrt(6)], tolerance=1e-10, rational=False)
            t = sp.latex(e)
            if len(t) <= 28 and abs(float(e) - x) < 1e-9:
                return t
        except Exception:
            pass
    return f"{x:.4f}".rstrip("0").rstrip(".")


def tex_mat(M) -> str:
    M = np.atleast_2d(np.asarray(M, float))
    rows = [" & ".join(tex_num(v) for v in row) for row in M]
    return r"\begin{bmatrix}" + r" \\ ".join(rows) + r"\end{bmatrix}"


def tex_vec(v) -> str:
    return tex_mat(np.asarray(v, float).reshape(-1, 1))


def tex_ang(a: float) -> str:
    d = math.degrees(a)
    if abs(d - round(d)) < 1e-9:
        return f"{int(round(d))}^\\circ"
    return f"{a:.4f}\\,\\text{{rad}}"


def fmt_mat_plain(M) -> list:
    return [[round(float(v), 4) for v in row] for row in np.atleast_2d(M)]


# --------------------------------------------------------------------------- #
# Answer checking
# --------------------------------------------------------------------------- #

def _mat(x):
    return np.array([[val(v) for v in row] for row in x], float)


def check_part(chk: dict, ans: dict) -> dict:
    """Return {'correct': bool, 'detail': str}. Never reveals expected values."""
    t = chk["type"]
    tol = chk.get("tol", 2e-3)
    try:
        if t == "matrix":
            A = _mat(ans["R"] if "R" in ans else ans["M"])
            E = np.array(chk["expected"], float)
            if A.shape != E.shape:
                return {"correct": False, "detail": f"shape {A.shape}, expected {E.shape}"}
            bad = [(i + 1, j + 1) for i in range(E.shape[0]) for j in range(E.shape[1])
                   if abs(A[i, j] - E[i, j]) > tol]
            if not bad:
                return {"correct": True, "detail": "all entries match"}
            return {"correct": False, "detail": "entries differ at (row,col): " + ", ".join(map(str, bad))}
        if t == "vector":
            a = np.array([val(v) for v in ans["v"]], float)
            e = np.array(chk["expected"], float)
            bad = [i + 1 for i in range(len(e)) if i >= len(a) or abs(a[i] - e[i]) > tol]
            return {"correct": not bad, "detail": "all components match" if not bad
                    else "components differ: " + ", ".join(map(str, bad))}
        if t == "scalar":
            a = val(ans["value"])
            e = float(chk["expected"])
            if chk.get("angle"):
                a = to_rad(a, ans.get("unit", "rad"))
                d = abs(wrap(a - e))
            else:
                d = abs(a - e)
            return {"correct": d <= tol, "detail": "matches" if d <= tol else "value differs"}
        if t == "bool":
            a = ans["value"]
            if isinstance(a, str):
                a = a.strip().lower() in ("true", "yes", "1", "y")
            ok = bool(a) == bool(chk["expected"])
            return {"correct": ok, "detail": "matches" if ok else "wrong verdict"}
        if t == "angles":
            target = np.array(chk["target_R"], float)
            unit = ans.get("unit", "rad")
            sols = ans["solutions"]
            good, badidx = [], []
            for k, s in enumerate(sols):
                ang = [to_rad(val(x), unit) for x in s]
                if np.allclose(R_seq(chk["seq"], ang, chk["mode"]), target, atol=tol * 5):
                    if not any(np.allclose(np.cos(ang), np.cos(g), atol=1e-3) and
                               np.allclose(np.sin(ang), np.sin(g), atol=1e-3) for g in good):
                        good.append(ang)
                else:
                    badidx.append(k + 1)
            need = chk.get("min_solutions", 1)
            ok = not badidx and len(good) >= need
            det = []
            if badidx:
                det.append("triple(s) " + ", ".join(map(str, badidx)) + " do not reproduce the target matrix")
            if len(good) < need:
                det.append(f"{len(good)} distinct valid triple(s), {need} expected")
            return {"correct": ok, "detail": "; ".join(det) or "all triples reproduce the target"}
        if t == "axis_angle":
            target = np.array(chk["target_R"], float)
            unit = ans.get("unit", "rad")
            good, badidx, notes = [], [], []
            for k, s in enumerate(ans["solutions"]):
                r = np.array([val(x) for x in s["r"]], float)
                th = to_rad(val(s["theta"]), unit)
                if abs(np.linalg.norm(r) - 1) > 1e-2:
                    notes.append(f"axis {k + 1} is not unit length")
                if np.allclose(R_axis_angle(r, th), target, atol=tol * 5):
                    rn = r / np.linalg.norm(r)
                    if not any(np.allclose(rn, g, atol=1e-3) for g in good):
                        good.append(rn)
                else:
                    badidx.append(k + 1)
            need = chk.get("min_solutions", 1)
            ok = not badidx and len(good) >= need and not notes
            det = notes[:]
            if badidx:
                det.append("pair(s) " + ", ".join(map(str, badidx)) + " do not reproduce the target matrix")
            if len(good) < need:
                det.append(f"{len(good)} distinct valid pair(s), {need} expected")
            return {"correct": ok, "detail": "; ".join(det) or "all pairs reproduce the target"}
        if t == "quaternion":
            target = np.array(chk["target_R"], float)
            eta = val(ans["eta"])
            eps = np.array([val(x) for x in ans["eps"]], float)
            n = math.sqrt(eta ** 2 + eps @ eps)
            if abs(n - 1) > 1e-2:
                return {"correct": False, "detail": "quaternion is not unit norm"}
            ok = np.allclose(R_from_quat(eta, eps), target, atol=tol * 5)
            return {"correct": ok, "detail": "reproduces the target" if ok else "does not reproduce the target matrix"}
        if t == "completion":
            if sp is None:
                raise RuntimeError("sympy needed")
            tsym = sp.Symbol("t")
            need = chk.get("min_solutions", 1)
            good, badidx = 0, []
            for k, sol in enumerate(ans["solutions"]):
                subs = {u: sp.sympify(str(sol[u]).replace("^", "**"), locals={"t": tsym})
                        for u in chk["unknowns"]}
                ok = True
                for tv in (0.3, 1.1, 2.0, -0.7, 2.9):
                    M = np.array([[float(sp.sympify(e, locals={"t": tsym}).subs(subs).subs(tsym, tv).evalf())
                                   for e in row] for row in chk["template"]], float)
                    if not (np.allclose(M.T @ M, np.eye(3), atol=1e-6) and abs(np.linalg.det(M) - 1) < 1e-6):
                        ok = False
                        break
                if ok:
                    good += 1
                else:
                    badidx.append(k + 1)
            done = not badidx and good >= need
            det = []
            if badidx:
                det.append("solution(s) " + ", ".join(map(str, badidx)) + " do not give a rotation matrix for all t")
            if good < need:
                det.append(f"{good} valid solution(s), {need} expected")
            return {"correct": done, "detail": "; ".join(det) or "valid rotation matrix for all t"}
        if t == "path_singularity":
            seq, mode = chk["seq"], chk["mode"]
            Ri, Rf = np.array(chk["Ri"], float), np.array(chk["Rf"], float)
            unit = ans.get("unit", "rad")
            wi = [to_rad(val(x), unit) for x in ans["wi"]]
            wf = [to_rad(val(x), unit) for x in ans["wf"]]
            s = val(ans["s"])
            det = []
            if not np.allclose(R_seq(seq, wi, mode), Ri, atol=1e-2):
                det.append("wi does not represent R_i")
            if not np.allclose(R_seq(seq, wf, mode), Rf, atol=1e-2):
                det.append("wf does not represent R_f")
            if not (-1e-9 <= s <= 1 + 1e-9):
                det.append("s outside [0, 1]")
            w = [a + s * (b - a) for a, b in zip(wi, wf)]
            mid = w[1]
            singular = abs(math.sin(mid)) < 1e-3 if seq[0] == seq[2] else abs(math.cos(mid)) < 1e-3
            if not singular:
                det.append("the middle angle at s is not singular")
            if "R" in ans:
                if not np.allclose(_mat(ans["R"]), R_seq(seq, w, mode), atol=tol * 5):
                    det.append("R(w(s)) entries differ")
            return {"correct": not det, "detail": "; ".join(det) or "consistent singular crossing"}
        if t == "angle_set":
            unit = ans.get("unit", "rad")
            got = [to_rad(val(x), unit) for x in ans["values"]]
            exp = [float(e) for e in chk["expected"]]
            same = lambda p, q: abs(wrap(p - q)) <= tol
            extra = [k + 1 for k, g in enumerate(got) if not any(same(g, e) for e in exp)]
            missing = sum(1 for e in exp if not any(same(g, e) for g in got))
            det = []
            if extra:
                det.append("value(s) " + ", ".join(map(str, extra)) + " are not solutions")
            if missing:
                det.append(f"{missing} solution(s) missing")
            return {"correct": not det, "detail": "; ".join(det) or "all solutions, nothing extra"}
        if t == "choice":
            aliases = {_norm_choice(k): _norm_choice(x) for k, x in (chk.get("aliases") or {}).items()}
            a = _norm_choice(ans["value"])
            a = aliases.get(a, a)
            opts = [_norm_choice(o) for o in chk.get("options", [])]
            if opts and a not in opts:
                return {"correct": False, "detail": "not one of the options: " + ", ".join(chk["options"])}
            ok = a == _norm_choice(chk["expected"])
            return {"correct": ok, "detail": "matches" if ok else "wrong choice"}
        if t == "judge":
            pts = rubric_points(chk)
            if "hits" not in ans:
                return {"correct": None, "detail": "judge the learner's text against these rubric points privately; never show them. "
                        "Then run check again with --answer '{\"hits\": [<ids of the points the text covers>]}'",
                        "rubric": pts}
            hits = {str(h).strip() for h in (ans.get("hits") or [])}
            unknown = sorted(hits - {p["id"] for p in pts})
            if unknown:
                return {"correct": False, "detail": "unknown rubric point(s): " + ", ".join(unknown)}
            missing = [p for p in pts if p.get("required", True) and p["id"] not in hits]
            need = int(chk.get("min_hits", 0))
            ok = not missing and len(hits) >= need
            if ok:
                return {"correct": True, "detail": "covers every required point"}
            first = missing[0] if missing else None
            return {"correct": False,
                    "detail": (f"missing point {first['id']}" if first else f"{len(hits)} of {need} points covered"),
                    "say": ("Not yet: your answer doesn't cover " + (first.get("aspect") or "one required point") +
                            ". Name it without giving the content.") if first else "Not yet: one more point is needed."}
        if t in CUSTOM_CHECKS:
            return CUSTOM_CHECKS[t](chk, ans)
    except (KeyError, ValueError, TypeError) as e:
        return {"correct": False, "detail": f"answer not in the expected format ({e}); format: {chk.get('format', t)}"}
    raise ValueError(f"unknown check type {t}")


CUSTOM_CHECKS = {}  # check types a course adds in its generator module (CHECKS = {"type": fn(chk, ans)})


def rubric_points(chk: dict) -> list:
    """A judge rubric as points [{id, point, aspect?, required}]. A plain string is one required point (pre-0.5 tasks);
    a list of strings is r1..rn, all required."""
    r = chk.get("rubric", "")
    if isinstance(r, str):
        return [{"id": "r1", "point": r, "required": True}]
    out_ = []
    for k, x in enumerate(r):
        if isinstance(x, str):
            out_.append({"id": f"r{k + 1}", "point": x, "required": True})
        else:
            out_.append({"id": x.get("id", f"r{k + 1}"), "point": x["point"], "aspect": x.get("aspect", ""),
                         "required": x.get("required", True)})
    return out_


def _norm_choice(x) -> str:
    """'Negative z', '-z', '−z ' -> '-z'; 'Acute' -> 'acute'; a bare axis letter gets '+'."""
    s_ = str(x).strip().lower().replace("−", "-").replace("–", "-")
    s_ = re.sub(r"\b(positive|plus)\s*", "+", s_)
    s_ = re.sub(r"\b(negative|minus)\s*", "-", s_)
    s_ = re.sub(r"[\s$\\{}]|direction|axis|angle", "", s_)
    if re.fullmatch(r"[xyz]", s_):
        s_ = "+" + s_
    return s_


ANSWER_FORMATS = {
    "matrix": '{"R": [[r11,r12,r13],[r21,r22,r23],[r31,r32,r33]]}  (numbers or expressions like "sqrt(2)/2")',
    "vector": '{"v": [x, y, z]}',
    "scalar": '{"value": x, "unit": "deg|rad"}  (unit only for angles)',
    "bool": '{"value": true|false}',
    "angles": '{"solutions": [[a1,a2,a3], ...], "unit": "deg|rad"}',
    "axis_angle": '{"solutions": [{"r": [x,y,z], "theta": t}, ...], "unit": "deg|rad"}',
    "quaternion": '{"eta": e, "eps": [x, y, z]}',
    "completion": '{"solutions": [{"<unknown>": "expression in t", ...}, ...]}',
    "path_singularity": '{"wi": [..], "wf": [..], "s": s, "R": [[..],[..],[..]], "unit": "deg|rad"}',
    "judge": '{"text": "<learner answer, verbatim>"} first; then {"hits": ["r1", ...]} after comparing it with the rubric',
    "angle_set": '{"values": [a1, a2, ...], "unit": "deg|rad"}  (every solution, each once)',
    "choice": '{"value": "<one of the options named in the statement>"}',
}


# --------------------------------------------------------------------------- #
# Drill generators (answers computed by code, never invented)
# --------------------------------------------------------------------------- #

ANG = {1: [90, -90, 180], 2: [30, 45, 60, -30, -45, -60, 90, 120, 135, -120],
       3: [15 * k for k in range(-11, 13) if k not in (0,)]}
AXES_NICE = {1: [(1, 0, 0), (0, 1, 0), (0, 0, 1), (-1, 0, 0), (0, -1, 0), (0, 0, -1)],
             2: [(1, 1, 0), (1, 0, 1), (0, 1, 1), (1, -1, 0), (0, 1, -1), (-1, 0, 1)],
             3: [(1, 1, 1), (1, -1, 1), (1, 2, 2), (2, -1, 2), (2, 2, -1)]}
EULER_SEQS = {1: ["ZYZ"], 2: ["ZYZ", "ZYX", "XYZ", "ZXZ"],
              3: ["ZYZ", "ZXZ", "XYX", "XZX", "YXY", "YZY", "XYZ", "XZY", "YXZ", "YZX", "ZXY", "ZYX"]}


def _ang(rng, lvl):
    return math.radians(rng.choice(ANG[min(lvl, 3)]))


def _rand_R(rng, lvl):
    n = 1 if lvl <= 1 else 2
    R = np.eye(3)
    for _ in range(n):
        R = AXR[rng.choice("XYZ")](_ang(rng, lvl)) @ R
    return R


def _nz(v):
    return v is not None and len(v) == 3 and any(abs(float(x)) > 1e-12 for x in v)


def _rand_int_vec(rng, lo, hi):
    while True:
        v = [rng.randint(lo, hi) for _ in range(3)]
        if any(v):
            return v


def _num(x):
    x = float(x)
    return int(round(x)) if abs(x - round(x)) < 1e-12 else x


def _same_vecs(data, keys=("a", "b")):
    """Two non-zero vectors from a previous task's data, or None."""
    if not data or not all(_nz(data.get(k)) for k in keys):
        return None
    return [[_num(x) for x in data[k]] for k in keys]


def tex_sqrt(n2: float) -> str:
    """sqrt of a non-negative number known to be (close to) an integer, as LaTeX."""
    n = int(round(n2))
    if abs(n2 - n) > 1e-9:
        return tex_num(math.sqrt(n2))
    r = int(math.isqrt(n))
    if r * r == n:
        return str(r)
    k = max(f for f in range(1, r + 1) if n % (f * f) == 0)
    return (f"{k}\\sqrt{{{n // (k * k)}}}" if k > 1 else f"\\sqrt{{{n}}}")


def g_vec_dot(rng, lvl, data=None, vary=None):
    a = [rng.randint(-3, 3) for _ in range(3)]
    b = [rng.randint(-3, 3) for _ in range(3)]
    v = float(np.dot(a, b))
    return dict(statement=f"Compute the dot product $a^\\top b$ for $a = {tex_vec(a)}$ and $b = {tex_vec(b)}$.",
                check={"type": "scalar", "expected": v}, fmt="scalar",
                solution=f"$a^\\top b = \\sum_i a_i b_i = {v:g}$.", data={"a": a, "b": b})


def g_vec_cross(rng, lvl, data=None, vary=None):
    a = [rng.randint(-2, 2) for _ in range(3)]
    b = [rng.randint(-2, 2) for _ in range(3)]
    c = np.cross(a, b)
    return dict(statement=f"Compute the cross product $a \\times b$ for $a = {tex_vec(a)}$ and $b = {tex_vec(b)}$.",
                check={"type": "vector", "expected": c.tolist()}, fmt="vector",
                solution=f"$a \\times b = (a_y b_z - a_z b_y,\\ a_z b_x - a_x b_z,\\ a_x b_y - a_y b_x) = {tex_vec(c)}$.",
                data={"a": a, "b": b})


def g_mat_mul(rng, lvl, data=None, vary=None):
    n = 2 if lvl <= 1 else 3
    A = np.array([[rng.randint(-2, 2) for _ in range(n)] for _ in range(n)])
    B = np.array([[rng.randint(-2, 2) for _ in range(n)] for _ in range(n)])
    C = A @ B
    return dict(statement=f"Compute $C = AB$ for $A = {tex_mat(A)}$, $B = {tex_mat(B)}$.",
                check={"type": "matrix", "expected": C.tolist()}, fmt="matrix",
                solution=f"Entry $(i,j)$ is row $i$ of $A$ times column $j$ of $B$: $C = {tex_mat(C)}$.",
                data={"A": A.tolist(), "B": B.tolist()})


def g_mat_det(rng, lvl, data=None, vary=None):
    while True:
        A = np.array([[rng.randint(-2, 3) for _ in range(3)] for _ in range(3)])
        d = round(float(np.linalg.det(A)))
        if d != 0:
            break
    return dict(statement=f"Compute $\\det A$ for $A = {tex_mat(A)}$.",
                check={"type": "scalar", "expected": d}, fmt="scalar",
                solution=f"Expand along the first row (or use Sarrus' rule): $\\det A = {d}$.", data={"A": A.tolist()})


def g_atan2(rng, lvl, data=None, vary=None):
    a = math.radians(rng.choice([30, 45, 60, 120, 135, 150, -30, -45, -60, -120, -135, -150, 90, -90, 180]))
    r = rng.choice([1, 2])
    y, x = r * math.sin(a), r * math.cos(a)
    return dict(statement=(f"A point has coordinates $x = {tex_num(x)}$, $y = {tex_num(y)}$. "
                           "Find its angle $\\theta = \\operatorname{atan2}(y, x)$ in degrees, in $(-180^\\circ, 180^\\circ]$."),
                check={"type": "scalar", "expected": a, "angle": True}, fmt="scalar",
                solution=(f"$\\operatorname{{atan2}}$ uses the signs of both $y$ and $x$ to pick the quadrant: "
                          f"$\\theta = {tex_ang(a)}$. Plain $\\arctan(y/x)$ would lose the quadrant when $x<0$."),
                data={"theta": a, "r": r})


def g_rot_is_rotation(rng, lvl, data=None, vary=None):
    R = _rand_R(rng, max(lvl, 2))
    kind = rng.choice(["valid", "valid", "reflect", "scaled"])
    M = R.copy()
    if kind == "reflect":
        M[:, [0, 1]] = M[:, [1, 0]]
        why = "two columns were swapped, so $\\det M = -1$ (a reflection, not a rotation)"
    elif kind == "scaled":
        k = rng.choice([0, 1, 2])
        M[:, k] = 2 * M[:, k]
        why = f"column {k + 1} has length 2, so the columns are not orthonormal"
    else:
        why = "the columns are unit vectors, mutually orthogonal, and $\\det M = +1$"
    ok = kind == "valid"
    return dict(statement=(f"Is $M = {tex_mat(M)}$ a rotation matrix? Answer true or false, "
                           "and say which property decides it."),
                check={"type": "bool", "expected": ok}, fmt="bool",
                solution=f"{'True' if ok else 'False'}: {why}. Check: $M^\\top M = I$ and $\\det M = +1$.",
                data={"M": M.tolist(), "valid": ok})


def g_rot_complete_column(rng, lvl, data=None, vary=None):
    R = _rand_R(rng, max(lvl, 2))
    return dict(statement=(f"The first two columns of a rotation matrix are $x = {tex_vec(R[:, 0])}$ and "
                           f"$y = {tex_vec(R[:, 1])}$. Find the third column $z$."),
                check={"type": "vector", "expected": R[:, 2].tolist()}, fmt="vector",
                solution=f"The columns form a right-handed orthonormal frame, so $z = x \\times y = {tex_vec(R[:, 2])}$.",
                data={"R": R.tolist()})


def g_rot_elementary(rng, lvl, data=None, vary=None):
    ax = rng.choice("XYZ")
    a = _ang(rng, lvl)
    R = AXR[ax](a)
    return dict(statement=f"Write the elementary rotation matrix $R_{ax.lower()}(\\alpha)$ for $\\alpha = {tex_ang(a)}$.",
                check={"type": "matrix", "expected": R.tolist()}, fmt="matrix",
                solution=(f"About ${ax.lower()}$ the ${ax.lower()}$-row and column stay $(0,0,1)$-like, the other two "
                          f"axes turn by $\\alpha$: $R_{ax.lower()}({tex_ang(a)}) = {tex_mat(R)}$."),
                data={"axis": ax, "alpha": a})


def g_rot_vector(rng, lvl, data=None, vary=None):
    R = _rand_R(rng, lvl)
    p = np.array([rng.randint(-2, 2) for _ in range(3)])
    while not p.any():
        p = np.array([rng.randint(-2, 2) for _ in range(3)])
    q = R @ p
    return dict(statement=(f"Frame 1 is rotated with respect to frame 0 by ${{}}^0R_1 = {tex_mat(R)}$. "
                           f"A point has coordinates ${{}}^1p = {tex_vec(p)}$ in frame 1. Find ${{}}^0p$."),
                check={"type": "vector", "expected": q.tolist()}, fmt="vector",
                solution=f"Change of coordinates: ${{}}^0p = {{}}^0R_1\\,{{}}^1p = {tex_vec(q)}$.",
                data={"R": R.tolist(), "p": p.tolist()})


def g_rot_compose(rng, lvl, data=None, vary=None):
    n = 2 if lvl <= 2 else 3
    axes = [rng.choice("XYZ") for _ in range(n)]
    angs = [_ang(rng, lvl) for _ in range(n)]
    mode = rng.choice(["fixed", "moving"])
    if data and data.get("axes") and data.get("angles"):
        a2, g2, m2 = list(data["axes"]), [float(x) for x in data["angles"]], data.get("mode", mode)
        if vary == "mode":
            m2 = "moving" if m2 == "fixed" else "fixed"
        # same rotations in the other mode must give a different matrix, or the follow-up is a copy
        if vary != "mode" or not np.allclose(R_seq("".join(a2), g2, m2), R_seq("".join(a2), g2, data.get("mode", mode))):
            axes, angs, mode = a2, g2, m2
        else:
            while True:
                axes = [rng.choice("XYZ") for _ in range(n)]
                angs = [_ang(rng, max(lvl, 2)) for _ in range(n)]
                if not np.allclose(R_seq("".join(axes), angs, "fixed"), R_seq("".join(axes), angs, "moving")):
                    break
    R = R_seq("".join(axes), angs, mode)
    steps = ", then ".join(f"${tex_ang(a)}$ about ${x.lower()}$" for x, a in zip(axes, angs))
    which = ("the fixed axes of the initial frame" if mode == "fixed" else "the current (moving) axes")
    order = (" ".join(f"R_{x.lower()}({tex_ang(a)})" for x, a in reversed(list(zip(axes, angs))))
             if mode == "fixed" else " ".join(f"R_{x.lower()}({tex_ang(a)})" for x, a in zip(axes, angs)))
    rule = "pre-multiply (each new rotation goes on the left)" if mode == "fixed" else "post-multiply (each new rotation goes on the right)"
    return dict(statement=f"A frame is rotated by {steps}, all about {which}. Find the final rotation matrix $R$.",
                check={"type": "matrix", "expected": R.tolist()}, fmt="matrix",
                solution=f"About {which} you {rule}: $R = {order} = {tex_mat(R)}$.",
                data={"axes": axes, "angles": [float(x) for x in angs], "mode": mode})


def g_rel_rotation(rng, lvl, data=None, vary=None):
    Ri, Rf = _rand_R(rng, lvl), _rand_R(rng, lvl)
    Rif = Ri.T @ Rf
    return dict(statement=(f"Initial orientation $R_i = {tex_mat(Ri)}$, final orientation $R_f = {tex_mat(Rf)}$ "
                           "(both w.r.t. the base frame). Find the relative rotation ${}^iR_f$ (expressed in the initial frame)."),
                check={"type": "matrix", "expected": Rif.tolist()}, fmt="matrix",
                solution=f"$R_f = R_i\\,{{}}^iR_f$, so ${{}}^iR_f = R_i^\\top R_f = {tex_mat(Rif)}$.",
                data={"Ri": Ri.tolist(), "Rf": Rf.tolist()})


def _nice_axis(rng, lvl):
    a = np.array(rng.choice(AXES_NICE[min(lvl, 3)]), float)
    return a / np.linalg.norm(a)


def g_aa_direct(rng, lvl, data=None, vary=None):
    r = _nice_axis(rng, lvl)
    th = math.radians(rng.choice([30, 45, 60, 90, 120, 180, -60, -90]))
    R = R_axis_angle(r, th)
    return dict(statement=f"Compute the rotation matrix $R(r, \\theta)$ for the unit axis $r = {tex_vec(r)}$ and $\\theta = {tex_ang(th)}$.",
                check={"type": "matrix", "expected": R.tolist()}, fmt="matrix",
                solution=(r"$R(r,\theta) = r r^\top + (I - r r^\top)\cos\theta + S(r)\sin\theta$, where $S(r)$ is the skew matrix of $r$. "
                          f"Result: $R = {tex_mat(R)}$."),
                data={"r": r.tolist(), "theta": th})


def g_aa_inverse(rng, lvl, data=None, vary=None):
    r = _nice_axis(rng, lvl)
    th = math.pi if lvl >= 3 else math.radians(rng.choice([30, 45, 60, 90, 120, 150]))
    R = R_axis_angle(r, th)
    sols = axis_angle_from_R(R)
    sol_txt = "; ".join(f"$r = {tex_vec(s[0])}$, $\\theta = {tex_ang(s[1])}$" for s in sols)
    return dict(statement=(f"Find all axis-angle pairs $(r, \\theta)$ with $R(r,\\theta) = {tex_mat(R)}$ "
                           "(give both pairs)."),
                check={"type": "axis_angle", "target_R": R.tolist(), "min_solutions": 2}, fmt="axis_angle",
                solution=(r"$\cos\theta = (\mathrm{tr}R - 1)/2$; if $\sin\theta \ne 0$, $r = \frac{1}{2\sin\theta}(R_{32}-R_{23},\ R_{13}-R_{31},\ R_{21}-R_{12})$; "
                          r"if $\theta=\pi$ use $r r^\top = (R + I)/2$. Pairs: " + sol_txt + "."),
                data={"R": R.tolist(), "case": "pi" if lvl >= 3 else "regular"})


def g_quat_from_aa(rng, lvl, data=None, vary=None):
    r = _nice_axis(rng, lvl)
    th = math.radians(rng.choice([60, 90, 120, 180, -90]))
    eta, eps = math.cos(th / 2), math.sin(th / 2) * r
    if eta < 0:
        eta, eps = -eta, -eps
    R = R_axis_angle(r, th)
    return dict(statement=f"Give the unit quaternion $Q = \\{{\\eta, \\epsilon\\}}$ for $r = {tex_vec(r)}$, $\\theta = {tex_ang(th)}$.",
                check={"type": "quaternion", "target_R": R.tolist()}, fmt="quaternion",
                solution=f"$\\eta = \\cos(\\theta/2) = {tex_num(eta)}$, $\\epsilon = \\sin(\\theta/2)\\,r = {tex_vec(eps)}$.",
                data={"r": r.tolist(), "theta": th})


def g_quat_from_R(rng, lvl, data=None, vary=None):
    r = _nice_axis(rng, lvl)
    th = math.radians(rng.choice([60, 90, 120]))
    R = R_axis_angle(r, th)
    eta, eps = quat_from_R(R)
    return dict(statement=f"Give the unit quaternion $Q = \\{{\\eta, \\epsilon\\}}$ (with $\\eta \\ge 0$) for $R = {tex_mat(R)}$.",
                check={"type": "quaternion", "target_R": R.tolist()}, fmt="quaternion",
                solution=(r"$\eta = \frac12\sqrt{R_{11}+R_{22}+R_{33}+1}$ and $\epsilon$ from the off-diagonal differences: "
                          f"$\\eta = {tex_num(eta)}$, $\\epsilon = {tex_vec(eps)}$."),
                data={"R": R.tolist()})


def euler_pair(seq: str, angs, mode: str = "moving"):
    """Both solution triples from one known triple (no scipy needed); [] if singular."""
    a, b, c = angs
    proper = seq[0].upper() == seq[2].upper()
    if (proper and abs(math.sin(b)) < 1e-6) or (not proper and abs(math.cos(b)) < 1e-6):
        return []
    alt = (a + math.pi, -b, c + math.pi) if proper else (a + math.pi, math.pi - b, c + math.pi)
    sols = [tuple(wrap(x) for x in angs), tuple(wrap(x) for x in alt)]
    R = R_seq(seq, angs, mode)
    return [s for s in sols if np.allclose(R_seq(seq, s, mode), R, atol=1e-7)]


def _euler_common(rng, lvl, mode):
    seq = rng.choice(EULER_SEQS[min(lvl, 3)] if mode == "moving" else (["XYZ"] if lvl <= 1 else EULER_SEQS[min(lvl, 3)]))
    while True:
        angs = [_ang(rng, max(lvl, 2)) for _ in range(3)]
        if len(euler_pair(seq, angs, mode)) == 2:
            return seq, angs, R_seq(seq, angs, mode)


def _other_seq_same_R(rng, R, old_seq, mode):
    """Same matrix, another sequence that is regular for it (needs scipy); None if none."""
    if _SciRot is None:
        return None
    seqs = [s for s in EULER_SEQS[3] if s != old_seq]
    rng.shuffle(seqs)
    for s in seqs:
        sols = euler_solutions(R, s, mode)
        if len(sols) == 2:
            return s, sols
    return None


def g_euler_direct(rng, lvl, data=None, vary=None):
    seq, angs, R = _euler_common(rng, lvl, "moving")
    prod = " ".join(f"R_{a.lower()}({tex_ang(t)})" for a, t in zip(seq, angs))
    return dict(statement=(f"Euler angles {seq} (rotations about the current/moving axes): "
                           f"$(\\alpha,\\beta,\\gamma) = ({', '.join(tex_ang(t) for t in angs)})$. Compute $R$."),
                check={"type": "matrix", "expected": R.tolist()}, fmt="matrix",
                solution=f"Moving axes: post-multiply in order, $R = {prod} = {tex_mat(R)}$.",
                data={"seq": seq, "angles": [float(x) for x in angs], "R": R.tolist()})


def _angles_task(rng, lvl, mode, data, vary):
    seq, angs, R = _euler_common(rng, lvl, mode)
    sols = euler_pair(seq, angs, mode)
    if data and data.get("R") and data.get("seq") and vary == "seq":
        other = _other_seq_same_R(rng, np.array(data["R"], float), data["seq"], mode)
        if other:
            seq, sols = other
            R = np.array(data["R"], float)
    return seq, R, sols


def g_euler_inverse(rng, lvl, data=None, vary=None):
    seq, R, sols = _angles_task(rng, lvl, "moving", data, vary)
    st = "; ".join("$(" + ", ".join(tex_ang(x) for x in s) + ")$" for s in sols)
    return dict(statement=(f"Find both triples of {seq} Euler angles (moving axes) that give $R = {tex_mat(R)}$."),
                check={"type": "angles", "target_R": R.tolist(), "seq": seq, "mode": "moving", "min_solutions": 2},
                fmt="angles",
                solution=("Write $R_{" + seq + "}$ symbolically, find the middle angle from the entry that depends on it alone "
                          "(two signs of the square root give the two solutions), then the other two with atan2. Solutions: " + st + "."),
                data={"seq": seq, "R": R.tolist()})


def g_rpy_direct(rng, lvl, data=None, vary=None):
    seq, angs, R = _euler_common(rng, lvl, "fixed")
    prod = " ".join(f"R_{a.lower()}({tex_ang(t)})" for a, t in reversed(list(zip(seq, angs))))
    return dict(statement=(f"Rotate by $({', '.join(tex_ang(t) for t in angs)})$ about the FIXED axes {', '.join(seq)} "
                           "(in this order). Compute $R$."),
                check={"type": "matrix", "expected": R.tolist()}, fmt="matrix",
                solution=f"Fixed axes: pre-multiply, so the product is in reverse order: $R = {prod} = {tex_mat(R)}$.",
                data={"seq": seq, "angles": [float(x) for x in angs], "R": R.tolist()})


def g_rpy_inverse(rng, lvl, data=None, vary=None):
    seq, R, sols = _angles_task(rng, lvl, "fixed", data, vary)
    st = "; ".join("$(" + ", ".join(tex_ang(x) for x in s) + ")$" for s in sols)
    return dict(statement=(f"Find both triples of angles about the FIXED axes {seq} (first about {seq[0]}) "
                           f"that give $R = {tex_mat(R)}$."),
                check={"type": "angles", "target_R": R.tolist(), "seq": seq, "mode": "fixed", "min_solutions": 2},
                fmt="angles",
                solution=("Fixed-axes sequence = moving sequence in reverse order with the angles reversed. "
                          "Solve the middle angle first (two signs), then the outer two with atan2. Solutions: " + st + "."),
                data={"seq": seq, "R": R.tolist()})


# Twist follow-ups: small variations an examiner makes. Answers computed by code.
# With `data` (the previous task's inputs) they reuse the same vectors or matrices where that is a real new step.

def g_vec_angle(rng, lvl, data=None, vary=None):
    pool = [(1, 0, 0), (0, 1, 0), (0, 0, 1), (1, 1, 0), (1, 0, 1), (0, 1, 1), (1, -1, 0), (-1, 1, 0),
            (0, -1, 1), (1, 1, 1), (-1, 0, 0), (2, 0, 0), (0, 2, 2), (1, 2, 2), (2, -1, 2)]
    nice = {0, 30, 45, 60, 90, 120, 135, 150, 180}
    for _ in range(500):
        a = np.array(rng.choice(pool), float) * rng.choice([1, 2])
        b = np.array(rng.choice(pool), float)
        c = float(a @ b) / (np.linalg.norm(a) * np.linalg.norm(b))
        th = math.acos(max(-1.0, min(1.0, c)))
        d = math.degrees(th)
        if 0 < d < 180 and (lvl >= 3 or any(abs(d - x) < 1e-9 for x in nice)):
            break
    same = _same_vecs(data)
    if same:
        a, b = (np.array(x, float) for x in same)
        c = float(a @ b) / (np.linalg.norm(a) * np.linalg.norm(b))
        th = math.acos(max(-1.0, min(1.0, c)))
        d = math.degrees(th)
    ang_txt = tex_ang(th) if abs(d - round(d)) < 1e-9 else ("%.2f" % d) + "^\\circ"
    return dict(statement=(f"Find the angle $\\theta \\in [0^\\circ, 180^\\circ]$ between $a = {tex_vec(a)}$ and $b = {tex_vec(b)}$."),
                check={"type": "scalar", "expected": th, "angle": True}, fmt="scalar",
                solution=(f"$\\cos\\theta = \\dfrac{{a^\\top b}}{{\\|a\\|\\,\\|b\\|}} = {tex_num(c)}$, so "
                          f"$\\theta = {ang_txt}$."),
                data={"a": [_num(x) for x in a], "b": [_num(x) for x in b]})


def g_atan2_two(rng, lvl, data=None, vary=None):
    th = math.radians(rng.choice([30, 45, 60, 120, 135, 150, -30, -45, -60, -120, -135, -150]))
    if data and data.get("theta") is not None:
        th = float(data["theta"])
    if rng.random() < 0.5:
        given, gv = "\\cos\\theta", math.cos(th)
        sols = [th, wrap(-th)]
        how = "$\\theta = \\pm\\operatorname{atan2}(\\sqrt{1 - c^2},\\ c)$"
    else:
        given, gv = "\\sin\\theta", math.sin(th)
        sols = [th, wrap(math.pi - th)]
        how = "$\\theta = \\operatorname{atan2}(s,\\ \\pm\\sqrt{1 - s^2})$"
    return dict(statement=(f"Only ${given} = {tex_num(gv)}$ is known. Give every $\\theta \\in (-180^\\circ, 180^\\circ]$ "
                           "that satisfies it."),
                check={"type": "angle_set", "expected": sols}, fmt="angle_set",
                solution=(f"One equation fixes $\\theta$ only up to a sign choice: {how}. "
                          f"Solutions: ${tex_ang(sols[0])}$ and ${tex_ang(sols[1])}$."),
                data={"theta": th})


def g_rot_complete_row(rng, lvl, data=None, vary=None):
    R = _rand_R(rng, max(lvl, 2))
    return dict(statement=(f"The first two ROWS of a rotation matrix are $({', '.join(tex_num(x) for x in R[0])})$ and "
                           f"$({', '.join(tex_num(x) for x in R[1])})$. Find the third row (as a vector)."),
                check={"type": "vector", "expected": R[2].tolist()}, fmt="vector",
                solution=(f"$R^\\top$ is a rotation too, so the rows are a right-handed orthonormal set: "
                          f"row 3 = row 1 $\\times$ row 2 $= {tex_vec(R[2])}$."),
                data={"R": R.tolist()})


def g_rot_elementary_neg(rng, lvl, data=None, vary=None):
    ax = rng.choice("XYZ")
    a = -math.radians(rng.choice([30, 45, 60, 90, 120]))
    if data and data.get("axis") in ("X", "Y", "Z"):
        ax = data["axis"]  # same axis; a new (negative) angle, so the answer is not a copy of the last one
    R = AXR[ax](a)
    return dict(statement=f"Write $R_{ax.lower()}(\\alpha)$ for the negative angle $\\alpha = {tex_ang(a)}$.",
                check={"type": "matrix", "expected": R.tolist()}, fmt="matrix",
                solution=(f"$R_{ax.lower()}(-\\alpha) = R_{ax.lower()}(\\alpha)^\\top$: only the $\\sin$ entries change sign. "
                          f"$R_{ax.lower()}({tex_ang(a)}) = {tex_mat(R)}$."),
                data={"axis": ax, "alpha": a})


def g_rot_vector_back(rng, lvl, data=None, vary=None):
    R = _rand_R(rng, lvl)
    q = np.array([rng.randint(-2, 2) for _ in range(3)])
    while not q.any():
        q = np.array([rng.randint(-2, 2) for _ in range(3)])
    if data and data.get("R"):
        R = np.array(data["R"], float)  # same frames; a new point
    p = R.T @ q
    return dict(statement=(f"Frame 1 is rotated with respect to frame 0 by ${{}}^0R_1 = {tex_mat(R)}$. "
                           f"A point has coordinates ${{}}^0p = {tex_vec(q)}$ in frame 0. Find ${{}}^1p$."),
                check={"type": "vector", "expected": p.tolist()}, fmt="vector",
                solution=f"${{}}^1p = ({{}}^0R_1)^{{-1}}\\,{{}}^0p = {{}}^0R_1^\\top\\,{{}}^0p = {tex_vec(p)}$.",
                data={"R": R.tolist(), "p": q.tolist()})


def g_rel_rotation_base(rng, lvl, data=None, vary=None):
    Ri, Rf = _rand_R(rng, lvl), _rand_R(rng, lvl)
    if data and data.get("Ri") and data.get("Rf"):
        Ri, Rf = np.array(data["Ri"], float), np.array(data["Rf"], float)
    Rb = Rf @ Ri.T
    return dict(statement=(f"Initial orientation $R_i = {tex_mat(Ri)}$, final orientation $R_f = {tex_mat(Rf)}$ "
                           "(both w.r.t. the base frame). Find the rotation $R_b$ that takes $R_i$ to $R_f$ when it is "
                           "expressed in the BASE frame, i.e. $R_f = R_b\\,R_i$."),
                check={"type": "matrix", "expected": Rb.tolist()}, fmt="matrix",
                solution=(f"About base (fixed) axes the new rotation goes on the left: $R_f = R_b R_i$, so "
                          f"$R_b = R_f R_i^\\top = {tex_mat(Rb)}$ (compare ${{}}^iR_f = R_i^\\top R_f$)."),
                data={"Ri": Ri.tolist(), "Rf": Rf.tolist()})


# Interpretation stage (0.4.0): what dot and cross products mean. Every answer is checked by code.

ANGLE_CLASS_ALIASES = {"orthogonal": "right", "perpendicular": "right", "rightangle": "right", "90": "right",
                       "90deg": "right", "90°": "right", "zero": "right", "positive": "acute", "negative": "obtuse"}
DIRS = {"+x": (1, 0, 0), "-x": (-1, 0, 0), "+y": (0, 1, 0), "-y": (0, -1, 0), "+z": (0, 0, 1), "-z": (0, 0, -1)}


def g_vec_proj(rng, lvl, data=None, vary=None):
    a, b = _rand_int_vec(rng, -3, 3), _rand_int_vec(rng, -3, 3)
    same = _same_vecs(data)
    if same:
        a, b = same
    A, B = np.array(a, float), np.array(b, float)
    na2, dot = float(A @ A), float(A @ B)
    av, bv = tex_vec(a), tex_vec(b)
    if lvl <= 1:
        x = dot / math.sqrt(na2)
        return dict(statement=(f"How far does $b$ reach along the direction of $a$? Give the signed length of the projection "
                               f"of $b$ onto $a$, for $a = {av}$ and $b = {bv}$."),
                    check={"type": "scalar", "expected": x}, fmt="scalar",
                    solution=(f"Projection length $= \\dfrac{{a^\\top b}}{{\\|a\\|}} = \\dfrac{{{dot:g}}}{{{tex_sqrt(na2)}}} = {tex_num(x)}$. "
                              "A negative value means $b$ points partly against $a$."),
                    data={"a": a, "b": b})
    P = dot / na2 * A
    if lvl == 2:
        return dict(statement=(f"Give the projection of $b$ onto the line of $a$ (the vector, not its length), "
                               f"for $a = {av}$ and $b = {bv}$."),
                    check={"type": "vector", "expected": P.tolist()}, fmt="vector",
                    solution=(f"$\\dfrac{{a^\\top b}}{{\\|a\\|^2}}\\,a = \\dfrac{{{dot:g}}}{{{na2:g}}}\\,a = {tex_vec(P)}$. "
                              "It is parallel to $a$; $\\|a\\|^2$ appears because $a$ is not a unit vector."),
                    data={"a": a, "b": b})
    Q = B - P
    return dict(statement=(f"Split $b$ into a part along $a$ and a part orthogonal to $a$. Give the orthogonal part $b_\\perp$, "
                           f"for $a = {av}$ and $b = {bv}$."),
                check={"type": "vector", "expected": Q.tolist()}, fmt="vector",
                solution=(f"$b_\\perp = b - \\dfrac{{a^\\top b}}{{\\|a\\|^2}}\\,a = {tex_vec(Q)}$. "
                          "Check: $a^\\top b_\\perp = 0$."),
                data={"a": a, "b": b})


def g_vec_angle_class(rng, lvl, data=None, vary=None):
    want = rng.choice(["acute", "right", "obtuse"])
    lo, hi = (-2, 2) if lvl <= 1 else (-4, 4)
    for _ in range(5000):
        a, b = _rand_int_vec(rng, lo, hi), _rand_int_vec(rng, lo, hi)
        d = int(np.dot(a, b))
        cls = "acute" if d > 0 else "right" if d == 0 else "obtuse"
        if cls == want and np.any(np.cross(a, b)):
            break
    same = _same_vecs(data)
    if same and np.any(np.cross(*same)):
        a, b = same
        d = float(np.dot(a, b))
        cls = "acute" if d > 1e-12 else "right" if abs(d) <= 1e-12 else "obtuse"
    sign = {"acute": "positive", "right": "zero", "obtuse": "negative"}[cls]
    return dict(statement=(f"Without computing the angle: is the angle between $a = {tex_vec(a)}$ and $b = {tex_vec(b)}$ "
                           "acute, right or obtuse?"),
                check={"type": "choice", "expected": cls, "options": ["acute", "right", "obtuse"],
                       "aliases": ANGLE_CLASS_ALIASES}, fmt="choice",
                solution=(f"$a^\\top b = \\|a\\|\\,\\|b\\|\\cos\\theta = {float(np.dot(a, b)):g}$ is {sign}, so $\\cos\\theta$ is "
                          f"{sign} and the angle is {cls}."),
                data={"a": a, "b": b})


def g_vec_area(rng, lvl, data=None, vary=None):
    while True:
        a, b = _rand_int_vec(rng, -2, 3), _rand_int_vec(rng, -2, 3)
        if np.any(np.cross(a, b)):
            break
    same = _same_vecs(data)
    if same and np.any(np.cross(*same)):
        a, b = same
    c = np.cross(a, b)
    n2 = float(c @ c)
    area = math.sqrt(n2)
    if lvl <= 1:
        return dict(statement=f"Find the area of the parallelogram spanned by $a = {tex_vec(a)}$ and $b = {tex_vec(b)}$.",
                    check={"type": "scalar", "expected": area}, fmt="scalar",
                    solution=(f"$\\|a \\times b\\| = \\|a\\|\\,\\|b\\|\\sin\\theta$ is that area: "
                              f"$a \\times b = {tex_vec(c)}$, so the area is ${tex_sqrt(n2)}$."),
                    data={"a": a, "b": b})
    if lvl == 2:
        return dict(statement=(f"A triangle has two edges $a = {tex_vec(a)}$ and $b = {tex_vec(b)}$ leaving the same vertex. "
                               "Find its area."),
                    check={"type": "scalar", "expected": area / 2}, fmt="scalar",
                    solution=(f"Half the parallelogram: $\\tfrac12\\|a \\times b\\|$ with $a \\times b = {tex_vec(c)}$, "
                              f"so the area is $\\tfrac12 \\cdot {tex_sqrt(n2)} = {tex_num(area / 2)}$."),
                    data={"a": a, "b": b})
    P = np.array([rng.randint(-2, 2) for _ in range(3)])
    Q, S = P + np.array(a), P + np.array(b)
    return dict(statement=(f"Find the area of the triangle with vertices $P = {tex_vec(P)}$, $Q = {tex_vec(Q)}$, $S = {tex_vec(S)}$."),
                check={"type": "scalar", "expected": area / 2}, fmt="scalar",
                solution=(f"Edges from $P$: $Q - P = {tex_vec(a)}$, $S - P = {tex_vec(b)}$; their cross product is ${tex_vec(c)}$, "
                          f"so the area is $\\tfrac12 \\cdot {tex_sqrt(n2)} = {tex_num(area / 2)}$."),
                data={"a": a, "b": b, "P": P.tolist()})


def g_vec_normal(rng, lvl, data=None, vary=None):
    if lvl <= 1:
        while True:
            ka, kb = rng.choice(sorted(DIRS)), rng.choice(sorted(DIRS))
            if ka[1] != kb[1]:
                break
        a = (np.array(DIRS[ka]) * rng.choice([1, 2])).tolist()
        b = (np.array(DIRS[kb]) * rng.choice([1, 3])).tolist()
    else:
        k = rng.choice([0, 1, 2])
        while True:
            a, b = _rand_int_vec(rng, -3, 3), _rand_int_vec(rng, -3, 3)
            a[k], b[k] = 0, 0
            if np.any(np.cross(a, b)):
                break
    swap = lvl >= 3 and rng.random() < 0.5
    c = np.cross(b, a) if swap else np.cross(a, b)
    i = int(np.argmax(np.abs(c)))
    key = ("+" if c[i] > 0 else "-") + "xyz"[i]
    expr = "b \\times a" if swap else "a \\times b"
    first, second = ("b", "a") if swap else ("a", "b")
    return dict(statement=(f"$a = {tex_vec(a)}$, $b = {tex_vec(b)}$. Along which coordinate direction does ${expr}$ point? "
                           "Answer one of $+x, -x, +y, -y, +z, -z$; the right-hand rule is enough."),
                check={"type": "choice", "expected": key, "options": sorted(DIRS)}, fmt="choice",
                solution=(f"${expr}$ is orthogonal to both vectors, so it lies along the ${'xyz'[i]}$ axis; curling the fingers "
                          f"from ${first}$ to ${second}$, the thumb points to ${key}$. Indeed ${expr} = {tex_vec(c)}$."),
                data={"a": [_num(x) for x in a], "b": [_num(x) for x in b]})


def g_vec_handed(rng, lvl, data=None, vary=None):
    R = _rand_R(rng, 1 if lvl <= 1 else 2)
    kind = rng.choice(["right", "right", "negated", "swapped"])
    M = R.copy()
    if kind == "negated":
        k = rng.choice([0, 1, 2])
        M[:, k] = -M[:, k]
    elif kind == "swapped":
        M[:, [0, 1]] = M[:, [1, 0]]
    x, y, z = M[:, 0], M[:, 1], M[:, 2]
    ok = bool(np.allclose(np.cross(x, y), z))
    xy = np.cross(x, y)
    return dict(statement=(f"The unit vectors $x = {tex_vec(x)}$, $y = {tex_vec(y)}$, $z = {tex_vec(z)}$ are mutually "
                           "orthogonal. Do they form a right-handed frame, in this order? Answer true or false."),
                check={"type": "bool", "expected": ok}, fmt="bool",
                solution=(f"Right-handed means $x \\times y = z$. Here $x \\times y = {tex_vec(xy)}$, which "
                          f"{'is' if ok else 'is not'} $z$: {'true' if ok else 'false'}. "
                          f"Same test: $\\det[\\,x\\ y\\ z\\,] = {'+1' if ok else '-1'}$."),
                data={"M": M.tolist()})


def g_vec_dircos(rng, lvl, data=None, vary=None):
    names = ["x", "y", "z"]
    if lvl <= 1:
        ax = rng.choice("XYZ")
        R = AXR[ax](math.radians(rng.choice([30, 45, 60, 120, 135, 150, -30, -45, -60])))
        k = "XYZ".index(ax)
        idx = [m for m in range(3) if m != k]
        i, j = rng.choice(idx), rng.choice(idx)
    else:
        R = _rand_R(rng, lvl)
        cells = [(i, j) for i in range(3) for j in range(3) if abs(abs(R[i, j]) - 1) > 1e-9] or [(0, 0)]
        i, j = rng.choice(cells)
    c = max(-1.0, min(1.0, float(R[i, j])))
    th = math.acos(c)
    d = math.degrees(th)
    ang_txt = tex_ang(th) if abs(d - round(d)) < 1e-9 else ("%.2f" % d) + "^\\circ"
    return dict(statement=(f"Frame 1 has orientation ${{}}^0R_1 = {tex_mat(R)}$ with respect to frame 0. What is the angle "
                           f"between the axes ${names[i]}_0$ and ${names[j]}_1$, in $[0^\\circ, 180^\\circ]$?"),
                check={"type": "scalar", "expected": th, "angle": True}, fmt="scalar",
                solution=(f"Entry $({i + 1},{j + 1})$ of ${{}}^0R_1$ is ${names[i]}_0^\\top {names[j]}_1 = \\cos\\theta = {tex_num(c)}$ "
                          f"(a direction cosine), so $\\theta = {ang_txt}$."),
                data={"R": R.tolist(), "i": i, "j": j})


GENERATORS = {
    "vec-dot": g_vec_dot, "vec-cross": g_vec_cross, "mat-mul": g_mat_mul, "mat-det": g_mat_det,
    "atan2": g_atan2, "rot-is-rotation": g_rot_is_rotation, "rot-complete-column": g_rot_complete_column,
    "rot-elementary": g_rot_elementary, "rot-vector": g_rot_vector, "rot-compose": g_rot_compose,
    "rel-rotation": g_rel_rotation, "aa-direct": g_aa_direct, "aa-inverse": g_aa_inverse,
    "quat-from-aa": g_quat_from_aa, "quat-from-R": g_quat_from_R, "euler-direct": g_euler_direct,
    "euler-inverse": g_euler_inverse, "rpy-direct": g_rpy_direct, "rpy-inverse": g_rpy_inverse,
    "vec-angle": g_vec_angle, "atan2-two": g_atan2_two, "rot-complete-row": g_rot_complete_row,
    "rot-elementary-neg": g_rot_elementary_neg, "rot-vector-back": g_rot_vector_back,
    "rel-rotation-base": g_rel_rotation_base,
    "vec-proj": g_vec_proj, "vec-angle-class": g_vec_angle_class, "vec-area": g_vec_area,
    "vec-normal": g_vec_normal, "vec-handed": g_vec_handed, "vec-dircos": g_vec_dircos,
}
BUILTIN_GENERATORS = frozenset(GENERATORS)  # the kit's own library (vectors, matrices, rotations)
COURSE_GENERATORS = {}                      # name -> module file, loaded from <vault>/system/generators/*.py
GEN_LOAD_PROBLEMS = []


def load_course_generators(gen_dir) -> list:
    """Load a course's own task generators (0.5.0). Each `*.py` in gen_dir may define
    GENERATORS = {name: fn(rng, lvl, data=None, vary=None) -> {statement, fmt, check, solution, data}},
    DRILL_PRIOR = {name: (d1, d2, d3)}, ANSWER_FORMATS = {fmt: text} and CHECKS = {type: fn(chk, ans)}.
    The tracker module is injected as `tk` before the file runs (tk.tex_num, tk.tex_vec, ...).
    A file that fails to load is reported (verify-tasks, doctor), never fatal."""
    gen_dir = Path(gen_dir)
    loaded = []
    if not gen_dir.is_dir():
        return loaded
    me = sys.modules[__name__]
    sys.dont_write_bytecode = True  # no __pycache__ in the vault folder
    for f in sorted(gen_dir.glob("*.py")):
        try:
            spec = importlib.util.spec_from_file_location(f"course_gen_{f.stem}", f)
            mod = importlib.util.module_from_spec(spec)
            mod.tk = me
            spec.loader.exec_module(mod)
        except Exception as e:  # noqa: BLE001
            GEN_LOAD_PROBLEMS.append(f"{f.name}: {type(e).__name__}: {e}")
            continue
        for name, fn in (getattr(mod, "GENERATORS", None) or {}).items():
            if name in BUILTIN_GENERATORS:
                GEN_LOAD_PROBLEMS.append(f"{f.name}: generator {name} clashes with a built-in one (rename it)")
                continue
            GENERATORS[name] = fn
            COURSE_GENERATORS[name] = f.name
            loaded.append(name)
        DRILL_PRIOR.update(getattr(mod, "DRILL_PRIOR", None) or {})
        ANSWER_FORMATS.update(getattr(mod, "ANSWER_FORMATS", None) or {})
        CUSTOM_CHECKS.update(getattr(mod, "CHECKS", None) or {})
    return loaded


def _jsonable(x):
    if isinstance(x, dict):
        return {k: _jsonable(v) for k, v in x.items()}
    if isinstance(x, (list, tuple)):
        return [_jsonable(v) for v in x]
    if isinstance(x, np.ndarray):
        return _jsonable(x.tolist())
    if isinstance(x, (np.floating, float)):
        return float(x)
    if isinstance(x, (np.integer,)):
        return int(x)
    return x


def make_drill(gen: str, level: int, seed: int, data=None, vary=None) -> dict:
    """A drill with a code-computed answer. `data`/`vary` (0.4.0): build it from the previous task's inputs."""
    rng = random.Random(seed)
    d = GENERATORS[gen](rng, level, data=data, vary=vary)
    out_ = {"id": f"drill:{gen}:L{level}:{seed}", "kind": "drill", "gen": gen, "level": level, "seed": seed,
            "statement": d["statement"],
            "parts": [{"id": "a", "ask": "Answer", "format": ANSWER_FORMATS[d["fmt"]], "check": d["check"]}],
            "solution": d["solution"], "difficulty": level, "data": _jsonable(d.get("data") or {})}
    if data:
        out_["from_data"] = True
    return out_


# --------------------------------------------------------------------------- #
# Learner model: task difficulty (prior, set at setup) + capability per concept (posterior)
# --------------------------------------------------------------------------- #
# Every item has a prior difficulty d on a 1-5 scale: a drill type at a level (DRILL_PRIOR, or
# model.difficulty_overrides in _config.yaml), or an exam task (its "difficulty"). Each concept has a
# capability theta ~ N(mu, var) on a logit scale, and P(solve d) = sigmoid(a * (mu - (d - 3))).
# After each attempt one Newton (Laplace) step gives the posterior: online Bayesian logistic regression.
# The picker serves items whose P is closest to target_p and skips those above too_easy_p.

DRILL_PRIOR = {  # difficulty at levels 1, 2, 3 (estimates)
    "vec-dot": (1, 1, 1), "vec-cross": (1.5, 1.5, 1.5), "vec-angle": (2, 2, 2.5),
    "mat-mul": (1, 1.5, 1.5), "mat-det": (1.5, 1.5, 1.5),
    "atan2": (1.5, 1.5, 1.5), "atan2-two": (2.5, 2.5, 2.5),
    "rot-is-rotation": (2, 2, 2), "rot-complete-column": (2, 2.5, 2.5), "rot-complete-row": (2.5, 2.5, 3),
    "rot-elementary": (1.5, 2, 2.5), "rot-elementary-neg": (2, 2, 2),
    "rot-vector": (2, 2.5, 3), "rot-vector-back": (2, 2.5, 3),
    "rot-compose": (2.5, 3, 3.5), "rel-rotation": (2.5, 3, 3.5), "rel-rotation-base": (2.5, 3, 3.5),
    "aa-direct": (2.5, 3, 3.5), "aa-inverse": (3, 3.5, 4),
    "quat-from-aa": (2.5, 3, 3), "quat-from-R": (3, 3, 3.5),
    "euler-direct": (3, 3, 3.5), "euler-inverse": (3.5, 4, 4.5),
    "rpy-direct": (3, 3, 3.5), "rpy-inverse": (3.5, 4, 4.5),
    # interpretation stage of dot and cross products (0.4.0)
    "vec-proj": (2, 2.5, 3), "vec-angle-class": (1.5, 1.5, 2), "vec-area": (2, 2, 2.5),
    "vec-normal": (2, 2, 2.5), "vec-handed": (2, 2.5, 2.5), "vec-dircos": (2, 2.5, 3),
}
FELT = ("easy", "ok", "hard")


def _sig(x):
    return 1.0 / (1.0 + math.exp(-x))


def item_d(cfg, kind, gen=None, level=1, difficulty=None) -> float:
    if kind == "drill":
        ov = (cfg["model"].get("difficulty_overrides") or {}).get(f"{gen}:L{level}")
        if ov is not None:
            return float(ov)
        pri = DRILL_PRIOR.get(gen)
        return float(pri[min(int(level), 3) - 1]) if pri else 1.5 + 0.5 * int(level)
    return float(difficulty or 3)


def task_d(cfg, task) -> float:
    if task["kind"] == "drill":
        return item_d(cfg, "drill", task["gen"], task["level"])
    return item_d(cfg, "exam", difficulty=task.get("difficulty"))


def expected_minutes(task, d) -> float:
    if task.get("est_minutes"):
        return float(task["est_minutes"])
    return max(1.0, 1.5 * d - 0.5)


def p_solve(cfg, mu, d) -> float:
    return _sig(cfg["model"]["discrimination"] * (mu - (d - 3)))


def mstate(cfg, cs):
    if "mu" not in cs:
        cs.update({"mu": 0.0, "var": cfg["model"]["prior_sd"] ** 2, "n_obs": 0, "model_t": None})
    return cs


def _drift(cfg, cs, t):
    """Random-walk process noise: the learner's capability changes with practice and with time (Kalman-style)."""
    m = cfg["model"]
    add = m.get("drift_per_attempt", 0.0) if cs.get("n_obs") else 0.0
    if cs.get("model_t"):
        add += m["drift_per_day"] * max(0.0, (t - parse_iso(cs["model_t"])).total_seconds() / 86400)
    cs["var"] = min(m["prior_sd"] ** 2, cs["var"] + add)


def model_update(cfg, cs, d, y, t) -> float:
    """One Laplace step of Bayesian logistic regression; returns the predicted P before the update."""
    a = cfg["model"]["discrimination"]
    mstate(cfg, cs)
    _drift(cfg, cs, t)
    p = p_solve(cfg, cs["mu"], d)
    var = 1.0 / (1.0 / cs["var"] + a * a * p * (1 - p))
    cs["mu"] = cs["mu"] + var * a * (y - p)
    cs["var"] = var
    cs["n_obs"] = cs.get("n_obs", 0) + 1
    cs["model_t"] = iso(t)
    return p


def capability(cfg, cs):
    """(difficulty on the 1-5 scale the learner solves 75% of the time, its sd)."""
    mstate(cfg, cs)
    return cs["mu"] + 3 - math.log(3) / cfg["model"]["discrimination"], math.sqrt(cs["var"])


def observation(cfg, solved, max_r, wrong, minutes, d, exp_min, felt):
    """What an attempt says: (y, d_eff, fsrs_rating, label, fast, unaided).
    Unaided = success at d; fast or 'easy' = success at d+1 (they could do harder); 'hard' = success at d-0.75."""
    m = cfg["model"]
    unaided = bool(solved) and max_r == 0 and wrong == 0
    fast = unaided and minutes is not None and minutes <= max(m["fast_floor_min"], m["fast_fraction"] * exp_min)
    if unaided:
        if felt == "hard":
            return 1.0, d - 0.75, 2, "unaided, felt hard", fast, True
        if felt == "easy" or (fast and felt != "ok"):
            return 1.0, d + 1.0, 4, "unaided, " + ("felt easy" if felt == "easy" else "fast"), fast, True
        return 1.0, d, 3, "unaided", fast, True
    if solved and max_r == 0:
        y, r, lab = 0.5, 2, "solved after a retry"
    elif solved and max_r == 1:
        y, r, lab = 0.4, 2, "solved after a pointer"
    elif solved and max_r == 2:
        y, r, lab = 0.2, 1, "solved after rung 2"
    elif solved:
        y, r, lab = 0.1, 1, "solved after rung 3+"
    else:
        y, r, lab = 0.0, 1, "not solved"
    y = min(1.0, max(0.0, y + {"easy": 0.1, "hard": -0.1}.get(felt, 0.0)))
    return y, d, r, lab, False, False


def concept_hardest_d(cfg, course, tasks, cid) -> float:
    c = next((x for x in course["concepts"] if x["id"] == cid), {})
    ds = [item_d(cfg, "drill", g, L) for g in c.get("drills", []) for L in (1, 2, 3)]
    if ds:
        return max(ds)
    ex = sorted(float(t.get("difficulty", 3)) for t in tasks
                if cid in t["concepts"] and t.get("verified", {}).get("status") == "pass")
    return ex[len(ex) // 2] if ex else 3.0


def p_hardest(cfg, course, tasks, st, cid) -> float:
    return p_solve(cfg, mstate(cfg, st["concepts"][cid])["mu"], concept_hardest_d(cfg, course, tasks, cid))


def refresh_status(cfg, course, tasks, st, cid):
    cs = mstate(cfg, st["concepts"][cid])
    cap, sd = capability(cfg, cs)
    cs["level"] = int(min(5, max(1, round(cap))))
    if not cs.get("introduced"):
        return
    m = cfg["model"]
    ok = (p_hardest(cfg, course, tasks, st, cid) >= m["mastered_p"] and sd <= m["mastered_max_sd"]
          and cs.get("n_obs", 0) >= m["mastered_min_obs"])
    cs["status"] = "mastered" if ok else "learning"


def model_view(cfg, course, tasks, st, cid) -> dict:
    cs = mstate(cfg, st["concepts"][cid])
    cap, sd = capability(cfg, cs)
    return {"capability": round(cap, 2), "sd": round(sd, 2), "status": cs["status"],
            "p_hardest": round(p_hardest(cfg, course, tasks, st, cid), 2), "obs": cs.get("n_obs", 0)}


# --------------------------------------------------------------------------- #
# FSRS wrapper
# --------------------------------------------------------------------------- #

def scheduler(cfg):
    if _FScheduler is None:
        return None
    return _FScheduler(desired_retention=cfg["reviews"]["desired_retention"], learning_steps=(),
                       relearning_steps=(), enable_fuzzing=False)


def fsrs_review(cfg, card_dict, rating: int, when: dt.datetime) -> dict:
    sch = scheduler(cfg)
    if sch is None:  # fallback: simple doubling
        c = card_dict or {"interval": 0}
        iv = {1: 1, 2: max(1, c["interval"]), 3: max(2, c["interval"] * 2), 4: max(4, c["interval"] * 3)}[rating]
        return {"interval": iv, "due": iso(when + dt.timedelta(days=iv)), "last_review": iso(when)}
    card = _FCard.from_dict(card_dict) if card_dict else _FCard()
    card, _ = sch.review_card(card, _FRating(rating), when)
    return card.to_dict()


def card_due(card) -> dt.datetime | None:
    if not card:
        return None
    return parse_iso(card["due"])


# --------------------------------------------------------------------------- #
# State
# --------------------------------------------------------------------------- #

STATE = "tracker/state.json"
TASKS = "tracker/tasks.json"
COURSE = "tracker/course.json"


def load(v: Vault):
    st = v.read_json(STATE)
    if st is None:
        sys.exit("No vault state found. Install first (tracker.py init ...) or hydrate the vault.")
    return st


def save(v: Vault, st):
    v.write_json(STATE, st)


def log_event(v: Vault, st, typ: str, **data):
    ev = {"t": iso(now()), "type": typ, **data}
    sess = st.get("session")
    rel = f"tracker/logs/{sess['id']}.jsonl" if sess else f"tracker/logs/misc-{now():%Y-%m}.jsonl"
    v.append_jsonl(rel, ev)
    return ev


def out(obj):
    print(json.dumps(obj, indent=1, ensure_ascii=False))


def fail(v: Vault, st, rule: str, msg: str):
    log_event(v, st, "gate_fail", rule=rule, msg=msg)
    save(v, st)
    out({"ok": False, "rule": rule, "reason": msg})
    sys.exit(2)


LINK_RE = re.compile(r"\[([^\]]*)\]\((?:[^()\s]|\([^()\s]*\))+\)")


def words(text: str) -> int:
    """Visible words: a formula counts as one word, a markdown link as its text only, a bare URL as one word."""
    t = LINK_RE.sub(lambda m: " " + m.group(1) + " ", text or "")
    t = re.sub(r"https?://\S+", " URL ", t)
    t = re.sub(r"\$[^$]*\$", " X ", t)  # a formula counts as one word
    return len(re.findall(r"[\w'’-]+", t))


def has_link(text: str) -> bool:
    return bool(LINK_RE.search(text or ""))


def concept_ok_for(st, cid):
    c = st["concepts"].get(cid)
    return c and (c["status"] == "mastered" or c.get("unaided"))


def today_str(t=None):
    return (t or now()).astimezone(dt.timezone.utc).strftime("%Y-%m-%d")


# --------------------------------------------------------------------------- #
# Commands
# --------------------------------------------------------------------------- #

def cmd_init(v: Vault, a):
    seed = Path(a.seed)
    tmpl = Path(a.templates)
    if v.p(STATE).exists() and not a.force:
        sys.exit("vault already initialised (use --force to overwrite)")
    v.root.mkdir(parents=True, exist_ok=True)
    for src_root in (tmpl, seed):
        for f in sorted(src_root.rglob("*")):
            if f.is_file() and "__pycache__" not in f.parts and f.suffix != ".pyc":
                rel = str(f.relative_to(src_root))
                v.write_text(rel, f.read_text(encoding="utf-8"))
    # install this script as the vault's own copy
    v.write_text("system/tracker.py", Path(__file__).read_text(encoding="utf-8"))
    course = v.read_json(COURSE)
    st = {"version": 1, "tracker_version": VERSION, "course": course["course"], "created": iso(now()),
          "concepts": {c["id"]: {"status": "new", "level": 1, "introduced": False, "unaided": [],
                                 "streak_good": 0, "streak_bad": 0, "card": None, "core": False,
                                 "last_seen": None}
                       for c in course["concepts"]},
          "mistakes": {}, "diagnostic": {"done": False, "next": 0, "results": {}},
          "session": None, "last_maintenance": None, "sessions_since_maintenance": 0,
          "recent_tasks": [], "twists_seen": {}, "block_reviews": {}, "capstones": {}}
    load_course_generators(v.p("system/generators"))
    ensure_note_parts(v, course)
    if not diagnostic_items(course):
        st["diagnostic"]["done"] = True
    save(v, st)
    regenerate_index(v, st)
    out({"ok": True, "vault": str(v.root), "version": VERSION, "files": v.dirty(), "health": _health(v)})


def cmd_hydrate(v: Vault, a):
    """Copy the vault out of a flattened read-only project mount (path '/' -> '_')."""
    src = Path(a.src)
    man_src = src / "vault_MANIFEST.json"
    if not man_src.exists():
        out({"ok": False, "reason": f"no vault manifest in {src}; the vault is not installed in this project yet"})
        sys.exit(3)
    man = json.loads(man_src.read_text(encoding="utf-8"))
    v.root.mkdir(parents=True, exist_ok=True)
    (v.root / "MANIFEST.json").write_text(json.dumps(man, indent=1) + "\n", encoding="utf-8")
    missing = []
    for rel in man["files"]:
        flat = ("vault/" + rel).replace("/", "_")
        f = src / flat
        if f.exists():
            dst = v.p(rel)
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(f, dst)
        else:
            missing.append(rel)
    v.clear_dirty()
    out({"ok": True, "files": len(man["files"]) - len(missing), "missing": missing})


def _auto_end_stale(v, st):
    s = st.get("session")
    if s and (now() - parse_iso(s["started"])) > dt.timedelta(hours=8):
        _close_session(v, st, note="auto-closed (stale)")


def cmd_start(v: Vault, a):
    st = load(v)
    cfg = v.cfg()
    _auto_end_stale(v, st)
    if st.get("session"):
        out({"ok": True, "resumed": True, "session": st["session"]["id"],
             "active_task": bool(st["session"].get("task"))})
        return
    t = now()
    sid = t.astimezone(dt.timezone.utc).strftime("%Y-%m-%d-%H%M") + ("-" + a.mode if a.mode != "normal" else "")
    st["session"] = {"id": sid, "started": iso(t), "mode": a.mode, "tasks_done": 0, "notes_new": 0,
                     "task": None, "results": []}
    due = due_items(st, t)
    course = v.read_json(COURSE)
    if not st["diagnostic"]["done"] and st["diagnostic"]["next"] >= len(diagnostic_items(course)):
        st["diagnostic"]["done"] = True  # this course has no (or a shorter) basics check
    titles = {c["id"]: c["title"] for c in course["concepts"]}
    weekly = ""
    wf = v.p("playbook/WEEKLY.md")
    if wf.exists():
        lines = [l.strip() for l in wf.read_text(encoding="utf-8").splitlines() if l.strip() and not l.startswith("#")]
        weekly = lines[0] if lines else ""
    approval = ""
    if wf.exists():
        for l in wf.read_text(encoding="utf-8").splitlines():
            if l.strip().upper().startswith("APPROVE?"):
                approval = l.strip()
    maint_days = cfg["maintenance"]["every_days"]
    lm = st.get("last_maintenance")
    maint_due = (st.get("sessions_since_maintenance", 0) >= cfg["maintenance"]["min_sessions"] and
                 (lm is None or (t - parse_iso(lm)).days >= maint_days))
    log_event(v, st, "session_start", mode=a.mode, due=len(due))
    save(v, st)
    cap_tasks = cfg["reviews"]["morning_tasks"] if a.mode == "morning" else cfg["session"]["max_tasks"]
    plan = session_plan(cfg, st, course, t, a.mode, cap_tasks, v.read_json(TASKS, []))
    stale = None
    if st.get("tracker_version") != VERSION:
        stale = f"vault data is {st.get('tracker_version')}, tracker is {VERSION}: run `upgrade`"
    out({"ok": True, "session": sid, "mode": a.mode, "plan": plan, "kit_version": VERSION,
         **({"version_problem": stale} if stale else {}),
         "diagnostic_pending": not st["diagnostic"]["done"],
         "due_count": len(due), "due": [{"id": d[0], "kind": d[1], "title": titles.get(d[0], d[0])} for d in due[:8]],
         "frontier": frontier(st, course)[:3], "weekly_line": weekly, "pending_approval": approval,
         "maintenance_due": maint_due, "max_tasks": cap_tasks, "max_minutes": cfg["session"]["max_minutes"],
         "playbook": "playbook/study-ladder.md"})


def session_plan(cfg, st, course, t, mode, cap_tasks, tasks=None) -> dict:
    """What this session will most likely cover, for the 1-2 line opener: blocks, concepts, goals."""
    cmap = {c["id"]: c for c in course["concepts"]}
    title = lambda cid: cmap[cid]["title"] if cid in cmap else cid
    if not st["diagnostic"]["done"]:
        return {"diagnostic": True, "tasks": len(diagnostic_items(course)) - st["diagnostic"]["next"],
                "what": course.get("diagnostic_what", "a quick check of the basics")}
    review = []
    for nid, kind in due_items(st, t):
        cid = nid if kind == "concept" else (st["mistakes"][nid].get("concepts") or [None])[0]
        if cid and cid not in review:
            review.append(cid)
    fr = frontier(st, course)
    learning = [c for c in fr if st["concepts"][c]["introduced"]]
    fresh = [c for c in fr if not st["concepts"][c]["introduced"]]
    slots = max(0, cfg["model"]["max_open_concepts"] - len(learning)) or (0 if learning else 1)
    new = [] if mode == "morning" else fresh[:min(slots, 2)]
    practice = [] if mode == "morning" else [c for c in learning if c not in review][:3]
    review = review[:3]
    shown = new + practice + review
    blocks = course.get("blocks", {})
    blk = []
    for cid in shown:
        b = str(cmap.get(cid, {}).get("block", ""))
        name = f"Block {b}: {blocks.get(b, '')}".split(" - not set up")[0]
        if b and name not in blk:
            blk.append(name)
    tasks = tasks or []
    rv_ready = [b for b, x in block_review_status(st, course, tasks).items() if x == "ready"]
    caps = [x for x in capstone_status(st, course, tasks) if x["state"] == "open"]
    extra = {}
    if rv_ready and mode != "morning":
        extra["block_review"] = f"Block {rv_ready[0]}: {blocks.get(rv_ready[0], '')}".split(" - not set up")[0]
    if caps and mode != "morning":
        extra["capstone"] = f"{caps[0]['title']} (step {int(caps[0]['steps_done'].split('/')[0]) + 1} of {caps[0]['steps_done'].split('/')[1]})"
    return {"blocks": blk, "new": [title(c) for c in new], "practice": [title(c) for c in practice],
            "review": [title(c) for c in review], **extra,
            "goals": {title(c): cmap[c]["goal"] for c in new + practice if cmap.get(c, {}).get("goal")},
            "tasks": cap_tasks, "minutes": cfg["session"]["max_minutes"],
            "note": "minutes count active work: a pause counts at most idle_gap_min"}


def due_items(st, t):
    items = []
    for cid, c in st["concepts"].items():
        d = card_due(c.get("card"))
        if d and d <= t:
            items.append((cid, "concept", d))
    for mid, m in st["mistakes"].items():
        d = card_due(m.get("card"))
        if d and d <= t and m.get("status", "open") == "open":
            items.append((mid, "mistake", d))
    items.sort(key=lambda x: x[2])
    return [(i, k) for i, k, _ in items]


def frontier(st, course):
    out_ = []
    for c in course["concepts"]:
        cs = st["concepts"][c["id"]]
        if cs["status"] == "mastered":
            continue
        if c.get("of") and not cs.get("introduced") and st["concepts"].get(c["of"], {}).get("status") != "mastered":
            continue  # an interpretation stage opens once computing its base concept is mastered
        if all(concept_ok_for(st, p) for p in c.get("prereqs", [])):
            out_.append(c["id"])
    return out_


DIAGNOSTIC = ["vec-dot", "vec-cross", "mat-mul", "mat-det", "atan2", "rot-elementary", "rot-vector"]  # built-in default (pre-0.5)


def diagnostic_items(course) -> list:
    """The course's basics check (0.5.0): course.json `diagnostic` (generator names, in order). Without it: the first
    generator of each non-stage concept in the lowest block, at most 7. Generators no concept owns are dropped."""
    owned = {g for c in course["concepts"] for g in c.get("drills", [])}
    if "diagnostic" in course:
        return [g for g in course["diagnostic"] if g in owned and g in GENERATORS]
    blocks = sorted({str(c.get("block")) for c in course["concepts"]})
    low = blocks[0] if blocks else None
    items = [c["drills"][0] for c in course["concepts"]
             if str(c.get("block")) == low and not c.get("stage") and c.get("drills")]
    return [g for g in items if g in GENERATORS][:7]


def _serve(v, st, cfg, task: dict, concepts: list, reason: str, needs_card: list, pred=None, needs_op=None):
    t = now()
    kind = task["kind"]
    if pred is None:
        d = task_d(cfg, task)
        mus = [mstate(cfg, st["concepts"][c])["mu"] for c in concepts if c in st["concepts"]]
        pred = {"d": d, "p": round(p_solve(cfg, min(mus) if mus else 0.0, d), 3)}
    win = cfg["session"]["attempt_window_min"]
    win = win.get(kind, 10) if isinstance(win, dict) else win
    st["session"]["task"] = {"task": task, "concepts": concepts, "started": iso(t), "window_min": win,
                             "stuck": False, "rungs": [], "checks": {}, "wrong": 0, "solved": False,
                             "revealed": False, "reason": reason, "pred": pred}
    st["recent_tasks"] = (st.get("recent_tasks", []) + [task["id"]])[-30:]
    log_event(v, st, "task_served", task=task["id"], concepts=concepts, reason=reason, pred=pred,
              exp_min=expected_minutes(task, pred["d"]))
    save(v, st)
    course = v.read_json(COURSE)
    cmap = {c["id"]: c for c in course["concepts"]}
    ptrs = {c: cmap[c].get("pointers", "") for c in concepts if c in cmap and cmap[c].get("pointers")}
    out({"ok": True, "task_id": task["id"], "kind": kind, "reason": reason, "concepts": concepts,
         "difficulty": pred["d"], "predicted_p": pred["p"], "statement": task["statement"],
         "parts": [{"id": p["id"], "ask": p.get("ask", ""), "answer_format": p.get("format", ANSWER_FORMATS.get(p["check"]["type"]))}
                   for p in task["parts"]],
         "source": task.get("source"), "attempt_window_min": win, "pointers": ptrs,
         "needs_card": [{"concept": c, "note": cmap[c]["note"], "pointers": cmap[c].get("pointers", ""),
                         "stage": cmap[c].get("stage", "compute"), "example_cmd": f"example {c}"} for c in needs_card],
         "needs_card_op": needs_op or [],
         **({"question": task.get("question")} if task.get("question") else {}),
         **({"case": task["case"]} if task.get("case") else {}),
         **({"judging_hint": "hints only (rungs 1-3); no reveal: it is the learner's own case"} if kind == "capstone" else {})})


def _candidates(cfg, st, tasks, course, cid):
    """Every item that exercises this concept, with its prior difficulty and predicted P(solve)."""
    cmap = {c["id"]: c for c in course["concepts"]}
    cs = mstate(cfg, st["concepts"][cid])
    seen = st.get("twists_seen", {})
    gens = list(dict.fromkeys(cmap[cid].get("drills", []) + [
        tw["task"]["gen"] for tw in cmap[cid].get("twists", [])
        if tw["id"] in seen and tw.get("task", {}).get("gen") and tw["task"].get("concept", cid) == cid]))
    out_, keyset = [], set()
    for g in gens:
        for L in (1, 2, 3):
            d = item_d(cfg, "drill", g, L)
            if (g, d) in keyset:
                continue
            keyset.add((g, d))
            out_.append({"kind": "drill", "gen": g, "level": L, "d": d, "p": p_solve(cfg, cs["mu"], d)})
    recent = set(st.get("recent_tasks", [])[-10:])
    for x in tasks:
        if (cid in x["concepts"] and x.get("verified", {}).get("status") == "pass" and x["id"] not in recent
                and x.get("kind") != "review"
                and all(st["concepts"].get(c, {}).get("introduced") for c in x["concepts"] if c != cid)):
            mu = min(mstate(cfg, st["concepts"][c])["mu"] for c in x["concepts"] if c in st["concepts"])
            d = item_d(cfg, "exam", difficulty=x.get("difficulty"))
            out_.append({"kind": "exam", "task": x, "d": d, "p": p_solve(cfg, mu, d)})
    return out_


def _pick_for_concept(cfg, st, tasks, course, cid, rng, last_gen=None):
    """Item with P(solve) closest to target_p; never one above too_easy_p unless all are (then the hardest).
    Exam tasks win when they are in the band. Returns (task, pred) or (None, None)."""
    m = cfg["model"]
    cands = _candidates(cfg, st, tasks, course, cid)
    if not cands:
        return None, None
    ok = [c for c in cands if c["p"] <= m["too_easy_p"]]
    if not ok:
        best = max(cands, key=lambda c: (c["d"], c["kind"] == "exam"))
    else:
        exams = [c for c in ok if c["kind"] == "exam" and c["p"] >= m["exam_min_p"]]
        pool = exams or ok
        best = min(pool, key=lambda c: (abs(c["p"] - m["target_p"]) + (0.05 if c.get("gen") == last_gen else 0),
                                        rng.random()))
    pred = {"d": best["d"], "p": round(best["p"], 3)}
    if best["kind"] == "exam":
        return best["task"], pred
    return make_drill(best["gen"], best["level"], rng.randint(1, 10 ** 9)), pred


def _init_prior(cfg, st, course, cid):
    """A concept's first prior borrows a little from its prerequisites' capability."""
    cs = mstate(cfg, st["concepts"][cid])
    if cs.get("n_obs", 0) or cs.get("introduced"):
        return
    c = next((x for x in course["concepts"] if x["id"] == cid), {})
    if c.get("stage") == "interpret":
        return  # computing a concept says little about reading its meaning: start neutral
    pre = [mstate(cfg, st["concepts"][p])["mu"] for p in c.get("prereqs", []) if p in st["concepts"]]
    if pre:
        cs["mu"] = cfg["model"]["prior_from_prereqs"] * sum(pre) / len(pre)


NO_MODEL_KINDS = ("review", "capstone")  # judged milestones: they don't move capability or review cards
JUDGED_KINDS = ("review", "capstone", "meaning")  # every judge part needs a recorded verdict before `log solved`


def _bkey(b):
    b = str(b)
    return (0, int(b), b) if b.isdigit() else (1, 0, b)


def block_done(st, course, b) -> bool:
    """Every concept of block b that is not an interpretation stage is mastered."""
    cs = [c for c in course["concepts"] if str(c.get("block")) == str(b) and not c.get("stage")]
    return bool(cs) and all(st["concepts"].get(c["id"], {}).get("status") == "mastered" for c in cs)


def block_review_status(st, course, tasks) -> dict:
    """Per block: ready (block done, review not passed), passed, or waiting; only blocks that have a review."""
    out_ = {}
    brs = st.get("block_reviews", {})
    for b in sorted({str(t.get("block")) for t in tasks if t.get("kind") == "review"}, key=_bkey):
        rec = brs.get(b, {})
        out_[b] = ("passed" if rec.get("passed") else "ready" if block_done(st, course, b) else "waiting")
    return out_


def _block_review_pick(cfg, st, course, tasks, s):
    if sum(1 for r in s["results"] if r["reason"].startswith("block review")) >= cfg["block_review"]["per_session"]:
        return None
    brs = st.setdefault("block_reviews", {})
    t = now()
    for b, state_ in block_review_status(st, course, tasks).items():
        if state_ != "ready":
            continue
        rec = brs.get(b, {})
        if rec.get("last") and (t - parse_iso(rec["last"])).days < cfg["block_review"]["retry_after_days"]:
            continue
        cands = [x for x in tasks if x.get("kind") == "review" and str(x.get("block")) == b
                 and x.get("verified", {}).get("status") == "pass"]
        tried = rec.get("tasks", [])
        fresh = [x for x in cands if x["id"] not in tried]
        pool = fresh or sorted(cands, key=lambda x: tried.count(x["id"]))
        if pool:
            return pool[0]
    return None


def _capstone_blocks(course, cap) -> list:
    lim = _bkey(cap["after_block"])
    return sorted({str(c.get("block")) for c in course["concepts"] if _bkey(c.get("block")) <= lim}, key=_bkey)


def capstone_status(st, course, tasks) -> list:
    """Each capstone: open once every block up to after_block is done and its judging review (if any) passed."""
    res = []
    rv = block_review_status(st, course, tasks)
    for cap in course.get("capstones") or []:
        rec = st.get("capstones", {}).get(cap["id"], {})
        done = rec.get("done", [])
        steps = [x["id"] for x in cap["steps"]]
        blocks = _capstone_blocks(course, cap)
        is_open = all(block_done(st, course, b) for b in blocks) and all(rv.get(b, "passed") == "passed" for b in blocks)
        res.append({"id": cap["id"], "title": cap["title"], "after_block": str(cap["after_block"]),
                    "state": "finished" if len(done) >= len(steps) else "open" if is_open else "locked",
                    "steps_done": f"{len(done)}/{len(steps)}", "case": rec.get("case", "")})
    return res


def capstone_task(course, cap, step, rec) -> dict:
    concepts = [c["id"] for c in course["concepts"] if str(c.get("block")) in _capstone_blocks(course, cap)
                and not c.get("stage")]
    k = [x["id"] for x in cap["steps"]].index(step["id"])
    case = rec.get("case", "")
    stmt = (f"**Capstone: {cap['title']}** (step {k + 1} of {len(cap['steps'])}).\n\n"
            + (cap.get("brief", "") + "\n\n" if k == 0 else f"Your case: {case}\n\n" if case else "")
            + step["ask"])
    return {"id": f"capstone:{cap['id']}:{step['id']}", "kind": "capstone", "capstone": cap["id"], "step": step["id"],
            "concepts": concepts, "difficulty": step.get("difficulty", 4), "est_minutes": step.get("est_minutes", 20),
            "statement": stmt, "judging": step.get("judging", ""),
            "parts": [{"id": "a", "ask": step["ask"], "format": ANSWER_FORMATS["judge"],
                       "check": {"type": "judge", "rubric": step["rubric"]}}]}


def _capstone_pick(cfg, st, course, tasks, s):
    if s.get("mode") == "morning":
        return None
    if sum(1 for r in s["results"] if r["reason"].startswith("capstone")) >= cfg["capstone"]["steps_per_session"]:
        return None
    for info in capstone_status(st, course, tasks):
        if info["state"] != "open":
            continue
        cap = next(c for c in course["capstones"] if c["id"] == info["id"])
        rec = st.setdefault("capstones", {}).setdefault(cap["id"], {"done": [], "answers": {}, "case": ""})
        step = next((x for x in cap["steps"] if x["id"] not in rec["done"]), None)
        if step:
            return capstone_task(course, cap, step, rec)
    return None


def cmd_next(v: Vault, a):
    st = load(v)
    cfg = v.cfg()
    s = st.get("session")
    if not s:
        sys.exit("no session: run `start` first")
    if s.get("task"):
        out({"ok": False, "reason": "a task is still open: `log` it first", "task_id": s["task"]["task"]["id"]})
        sys.exit(2)
    course = v.read_json(COURSE)
    tasks = v.read_json(TASKS, [])
    rng = random.Random()
    m = cfg["model"]
    last_gen = (s["results"][-1]["task"].split(":")[1] if s["results"] and s["results"][-1]["task"].startswith("drill:")
                else None)
    # 1. diagnostic
    diag_items = diagnostic_items(course)
    if not st["diagnostic"]["done"] and st["diagnostic"]["next"] >= len(diag_items):
        st["diagnostic"]["done"] = True  # a course with no basics check (or a shorter one)
    if not st["diagnostic"]["done"] and not a.skip_diagnostic:
        i = st["diagnostic"]["next"]
        gen = diag_items[i]
        cmap_g = {g: c["id"] for c in course["concepts"] for g in c.get("drills", [])}
        task = make_drill(gen, 1, rng.randint(1, 10 ** 9))
        return _serve(v, st, cfg, task, [cmap_g[gen]], f"diagnostic {i + 1}/{len(diag_items)}", [])
    # 2. a twist follow-up queued by `twist`
    q = s.pop("queued", None)
    if q:
        if q.get("bank"):
            task = next((x for x in tasks if x["id"] == q["bank"]), None)
        else:
            task = make_drill(q["gen"], q.get("level", 2), rng.randint(1, 10 ** 9), data=q.get("data"), vary=q.get("vary"))
        if task:
            return _serve(v, st, cfg, task, [q["concept"]], f"twist {q['twist']}", [])
    # 3. due notes; a concept far above its hardest item skips the review (rescheduled as Easy)
    t = now()
    skipped = []
    for nid, kind in due_items(st, t):
        cid = nid if kind == "concept" else st["mistakes"][nid]["concepts"][0]
        if kind == "concept":
            cs = mstate(cfg, st["concepts"][cid])
            if (cs["status"] == "mastered" and p_hardest(cfg, course, tasks, st, cid) >= m["skip_review_p"]
                    and math.sqrt(cs["var"]) <= m["skip_review_max_sd"]):
                cs["card"] = fsrs_review(cfg, cs.get("card"), 4, t)
                skipped.append(cid)
                log_event(v, st, "review_skipped", concept=cid, p_hardest=round(p_hardest(cfg, course, tasks, st, cid), 3),
                          next_due=cs["card"].get("due"))
                continue
        task, pred = _pick_for_concept(cfg, st, tasks, course, cid, rng, last_gen)
        if task:
            if skipped:
                s["reviews_skipped"] = s.get("reviews_skipped", []) + skipped
            return _serve(v, st, cfg, task, task.get("concepts", [cid]) if task["kind"] == "exam" else [cid],
                          f"review of {kind} {nid}", [], pred, _needs_op(course, st, task, cid))
    if skipped:
        s["reviews_skipped"] = s.get("reviews_skipped", []) + skipped
    # 3b. a judging review once a block is done (0.5.0): the block's questions on a case the learner has not seen
    if s.get("mode") != "morning":
        rv = _block_review_pick(cfg, st, course, tasks, s)
        if rv:
            return _serve(v, st, cfg, rv, rv["concepts"], f"block review {rv['block']}", [])
    # 3c. a capstone step (0.5.0): the learner's own case, hints only
    cap_task = _capstone_pick(cfg, st, course, tasks, s)
    if cap_task:
        return _serve(v, st, cfg, cap_task, cap_task["concepts"], f"capstone {cap_task['capstone']}", [])
    # 4. frontier (block a new type for its first tasks, then interleave)
    fr = frontier(st, course)
    if not fr:
        save(v, st)
        out({"ok": False, "reason": "nothing due and no open concept: run setting-up-course for the next block",
             "reviews_skipped": skipped})
        sys.exit(4)
    # rotate open concepts (least recently served in this session first, then course order); open a new
    # concept only while fewer than max_open_concepts are being learned; a new one gets its first tasks in a row
    order = {c["id"]: i for i, c in enumerate(course["concepts"])}
    learning = [c for c in fr if st["concepts"][c]["introduced"]]
    fresh = [c for c in fr if not st["concepts"][c]["introduced"]]
    pool = learning + (fresh[:1] if len(learning) < m["max_open_concepts"] or not learning else [])
    real = [r for r in s["results"] if not r["reason"].startswith("diagnostic")]
    last_c = real[-1]["concepts"] if real else []
    opened = s.get("opened", [])
    if (len(last_c) == 1 and last_c[0] in opened and last_c[0] in pool
            and sum(1 for r in real if r["concepts"] == last_c) < m["block_new_tasks"]):
        cid = last_c[0]
    else:
        lastidx = {c: max([i for i, r in enumerate(real) if c in r["concepts"]], default=-1) for c in pool}
        pool.sort(key=lambda c: (lastidx[c], order[c]))
        cid = pool[0]
    cs = st["concepts"][cid]
    task = None
    for cand in [cid] + [x for x in pool if x != cid] + [x for x in fr if x not in pool]:
        _init_prior(cfg, st, course, cand)
        task, pred = _pick_for_concept(cfg, st, tasks, course, cand, rng, last_gen)
        if task:
            cid, cs = cand, st["concepts"][cand]
            break
    if not task:
        save(v, st)
        out({"ok": False, "reason": "no servable item for the open concepts (exam tasks seen recently, no drills)"})
        sys.exit(4)
    needs = [] if cs["introduced"] else [cid]
    if needs:
        s["opened"] = opened + [cid]
    return _serve(v, st, cfg, task, task.get("concepts", [cid]) if task["kind"] == "exam" else [cid],
                  "new concept" if needs else "practice", needs, pred, [] if needs else _needs_op(course, st, task, cid))


def _needs_op(course, st, task, cid) -> list:
    """A drill of an introduced concept whose operation the learner has never solved (e.g. skipped in the diagnostic)
    gets a short card for that operation first."""
    if task.get("kind") != "drill":
        return []
    c = next((x for x in course["concepts"] if x["id"] == cid), {})
    cs = st["concepts"].get(cid, {})
    if task["gen"] not in c.get("drills", []) or not cs.get("introduced") or task["gen"] in cs.get("gens_solved", []):
        return []
    return [{"concept": cid, "gen": task["gen"], "example_cmd": f"example {cid} --gen {task['gen']}"}]


def cmd_example(v: Vault, a):
    course = v.read_json(COURSE)
    cmap = {c["id"]: c for c in course["concepts"]}
    if a.concept not in cmap:
        sys.exit(f"unknown concept {a.concept}")
    gens = cmap[a.concept].get("drills", [])
    if not gens:
        sys.exit("no generator for this concept")
    gen = gens[0]
    if getattr(a, "gen", None):
        extra = [tw["task"]["gen"] for tw in cmap[a.concept].get("twists", []) if (tw.get("task") or {}).get("gen")]
        if a.gen not in gens + extra:
            sys.exit(f"{a.gen} is not an operation of {a.concept}: {gens + extra}")
        gen = a.gen
    d = make_drill(gen, a.level, random.randint(1, 10 ** 9))
    out({"ok": True, "worked_example": {"statement": d["statement"], "solution": d["solution"]},
         "note": "Show this fully worked example, then serve a similar task with `next`."})


def _task(st):
    s = st.get("session")
    if not s or not s.get("task"):
        sys.exit("no open task")
    return s["task"]


def cmd_check(v: Vault, a):
    st = load(v)
    T = _task(st)
    task = T["task"]
    part = next((p for p in task["parts"] if p["id"] == a.part), None)
    if part is None:
        sys.exit(f"no part {a.part}; parts: {[p['id'] for p in task['parts']]}")
    try:
        ans = json.loads(a.answer)
    except json.JSONDecodeError as e:
        out({"ok": False, "reason": f"answer must be JSON ({e}); format: {part.get('format')}"})
        sys.exit(2)
    is_judge = part["check"]["type"] == "judge"
    if is_judge:
        if "hits" in ans and part["id"] not in T.get("judge_text", {}):
            fail(v, st, "S8", "a judge part needs the learner's text first: check --answer '{\"text\": \"<the learner's answer>\"}'")
        if "hits" not in ans:
            if not str(ans.get("text", "")).strip():
                out({"ok": False, "reason": "judge parts take {\"text\": \"<the learner's answer, verbatim>\"} first"})
                sys.exit(2)
            T.setdefault("judge_text", {})[part["id"]] = str(ans["text"])[:4000]
            if task.get("kind") == "capstone":
                rec = st.setdefault("capstones", {}).setdefault(task["capstone"], {"done": [], "answers": {}, "case": ""})
                rec.setdefault("answers", {})[task["step"]] = str(ans["text"])[:4000]
                if task["step"] == _first_step(v, task["capstone"]):
                    rec["case"] = str(ans["text"])[:300]
    res = check_part(part["check"], ans)
    T["checks"].setdefault(part["id"], []).append({"t": iso(now()), "correct": res["correct"]})
    if res["correct"] is False:
        T["wrong"] += 1
    parts_ok = {p["id"]: any(c["correct"] for c in T["checks"].get(p["id"], [])) or
                (p["check"]["type"] == "judge" and not _judge_required(task, p))
                for p in task["parts"]}
    T["solved"] = all(parts_ok.values())
    if T["solved"] and not T.get("solved_at"):
        T["solved_at"] = iso(now())
    log_event(v, st, "check", task=task["id"], part=part["id"], correct=res["correct"])
    save(v, st)
    out({"ok": True, "part": part["id"], **res, "task_solved": T["solved"],
         "wrong_so_far": T["wrong"],
         "next_step": ("compare the learner's text with the rubric privately, then check this part again with the hits"
                       if res["correct"] is None else
                       "ask one 'why' question, then `log --result solved`" if T["solved"] else
                       "check the remaining parts" if res["correct"] else
                       "point to the first differing item only (not the fix); one retry" if T["wrong"] == 1 else
                       "offer the hint ladder (rung 1 first)")})


def _judge_required(task, part) -> bool:
    """Judge parts of reviews, capstone steps and meaning tasks, and any rubric written as points (0.5.0), need a
    recorded verdict. A pre-0.5 exam task's one-string rubric stays agent-judged at `log` as before."""
    return task.get("kind") in JUDGED_KINDS or not isinstance(part["check"].get("rubric", ""), str)


def _first_step(v: Vault, cap_id: str):
    cap = next((c for c in v.read_json(COURSE).get("capstones") or [] if c["id"] == cap_id), None)
    return cap["steps"][0]["id"] if cap and cap.get("steps") else None


def cmd_stuck(v: Vault, a):
    st = load(v)
    T = _task(st)
    T["stuck"] = True
    log_event(v, st, "stuck", task=T["task"]["id"])
    save(v, st)
    out({"ok": True, "allowed": "rung 1 only until the attempt window ends"})


def cmd_hint(v: Vault, a):
    st = load(v)
    cfg = v.cfg()
    T = _task(st)
    lvl = a.level
    text = a.text or ""
    given = [r["level"] for r in T["rungs"]]
    last = max(given) if given else 0
    elapsed = (now() - parse_iso(T["started"])).total_seconds() / 60
    window_over = elapsed >= T["window_min"]
    if lvl >= 4:
        fail(v, st, "S6", "rung 4 is only available through `reveal`")
    if lvl != last + 1:
        fail(v, st, "S2", f"next allowed rung is {last + 1}, not {lvl}")
    if not window_over and not T["solved"]:
        if not T["stuck"]:
            fail(v, st, "S1", f"attempt window not over ({T['window_min'] - elapsed:.1f} min left). "
                              "Only if the learner says they're stuck: run `stuck`, then rung 1.")
        if lvl > 1:
            fail(v, st, "S1", "before the window ends only rung 1 is allowed")
    w = words(text)
    if lvl == 1:
        cmap = {c["id"]: c for c in v.read_json(COURSE)["concepts"]}
        if any(has_link(cmap.get(c, {}).get("pointers", "")) for c in T["concepts"]) and not has_link(text):
            fail(v, st, "S3", "rung 1 is a pointer: include the source link from `pointers` "
                              "(e.g. [07_PositionOrientation, slide 4](...))")
    if lvl == 1 and w > cfg["hints"]["rung1_max_words"]:
        fail(v, st, "S3", f"rung 1 has {w} words (max {cfg['hints']['rung1_max_words']}): pointer only")
    if lvl == 2 and w > cfg["hints"]["rung2_max_words"]:
        fail(v, st, "S4", f"rung 2 has {w} words (max {cfg['hints']['rung2_max_words']})")
    if lvl in (1, 2, 3) and w == 0:
        fail(v, st, "S2", "empty hint text")
    T["rungs"].append({"level": lvl, "words": w, "t": iso(now())})
    log_event(v, st, "hint", task=T["task"]["id"], level=lvl, words=w, text=text[:1200])
    save(v, st)
    out({"ok": True, "level": lvl, "words": w, "show": True})


def cmd_reveal(v: Vault, a):
    st = load(v)
    T = _task(st)
    given = [r["level"] for r in T["rungs"]]
    if T["task"].get("kind") == "capstone":
        fail(v, st, "C1", "capstone steps get hints only: there is no official solution for the learner's own case")
    if not T["solved"] and (max(given) if given else 0) < 3:
        fail(v, st, "S6", "official solution only after rung 3 (or after solving)")
    task = T["task"]
    T["revealed"] = True
    if not T["solved"]:
        T["rungs"].append({"level": 4, "words": 0, "t": iso(now())})
    log_event(v, st, "reveal", task=task["id"], after_solve=T["solved"])
    save(v, st)
    if task["kind"] == "drill":
        out({"ok": True, "solution": task["solution"], "source": "computed by tracker.py"})
    else:
        out({"ok": True, "solution": task.get("solution_summary", ""), "official_source": task.get("source"),
             "note": "Show the official solution (summary + exact source). Ask the learner to explain each step."})


def _apply_attempt(cfg, course, tasks, st, T_concepts, task_kind, d, exp_min, solved, max_r, wrong,
                   minutes, felt, diag, t, task_id, mistake_ids=()):
    """Update every concept of an attempt (capability + FSRS card + status). Returns (obs, updates)."""
    y, d_eff, rating, label, fast, unaided = observation(cfg, solved, max_r, wrong, minutes, d, exp_min, felt)
    updates = {}
    for cid in T_concepts:
        c = st["concepts"].setdefault(cid, {"status": "new", "level": 1, "introduced": False, "unaided": [],
                                            "streak_good": 0, "streak_bad": 0, "card": None, "core": False,
                                            "last_seen": None})
        mstate(cfg, c)
        p = model_update(cfg, c, d_eff, y, t)
        if diag and not solved:
            # unknown yet: stays new, will be taught with a card + worked example; no review card
            updates[cid] = {**model_view(cfg, course, tasks, st, cid), "next_due": None, "diagnostic": "not yet known"}
            continue
        c["introduced"] = True
        c["last_seen"] = iso(t)
        c["card"] = fsrs_review(cfg, c.get("card"), rating, t)
        if unaided:
            c["unaided"].append({"task": task_id.rsplit(":", 1)[0] if task_kind == "drill" else task_id,
                                 "uid": task_id, "day": today_str(t), "level": d})
        refresh_status(cfg, course, tasks, st, cid)
        updates[cid] = {**model_view(cfg, course, tasks, st, cid), "next_due": c["card"].get("due")}
    for mid in mistake_ids:
        m = st["mistakes"].get(mid)
        if m:
            m["card"] = fsrs_review(cfg, m.get("card"), rating, t)
    return {"y": y, "d_eff": d_eff, "rating": rating, "label": label, "fast": fast, "unaided": unaided}, updates


def _snapshot(st, concepts, mistake_ids):
    keys = ("mu", "var", "n_obs", "model_t", "card", "status", "level", "introduced", "last_seen", "unaided")
    return {"concepts": {c: {k: json.loads(json.dumps(st["concepts"][c].get(k))) for k in keys}
                         for c in concepts if c in st["concepts"]},
            "mistakes": {mid: json.loads(json.dumps(st["mistakes"][mid].get("card"))) for mid in mistake_ids
                         if mid in st["mistakes"]}}


def _restore(st, snap):
    for c, vals in snap["concepts"].items():
        st["concepts"][c].update(vals)
    for mid, card in snap["mistakes"].items():
        st["mistakes"][mid]["card"] = card


def _ask_felt(cfg, course, tasks, st, s, T_concepts, solved, felt, diag) -> dict:
    """Ask 'easy/ok/hard?' only when one word would settle whether a concept is done; at most N per session."""
    m = cfg["model"]
    if felt or not solved or diag or s.get("felt_asked", 0) >= m["ask_felt_per_session"]:
        return {}
    for cid in T_concepts:
        cs = st["concepts"][cid]
        ph = p_hardest(cfg, course, tasks, st, cid)
        if cs.get("introduced") and cs["status"] != "mastered" and m["mastered_p"] - 0.12 <= ph < m["mastered_p"]:
            s["felt_asked"] = s.get("felt_asked", 0) + 1
            title = next((c["title"] for c in course["concepts"] if c["id"] == cid), cid)
            return {"concept": cid, "why": f"one word could settle whether '{title}' is mastered"}
    return {}


def cmd_log(v: Vault, a):
    st = load(v)
    cfg = v.cfg()
    T = _task(st)
    task = T["task"]
    t = now()
    if a.result == "solved" and not T["solved"]:
        open_parts = [p["id"] for p in task["parts"]
                      if not any(c["correct"] for c in T["checks"].get(p["id"], []))
                      and (p["check"]["type"] != "judge" or _judge_required(task, p))]
        if task.get("kind") in JUDGED_KINDS and open_parts:
            fail(v, st, "S8", f"part(s) {', '.join(open_parts)} not passed by `check` yet: log wrong/gave_up, or check them")
        T["solved"] = True  # learner solved a judge-only part; agent confirms
    if a.result in ("wrong", "gave_up"):
        T["solved"] = False
    max_r = max([r["level"] for r in T["rungs"]], default=0)
    minutes = round((t - parse_iso(T["started"])).total_seconds() / 60, 1)
    m_solve = round((parse_iso(T["solved_at"]) - parse_iso(T["started"])).total_seconds() / 60, 1) \
        if T.get("solved_at") else minutes
    course = v.read_json(COURSE)
    tasks = v.read_json(TASKS, [])
    diag = T["reason"].startswith("diagnostic")
    d = (T.get("pred") or {}).get("d") or task_d(cfg, task)
    exp_min = expected_minutes(task, d)
    mistake_ids = [mid for mid in st["mistakes"] if T["reason"] == f"review of mistake {mid}"]
    snap = _snapshot(st, T["concepts"], mistake_ids)
    felt = a.felt if a.felt in FELT else None
    if task["kind"] in NO_MODEL_KINDS:
        felt = None
        unaided = bool(T["solved"]) and max_r == 0 and T["wrong"] == 0
        obs = {"y": 1.0 if T["solved"] else 0.0, "rating": 3 if unaided else 2 if T["solved"] else 1,
               "label": task["kind"], "fast": False, "unaided": unaided}
        updates = {}
        milestone = _record_milestone(st, course, task, T, t)
    else:
        milestone = None
        obs, updates = _apply_attempt(cfg, course, tasks, st, T["concepts"], task["kind"], d, exp_min, T["solved"],
                                      max_r, T["wrong"], m_solve, felt, diag, t, task["id"], mistake_ids)
    rating = obs["rating"]
    if diag:
        st["diagnostic"]["results"][task.get("gen", task["id"])] = rating
        st["diagnostic"]["next"] += 1
        if st["diagnostic"]["next"] >= len(diagnostic_items(course)):
            st["diagnostic"]["done"] = True
    res = {"task": task["id"], "kind": task["kind"], "concepts": T["concepts"], "rating": rating,
           "max_rung": max_r, "wrong": T["wrong"], "solved": T["solved"], "minutes": minutes,
           "minutes_solve": m_solve, "reason": T["reason"], "level": task.get("difficulty"),
           "d": d, "exp_min": exp_min, "p_pred": (T.get("pred") or {}).get("p"), "felt": felt,
           "unaided": obs["unaided"], "fast": obs["fast"], "y": obs["y"], "obs": obs["label"]}
    if task["kind"] == "drill":
        res["data"] = task.get("data") or {}
        if T["solved"]:
            for cid in T["concepts"]:
                gs = st["concepts"].setdefault(cid, {}).setdefault("gens_solved", [])
                if task["gen"] not in gs:
                    gs.append(task["gen"])
    st["session"]["results"].append(res)
    st["session"]["tasks_done"] += 1
    st["session"]["task"] = None
    st["session"]["last_snap"] = {"task": task["id"], "diag": diag, "mistakes": mistake_ids, **snap}
    log_event(v, st, "attempt", **res)
    s = st["session"]
    ask = _ask_felt(cfg, course, tasks, st, s, T["concepts"], T["solved"], felt, diag)
    save(v, st)
    regenerate_index(v, st)
    wall = (t - parse_iso(s["started"])).total_seconds() / 60
    elapsed = _active_minutes(v, st, cfg, t)
    cap_tasks = cfg["reviews"]["morning_tasks"] if s.get("mode") == "morning" else cfg["session"]["max_tasks"]
    earned = {"mistake_note": (not T["solved"]) or max_r >= 2 or T["wrong"] >= 1,
              "concept_cores_empty": [cid for cid in T["concepts"] if not st["concepts"][cid].get("core")],
              "notes_left_this_session": cfg["notes"]["max_new_per_session"] - s["notes_new"]}
    real_tasks = sum(1 for r in s["results"] if not r["reason"].startswith("diagnostic"))
    twist_due = bool(T["solved"]) and not diag and task["kind"] not in NO_MODEL_KINDS
    out({"ok": True, **res, "updates": updates, "earned_notes": earned,
         **({"milestone": milestone} if milestone else {}),
         "twist_due": twist_due,
         "after_notes": "run `twist` and show it together with the next task" if twist_due else "",
         "ask_felt": ask,
         "cap_reached": real_tasks >= cap_tasks or elapsed >= cfg["session"]["max_minutes"],
         "tasks_done": s["tasks_done"], "minutes_in_session": round(elapsed, 1), "wall_minutes": round(wall, 1)})


def _record_milestone(st, course, task, T, t) -> dict:
    """A block review or capstone step: record the outcome; no capability or review-card update."""
    if task["kind"] == "review":
        b = str(task.get("block"))
        rec = st.setdefault("block_reviews", {}).setdefault(b, {"attempts": 0, "passed": False, "tasks": []})
        rec["attempts"] += 1
        rec["last"] = iso(t)
        rec["tasks"].append(task["id"])
        if T["solved"]:
            rec["passed"] = True
            rec["passed_on"] = today_str(t)
        return {"block_review": b, "passed": rec["passed"], "attempts": rec["attempts"]}
    rec = st.setdefault("capstones", {}).setdefault(task["capstone"], {"done": [], "answers": {}, "case": ""})
    if T["solved"] and task["step"] not in rec["done"]:
        rec["done"].append(task["step"])
    cap = next((c for c in course.get("capstones") or [] if c["id"] == task["capstone"]), {"steps": []})
    return {"capstone": task["capstone"], "step": task["step"], "steps_done": f"{len(rec['done'])}/{len(cap['steps'])}",
            "finished": len(rec["done"]) >= len(cap["steps"])}


def _active_minutes(v: Vault, st, cfg, t=None) -> float:
    """Minutes of active work in the open session: every gap between two logged events counts, but at most
    idle_gap_min (between tasks) or max(idle_gap_min, 1.5 x the expected time of the open task) (while one is open).
    So a break no longer ends a session early; a long exam task still counts in full."""
    s = st.get("session")
    if not s:
        return 0.0
    t = t or now()
    f = v.p(f"tracker/logs/{s['id']}.jsonl")
    evs = []
    if f.exists():
        evs = [json.loads(x) for x in f.read_text(encoding="utf-8").splitlines() if x.strip()]
    evs.sort(key=lambda e: e["t"])
    idle = float(cfg["session"].get("idle_gap_min", 10))
    total, prev, open_min = 0.0, parse_iso(s["started"]), None
    for e in evs + [{"t": iso(t), "type": "_now"}]:
        te = parse_iso(e["t"])
        gap = max(0.0, (te - prev).total_seconds() / 60)
        cap = max(idle, 1.5 * open_min) if open_min else idle
        total += min(gap, cap)
        prev = max(prev, te)
        if e["type"] == "task_served":
            d = float((e.get("pred") or {}).get("d") or 3)
            open_min = float(e.get("exp_min") or max(1.0, 1.5 * d - 0.5))
        elif e["type"] in ("attempt", "task_abandoned"):
            open_min = None
    return round(total, 1)


def cmd_felt(v: Vault, a):
    """Optional 'easy / ok / hard' for the last logged task: redo its update with that information."""
    st = load(v)
    cfg = v.cfg()
    s = st.get("session")
    if not s or not s.get("results") or not s.get("last_snap"):
        out({"ok": False, "reason": "no logged task in this session to rate"})
        sys.exit(2)
    res = s["results"][-1]
    snap = s["last_snap"]
    if res.get("kind") in NO_MODEL_KINDS:
        out({"ok": False, "reason": "block reviews and capstone steps take no rating"})
        sys.exit(2)
    if snap["task"] != res["task"]:
        out({"ok": False, "reason": "the last task changed; rate it right after `log`"})
        sys.exit(2)
    course = v.read_json(COURSE)
    tasks = v.read_json(TASKS, [])
    _restore(st, snap)
    t = now()
    obs, updates = _apply_attempt(cfg, course, tasks, st, res["concepts"], res["kind"], res["d"], res["exp_min"],
                                  res["solved"], res["max_rung"], res["wrong"], res["minutes_solve"], a.value,
                                  snap["diag"], t, res["task"], snap["mistakes"])
    res.update({"felt": a.value, "rating": obs["rating"], "y": obs["y"], "obs": obs["label"]})
    log_event(v, st, "felt", task=res["task"], felt=a.value, rating=obs["rating"])
    save(v, st)
    regenerate_index(v, st)
    out({"ok": True, "task": res["task"], "felt": a.value, "obs": obs["label"], "updates": updates})


def _rebuild_model(v: Vault, st, cfg) -> dict:
    """Replay every logged attempt through the model (capability + concept FSRS cards), oldest first."""
    course = v.read_json(COURSE)
    tasks = v.read_json(TASKS, [])
    tmap = {x["id"]: x for x in tasks}
    for cs in st["concepts"].values():
        for k in ("mu", "var", "n_obs", "model_t"):
            cs.pop(k, None)
        cs["card"] = None
        cs["unaided"] = []
    evs = sorted(_events(v, dt.datetime(2000, 1, 1, tzinfo=dt.timezone.utc)), key=lambda e: e["t"])
    felt_for = {}
    for e in evs:
        if e["type"] == "felt":
            felt_for[(e["_file"], e["task"])] = e["felt"]
    n = 0
    for e in evs:
        if e["type"] != "attempt" or e.get("kind") in NO_MODEL_KINDS:
            continue
        tid = e["task"]
        if tid.startswith("drill:"):
            _, gen, lv, _seed = tid.split(":")
            task = {"kind": "drill", "gen": gen, "level": int(lv[1:])}
        else:
            task = {"kind": "exam", **({k: tmap[tid][k] for k in ("difficulty", "est_minutes") if k in tmap.get(tid, {})}
                                       or {"difficulty": e.get("level") or 3})}
        d = task_d(cfg, task)  # current priors, so an approved prior correction also corrects the past
        exp_min = expected_minutes(task, d)
        diag = e["reason"].startswith("diagnostic")
        _apply_attempt(cfg, course, tasks, st, [c for c in e["concepts"] if c in st["concepts"]], task["kind"], d,
                       exp_min, e["solved"], e["max_rung"], e["wrong"], e.get("minutes_solve", e.get("minutes")),
                       felt_for.get((e["_file"], tid), e.get("felt")), diag, parse_iso(e["t"]), tid)
        n += 1
    for cid in st["concepts"]:
        refresh_status(cfg, course, tasks, st, cid)
    return {"attempts_replayed": n,
            "concepts": {cid: model_view(cfg, course, tasks, st, cid) for cid in st["concepts"]
                         if st["concepts"][cid].get("introduced")}}


def cmd_rebuild_model(v: Vault, a):
    st = load(v)
    if st.get("session"):
        sys.exit("close the session first (`end`)")
    res = _rebuild_model(v, st, v.cfg())
    log_event(v, st, "model_rebuilt", attempts=res["attempts_replayed"])
    save(v, st)
    regenerate_index(v, st)
    out({"ok": True, **res, "files_to_upload": v.dirty()})


def _task_gen(task_id: str):
    return task_id.split(":")[1] if task_id.startswith("drill:") else None


def _twist_applies(tw, task_id, data) -> bool:
    """A twist varies a task only if its applies_to names the task's generator or bank id,
    and its optional `when` matches the task's data (e.g. {"axis": ["X", "Z"]})."""
    keys = tw.get("applies_to") or []
    gen = _task_gen(task_id)
    if task_id in keys:
        return True  # a bank task named explicitly (`when` filters generated tasks only)
    if not gen or gen not in keys:
        return False
    for k, allowed in (tw.get("when") or {}).items():
        if not data or k not in data or data[k] not in allowed:
            return False
    return True


def _twist_pool(course, tasks, task_id, concepts, data=None):
    """(twist, owner concept) pairs that vary THIS task: the bank task's own twists, then every course twist
    whose applies_to matches it. Nothing matches -> no twist (since 0.4.0 a concept's other twists never fill in)."""
    pool = []
    t = next((x for x in tasks if x["id"] == task_id), None)
    for tw in (t or {}).get("twists", []):
        pool.append((tw, tw.get("concept", concepts[0])))
    for c in course["concepts"]:
        for tw in c.get("twists", []):
            if _twist_applies(tw, task_id, data):
                pool.append((tw, c["id"]))
    return pool


def twist_coverage(st, course, cids=None):
    seen = st.get("twists_seen", {})
    cov = {}
    for c in course["concepts"]:
        if cids is not None and c["id"] not in cids:
            continue
        ids = [tw["id"] for tw in c.get("twists", [])]
        if ids:
            cov[c["id"]] = {"seen": sum(1 for i in ids if i in seen), "total": len(ids)}
    return cov


def cmd_twist(v: Vault, a):
    """After a solved task: one exam twist (how the examiner could change it + the missing piece)."""
    st = load(v)
    cfg = v.cfg()
    s = st.get("session")
    if not s:
        sys.exit("no session: run `start` first")
    if s.get("task"):
        fail(v, st, "T1", "close the task with `log` first; twists come after the task")
    if not s["results"]:
        fail(v, st, "T1", "no finished task in this session")
    last = s["results"][-1]
    if last["reason"].startswith("diagnostic"):
        out({"ok": True, "twist": None, "reason": "no twists during the diagnostic"})
        return
    if not last["solved"]:
        fail(v, st, "T1", "twists only after a solved task; after a miss the mistake note and its twin task do the work")
    if last["task"] in s.get("twisted", []):
        fail(v, st, "T1", "one twist per task")
    course = v.read_json(COURSE)
    tasks = v.read_json(TASKS, [])
    t = now()
    seen = st.setdefault("twists_seen", {})
    pool = _twist_pool(course, tasks, last["task"], last["concepts"], last.get("data"))
    cov = twist_coverage(st, course)
    frac = lambda cid: (cov[cid]["seen"] / cov[cid]["total"]) if cid in cov else 1.0
    unseen = [(k, tw, cid) for k, (tw, cid) in enumerate(pool) if tw["id"] not in seen]
    cmap_ = {c["id"]: c for c in course["concepts"]}
    # once computing a concept is mastered, its interpretation stage's twists come first (meaning over mechanics)
    meaning_first = lambda cid: not (cmap_.get(cid, {}).get("stage") == "interpret"
                                     and st["concepts"].get(cmap_[cid].get("of"), {}).get("status") == "mastered")
    pick = None
    if unseen:
        unseen.sort(key=lambda x: (meaning_first(x[2]), frac(x[2]), x[0]))
        pick = unseen[0][1:]
    else:
        gap = cfg["twists"]["repeat_after_days"]
        old = [(tw, cid) for tw, cid in pool if (t - parse_iso(seen[tw["id"]]["last"])).days >= gap]
        if old:
            pick = min(old, key=lambda x: seen[x[0]["id"]]["last"])
    s.setdefault("twisted", []).append(last["task"])
    if pick is None:
        log_event(v, st, "twist", task=last["task"], twist=None)
        save(v, st)
        out({"ok": True, "twist": None, "for_task": last["task"],
             "reason": ("no twist varies this task" if not pool else "every twist for this task was shown recently")
                       + ": say nothing about twists"})
        return
    tw, cid = pick
    rec = seen.get(tw["id"], {"first": iso(t), "count": 0})
    rec.update({"last": iso(t), "count": rec["count"] + 1, "task": last["task"], "concept": cid})
    seen[tw["id"]] = rec
    follow, why_not = False, ""
    tk = tw.get("task") or {}
    if tk:
        fc = tk.get("concept", cid)
        cap = cfg["reviews"]["morning_tasks"] if s.get("mode") == "morning" else cfg["session"]["max_tasks"]
        real = sum(1 for r in s["results"] if not r["reason"].startswith("diagnostic"))
        n_follow = sum(1 for r in s["results"] if r["reason"].startswith("twist"))
        if s.get("mode") == "morning":
            why_not = "morning mode: tip only"
        elif last["reason"].startswith("twist"):
            why_not = "this task was already a twist follow-up: tip only"
        elif not st["concepts"].get(fc, {}).get("introduced"):
            why_not = f"{fc} not introduced yet: tip only"
        elif n_follow >= cfg["twists"]["max_followup_tasks"]:
            why_not = "follow-up cap for this session reached: tip only"
        elif real >= cap:
            why_not = "session cap reached: tip only"
        elif tk.get("gen") and p_solve(cfg, mstate(cfg, st["concepts"][fc])["mu"],
                                       item_d(cfg, "drill", tk["gen"], tk.get("level", 2))) > cfg["model"]["too_easy_p"]:
            why_not = "the follow-up would be too easy for you now: tip only"
        else:
            q = {"concept": fc, "twist": tw["id"]}
            if tk.get("bank"):
                q["bank"] = tk["bank"]
            else:
                q.update({"gen": tk["gen"], "level": tk.get("level", 2)})
                if tk.get("same_data") and last.get("data"):
                    q["data"] = last["data"]
                if tk.get("vary"):
                    q["vary"] = tk["vary"]
            s["queued"] = q
            follow = True
    log_event(v, st, "twist", task=last["task"], twist=tw["id"], concept=cid, follow_up=follow)
    save(v, st)
    regenerate_index(v, st)
    c_now = twist_coverage(st, course, [cid]).get(cid, {})
    out({"ok": True,
         "twist": {"id": tw["id"], "concept": cid, "change": tw["change"], "tip": tw["tip"],
                   "pointer": tw.get("pointer", "")}, "for_task": last["task"],
         "same_data": bool(follow and s.get("queued", {}).get("data")),
         "follow_up_task": follow, "follow_up_note": why_not,
         "coverage": f"{c_now.get('seen', 0)}/{c_now.get('total', 0)} twists of {cid}",
         "show": ("Show change, tip and pointer exactly as given (formulas as LaTeX, the pointer as its link), "
                  "in the same message as the next task. "
                  + ("The next `next` serves this twist as a task: say so in one line." if follow else
                     "No extra task: the tip rides along with the next task."))})


def _backup(v: Vault, label: str, keep: int = 3) -> str:
    """Zip the whole vault (except earlier backups) to .backups/<label>.zip; keep the newest `keep` zips."""
    bdir = v.p(".backups")
    bdir.mkdir(parents=True, exist_ok=True)
    zpath = bdir / f"{label}.zip"
    import zipfile
    with zipfile.ZipFile(zpath, "w", zipfile.ZIP_DEFLATED) as z:
        for f in sorted(v.root.rglob("*")):
            rel = f.relative_to(v.root)
            if f.is_file() and rel.parts[0] != ".backups":
                z.write(f, str(rel))
    olds = sorted(bdir.glob("*.zip"), key=lambda f: f.stat().st_mtime)
    for f in olds[:-keep]:
        try:
            f.unlink()
        except OSError:
            pass
    return str(zpath.relative_to(v.root))


def cmd_upgrade(v: Vault, a):
    """Install this tracker as the vault's copy and migrate the vault to it. Idempotent: running it again changes
    nothing. Refuses while a study session is open (U1); writes a backup zip first when the version changes."""
    st = load(v)
    old = st.get("tracker_version")
    _auto_end_stale(v, st)
    s = st.get("session")
    if s and not getattr(a, "force", False):
        out({"ok": False, "rule": "U1", "from": old, "to": VERSION,
             "reason": f"a study session is open (started {s['started']}): upgrade once it has ended",
             "report": f"Kit {VERSION} is ready, but a session is open in another thread; the upgrade runs at the next start."})
        sys.exit(2)
    backup = None
    if old != VERSION and not getattr(a, "no_backup", False):
        backup = _backup(v, f"{old or 'old'}-to-{VERSION}-{now():%Y%m%d-%H%M}")
    changed = []
    if a.seed:
        changed += _merge_seed(v, st, Path(a.seed))
    if a.templates:
        tdir = Path(a.templates)
        for f in sorted(tdir.rglob("*")):
            if not f.is_file():
                continue
            rel = str(f.relative_to(tdir))
            if rel == "_schema.md" or not v.p(rel).exists():
                if not v.p(rel).exists() or v.p(rel).read_text(encoding="utf-8") != f.read_text(encoding="utf-8"):
                    v.write_text(rel, f.read_text(encoding="utf-8"))
                    changed.append(rel)
    me = Path(__file__).read_text(encoding="utf-8")
    if not v.p("system/tracker.py").exists() or v.p("system/tracker.py").read_text(encoding="utf-8") != me:
        v.write_text("system/tracker.py", me)
    st["tracker_version"] = VERSION
    if _ver(old) < (0, 4, 0):
        n = _gens_solved_from_logs(v, st)
        changed.append(f"solved operations recorded for {n} concepts")
    rebuilt = None
    if _ver(old) < (0, 3, 0):
        rebuilt = _rebuild_model(v, st, v.cfg())
        changed.append(f"model rebuilt from {rebuilt['attempts_replayed']} logged attempts")
    # 0.5.0: course generators, note parts, new state keys (each step is idempotent)
    load_course_generators(v.p("system/generators"))
    course = v.read_json(COURSE)
    changed += ensure_note_parts(v, course)
    for k, dflt in (("twists_seen", {}), ("block_reviews", {}), ("capstones", {})):
        if k not in st:
            st[k] = dflt
            changed.append(f"state: {k}")
    if not st["diagnostic"]["done"] and st["diagnostic"]["next"] >= len(diagnostic_items(course)):
        st["diagnostic"]["done"] = True
    cl = v.p("_changelog.md").read_text(encoding="utf-8") if v.p("_changelog.md").exists() else "# Changelog\n"
    if old != VERSION or changed:
        how = "automatic upgrade at session start" if getattr(a, "auto", False) else "upgrade"
        v.write_text("_changelog.md", cl.rstrip() + f"\n- {today_str()} · tracker {old} -> {VERSION} ({how}) · "
                     f"{len(changed)} data changes" + (f" · backup {backup}" if backup else "") + "\n")
    log_event(v, st, "upgrade", old=old, new=VERSION, changes=len(changed), backup=backup)
    save(v, st)
    regenerate_index(v, st)
    health = _health(v)
    if old == VERSION and not changed:
        report = f"Study kit {VERSION}: up to date."
    elif old == VERSION:
        report = f"Study kit {VERSION}: course data refreshed ({len(changed)} changes), progress kept."
    else:
        report = (f"Study kit {old} → {VERSION}: {NEWS.get(VERSION, 'see the kit page')}. Progress and notes kept"
                  + (f"; backup in vault/{backup}" if backup else "") + ".")
    if not health["ok"]:
        report += " Check failed: " + "; ".join(health["problems"][:2])
    out({"ok": True, "from": old, "to": VERSION, "changes": changed, "backup": backup, "health": health,
         "report": report, "model": (rebuilt or {}).get("concepts")})


def _health(v: Vault) -> dict:
    """After an install or upgrade: state loads, every manifest file exists, bank and course data verify,
    course generators load, every concept note has its kit-owned parts."""
    probs = []
    try:
        st = v.read_json(STATE)
        course = v.read_json(COURSE)
        tasks = v.read_json(TASKS, [])
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "problems": [f"cannot read tracker data: {e}"]}
    if not st or not course:
        return {"ok": False, "problems": ["state.json or course.json missing"]}
    man = v.read_json("MANIFEST.json", {"files": []})
    miss = [f for f in man["files"] if not v.p(f).exists()]
    if miss:
        probs.append(f"{len(miss)} manifest file(s) missing, e.g. {miss[0]}")
    bad = [t["id"] for t in tasks for p in t["parts"] if "self_test" in p
           and check_part(p["check"], p["self_test"])["correct"] is False]
    if bad:
        probs.append(f"bank self-test fails: {bad[0]}")
    probs += verify_course(course, tasks)
    probs += GEN_LOAD_PROBLEMS
    for c in course["concepts"]:
        f = v.p(c.get("note", ""))
        if c.get("note") and f.exists():
            txt = f.read_text(encoding="utf-8")
            if "**Relations:**" not in txt or "**Judging questions:**" not in txt:
                probs.append(f"{c['id']}: note without Relations / Judging questions")
    if v.read_json(STATE).get("tracker_version") != VERSION:
        probs.append("state.json tracker_version differs from this tracker")
    return {"ok": not probs, "problems": probs}


def cmd_doctor(v: Vault, a):
    h = _health(v)
    st = v.read_json(STATE) or {}
    out({"ok": h["ok"], "vault_version": st.get("tracker_version"), "tracker": VERSION, **h})


def _ver(x) -> tuple:
    return tuple(int(p) for p in (x or "0.0.0").split("."))


def _gens_solved_from_logs(v: Vault, st) -> int:
    """Which drill operations the learner has solved, per concept, from every logged attempt."""
    seen = {}
    for e in _events(v, dt.datetime(2000, 1, 1, tzinfo=dt.timezone.utc)):
        if e["type"] == "attempt" and e.get("solved") and e["task"].startswith("drill:"):
            for cid in e.get("concepts", []):
                seen.setdefault(cid, []).append(_task_gen(e["task"]))
    for cid, gens in seen.items():
        if cid in st["concepts"]:
            cur = st["concepts"][cid].setdefault("gens_solved", [])
            for g in gens:
                if g not in cur:
                    cur.append(g)
    return len(seen)


SEED_OWNED = ("twists", "pointers", "goal", "stage", "of", "relations", "judging")  # per concept, kit-owned: refreshed
COURSE_SEED_OWNED = ("diagnostic", "diagnostic_what", "capstones")  # course-level, kit-owned: refreshed
COURSE_SEED_ADD = ("blocks", "references")  # course-level: missing keys added, existing ones kept


def _refresh_note_lines(v: Vault, rel: str, seed_note: Path) -> bool:
    """Replace only the Pointers line and the `sources:` frontmatter line of an installed concept note."""
    if not v.p(rel).exists() or not seed_note.exists():
        return False
    cur = v.p(rel).read_text(encoding="utf-8")
    new = seed_note.read_text(encoding="utf-8")
    txt = cur
    for pat in (r"^\*\*Pointers:\*\*.*$", r"^sources: .*$"):
        m_new = re.search(pat, new, flags=re.M)
        if m_new and re.search(pat, txt, flags=re.M):
            txt = re.sub(pat, lambda m: m_new.group(0), txt, count=1, flags=re.M)
    if txt != cur:
        v.write_text(rel, txt)
        return True
    return False


REL_TODO = "_not written yet: setting-up-course adds it_"


def note_relations(course, c) -> str:
    """Question 4 of the six (how does it connect): what it needs, what uses it, what could replace it.
    From course.json `relations` ({needs, used_by, instead}); missing parts come from the prerequisite graph."""
    title = {x["id"]: x["title"] for x in course["concepts"]}
    r = c.get("relations") or {}
    needs = r.get("needs") or (", ".join(f"[[{p}]] {title.get(p, p)}" for p in c.get("prereqs", [])) or "nothing earlier")
    users = [x["id"] for x in course["concepts"] if c["id"] in x.get("prereqs", []) and x.get("of") != c["id"]]
    used_by = r.get("used_by") or (", ".join(f"[[{u}]] {title.get(u, u)}" for u in users) or "nothing yet in this course")
    instead = r.get("instead") or REL_TODO
    return f"**Relations:** needs {needs} · used by {used_by} · could be replaced by {instead}"


def note_judging(c) -> str:
    """Questions 5 and 6 (how do you judge it, how does it fail): 2-3 judging questions, each with what decides it."""
    js = c.get("judging") or []
    if not js:
        return f"**Judging questions:** {REL_TODO}"
    parts = []
    for k, j in enumerate(js, 1):
        q, dec = (j, "") if isinstance(j, str) else (j.get("q", ""), j.get("decides", ""))
        parts.append(f"({k}) {q}" + (f" Decides: {dec}" if dec else ""))
    return "**Judging questions:** " + " ".join(parts)


def _set_note_line(txt: str, label: str, line: str, after: tuple, before: tuple) -> str:
    """Replace the `**<label>:**` line, or insert it after the first `after` line (or before the first `before` line,
    else at the end). Idempotent."""
    pat = rf"^\*\*{re.escape(label)}:\*\*.*$"
    if re.search(pat, txt, flags=re.M):
        return re.sub(pat, lambda m: line, txt, count=1, flags=re.M)
    lines = txt.rstrip("\n").split("\n")
    for lab in after:
        idx = next((i for i, l in enumerate(lines) if l.startswith(f"**{lab}:**")), None)
        if idx is not None:
            lines[idx + 1:idx + 1] = ["", line]
            return "\n".join(lines) + "\n"
    for lab in before:
        idx = next((i for i, l in enumerate(lines) if l.startswith(f"**{lab}:**")), None)
        if idx is not None:
            lines[idx:idx] = [line, ""]
            return "\n".join(lines) + "\n"
    return "\n".join(lines) + "\n\n" + line + "\n"


def ensure_note_parts(v: Vault, course) -> list:
    """Every concept note has a Relations line (after Black box) and a Judging questions line (before Watch out),
    rebuilt from course data. These lines are course data, not the learner's: their Core and mistake lines are never touched."""
    changed = []
    for c in course["concepts"]:
        rel = c.get("note")
        if not rel or not v.p(rel).exists():
            continue
        cur = v.p(rel).read_text(encoding="utf-8")
        txt = _set_note_line(cur, "Relations", note_relations(course, c), ("Black box",), ("Pointers",))
        txt = _set_note_line(txt, "Judging questions", note_judging(c), (), ("Watch out",))
        if txt != cur:
            v.write_text(rel, txt)
            changed.append(f"{c['id']} note: relations, judging questions")
    return changed


def _map_add(v: Vault, course_dir: str, c: dict):
    rel = f"{course_dir}/_map.md"
    if not v.p(rel).exists():
        return
    txt = v.p(rel).read_text(encoding="utf-8")
    if f"[[{c['id']}]]" in txt:
        return
    pre = (" ← " + ", ".join(f"[[{p}]]" for p in c.get("prereqs", []))) if c.get("prereqs") else ""
    line = f"- [[{c['id']}]] {c['title']}{pre}"
    lines = txt.splitlines()
    hdr = next((i for i, l in enumerate(lines) if l.startswith(f"## Block {c.get('block')}")), None)
    if hdr is None:
        lines += ["", f"## Block {c.get('block')}", line]
    else:
        j = hdr + 1
        while j < len(lines) and lines[j].startswith("- "):
            j += 1
        lines.insert(j, line)
    v.write_text(rel, "\n".join(lines) + "\n")


def _merge_seed(v: Vault, st, seed: Path) -> list:
    """Merge a kit seed into the vault: course data the kit owns (twists, pointers, goals, stages), missing keys,
    new concepts in course order, new tasks, task sources; Pointers lines of installed notes. Never touches progress
    or anything the learner wrote (cores, mistake lines)."""
    changed = []
    sc = json.loads((seed / "tracker" / "course.json").read_text(encoding="utf-8"))
    vc = v.read_json(COURSE)
    for k in COURSE_SEED_OWNED:
        if k in sc and vc.get(k) != sc[k]:
            vc[k] = sc[k]
            changed.append(f"course.{k}")
    for k in COURSE_SEED_ADD:
        if isinstance(sc.get(k), dict):
            vk = vc.setdefault(k, {})
            for kk, x in sc[k].items():
                if kk not in vk:
                    vk[kk] = x
                    changed.append(f"course.{k}.{kk}")
    gsrc = seed / "system" / "generators"
    if gsrc.is_dir():
        for f in sorted(gsrc.glob("*.py")):
            rel = f"system/generators/{f.name}"
            txt = f.read_text(encoding="utf-8")
            if not v.p(rel).exists() or v.p(rel).read_text(encoding="utf-8") != txt:
                v.write_text(rel, txt)
                changed.append(f"generators {f.name}")
    vmap = {c["id"]: c for c in vc["concepts"]}
    prev_id = None
    for c in sc["concepts"]:
        if c["id"] in vmap:
            vcpt = vmap[c["id"]]
            for k, x in c.items():
                if (k in SEED_OWNED or k not in vcpt) and vcpt.get(k) != x:
                    vcpt[k] = x
                    changed.append(f"{c['id']}.{k}")
            if _refresh_note_lines(v, vcpt["note"], seed / c["note"]):
                changed.append(f"{c['id']} note: pointers")
        else:
            ids = [x["id"] for x in vc["concepts"]]
            pos = ids.index(prev_id) + 1 if prev_id in ids else len(ids)
            vc["concepts"].insert(pos, c)
            vmap[c["id"]] = c
            st["concepts"][c["id"]] = {"status": "new", "level": 1, "introduced": False, "unaided": [],
                                       "streak_good": 0, "streak_bad": 0, "card": None, "core": False,
                                       "last_seen": None}
            note = seed / c["note"]
            if note.exists() and not v.p(c["note"]).exists():
                v.write_text(c["note"], note.read_text(encoding="utf-8"))
            _map_add(v, vc["course"], c)
            changed.append(f"new concept {c['id']}")
        prev_id = c["id"]
    v.write_json(COURSE, vc)
    st_tasks = seed / "tracker" / "tasks.json"
    if st_tasks.exists():
        vt = v.read_json(TASKS, [])
        vids = {t["id"]: t for t in vt}
        for t in json.loads(st_tasks.read_text(encoding="utf-8")):
            if t["id"] not in vids:
                vt.append(t)
                changed.append(f"new task {t['id']}")
            else:
                for k in ("twists", "source", "parts", "statement", "solution_summary", "question", "verified", "difficulty",
                      "est_minutes", "case"):
                    if k in t and t.get(k) is not None and vids[t["id"]].get(k) != t[k] and (
                            k in ("twists", "source") or t.get("kind") in ("review", "meaning")):
                        vids[t["id"]][k] = t[k]
                        changed.append(f"{t['id']}.{k}")
        v.write_json(TASKS, vt)
    return changed


def _slug(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")[:48]


def cmd_file_note(v: Vault, a):
    st = load(v)
    cfg = v.cfg()
    s = st.get("session")
    core = a.core.strip()
    w = words(core)
    if w == 0 or w > cfg["notes"]["core_max_words"]:
        fail(v, st, "N1", f"core has {w} words (1..{cfg['notes']['core_max_words']}): the learner's meaning in 1-2 sentences")
    if not getattr(a, "confirmed", False):
        fail(v, st, "N1", "show the learner the line first (their meaning, English fixed) and file it only after they say ok: "
                          "add --confirmed")
    course = v.read_json(COURSE)
    cmap = {c["id"]: c for c in course["concepts"]}
    t = now()
    if a.type == "concept":
        if a.id not in cmap:
            sys.exit(f"unknown concept {a.id}")
        rel = cmap[a.id]["note"]
        f = v.p(rel)
        txt = f.read_text(encoding="utf-8")
        new_line = f"**Core (you):** {core}"
        if re.search(r"^\*\*Core \(you\):\*\*.*$", txt, flags=re.M):
            txt = re.sub(r"^\*\*Core \(you\):\*\*.*$", lambda m: new_line, txt, count=1, flags=re.M)
        else:
            txt = txt.rstrip() + "\n\n" + new_line + "\n"
        v.write_text(rel, txt)
        first = not st["concepts"][a.id].get("core")
        st["concepts"][a.id]["core"] = True
        if first and s:
            s["notes_new"] += 1
        log_event(v, st, "note", note=a.id, kind="concept", words=w, fixed=not first)
        save(v, st)
        regenerate_index(v, st)
        out({"ok": True, "note": rel, "filed": "core" if first else "core replaced"})
        return
    if getattr(a, "replace", False):
        # fix the wording of an existing mistake line: no new occurrence, no review change
        mid = a.existing
        rel = f"{course['course']}/mistakes/{mid}.md" if mid else ""
        if not mid or mid not in st["mistakes"] or not v.p(rel).exists():
            sys.exit("--replace needs --existing <mistake id> of a filed mistake note")
        txt = v.p(rel).read_text(encoding="utf-8")
        new_line = f"**Why it went wrong (you):** {core}"
        if not re.search(r"^\*\*Why it went wrong \(you\):\*\*.*$", txt, flags=re.M):
            sys.exit(f"{rel} has no 'Why it went wrong (you)' line")
        txt = re.sub(r"^\*\*Why it went wrong \(you\):\*\*.*$", lambda m: new_line, txt, count=1, flags=re.M)
        v.write_text(rel, txt)
        log_event(v, st, "note", note=mid, kind="mistake", words=w, fixed=True)
        save(v, st)
        regenerate_index(v, st)
        out({"ok": True, "note": rel, "filed": "mistake line replaced", "count": st["mistakes"][mid]["count"]})
        return
    # mistake note
    if s and s["notes_new"] >= cfg["notes"]["max_new_per_session"] and not a.existing:
        fail(v, st, "N2", f"max {cfg['notes']['max_new_per_session']} new notes this session")
    concepts = a.concepts.split(",") if a.concepts else []
    for c in concepts:
        if c not in cmap:
            sys.exit(f"unknown concept {c}")
    mid = a.existing or ("m-" + _slug(a.title or core))
    course_dir = course["course"]
    rel = f"{course_dir}/mistakes/{mid}.md"
    last_task = (s["results"][-1]["task"] if s and s.get("results") else None)
    if mid in st["mistakes"]:
        m = st["mistakes"][mid]
        m["count"] += 1
        if last_task and last_task not in m["seen_in"]:
            m["seen_in"].append(last_task)
        m["card"] = fsrs_review(cfg, m.get("card"), 1, t)
        txt = v.p(rel).read_text(encoding="utf-8") if v.p(rel).exists() else ""
        txt = re.sub(r"^count: \d+", f"count: {m['count']}", txt, flags=re.M)
        txt = txt.rstrip() + f"\n\n- {today_str(t)}: seen again in `{last_task}`. You: {core}\n"
        v.write_text(rel, txt)
    else:
        title = a.title or core.split(".")[0][:80]
        m = {"title": title, "concepts": concepts, "count": 1, "seen_in": [last_task] if last_task else [],
             "card": fsrs_review(cfg, None, 1, t), "status": "open", "created": iso(t)}
        st["mistakes"][mid] = m
        links = ", ".join(f'"[[{c}]]"' for c in concepts)
        body = (f"---\nid: {mid}\ntype: mistake\ncourse: {course_dir}\ntitle: \"{title}\"\n"
                f"concepts: [{links}]\nseen_in: {json.dumps(m['seen_in'])}\ncount: 1\n---\n"
                f"**Why it went wrong (you):** {core}\n\n"
                f"**Diverging step:** {a.step or '-'}\n\n"
                f"**Twin task:** served automatically when this note comes due.\n")
        v.write_text(rel, body)
        if s:
            s["notes_new"] += 1
    log_event(v, st, "note", note=mid, kind="mistake", words=w)
    save(v, st)
    regenerate_index(v, st)
    out({"ok": True, "note": rel, "count": st["mistakes"][mid]["count"]})


def cmd_signal(v: Vault, a):
    st = load(v)
    s = st.get("session") or {}
    task_id = s["task"]["task"]["id"] if s.get("task") else None
    log_event(v, st, "signal", kind=a.kind, text=a.text[:500], task=task_id)
    save(v, st)
    out({"ok": True})


def _close_session(v, st, note=""):
    s = st["session"]
    t = now()
    if s.get("task"):
        T = s["task"]
        log_event(v, st, "task_abandoned", task=T["task"]["id"])
    res = s["results"]
    sess = {"session": s["id"], "mode": s.get("mode"), "minutes": round((t - parse_iso(s["started"])).total_seconds() / 60, 1),
            "active_minutes": _active_minutes(v, st, v.cfg(), t),
            "tasks": len(res), "unaided": sum(1 for r in res if r.get("unaided", r["rating"] == 3)),
            "max_rungs": [r["max_rung"] for r in res], "notes_new": s["notes_new"], "note": note}
    log_event(v, st, "session_end", **sess)
    st["session"] = None
    st["sessions_since_maintenance"] = st.get("sessions_since_maintenance", 0) + 1
    save(v, st)
    regenerate_index(v, st)
    return sess


def cmd_end(v: Vault, a):
    st = load(v)
    if not st.get("session"):
        out({"ok": True, "note": "no open session", "files_to_upload": v.dirty()})
        return
    res = list(st["session"]["results"])
    sid = st["session"]["id"]
    skipped = list(st["session"].get("reviews_skipped", []))
    sess = _close_session(v, st)
    tw_ev = [e for e in _events(v, now() - dt.timedelta(days=2)) if e["type"] == "twist" and e.get("twist")]
    tw_now = list(dict.fromkeys(e["twist"] for e in tw_ev if e.get("_file") == sid))
    cov = twist_coverage(st, v.read_json(COURSE))
    t = now() + dt.timedelta(days=1)
    tomorrow = [i for i, _ in due_items(st, t)]
    changed = sorted({cid: 1 for r in res for cid in r["concepts"]})
    files = v.dirty()
    out({"ok": True, "summary": sess, "concepts_touched": changed,
         "statuses": {c: st["concepts"][c]["status"] for c in changed},
         "model": {c: model_view(v.cfg(), v.read_json(COURSE), v.read_json(TASKS, []), st, c) for c in changed},
         "reviews_skipped": skipped,
         "due_by_tomorrow": tomorrow,
         "twists_this_session": tw_now,
         "interpretation_missing": interpretation_missing(st, v.read_json(COURSE)),
         "block_reviews": block_review_status(st, v.read_json(COURSE), v.read_json(TASKS, [])),
         "capstones": capstone_status(st, v.read_json(COURSE), v.read_json(TASKS, [])),
         "twist_coverage": f"{sum(c['seen'] for c in cov.values())}/{sum(c['total'] for c in cov.values())}",
         "saved": "written in place in the vault; nothing to upload"})


def interpretation_missing(st, course) -> list:
    """Mastered concepts whose meaning has no interpretation stage yet (setting-up-course builds one)."""
    staged = {c.get("of") for c in course["concepts"] if c.get("of")}
    return [c["id"] for c in course["concepts"] if not c.get("stage") and c["id"] not in staged
            and st["concepts"].get(c["id"], {}).get("status") == "mastered"]


def cmd_uploaded(v: Vault, a):
    v.clear_dirty()
    out({"ok": True})


def cmd_changed(v: Vault, a):
    out({"files_to_upload": v.dirty()})


def regenerate_index(v: Vault, st):
    course = v.read_json(COURSE)
    lines = ["# Index", "", f"Generated by tracker.py {VERSION} on {today_str()}. One line per note.", ""]
    lines.append("## Concepts")
    lines.append("")
    lines.append("capability = the difficulty (1-5, same scale as the tasks) the learner solves 3 times in 4, ± its uncertainty.")
    lines.append("")
    cov = twist_coverage(st, course)
    cfg_ = v.cfg()
    for c in course["concepts"]:
        cs = st["concepts"].get(c["id"], {})
        due = (cs.get("card") or {}).get("due", "")[:10] or "-"
        tw = f" · twists {cov[c['id']]['seen']}/{cov[c['id']]['total']}" if c["id"] in cov else ""
        cap, sd = capability(cfg_, cs) if c["id"] in st["concepts"] else (0, 0)
        ab = f"capability {cap:.1f} ± {sd:.1f}" if cs.get("n_obs") else "capability not measured"
        lines.append(f"- [[{c['id']}]] {c['title']} · {cs.get('status', 'new')} · {ab} · "
                     f"due {due} · core {'yes' if cs.get('core') else 'empty'}{tw}")
    lines.append("")
    lines.append("## Mistakes")
    for mid, m in sorted(st["mistakes"].items()):
        due = (m.get("card") or {}).get("due", "")[:10] or "-"
        lines.append(f"- [[{mid}]] {m['title']} · count {m['count']} · due {due} · concepts {', '.join(m['concepts'])}")
    v.write_text("_index.md", "\n".join(lines) + "\n")


def cmd_status(v: Vault, a):
    st = load(v)
    course = v.read_json(COURSE)
    rows = []
    cov = twist_coverage(st, course)
    cfg = v.cfg()
    tasks = v.read_json(TASKS, [])
    for c in course["concepts"]:
        cs = st["concepts"][c["id"]]
        mv = model_view(cfg, course, tasks, st, c["id"])
        rows.append({"concept": c["id"], "title": c["title"], "block": c.get("block"), "status": cs["status"],
                     "capability": mv["capability"], "sd": mv["sd"], "p_hardest": mv["p_hardest"], "obs": mv["obs"],
                     "unaided": len(cs["unaided"]), "core": cs.get("core", False),
                     "due": (cs.get("card") or {}).get("due", "")[:10],
                     "twists": (f"{cov[c['id']]['seen']}/{cov[c['id']]['total']}" if c["id"] in cov else "-")})
    out({"ok": True, "tracker": VERSION, "concepts": rows, "mistakes": len(st["mistakes"]),
         "diagnostic_done": st["diagnostic"]["done"], "interpretation_missing": interpretation_missing(st, course),
         "block_reviews": block_review_status(st, course, tasks), "capstones": capstone_status(st, course, tasks)})


def _events(v: Vault, since: dt.datetime):
    evs = []
    d = v.p("tracker/logs")
    if not d.exists():
        return evs
    for f in sorted(d.glob("*.jsonl")):
        for line in f.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            e = json.loads(line)
            if parse_iso(e["t"]) >= since:
                e["_file"] = f.stem
                evs.append(e)
    return evs


def cmd_audit(v: Vault, a):
    st = load(v)
    since = now() - dt.timedelta(days=a.days)
    evs = _events(v, since)
    att = [e for e in evs if e["type"] == "attempt"]
    sessions = [e for e in evs if e["type"] == "session_end"]
    gate = {}
    for e in evs:
        if e["type"] == "gate_fail":
            gate[e["rule"]] = gate.get(e["rule"], 0) + 1
    sig = {}
    for e in evs:
        if e["type"] == "signal":
            sig[e["kind"]] = sig.get(e["kind"], 0) + 1
    rungs = {}
    for e in att:
        rungs[e["max_rung"]] = rungs.get(e["max_rung"], 0) + 1
    unaided = sum(1 for e in att if e.get("unaided", e["rating"] == 3))
    le1 = sum(1 for e in att if e["solved"] and e["max_rung"] <= 1)
    reviews = [e for e in att if e["reason"].startswith("review")]
    prim = (sum(1 for e in reviews if e.get("unaided", e["rating"] == 3)) / len(reviews)) if reviews else None
    pred = [e for e in att if e.get("p_pred") is not None and not e["reason"].startswith("diagnostic")]
    by_item = {}
    for e in pred:
        key = ":".join(e["task"].split(":")[1:3]) if e["task"].startswith("drill:") else e["task"]
        by_item.setdefault(key, []).append(e)
    miscal = [{"item": k, "n": len(es), "predicted": round(sum(e["p_pred"] for e in es) / len(es), 2),
               "observed": round(sum(1 for e in es if e.get("unaided")) / len(es), 2)}
              for k, es in by_item.items() if len(es) >= 5]
    miscal = [x for x in miscal if abs(x["predicted"] - x["observed"]) >= 0.25]
    hints = [e for e in evs if e["type"] == "hint"]
    tws = [e for e in evs if e["type"] == "twist" and e.get("twist")]
    fol = [e for e in att if e["reason"].startswith("twist")]
    out({"ok": True, "days": a.days, "sessions": len(sessions), "attempts": len(att),
         "unaided_rate": round(unaided / len(att), 3) if att else None,
         "solved_with_at_most_rung1": round(le1 / len(att), 3) if att else None,
         "primary_next_attempt_unaided_on_reviews": round(prim, 3) if prim is not None else None,
         "rung_distribution": rungs, "gate_failures": gate, "signals": sig,
         "avg_session_minutes": round(sum(s.get("active_minutes", s["minutes"]) for s in sessions) / len(sessions), 1)
         if sessions else None,
         "avg_session_wall_minutes": round(sum(s["minutes"] for s in sessions) / len(sessions), 1) if sessions else None,
         "interpretation_missing": interpretation_missing(st, v.read_json(COURSE)),
         "course_gaps": course_gaps(v.read_json(COURSE), v.read_json(TASKS, [])),
         "block_reviews": block_review_status(st, v.read_json(COURSE), v.read_json(TASKS, [])),
         "capstones": capstone_status(st, v.read_json(COURSE), v.read_json(TASKS, [])),
         "notes_new": sum(s["notes_new"] for s in sessions), "hint_texts": len(hints),
         "twists_shown": len(tws), "twist_followups": len(fol),
         "twist_followup_unaided_rate": round(sum(1 for e in fol if e.get("unaided", e["rating"] == 3)) / len(fol), 3) if fol else None,
         "calibration": {"n": len(pred),
                         "predicted": round(sum(e["p_pred"] for e in pred) / len(pred), 3) if pred else None,
                         "observed_unaided": round(sum(1 for e in pred if e.get("unaided")) / len(pred), 3) if pred else None},
         "miscalibrated_items": miscal,
         "reviews_skipped": sum(1 for e in evs if e["type"] == "review_skipped"),
         "felt_given": sum(1 for e in evs if e["type"] == "felt") + sum(1 for e in att if e.get("felt")),
         "target_band": v.cfg()["difficulty"]["target_unaided"]})


# playbook -------------------------------------------------------------------- #

PB_SKILLS = ("study-ladder", "setting-up-course", "maintaining-study-vault")


def _pb_entries(text: str):
    return re.findall(r"^### ([A-Z]+-\d+) · (\w+)", text, flags=re.M)


def cmd_lesson_add(v: Vault, a):
    st = load(v)
    if a.skill not in PB_SKILLS:
        sys.exit(f"skill must be one of {PB_SKILLS}")
    prefix = {"study-ladder": "SL", "setting-up-course": "SC", "maintaining-study-vault": "MV"}[a.skill]
    f = "playbook/candidates.md"
    txt = v.p(f).read_text(encoding="utf-8") if v.p(f).exists() else "# Candidate lessons (probation)\n"
    allp = ""
    for name in ("candidates.md", "retired.md", f"{a.skill}.md"):
        if v.p(f"playbook/{name}").exists():
            allp += v.p(f"playbook/{name}").read_text(encoding="utf-8")
    n = 1 + max([int(x.split("-")[1]) for x, _ in _pb_entries(allp) if x.startswith(prefix)] or [0])
    lid = f"{prefix}-{n:03d}"
    sid = (st.get("session") or {}).get("id", "no-session")
    entry = (f"\n### {lid} · candidate · added {today_str()} · skill {a.skill} · sessions [{sid}] · helpful 0 · harmful 0\n"
             f"When: {a.when}\nDo: {a.do}\nWhy: {a.why}\nScope: {a.skill} only. Never overrides core rules.\n")
    v.write_text(f, txt.rstrip() + "\n" + entry)
    log_event(v, st, "lesson_candidate", id=lid, skill=a.skill)
    save(v, st)
    out({"ok": True, "id": lid})


def cmd_lesson_move(v: Vault, a):
    """promote a candidate to its skill playbook, or retire an active/candidate entry"""
    st = load(v)
    cfg = v.cfg()
    src_files = ["playbook/candidates.md"] + [f"playbook/{s}.md" for s in PB_SKILLS]
    found = None
    for f in src_files:
        if v.p(f).exists():
            txt = v.p(f).read_text(encoding="utf-8")
            m = re.search(rf"\n### {re.escape(a.id)} · .*?(?=\n### |\Z)", txt, flags=re.S)
            if m:
                found = (f, txt, m)
                break
    if not found:
        sys.exit(f"lesson {a.id} not found")
    f, txt, m = found
    block = m.group(0)
    skill = re.search(r"skill ([\w-]+)", block)
    skill = skill.group(1) if skill else None
    if a.action == "promote":
        if f != "playbook/candidates.md":
            sys.exit("only candidates can be promoted")
        dst = f"playbook/{skill}.md"
        dtxt = v.p(dst).read_text(encoding="utf-8") if v.p(dst).exists() else f"# Playbook: {skill}\n"
        active = len(re.findall(r"^### [A-Z]+-\d+ · active", dtxt, flags=re.M))
        if active >= cfg["playbook"]["max_active_per_skill"]:
            sys.exit("playbook full: retire an entry first")
        new_block = block.replace("· candidate ·", f"· active · promoted {today_str()} ·", 1)
        v.write_text(dst, dtxt.rstrip() + "\n" + new_block + "\n")
    else:
        dst = "playbook/retired.md"
        dtxt = v.p(dst).read_text(encoding="utf-8") if v.p(dst).exists() else "# Retired lessons\n"
        new_block = re.sub(r"· (active|candidate) ·", f"· retired {today_str()} ({a.reason or 'n/a'}) ·", block, count=1)
        v.write_text(dst, dtxt.rstrip() + "\n" + new_block + "\n")
    v.write_text(f, txt.replace(block, ""))
    log_event(v, st, f"lesson_{a.action}", id=a.id, skill=skill)
    save(v, st)
    out({"ok": True, "id": a.id, "action": a.action, "to": dst})


def cmd_weekly(v: Vault, a):
    st = load(v)
    lines = [f"# Weekly ({today_str()})", "", a.line]
    if a.approve:
        lines += ["", f"APPROVE? {a.approve} [y/n]"]
    v.write_text("playbook/WEEKLY.md", "\n".join(lines) + "\n")
    st["last_maintenance"] = iso(now())
    st["sessions_since_maintenance"] = 0
    log_event(v, st, "maintenance", line=a.line, approval=a.approve or "")
    save(v, st)
    out({"ok": True})


def cmd_config_set(v: Vault, a):
    """Change a number in _config.yaml. Requires --approved (the learner said yes)."""
    st = load(v)
    if not a.approved:
        fail(v, st, "M2", "_config.yaml changes need the learner's explicit approval (--approved)")
    if yaml is None:
        sys.exit("pyyaml needed")
    cfg_user = yaml.safe_load(v.p("_config.yaml").read_text(encoding="utf-8")) or {}
    keys = a.key.split(".")
    d = cfg_user
    for k in keys[:-1]:
        d = d.setdefault(k, {})
    old = d.get(keys[-1])
    d[keys[-1]] = yaml.safe_load(a.value)
    v.write_text("_config.yaml", "# Every number the loop uses. Changes need approval; logged in _changelog.md\n" +
                 yaml.safe_dump(cfg_user, sort_keys=False))
    cl = v.p("_changelog.md").read_text(encoding="utf-8") if v.p("_changelog.md").exists() else "# Changelog\n"
    v.write_text("_changelog.md", cl.rstrip() + f"\n- {today_str()} · {a.key} {old} -> {a.value} · why: {a.why} · watch: {a.watch}\n")
    log_event(v, st, "config_change", key=a.key, old=old, new=a.value)
    save(v, st)
    out({"ok": True, "key": a.key, "old": old, "new": a.value})


def cmd_verify_tasks(v: Vault, a):
    """Re-check every bank task: the stored expected values must satisfy their own checks."""
    tasks = v.read_json(TASKS, [])
    res = []
    for t in tasks:
        ok = all(check_part(p["check"], p["self_test"])["correct"] in (True, None) for p in t["parts"] if "self_test" in p)
        res.append({"id": t["id"], "self_test": ok, "status": t.get("verified", {}).get("status")})
    course = v.read_json(COURSE)
    probs = verify_twists(v.cfg(), course, tasks)
    cprobs = verify_course(course, tasks) + GEN_LOAD_PROBLEMS + verify_course_generators()
    gaps = course_gaps(course, tasks)
    out({"ok": all(r["self_test"] for r in res) and not probs and not cprobs, "tasks": res, "twist_problems": probs,
         "course_problems": cprobs, "course_gaps": gaps,
         "course_generators": sorted(COURSE_GENERATORS)})


MEANING_QUESTIONS = (2, 5, 6)  # of the six: why it exists, how you judge it, how it fails
MEANING_CHECKS = ("choice", "bool", "judge")  # an interpretation task is never another calculation


def verify_course(course, tasks=()) -> list:
    """Hard problems (verify-tasks fails): linked pointers and a goal per concept, known generators and stage bases,
    interpretation tasks that are questions 2/5/6 and not calculations, well-formed block reviews and capstones."""
    probs, ids = [], {c["id"] for c in course["concepts"]}
    for c in course["concepts"]:
        if not has_link(c.get("pointers", "")):
            probs.append(f"{c['id']}: pointers missing or without a link")
        if not c.get("goal"):
            probs.append(f"{c['id']}: no goal line")
        if c.get("stage") == "interpret" and c.get("of") not in ids:
            probs.append(f"{c['id']}: interpretation stage of unknown concept {c.get('of')}")
        for g in c.get("drills", []):
            if g not in GENERATORS:
                probs.append(f"{c['id']}: unknown generator {g}")
        for j in c.get("judging") or []:
            if not (j if isinstance(j, str) else j.get("q")):
                probs.append(f"{c['id']}: empty judging question")
    owned = {g for c in course["concepts"] for g in c.get("drills", [])}
    for g in course.get("diagnostic") or []:
        if g not in owned:
            probs.append(f"diagnostic item {g} is not a drill of any concept")
    cmap = {c["id"]: c for c in course["concepts"]}
    for t in tasks:
        kind = t.get("kind")
        if kind == "meaning":
            stage = [cmap.get(x, {}) for x in t.get("concepts", [])]
            if len(stage) != 1 or stage[0].get("stage") != "interpret":
                probs.append(f"{t['id']}: a meaning task belongs to exactly one interpretation stage")
            if t.get("question") not in MEANING_QUESTIONS:
                probs.append(f"{t['id']}: question must be one of {MEANING_QUESTIONS}")
            for p in t["parts"]:
                if p["check"]["type"] not in MEANING_CHECKS:
                    probs.append(f"{t['id']}: part {p['id']} is a calculation ({p['check']['type']}); use choice, bool or judge")
        if kind == "review":
            if str(t.get("block")) not in {str(c.get("block")) for c in course["concepts"]}:
                probs.append(f"{t['id']}: review of unknown block {t.get('block')}")
            if not t.get("case"):
                probs.append(f"{t['id']}: a judging review needs its unseen `case`")
        for p in t["parts"]:
            if p["check"]["type"] == "judge":
                pts = rubric_points(p["check"])
                if kind in ("review", "meaning") and (len(pts) < 2 or any(not x.get("aspect") for x in pts)):
                    probs.append(f"{t['id']}.{p['id']}: rubric needs 2+ points, each with an aspect label")
    for cap in course.get("capstones") or []:
        if not cap.get("steps"):
            probs.append(f"capstone {cap.get('id')}: no steps")
        if str(cap.get("after_block")) not in {str(c.get("block")) for c in course["concepts"]}:
            probs.append(f"capstone {cap.get('id')}: after_block {cap.get('after_block')} has no concepts")
        for stp in cap.get("steps", []):
            if not stp.get("ask") or len(rubric_points({"rubric": stp.get("rubric", [])})) < 2:
                probs.append(f"capstone {cap.get('id')} step {stp.get('id')}: needs an ask and 2+ rubric points")
    return probs


def verify_course_generators() -> list:
    """Each course generator, at levels 1-3 and 5 seeds: it runs, has a prior, and its own answer passes its check
    (where the answer can be derived from the check)."""
    probs = []
    for g in sorted(COURSE_GENERATORS):
        if g not in DRILL_PRIOR:
            probs.append(f"generator {g}: no DRILL_PRIOR entry")
        for lvl in (1, 2, 3):
            for seed in range(1, 6):
                try:
                    d = make_drill(g, lvl, seed)
                except Exception as e:  # noqa: BLE001
                    probs.append(f"generator {g} L{lvl} seed {seed}: {type(e).__name__}: {e}")
                    break
                exp = _self_answer(d)
                if exp is not None and check_part(d["parts"][0]["check"], exp)["correct"] is not True:
                    probs.append(f"generator {g} L{lvl} seed {seed}: fails its own check")
                    break
    return probs


def course_gaps(course, tasks=()) -> list:
    """Soft gaps (reported, never failing): the parts of the six-question setup a course has not built yet."""
    gaps = []
    staged = {c.get("of") for c in course["concepts"] if c.get("of")}
    by_stage = {}
    for t in tasks:
        if t.get("kind") == "meaning":
            for cid in t.get("concepts", []):
                by_stage.setdefault(cid, set()).add(t.get("question"))
    for c in course["concepts"]:
        if not (c.get("relations") or {}).get("instead"):
            gaps.append(f"{c['id']}: relations (what could replace it) not written")
        if len(c.get("judging") or []) < 2:
            gaps.append(f"{c['id']}: fewer than 2 judging questions")
        if c.get("stage") == "interpret":
            miss = [q for q in MEANING_QUESTIONS if q not in by_stage.get(c["id"], set())]
            if miss:
                gaps.append(f"{c['id']}: no meaning task for question(s) {miss}")
        elif c["id"] not in staged:
            gaps.append(f"{c['id']}: no interpretation stage yet")
    reviewed = {str(t.get("block")) for t in tasks if t.get("kind") == "review"}
    for b in sorted({str(c.get("block")) for c in course["concepts"]}):
        if b not in reviewed:
            gaps.append(f"block {b}: no judging review")
    if not course.get("capstones"):
        gaps.append("no capstone")
    if "diagnostic" not in course:
        gaps.append("no course basics check (`diagnostic`): the default is used")
    return gaps


def verify_twists(cfg, course, tasks):
    """Word caps, unique ids, follow-up generators that exist and pass their own checks."""
    probs, ids = [], set()
    cids = {c["id"] for c in course["concepts"]}
    items = [(c["id"], tw) for c in course["concepts"] for tw in c.get("twists", [])]
    items += [(t["id"], tw) for t in tasks for tw in t.get("twists", [])]
    for owner, tw in items:
        for k in ("id", "change", "tip"):
            if not tw.get(k):
                probs.append(f"{owner}: twist missing {k}")
        if tw.get("id") in ids:
            probs.append(f"duplicate twist id {tw.get('id')}")
        ids.add(tw.get("id"))
        if words(tw.get("tip", "")) > cfg["twists"]["tip_max_words"]:
            probs.append(f"{tw.get('id')}: tip has {words(tw['tip'])} words (max {cfg['twists']['tip_max_words']})")
        if words(tw.get("change", "")) > cfg["twists"]["change_max_words"]:
            probs.append(f"{tw.get('id')}: change has {words(tw['change'])} words")
        if not has_link(tw.get("pointer", "")):
            probs.append(f"{tw.get('id')}: pointer missing or without a link")
        app = tw.get("applies_to") or []
        if not app:
            probs.append(f"{tw.get('id')}: no applies_to (it would never be shown)")
        bank = {t["id"] for t in tasks}
        for x in app:
            if x not in GENERATORS and x not in bank:
                probs.append(f"{tw.get('id')}: applies_to names unknown task or generator {x}")
        tk = tw.get("task") or {}
        for src in [x for x in app if x in GENERATORS]:
            for seed in range(1, 4):
                sd = make_drill(src, 2, seed)
                for k in (tw.get("when") or {}):
                    if k not in sd["data"]:
                        probs.append(f"{tw.get('id')}: when-key {k} not in the data of {src}")
                if tk.get("gen") in GENERATORS and (tk.get("same_data") or tk.get("vary")):
                    fd = make_drill(tk["gen"], tk.get("level", 2), seed, data=sd["data"] if tk.get("same_data") else None,
                                    vary=tk.get("vary"))
                    exp = _self_answer(fd)
                    if exp is not None and check_part(fd["parts"][0]["check"], exp)["correct"] is not True:
                        probs.append(f"{tw.get('id')}: follow-up from {src} data fails its own check (seed {seed})")
        if tk.get("concept") and tk["concept"] not in cids:
            probs.append(f"{tw.get('id')}: unknown follow-up concept {tk['concept']}")
        if tk.get("gen"):
            if tk["gen"] not in GENERATORS:
                probs.append(f"{tw.get('id')}: unknown generator {tk['gen']}")
                continue
            for seed in range(1, 6):
                d = make_drill(tk["gen"], tk.get("level", 2), seed)
                exp = _self_answer(d)
                if exp is not None and check_part(d["parts"][0]["check"], exp)["correct"] is not True:
                    probs.append(f"{tw.get('id')}: generator {tk['gen']} fails its own check (seed {seed})")
        if tk.get("bank") and not any(t["id"] == tk["bank"] for t in tasks):
            probs.append(f"{tw.get('id')}: unknown bank task {tk['bank']}")
    return probs


def _self_answer(d):
    """The generator's own answer in answer format, for self-tests (None if not derivable)."""
    c = d["parts"][0]["check"]
    t = c["type"]
    if t == "matrix":
        return {"R": c["expected"]}
    if t == "vector":
        return {"v": c["expected"]}
    if t == "scalar":
        return {"value": c["expected"], "unit": "rad"}
    if t == "bool":
        return {"value": c["expected"]}
    if t == "angle_set":
        return {"values": c["expected"], "unit": "rad"}
    if t == "choice":
        return {"value": c["expected"]}
    if t == "angles":
        sols = euler_solutions(np.array(c["target_R"]), c["seq"], c["mode"])
        return {"solutions": [list(s) for s in sols], "unit": "rad"}
    if t == "axis_angle":
        return {"solutions": [{"r": r.tolist(), "theta": th} for r, th in axis_angle_from_R(np.array(c["target_R"]))],
                "unit": "rad"}
    if t == "quaternion":
        eta, eps = quat_from_R(np.array(c["target_R"]))
        return {"eta": eta, "eps": eps.tolist()}
    return None


def cmd_help(v, a):
    print(__doc__)
    print("""Commands
  init --seed DIR --templates DIR [--force]   install a vault (setup)
  hydrate --src /mnt/project                  copy the vault out of the project mount
  start [--mode normal|morning]               open a session; prints due notes, weekly line, approvals
  next [--skip-diagnostic]                    serve the next task (no answers in the output)
  example CONCEPT [--level N] [--gen G]       a fully worked example (computed) for a new concept or one operation
  check --part ID --answer JSON               check a transcribed answer (judge parts: {"text"} then {"hits"})
  stuck                                       learner said stuck: allows rung 1 before the window ends
  hint --level 1|2|3 --text "..."             gate: PASS -> show the hint; FAIL -> rewrite
  reveal                                      official/computed solution (after rung 3 or after solving)
  log --result solved|wrong|gave_up [--felt easy|ok|hard]   close the task: capability posterior, FSRS, mastery
  felt easy|ok|hard                           optional rating of the last logged task (redoes its update)
  twist                                       after a solved task: one exam twist (+ maybe a follow-up task)
  file-note --type concept --id C --core "..." --confirmed           the learner's meaning, English fixed, after their ok
  file-note --type mistake --concepts C1,C2 --title T --core "..." [--step S] [--existing M] --confirmed
  file-note --type mistake --existing M --replace --core "..." --confirmed   fix the wording of a filed mistake line
  signal --kind correction|flag|reask|early-quit --text "..."
  end                                         close the session; prints files to upload
  uploaded                                    after project_write of every listed file
  status | audit [--days N] | changed
  lesson-add --skill S --when W --do D --why Y | lesson-move ID promote|retire [--reason R]
  weekly --line "..." [--approve "..."]       write playbook/WEEKLY.md (maintenance)
  config-set KEY VALUE --approved --why W --watch M
  upgrade [--seed DIR] [--templates DIR] [--auto]   install this tracker in the vault, migrate it (idempotent, backup first)
  doctor                                      health check: state, manifest, bank, course data, generators, notes
  rebuild-model                               replay all logged attempts through the learner model
  verify-tasks                                bank self-tests + twist data checks""")


def main(argv=None):
    ap = argparse.ArgumentParser(add_help=False)
    ap.add_argument("--vault", default=os.environ.get("STUDY_VAULT", "/mnt/project-files/vault"))
    sub = ap.add_subparsers(dest="cmd")
    s = sub.add_parser("init"); s.add_argument("--seed", required=True); s.add_argument("--templates", required=True)
    s.add_argument("--force", action="store_true")
    s = sub.add_parser("hydrate"); s.add_argument("--src", default="/mnt/project")
    s = sub.add_parser("start"); s.add_argument("--mode", default="normal", choices=["normal", "morning"])
    s = sub.add_parser("next"); s.add_argument("--skip-diagnostic", action="store_true")
    s = sub.add_parser("example"); s.add_argument("concept"); s.add_argument("--level", type=int, default=1)
    s.add_argument("--gen")
    s = sub.add_parser("check"); s.add_argument("--part", default="a"); s.add_argument("--answer", required=True)
    sub.add_parser("stuck")
    s = sub.add_parser("hint"); s.add_argument("--level", type=int, required=True); s.add_argument("--text", required=True)
    sub.add_parser("reveal")
    s = sub.add_parser("log"); s.add_argument("--result", required=True, choices=["solved", "wrong", "gave_up"])
    s.add_argument("--felt", choices=list(FELT))
    s = sub.add_parser("felt"); s.add_argument("value", choices=list(FELT))
    sub.add_parser("rebuild-model")
    s = sub.add_parser("file-note"); s.add_argument("--type", required=True, choices=["concept", "mistake"])
    s.add_argument("--id"); s.add_argument("--core", required=True); s.add_argument("--concepts")
    s.add_argument("--title"); s.add_argument("--step"); s.add_argument("--existing")
    s.add_argument("--confirmed", action="store_true"); s.add_argument("--replace", action="store_true")
    s = sub.add_parser("signal"); s.add_argument("--kind", required=True); s.add_argument("--text", required=True)
    sub.add_parser("end"); sub.add_parser("uploaded"); sub.add_parser("changed"); sub.add_parser("status")
    s = sub.add_parser("audit"); s.add_argument("--days", type=int, default=7)
    s = sub.add_parser("lesson-add"); s.add_argument("--skill", required=True); s.add_argument("--when", required=True)
    s.add_argument("--do", required=True); s.add_argument("--why", required=True)
    s = sub.add_parser("lesson-move"); s.add_argument("id"); s.add_argument("action", choices=["promote", "retire"])
    s.add_argument("--reason")
    s = sub.add_parser("weekly"); s.add_argument("--line", required=True); s.add_argument("--approve")
    s = sub.add_parser("config-set"); s.add_argument("key"); s.add_argument("value")
    s.add_argument("--approved", action="store_true"); s.add_argument("--why", default="")
    s.add_argument("--watch", default="")
    sub.add_parser("verify-tasks"); sub.add_parser("help"); sub.add_parser("twist")
    s = sub.add_parser("upgrade"); s.add_argument("--seed"); s.add_argument("--templates")
    s.add_argument("--auto", action="store_true"); s.add_argument("--force", action="store_true")
    s.add_argument("--no-backup", action="store_true")
    sub.add_parser("doctor")
    a = ap.parse_args(argv)
    v = Vault(a.vault)
    if a.cmd not in ("init", "upgrade"):
        load_course_generators(v.p("system/generators"))
    cmds = {"init": cmd_init, "hydrate": cmd_hydrate, "start": cmd_start, "next": cmd_next, "example": cmd_example,
            "check": cmd_check, "stuck": cmd_stuck, "hint": cmd_hint, "reveal": cmd_reveal, "log": cmd_log,
            "file-note": cmd_file_note, "signal": cmd_signal, "end": cmd_end, "uploaded": cmd_uploaded,
            "changed": cmd_changed, "status": cmd_status, "audit": cmd_audit, "lesson-add": cmd_lesson_add,
            "lesson-move": cmd_lesson_move, "weekly": cmd_weekly, "config-set": cmd_config_set,
            "verify-tasks": cmd_verify_tasks, "help": cmd_help, "twist": cmd_twist, "upgrade": cmd_upgrade,
            "felt": cmd_felt, "rebuild-model": cmd_rebuild_model, "doctor": cmd_doctor,
            None: cmd_help}
    cmds[a.cmd](v, a)


if __name__ == "__main__":
    main()
