"""Child entry point for trusted teaching fixtures, invoked with python -I -B."""

import importlib
import json
import os
from pathlib import Path
import sys
from types import TracebackType
import unittest

_ExcInfo = (
    tuple[type[BaseException], BaseException, TracebackType]
    | tuple[None, None, None]
)


class _RecordingResult(unittest.TextTestResult):
    recorded_failures: list[list[str]]

    def startTestRun(self) -> None:
        super().startTestRun()
        self.recorded_failures = []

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


def run_unittest(pattern: str) -> int:
    suite = unittest.defaultTestLoader.discover("tests", pattern=pattern)
    result = _RecordingRunner(verbosity=2).run(suite)
    assert isinstance(result, _RecordingResult)
    payload = {
        "ran": result.testsRun,
        "skipped": len(result.skipped),
        "failures": result.recorded_failures,
        "invalid": bool(result.expectedFailures or result.unexpectedSuccesses),
    }
    Path("result.json").write_text(json.dumps(payload), encoding="utf-8")
    return 0 if result.wasSuccessful() else 1


def main() -> int:
    root, framework, phase = sys.argv[1:]
    os.chdir(root)
    sys.path.insert(0, str(Path("src").resolve()))
    baseline = phase == "reproduce"
    if framework == "unittest":
        return run_unittest("test_parser.py" if baseline else "test_*.py")
    pytest = importlib.import_module("pytest")
    return int(
        pytest.main(
            [
                "-p",
                "no:cacheprovider",
                "--junitxml=result.xml",
                "tests/test_parser.py" if baseline else "tests",
            ]
        )
    )


if __name__ == "__main__":
    raise SystemExit(main())
