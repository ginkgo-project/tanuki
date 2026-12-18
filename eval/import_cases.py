"""Import the blind-test cases of the Ginkgo agent files into eval/cases.

import_cases.py --patches DIR --ginkgo CHECKOUT --reviewing REVIEWING.md --out eval/cases
"""

import argparse
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

RULE = re.compile(r"^## ([a-z][a-z0-9-]*\.[a-z0-9][a-z0-9-]*) \(", re.M)
KINDS = ("seed", "rule", "mined", "neg")


def bases(patches: Path, kind: str) -> dict[str, str]:
    """Case name -> base revision; mined-bases.txt names cases without their prefix."""
    out = {}
    for line in (patches / f"{kind}-bases.txt").read_text().splitlines():
        parts = line.split()
        if len(parts) >= 2:
            name = parts[0] if kind != "mined" else f"mined-{parts[0]}"
            out[name] = parts[1]
    return out


def resolve(ginkgo: Path, rev: str) -> str:
    return subprocess.run(["git", "-C", str(ginkgo), "rev-parse", "--verify", "--end-of-options",
                           f"{rev}^{{commit}}"], capture_output=True, text=True, check=True).stdout.strip()


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--patches", type=Path, required=True)
    p.add_argument("--ginkgo", type=Path, required=True)
    p.add_argument("--reviewing", type=Path, required=True)
    p.add_argument("--out", type=Path, required=True)
    args = p.parse_args()

    rules = set(RULE.findall(args.reviewing.read_text()))
    counts, dropped = {k: 0 for k in KINDS}, []
    for kind in KINDS:
        for name, rev in sorted(bases(args.patches, kind).items()):
            diff = args.patches / f"{name}.diff"
            expected = args.patches / f"{name}.expected"
            if not diff.exists():
                print(f"{name}: no {diff.name}", file=sys.stderr)
                return 1
            exp = json.loads(expected.read_text()) if kind != "neg" else None
            if kind == "mined" and exp["rule"] not in rules:
                dropped.append(name)
                continue
            case = args.out / name
            if case.exists():
                shutil.rmtree(case)
            case.mkdir(parents=True)
            shutil.copyfile(diff, case / "change.diff")
            (case / "base").write_text(resolve(args.ginkgo, rev) + "\n")
            if exp is not None:
                (case / "expected.json").write_text(json.dumps(exp, indent=2) + "\n")
            counts[kind] += 1
    gone = f" ({len(dropped)} dropped: {', '.join(dropped)})" if dropped else ""
    print(f"seed: {counts['seed']}, rule: {counts['rule']}, mined: {counts['mined']}{gone}, "
          f"neg: {counts['neg']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
