"""Stable CLI failures mapped to process exit codes at the application edge."""

from __future__ import annotations

from ..api import AgentError


class CliError(AgentError):
    """A user-facing CLI failure with an explicit process exit code."""

    exit_code: int = 1


class CliUsageError(CliError):
    """Invalid command line input, including bad session IDs and unknown flags."""

    exit_code = 2


class CliConfigurationError(CliError):
    """Configuration, credential, or profile selection failed before running."""

    exit_code = 2


class CliExecutionError(CliError):
    """Runtime assembly or execution failed after valid input was accepted."""

    exit_code = 1


class CliStorageError(CliError):
    """A session file, lock, or close operation failed."""

    exit_code = 1