#!/usr/bin/env python3
"""The one check that covers everything (RM-217): lint, types and every test file.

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
#: pytest exit codes of a run that finished: passed, failed, nothing selected
FINISHED = (0, 1, 5)
_FAILED = re.compile(r"^(?:FAILED|ERROR) (.+?\.py(?:::.+?)?)(?: - .*)?$", re.MULTILINE)


def test_files(root: Path) -> dict[str, list[Path]]:
    """Every active test file, per suite (the two suites have their own conftest)."""
    suites = {"tests": root / "tests", "evals": root / "evals" / "tests"}
    return {
        name: sorted(
            p for p in base.rglob("test_*.py") if EVIDENCE_DIR not in p.relative_to(root).parts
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


def failures(output: str) -> list[str]:
    """The failed node ids (or files that did not load) named in pytest's summary."""
    return sorted({m.strip().replace("\\", "/") for m in _FAILED.findall(output)})


def _run(command: list[str], log: Path) -> tuple[int, str]:
    env = {**os.environ, "PYTHONIOENCODING": "utf-8"}
    with log.open("wb") as handle:
        code = subprocess.run(
            command, cwd=ROOT, env=env, stdout=handle, stderr=subprocess.STDOUT, check=False
        ).returncode
    return code, log.read_text(encoding="utf-8", errors="replace")


def _pytest(targets: list[str], log: Path) -> tuple[int, str]:
    flags = ["-q", "-p", "no:deepeval", "-p", "no:cacheprovider", "--tb=short", "-rfE"]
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
        "ruff": [*python, "ruff", "check", "."],
        "format": [*python, "ruff", "format", "--check", "."],
        "mypy": [*python, "mypy"],
        "tracker": [sys.executable, "scripts/refresh_tracker.py", "--check"],
    }
    found = test_files(ROOT)
    jobs = [(suite, group) for suite, files in found.items() for group in groups(files)]
    jobs.sort(key=lambda job: -sum(p.stat().st_size for p in job[1]))
    broken: list[str] = []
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
            if code not in FINISHED or (code == 1 and not names):
                broken.append(f"{suite}-{number:03} stopped early (exit {code})")
    counts = ", ".join(f"{len(files)} files in {suite}" for suite, files in found.items())
    print(f"{counts}; {len(jobs)} groups; {time.monotonic() - started:.0f}s; logs in {out}")
    for number, name in enumerate(failed):
        alone = _pytest([name], out / f"alone-{number:03}.txt")[0]
        print(f"FAILED {name} ({'passes' if alone == 0 else 'fails'} on its own)")
    for line in broken:
        print(f"BROKEN {line}")
    print("all green" if not failed and not broken else f"{len(failed) + len(broken)} problem(s)")
    return 1 if failed or broken else 0


if __name__ == "__main__":
    sys.exit(main())
