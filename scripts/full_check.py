#!/usr/bin/env python3
"""The one check that covers everything (RM-217): lint, types, import layers and every test file.

    python scripts/full_check.py [--workers N] [--output DIR]

Test files are found on disk (``tests/`` and ``evals/tests/``), so a new folder is included
without editing this script. They run in many small processes, a few at a time: one process for
everything can run out of memory. A failure is run once more on its own and reported either way;
any failure makes the exit code 1, also one that passes on its own.
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
#: saved copies of old runs, not active tests
EVIDENCE_DIR = "verification-results"
GROUP_BYTES = 120_000
_COUNTS = re.compile(r"(\d+) (passed|failed|skipped|deselected|errors?|xfailed|xpassed)\b")
_SUMMARY = re.compile(r"^(?:=+ )?(?:\d+ \w+(?:, )?)+ in [\d.]+s.*$", re.MULTILINE)
_COLLECTED = re.compile(r"^collected (\d+) items?(?:.*? (\d+) skipped)?", re.MULTILINE)
_FAILED = re.compile(r"^(?:FAILED|ERROR) (.+?\.py(?:::.+?)?)(?: - .*)?$", re.MULTILINE)


def test_files(root: Path) -> dict[str, list[Path]]:
    """Every active test file, per suite (the two suites have their own conftest)."""
    suites = {
        "tests": root / "tests",
        "evals": root / "evals" / "tests",
        "plan": root / "docs" / "v2" / "data",
    }
    return {
        name: sorted(
            p
            for pattern in ("test_*.py", "*_test.py")
            for p in base.rglob(pattern)
            if EVIDENCE_DIR not in p.relative_to(root).parts
        )
        for name, base in suites.items()
    }


def groups(files: list[Path], limit: int = GROUP_BYTES) -> list[list[Path]]:
    """Files packed into groups of about ``limit`` bytes, neighbours together, largest first."""
    packed: list[list[Path]] = []
    size = limit
    for path in files:
        weight = path.stat().st_size
        if size + weight > limit:
            packed.append([])
            size = 0
        packed[-1].append(path)
        size += weight
    return sorted(packed, key=lambda g: -sum(p.stat().st_size for p in g))


def counts(output: str) -> dict[str, int]:
    """The numbers of pytest's last line; empty when the run ended before writing it."""
    lines = _SUMMARY.findall(output)
    return {name: int(number) for number, name in _COUNTS.findall(lines[-1])} if lines else {}


def lost_tests(output: str) -> int:
    """How many collected tests have no result: a run can stop early and still report success."""
    found = _COLLECTED.search(output)
    if found is None:
        return 0
    expected = int(found[1]) + int(found[2] or 0)
    ran = counts(output)
    return max(0, expected - sum(n for name, n in ran.items() if not name.startswith("error")))


def silent_files(output: str, files: list[str]) -> list[str]:
    """The test files of a run that left no trace in its output: nothing in them was collected
    (a class pytest does not take, a wrong name). Files with ``perf`` tests are not counted."""
    shown = output.replace("\\", "/")
    return [
        name
        for name in files
        if not re.search(rf"{re.escape(name)}[: ]", shown)
        and "pytest.mark.perf" not in (ROOT / name).read_text(encoding="utf-8")
    ]


def untracked_code(root: Path, *, ignored: bool = True) -> list[str]:
    """Files that git ignores (or, with ``ignored=False``, that were never added): they work here
    but are missing from a clean checkout. Python files, and any file of the package itself
    (templates, prompts, migrations)."""
    listed = subprocess.run(
        [
            *("git", "ls-files", "--others", "--exclude-standard"),
            *(["--ignored"] if ignored else []),
            *("--", "*.py", "src/memspine", "tests", ":!*.pyc"),
        ],
        cwd=root,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    ).stdout.splitlines()
    top = ("src/", "tests/", "evals/", "scripts/", "examples/", "docs/")
    return [p for p in listed if p.startswith(top) and EVIDENCE_DIR not in p]


def failures(output: str) -> list[str]:
    """The failed node ids (or files that did not load) named in pytest's summary."""
    return sorted({m.strip().replace("\\", "/") for m in _FAILED.findall(output)})


def _run(command: list[str], log: Path) -> tuple[int, str]:
    # this checkout's source, whatever the interpreter has installed, and no personal test options
    env = {k: v for k, v in os.environ.items() if k != "PYTEST_ADDOPTS"}
    env |= {"PYTHONIOENCODING": "utf-8", "PYTHONPATH": str(ROOT / "src")}
    with log.open("wb") as handle:
        code = subprocess.run(
            command, cwd=ROOT, env=env, stdout=handle, stderr=subprocess.STDOUT, check=False
        ).returncode
    return code, log.read_text(encoding="utf-8", errors="replace")


def _pytest(targets: list[str], log: Path) -> tuple[int, str]:
    flags = ["-p", "no:deepeval", "-p", "no:cacheprovider", "--tb=short", "-rfEs", "-v"]
    return _run([sys.executable, "-m", "pytest", *flags, *targets], log)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workers", type=int, default=max(2, (os.cpu_count() or 4) * 2 // 3))
    parser.add_argument("--output", type=Path, default=None, help="where the logs go")
    args = parser.parse_args()
    out: Path = args.output or Path(tempfile.mkdtemp(prefix="memspine-check-"))
    out.mkdir(parents=True, exist_ok=True)
    started = time.monotonic()
    python = [sys.executable, "-m"]
    checks = {
        "ruff": [*python, "ruff", "check", "--no-cache", "."],
        "format": [*python, "ruff", "format", "--no-cache", "--check", "."],
        "mypy": [*python, "mypy"],
        "tracker": [sys.executable, "scripts/refresh_tracker.py", "--check"],
        "imports": [sys.executable, "scripts/ci_importlinter.py"],
        "skips": [
            *(sys.executable, "scripts/audit_test_skips.py"),
            *("--dispositions", "docs/provider_verification/test-skip-dispositions.json"),
            *("--output", str(out / "skips.json")),
        ],
    }
    found = test_files(ROOT)
    jobs = [(suite, group) for suite, files in found.items() for group in groups(files)]
    jobs.sort(key=lambda job: -sum(p.stat().st_size for p in job[1]))
    broken = [f"git ignores {path}" for path in untracked_code(ROOT)]
    broken += [f"not added to git: {path}" for path in untracked_code(ROOT, ignored=False)]
    broken += [f"no test files found in {suite}" for suite, files in found.items() if not files]
    total: dict[str, int] = {}
    failed: list[str] = []
    with ThreadPoolExecutor(args.workers) as pool:
        static = {n: pool.submit(_run, c, out / f"{n}.txt") for n, c in checks.items()}
        tests = [
            pool.submit(
                _pytest,
                [p.relative_to(ROOT).as_posix() for p in group],
                out / f"{suite}-{number:03}.txt",
            )
            for number, (suite, group) in enumerate(jobs)
        ]
        for name, check in static.items():
            if check.result()[0] != 0:
                broken.append(f"{name}: see {out / f'{name}.txt'}")
        for number, (suite, _) in enumerate(jobs):
            code, text = tests[number].result()
            names = failures(text)
            failed.extend(names)
            ran = counts(text)
            for name, count in ran.items():
                total[name] = total.get(name, 0) + count
            if code not in (0, 1) or not ran or (code == 1 and not names):
                broken.append(f"{suite}-{number:03} did not finish its tests (exit {code})")
            elif code == 0 and lost_tests(text):
                broken.append(f"{suite}-{number:03}: {lost_tests(text)} tests have no result")
            names_run = [p.relative_to(ROOT).as_posix() for p in jobs[number][1]]
            broken += [f"no test ran in {name}" for name in silent_files(text, names_run)]
    files_found = ", ".join(f"{len(files)} files in {suite}" for suite, files in found.items())
    print(f"{files_found}; {len(jobs)} groups; {time.monotonic() - started:.0f}s; logs in {out}")
    print(", ".join(f"{count} {name}" for name, count in sorted(total.items())))
    for number, name in enumerate(failed):
        alone = _pytest([name], out / f"alone-{number:03}.txt")[0]
        print(f"FAILED {name} ({'passes' if alone == 0 else 'fails'} on its own)")
    for line in broken:
        print(f"BROKEN {line}")
    if left_out := total.get("deselected"):
        print(f"not run: {left_out} perf tests (ADR-087; `pytest -m perf`)")
    print("all green" if not failed and not broken else f"{len(failed) + len(broken)} problem(s)")
    return 1 if failed or broken else 0


if __name__ == "__main__":
    sys.exit(main())
