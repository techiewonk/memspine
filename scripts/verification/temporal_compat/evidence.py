"""Pure offline evidence checks for the exact Temporal gate."""

from __future__ import annotations

import hashlib
import pathlib
import sys
import traceback
import xml.etree.ElementTree as ET
from collections.abc import Mapping
from typing import Any, cast

EXPECTED_TESTS = {
    "test_temporal_engine_cycle_persists_across_engine_reopen",
    "test_temporal_engine_outbox_activity_drains_reopened_namespace",
}


class EvidenceError(RuntimeError):
    def __init__(self, message: str, *, diagnostic: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.diagnostic = diagnostic


def returned_run_ids(handle: Any) -> tuple[str, str | None, str | None]:
    """Temporal start handles carry result/first IDs, unlike retrieved handles."""
    result = getattr(handle, "result_run_id", None)
    first = getattr(handle, "first_execution_run_id", None)
    for label, value in (("result_run_id", result), ("first_execution_run_id", first)):
        if value is not None and (not isinstance(value, str) or not value):
            raise EvidenceError(f"Temporal returned invalid {label}")
    if not result and not first:
        raise EvidenceError("Temporal start handle returned no exact run ID")
    return cast(str, result or first), cast(str | None, result), cast(str | None, first)


def exception_chain(exc: BaseException) -> list[dict[str, Any]]:
    """Capture masked causes by type and source location, never payload text."""
    chain: list[dict[str, Any]] = []
    seen: set[int] = set()
    while id(exc) not in seen and len(chain) < 8:
        seen.add(id(exc))
        frames = traceback.extract_tb(exc.__traceback__)
        frame = next(
            (
                f
                for f in reversed(frames)
                if f.filename.endswith("test_temporal_resonate_recovery.py")
            ),
            frames[-1] if frames else None,
        )
        chain.append(
            {
                "type": type(exc).__name__,
                "module": type(exc).__module__,
                "source": None
                if frame is None
                else {
                    "file": pathlib.Path(frame.filename).name,
                    "line": frame.lineno,
                    "function": frame.name,
                },
            }
        )
        if exc.__context__ is None:
            break
        exc = exc.__context__
    return chain


def digest(path: pathlib.Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def memspine_wrong_origins(
    root: pathlib.Path, modules: dict[str, Any] | None = None
) -> dict[str, str]:
    root = root.resolve()
    source = (root / "src" / "memspine").resolve()
    observed = sys.modules if modules is None else modules
    wrong = {}
    for name, module in tuple(observed.items()):
        if name != "memspine" and not name.startswith("memspine."):
            continue
        origin = getattr(module, "__file__", None)
        if not origin:
            wrong[name] = "<no __file__>"
            continue
        try:
            raw = pathlib.Path(origin)
            if not raw.is_absolute():
                wrong[name] = "<relative __file__>"
                continue
            path = raw.resolve()
            path.relative_to(source)
            if not path.is_file():
                wrong[name] = str(path) + " <missing>"
        except (ValueError, OSError, TypeError):
            wrong[name] = str(origin)
    return dict(sorted(wrong.items()))


class Imports:
    def __init__(self, root: pathlib.Path):
        self.root = root.resolve()
        self.modules: dict[str, dict[str, str]] = {}
        self.missing: dict[str, str] = {}
        self.wrong_origins: dict[str, str] = {}
        self.snapshots = 0

    def snapshot(
        self,
        modules: Mapping[str, Any] | None = None,
        *,
        delegated_names: frozenset[str] = frozenset(),
        delegated_prefixes: tuple[str, ...] = (),
    ) -> None:
        self.snapshots += 1
        observed = sys.modules if modules is None else modules
        self.wrong_origins.update(memspine_wrong_origins(self.root, dict(observed)))
        for name, module in tuple(observed.items()):
            if name in delegated_names or any(
                name == prefix or name.startswith(prefix + ".") for prefix in delegated_prefixes
            ):
                continue
            if name in self.modules:
                continue
            origin = getattr(module, "__file__", None)
            owned_name = name == "memspine" or name.startswith("memspine.")
            if origin is None:
                if owned_name:
                    self.wrong_origins[name] = "<no __file__>"
                continue
            try:
                raw = pathlib.Path(origin)
                if not raw.is_absolute():
                    if owned_name:
                        self.wrong_origins[name] = "<relative __file__>"
                    continue
                target = raw.resolve()
                relative = target.relative_to(self.root).as_posix()
            except (ValueError, OSError, TypeError):
                if owned_name:
                    self.wrong_origins[name] = "<foreign or invalid __file__>"
                continue
            if target.is_file():
                self.modules[name] = {"path": relative, "sha256": digest(target)}
            else:
                self.missing[name] = relative
        if self.wrong_origins:
            raise EvidenceError(
                "candidate-owned module origin differs",
                diagnostic={
                    "reason": "wrong_origin",
                    "modules": [
                        {"name": name, "origin": origin}
                        for name, origin in sorted(self.wrong_origins.items())
                    ],
                },
            )

    def pytest_runtest_setup(self, item: Any) -> None:
        self.snapshot()

    def pytest_runtest_teardown(self, item: Any, nextitem: Any) -> None:
        self.snapshot()

    def pytest_sessionfinish(self, session: Any, exitstatus: Any) -> None:
        self.snapshot()


def verify_imports(
    imports: Imports, before: dict[str, dict[str, Any]], after: dict[str, dict[str, Any]]
) -> dict[str, Any]:
    if imports.wrong_origins:
        raise EvidenceError(
            "wrong-origin candidate modules",
            diagnostic={
                "reason": "wrong_origin",
                "modules": [
                    {"name": name, "origin": origin}
                    for name, origin in sorted(imports.wrong_origins.items())
                ],
            },
        )
    if imports.missing:
        raise EvidenceError(
            "candidate module file disappeared",
            diagnostic={
                "reason": "missing_file",
                "modules": [
                    {"name": name, "path": path} for name, path in sorted(imports.missing.items())
                ],
            },
        )
    count = 0
    for name, entry in imports.modules.items():
        rel = entry["path"]
        recorded = entry["sha256"]
        target = imports.root / rel
        if (
            rel not in before
            or rel not in after
            or before[rel]["sha256"] != recorded
            or after[rel]["sha256"] != recorded
            or not target.is_file()
            or digest(target) != recorded
        ):
            raise EvidenceError(
                "actual imported module hash differs from raw before/after",
                diagnostic={
                    "reason": "hash_or_inventory_mismatch",
                    "modules": [{"name": name, "path": rel}],
                },
            )
        if name == "memspine" or name.startswith("memspine."):
            count += 1
            if not rel.startswith("src/memspine/"):
                raise EvidenceError(
                    "wrong memspine import path",
                    diagnostic={
                        "reason": "wrong_memspine_path",
                        "modules": [{"name": name, "path": rel}],
                    },
                )
    if count == 0:
        raise EvidenceError(
            "zero actual memspine imports",
            diagnostic={"reason": "zero_memspine_imports", "modules": []},
        )
    return {
        "actual_own_modules": len(imports.modules),
        "actual_memspine_modules": count,
        "hashes_match_raw_before_after": True,
    }


def validate_junit(path: pathlib.Path) -> dict[str, Any]:
    if not path.is_file():
        raise EvidenceError("JUnit XML missing")
    root = ET.parse(path).getroot()
    suites = [root] if root.tag == "testsuite" else list(root.findall("testsuite"))
    cases = [case for suite in suites for case in suite.findall("testcase")]
    names = {case.attrib.get("name") for case in cases}
    if len(cases) != 2 or names != EXPECTED_TESTS:
        raise EvidenceError(
            f"JUnit cases are not exactly the two selected identities: {sorted(str(n) for n in names)}"
        )
    if any(
        not case.attrib.get("classname", "").endswith("test_temporal_resonate_recovery")
        for case in cases
    ):
        raise EvidenceError("JUnit case comes from another module")
    counts = {
        key: sum(int(suite.attrib.get(key, 0)) for suite in suites)
        for key in ("tests", "failures", "errors", "skipped")
    }
    if counts != {"tests": 2, "failures": 0, "errors": 0, "skipped": 0} or any(
        any(case.find(tag) is not None for tag in ("failure", "error", "skipped")) for case in cases
    ):
        raise EvidenceError(f"JUnit did not show exactly two passing cases: {counts}")
    return {
        "identities": sorted(EXPECTED_TESTS),
        "tests": 2,
        "passed": 2,
        "failures": 0,
        "errors": 0,
        "skipped": 0,
    }
