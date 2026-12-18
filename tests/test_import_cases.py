import json
import subprocess
import sys
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "eval" / "import_cases.py"
RULES = "# Rules\n\n## correctness.kept-rule (important)\n\nText.\n\n## arch.other-rule (important)\n\nText.\n"


def test_import_cases(tmp_path, ginkgo_like_repo):
    repo = ginkgo_like_repo
    dev = repo.sha("develop")
    rel = repo.sha("release")
    p = tmp_path / "patches"
    p.mkdir()
    exp = {"rule": "correctness.kept-rule", "files": ["src.cpp"], "words": "x"}
    for name in ("seed-a", "rule-b", "mined-kept", "mined-gone", "neg-c", "trial-d", "case-e"):
        (p / f"{name}.diff").write_text(f"diff for {name}\n")
    for name in ("seed-a", "rule-b", "mined-kept"):
        (p / f"{name}.expected").write_text(json.dumps(exp))
    (p / "mined-gone.expected").write_text(json.dumps(dict(exp, rule="correctness.dropped")))
    (p / "seed-bases.txt").write_text(f"seed-a {dev[:10]} correctness.kept-rule\n")
    (p / "rule-bases.txt").write_text(f"rule-b {rel[:10]}^ correctness.kept-rule\n")
    (p / "mined-bases.txt").write_text(f"kept {dev} 10 src.cpp\ngone   {dev}\n")
    (p / "neg-bases.txt").write_text(f"neg-c {dev} correctness.kept-rule\n")
    reviewing = tmp_path / "REVIEWING.md"
    reviewing.write_text(RULES)
    out = tmp_path / "cases"
    r = subprocess.run([sys.executable, str(SCRIPT), "--patches", str(p), "--ginkgo", str(repo.work),
                        "--reviewing", str(reviewing), "--out", str(out)], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    assert sorted(d.name for d in out.iterdir()) == ["mined-kept", "neg-c", "rule-b", "seed-a"]
    parent = subprocess.run(["git", "-C", str(repo.work), "rev-parse", f"{rel}^"], capture_output=True,
                            text=True, check=True).stdout.strip()
    assert (out / "rule-b" / "base").read_text() == parent + "\n"
    assert (out / "seed-a" / "base").read_text() == dev + "\n"
    assert (out / "seed-a" / "change.diff").read_text() == "diff for seed-a\n"
    assert json.loads((out / "mined-kept" / "expected.json").read_text()) == exp
    assert not (out / "neg-c" / "expected.json").exists()
    assert "seed: 1, rule: 1, mined: 1 (1 dropped: mined-gone), neg: 1" in r.stdout
