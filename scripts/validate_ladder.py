#!/usr/bin/env python3
"""Check a ladder against the acceptance rules in docs/LADDER_FORMAT.md.

Standalone on purpose: it needs only Python 3.11+ and pytest, not the cdbench package, so ladder
authors can run it before the harness exists. It runs anchors directly on the host (no container),
which is fine for anchors we wrote ourselves and is NOT how agent-written code is graded.

Usage:
    python3 scripts/validate_ladder.py ladders/tillr [--anchors clean,awful] [--json out.json]

Exit status is 0 only if every rule holds.
"""

from __future__ import annotations

import argparse
import ast
import json
import re
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path

MIN_NEXT_STAGE_FAIL = 0.30
AWFUL_SIZE_RANGE = (0.6, 1.5)
ANCHOR_DIRS = {"clean": "solutions", "awful": "anchors/awful"}


def checkpoints(ladder: Path) -> list[int]:
    found = []
    for spec in ladder.glob("checkpoint_*.md"):
        match = re.fullmatch(r"checkpoint_(\d+)\.md", spec.name)
        if match:
            found.append(int(match.group(1)))
    return sorted(found)


def entry_file(ladder: Path) -> str:
    """Read ``entry_file`` from config.yaml without needing a YAML library."""
    for line in (ladder / "config.yaml").read_text().splitlines():
        match = re.match(r"^entry_file:\s*['\"]?([^'\"#\s]+)", line)
        if match:
            name = match.group(1)
            return name if name.endswith(".py") else name + ".py"
    raise SystemExit(f"{ladder}/config.yaml has no entry_file")


def timeout_seconds(ladder: Path) -> int:
    for line in (ladder / "config.yaml").read_text().splitlines():
        match = re.match(r"^timeout:\s*(\d+)", line)
        if match:
            return int(match.group(1))
    return 30


def run_tests(ladder: Path, anchor_tree: Path, entry: str, upto: int, label: str) -> dict[str, bool]:
    """Run test files for checkpoints 1..upto against one anchor tree. Returns test id -> passed."""
    test_files = [
        str(ladder / "tests" / f"test_checkpoint_{n}.py")
        for n in range(1, upto + 1)
        if (ladder / "tests" / f"test_checkpoint_{n}.py").exists()
    ]
    with tempfile.TemporaryDirectory() as tmp:
        junit = Path(tmp) / "junit.xml"
        command = [
            sys.executable, "-m", "pytest", *test_files,
            "--entrypoint", f"{sys.executable} {anchor_tree / entry}",
            "--checkpoint", f"checkpoint_{upto}",
            "-q", "-p", "no:cacheprovider", "--no-header", "-o", "junit_family=xunit1",
            f"--junitxml={junit}", f"--rootdir={ladder / 'tests'}",
        ]
        proc = subprocess.run(
            command, capture_output=True, text=True, cwd=tmp,
            env={"PATH": "/usr/bin:/bin:" + str(Path(sys.executable).parent), "PYTHONDONTWRITEBYTECODE": "1"},
            timeout=timeout_seconds(ladder) * 400,
        )
        if not junit.exists():
            raise SystemExit(f"pytest produced no report for {label}:\n{proc.stdout[-2000:]}\n{proc.stderr[-2000:]}")
        results: dict[str, bool] = {}
        for case in ET.parse(junit).getroot().iter("testcase"):
            file_attr = case.get("file") or case.get("classname", "").replace(".", "/") + ".py"
            test_id = f"{Path(file_attr).name}::{case.get('name')}"
            bad = any(child.tag in ("failure", "error") for child in case)
            skipped = any(child.tag == "skipped" for child in case)
            if not skipped:
                results[test_id] = not bad
        return results


def by_checkpoint(results: dict[str, bool]) -> dict[int, tuple[int, int]]:
    """checkpoint -> (passed, total)."""
    out: dict[int, list[int]] = {}
    for test_id, passed in results.items():
        match = re.match(r"test_checkpoint_(\d+)\.py::", test_id)
        if not match:
            continue
        slot = out.setdefault(int(match.group(1)), [0, 0])
        slot[0] += int(passed)
        slot[1] += 1
    return {k: (v[0], v[1]) for k, v in out.items()}


def source_lines(tree: Path) -> int:
    total = 0
    for path in tree.rglob("*.py"):
        total += sum(1 for line in path.read_text(errors="replace").splitlines() if line.strip())
    return total


def third_party_imports(tree: Path) -> set[str]:
    local = {p.stem for p in tree.rglob("*.py")} | {p.name for p in tree.rglob("*") if p.is_dir()}
    found: set[str] = set()
    for path in tree.rglob("*.py"):
        try:
            module = ast.parse(path.read_text(errors="replace"))
        except SyntaxError:
            found.add(f"<syntax error in {path.name}>")
            continue
        for node in ast.walk(module):
            names: list[str] = []
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                names = [node.module]
            for name in names:
                top = name.split(".")[0]
                if top not in sys.stdlib_module_names and top not in local:
                    found.add(top)
    return found


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("ladder", type=Path)
    parser.add_argument("--anchors", default="clean,awful")
    parser.add_argument("--json", type=Path, help="write the full report here")
    args = parser.parse_args()

    ladder = args.ladder.resolve()
    stages = checkpoints(ladder)
    if not stages:
        raise SystemExit(f"no checkpoint_N.md files in {ladder}")
    entry = entry_file(ladder)
    anchors = [a for a in args.anchors.split(",") if a]
    problems: list[str] = []
    report: dict = {"ladder": ladder.name, "checkpoints": stages, "anchors": {}}
    signatures: dict[tuple[str, int], dict[str, bool]] = {}

    for anchor in anchors:
        report["anchors"][anchor] = {}
        for k in stages:
            tree = ladder / ANCHOR_DIRS[anchor] / f"checkpoint_{k}"
            label = f"{anchor}@{k}"
            if not (tree / entry).exists():
                problems.append(f"{label}: missing {tree.relative_to(ladder) / entry}")
                continue
            upto = min(k + 1, stages[-1])
            results = run_tests(ladder, tree, entry, upto, label)
            signatures[(anchor, k)] = results
            per_stage = by_checkpoint(results)
            info = {
                "loc": source_lines(tree),
                "tests": {str(c): {"passed": p, "total": t} for c, (p, t) in sorted(per_stage.items())},
            }
            report["anchors"][anchor][str(k)] = info

            for c in range(1, k + 1):
                passed, total = per_stage.get(c, (0, 0))
                if total == 0:
                    problems.append(f"{label}: checkpoint {c} has no tests")
                elif passed != total:
                    problems.append(f"{label}: passes only {passed}/{total} of checkpoint {c} (rule 1)")
            if k + 1 in per_stage:
                passed, total = per_stage[k + 1]
                fail_frac = 1 - passed / total
                info["next_stage_fail_frac"] = round(fail_frac, 3)
                if fail_frac < MIN_NEXT_STAGE_FAIL:
                    problems.append(
                        f"{label}: fails only {fail_frac:.0%} of checkpoint {k + 1} tests, need "
                        f">= {MIN_NEXT_STAGE_FAIL:.0%} (rule 2)"
                    )
            bad_imports = third_party_imports(tree)
            if bad_imports:
                problems.append(f"{label}: non-stdlib imports {sorted(bad_imports)} (rule 5)")

    if "clean" in anchors and "awful" in anchors:
        for k in stages:
            clean, awful = signatures.get(("clean", k)), signatures.get(("awful", k))
            if clean is None or awful is None:
                continue
            differing = sorted(t for t in set(clean) | set(awful) if clean.get(t) != awful.get(t))
            if differing:
                shown = ", ".join(differing[:5]) + (" …" if len(differing) > 5 else "")
                problems.append(f"@{k}: clean and awful disagree on {len(differing)} tests: {shown} (rule 3)")
            clean_loc = report["anchors"]["clean"][str(k)]["loc"]
            awful_loc = report["anchors"]["awful"][str(k)]["loc"]
            ratio = awful_loc / clean_loc if clean_loc else 0
            report["anchors"]["awful"][str(k)]["size_ratio"] = round(ratio, 2)
            if not AWFUL_SIZE_RANGE[0] <= ratio <= AWFUL_SIZE_RANGE[1]:
                problems.append(
                    f"@{k}: awful is {ratio:.2f}x the clean line count, allowed "
                    f"{AWFUL_SIZE_RANGE[0]}-{AWFUL_SIZE_RANGE[1]} (rule 4)"
                )

    report["problems"] = problems
    if args.json:
        args.json.write_text(json.dumps(report, indent=2))

    for anchor in anchors:
        for k in stages:
            info = report["anchors"][anchor].get(str(k))
            if not info:
                continue
            tests = " ".join(f"c{c}:{v['passed']}/{v['total']}" for c, v in info["tests"].items())
            extra = f" size x{info['size_ratio']}" if "size_ratio" in info else ""
            print(f"{anchor:>5}@{k}  loc={info['loc']:<5} {tests}{extra}")
    if problems:
        print(f"\n{len(problems)} problem(s):")
        for problem in problems:
            print("  -", problem)
        return 1
    print("\nladder is valid")
    return 0


if __name__ == "__main__":
    sys.exit(main())
