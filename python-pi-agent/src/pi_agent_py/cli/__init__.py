"""Text Agent CLI built on the public application API.

``pi_agent_py.cli`` is an application package, not part of the stable harness
contract in :mod:`pi_agent_py.api`. Its embedded seams exist for offline
examples and tests; the installed command uses real configuration and
providers.
"""

from .assembly import CliOptions, CliOverrides
from .console import LineReader, PromptToolkitLineReader, ScriptedLineReader
from .entrypoint import (
    EXIT_FAILURE,
    EXIT_INTERRUPTED,
    EXIT_OK,
    EXIT_USAGE,
    CliServices,
    main,
    run_cli,
    run_cli_async,
)

__all__ = [
    "CliOptions",
    "CliOverrides",
    "CliServices",
    "EXIT_FAILURE",
    "EXIT_INTERRUPTED",
    "EXIT_OK",
    "EXIT_USAGE",
    "LineReader",
    "PromptToolkitLineReader",
    "ScriptedLineReader",
    "main",
    "run_cli",
    "run_cli_async",
]