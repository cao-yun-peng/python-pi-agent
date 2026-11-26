"""Subprocess helper for the CLI sidecar-lock contention test."""

from __future__ import annotations

import sys
from pathlib import Path

from pi_agent_py.cli.sessions import SessionFileLock


def main() -> int:
    lock = SessionFileLock(Path(sys.argv[1]))
    lock.acquire()
    print("locked", flush=True)
    try:
        sys.stdin.readline()
    finally:
        lock.release()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())