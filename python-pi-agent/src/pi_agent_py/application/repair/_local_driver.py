"""Child entry point for trusted teaching fixtures, invoked with python -I -B."""

import importlib
from collections.abc import Iterator
import json
import os
from pathlib import Path
import sys
from types import TracebackType
from typing import Protocol
import unittest

_ExcInfo = (
    tuple[type[BaseException], BaseException, TracebackType] | tuple[None, None, None]
)


class _RecordingResult(unittest.TextTestResult):
    recorded_failures: list[list[str]]
    case_ids: list[str]

    def startTestRun(self) -> None:
        super().startTestRun()
        self.recorded_failures = []
        self.case_ids = []

    def startTest(self, test: unittest.TestCase) -> None:
        super().startTest(test)
        self.case_ids.append(test.id().removeprefix("tests."))

    def addError(self, test: unittest.TestCase, err: _ExcInfo) -> None:
        super().addError(test, err)
        if err[0] is not None:
            self.recorded_failures.append([test.id(), err[0].__name__])

    def addFailure(self, test: unittest.TestCase, err: _ExcInfo) -> None:
        super().addFailure(test, err)
        if err[0] is not None:
            self.recorded_failures.append([test.id(), err[0].__name__])


class _RecordingRunner(unittest.TextTestRunner):
    def _makeResult(self) -> _RecordingResult:
        return _RecordingResult(self.stream, self.descriptions, self.verbosity)


def _cases(suite: unittest.TestSuite) -> Iterator[unittest.TestCase]:
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            yield from _cases(item)
        elif isinstance(item, unittest.TestCase):
            yield item


def run_unittest(target: str) -> int:
    loader = unittest.TestLoader()
    pattern = target.split(".")[0] + ".py" if target else "test_*.py"
    suite = loader.discover("tests", pattern=pattern)
    if target and not loader.errors:
        # A missing test is invalid evidence, not an import failure.
        suite = unittest.TestSuite(
            case for case in _cases(suite) if case.id() == target
        )
    result = _RecordingRunner(verbosity=2).run(suite)
    assert isinstance(result, _RecordingResult)
    payload = {
        "ran": result.testsRun,
        "case_ids": result.case_ids,
        "skipped": len(result.skipped),
        "failures": result.recorded_failures,
        "invalid": bool(result.expectedFailures or result.unexpectedSuccesses),
        "collection_failed": bool(loader.errors),
    }
    Path("result.json").write_text(json.dumps(payload), encoding="utf-8")
    return 0 if result.wasSuccessful() else 1


class _Report(Protocol):
    nodeid: str
    when: str
    skipped: bool
    failed: bool


class _ExceptionInfo(Protocol):
    value: BaseException


class _Call(Protocol):
    excinfo: _ExceptionInfo | None


def _case_id(nodeid: str) -> str:
    module, _, name = nodeid.partition("::")
    return ".".join((Path(module).stem, name.replace("::", ".")))


class _PytestRecorder:
    """Use live exception objects, never JUnit message strings or tracebacks."""

    def __init__(self) -> None:
        self.case_ids: list[str] = []
        self.failures: list[tuple[str, str]] = []
        self.skipped = 0
        self.invalid = False
        self.collection_failed = False

    def pytest_collectreport(self, report: _Report) -> None:
        self.collection_failed |= report.failed

    def pytest_runtest_logreport(self, report: _Report) -> None:
        if report.when == "call" or (report.when == "setup" and report.skipped):
            self.case_ids.append(_case_id(report.nodeid))
        if report.skipped:
            self.skipped += 1
        if hasattr(report, "wasxfail") or (report.failed and report.when != "call"):
            self.invalid = True

    def pytest_exception_interact(self, call: _Call, report: _Report) -> None:
        if call.excinfo is not None and getattr(report, "when", None) == "call":
            self.failures.append(
                (_case_id(report.nodeid), type(call.excinfo.value).__name__)
            )


def run_pytest(target: str) -> int:
    pytest = importlib.import_module("pytest")
    selection = "tests"
    if target:
        module, cls, method = target.split(".")
        selection = f"tests/{module}.py::{cls}::{method}"
    recorder = _PytestRecorder()
    code = pytest.main(["-p", "no:cacheprovider", selection], plugins=[recorder])
    payload = {
        "ran": len(recorder.case_ids),
        "case_ids": recorder.case_ids,
        "skipped": recorder.skipped,
        "failures": recorder.failures,
        "invalid": recorder.invalid,
        "collection_failed": recorder.collection_failed,
    }
    Path("result.json").write_text(json.dumps(payload), encoding="utf-8")
    return int(code)


def main() -> int:
    root, framework, target = sys.argv[1:]
    os.chdir(root)
    sys.path.insert(0, str(Path("src").resolve()))
    if framework == "unittest":
        return run_unittest(target)
    return run_pytest(target)


if __name__ == "__main__":
    raise SystemExit(main())
