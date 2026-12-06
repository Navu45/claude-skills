#!/usr/bin/env python3
"""Build the files the published Study System Kit serves (kit 0.5.0+).

Usage: python3 build_kit.py <kit dir> <skills dir> <out dir>

Writes to <out dir>:
- kit.json: {"name", "version", "created", "files": {path: text}, "sha256"} with tracker.py, templates/, seeds/
  (every course seed, bytecode excluded) and skills/<name>/SKILL.md (the current text of the study skills);
- version.json: {"kit", "skills": {name: version}, "released", "news", "kit_sha256"}, read at the start of every
  study session to decide whether to upgrade the vault and whether the saved skills are stale;
- tracker.py.txt (and index.html when a build_index.py is present).
The skill version is the "Skill version: **x.y.z**" line of each SKILL.md; the three skills share one version.
"""
import datetime as dt
import hashlib
import json
import re
import subprocess
import sys
from pathlib import Path

KIT, SKILLS, OUT = (Path(x).resolve() for x in sys.argv[1:4])
OUT.mkdir(parents=True, exist_ok=True)
sys.path.insert(0, str(KIT))
import tracker as T  # noqa: E402

files = {"tracker.py": (KIT / "tracker.py").read_text(encoding="utf-8")}
for root in ("templates", "seeds"):
    for f in sorted((KIT / root).rglob("*")):
        if f.is_file() and "__pycache__" not in f.parts and f.suffix != ".pyc":
            files[str(f.relative_to(KIT))] = f.read_text(encoding="utf-8")
skills = {}
for f in sorted(SKILLS.glob("*/SKILL.md")):
    txt = f.read_text(encoding="utf-8")
    m = re.search(r"^Skill version: \*\*([\d.]+)\*\*", txt, flags=re.M)
    if not m:
        sys.exit(f"{f}: no 'Skill version: **x.y.z**' line")
    skills[f.parent.name] = m.group(1)
    files[f"skills/{f.parent.name}/SKILL.md"] = txt
if len(set(skills.values())) != 1:
    sys.exit(f"the study skills must share one version: {skills}")
body = json.dumps(files, sort_keys=True, ensure_ascii=False)
sha = hashlib.sha256(body.encode()).hexdigest()
today = dt.date.today().isoformat()
kit = {"name": "study-system-kit", "version": T.VERSION, "created": today, "files": files, "sha256": sha}
(OUT / "kit.json").write_text(json.dumps(kit, ensure_ascii=False) + "\n", encoding="utf-8")
(OUT / "version.json").write_text(json.dumps({"kit": T.VERSION, "skills": skills, "released": today,
                                              "news": T.NEWS.get(T.VERSION, ""), "kit_sha256": sha}, indent=1) + "\n")
(OUT / "tracker.py.txt").write_text(files["tracker.py"], encoding="utf-8")
if (KIT / "build_index.py").exists():  # optional reference page, built from a course seed
    subprocess.run([sys.executable, str(KIT / "build_index.py"), str(KIT), str(OUT / "index.html")], check=True)
print(json.dumps({"kit": T.VERSION, "skills": skills, "files": len(files), "sha256": sha[:12]}))
