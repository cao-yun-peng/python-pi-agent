"""Child entry point for trusted teaching fixtures, invoked with python -I -B."""

import importlib
import json
import os
from pathlib import Path
import sys
import unittest


def run_unittest(pattern: str) -> int:
    suite = unittest.defaultTestLoader.discover("tests", pattern=pattern)
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    failed = [
        [case.id(), trace.strip().splitlines()[-1].split(":", 1)[0]]
        for case, trace in result.failures + result.errors
    ]
    payload = {
        "ran": result.testsRun,
        "skipped": len(result.skipped),
        "failures": failed,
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
