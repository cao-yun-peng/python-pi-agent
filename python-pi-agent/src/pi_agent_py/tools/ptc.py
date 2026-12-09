"""Programmatic Tool Calling (PTC) for read-only batch exploration and filtering.

Allows the model to run a small, bounded Python script that loops over
read-only workspace helpers (``read_file``, ``grep``, ``find_files``,
``list_dir``) and returns only concise aggregated findings to the main context.
This eliminates raw intermediate tool dumps from durable history and keeps
KV-cache prefixes small and stable.
"""

from __future__ import annotations

import ast
import asyncio
import fnmatch
import io
import json
import math
import re
import shlex
from collections.abc import Mapping
from contextlib import redirect_stdout
from dataclasses import dataclass
from pathlib import PurePosixPath
from types import MappingProxyType
from typing import Literal, Protocol

from ..domain import (
    JSONObject,
    SandboxProcessRequest,
    ShellExecRequest,
    ToolDefinition,
    ToolExecutionContext,
    ToolOutput,
)
from ..errors import SandboxTimeoutError, SandboxUnavailableError
from ..ports import ProcessSandbox, ShellExecutor

_ALLOWED_IMPORTS = frozenset({
    "collections",
    "functools",
    "itertools",
    "json",
    "math",
    "re",
    "statistics",
})
_FORBIDDEN_CALLS = frozenset({
    "__import__",
    "breakpoint",
    "compile",
    "delattr",
    "eval",
    "exec",
    "getattr",
    "globals",
    "input",
    "locals",
    "open",
    "setattr",
    "vars",
})


@dataclass(frozen=True, slots=True)
class PtcLimits:
    """Hard resource and output ceilings for one PTC script invocation."""

    timeout_seconds: float = 15.0
    max_script_bytes: int = 16_384
    max_output_chars: int = 8_000
    max_tool_calls: int = 32

    def __post_init__(self) -> None:
        if (
            isinstance(self.timeout_seconds, bool)
            or not isinstance(self.timeout_seconds, (int, float))
            or not math.isfinite(self.timeout_seconds)
            or self.timeout_seconds <= 0.0
        ):
            raise ValueError("timeout_seconds must be positive and finite")
        if type(self.max_script_bytes) is not int or self.max_script_bytes <= 0:
            raise ValueError("max_script_bytes must be a positive integer")
        if type(self.max_output_chars) is not int or self.max_output_chars <= 0:
            raise ValueError("max_output_chars must be a positive integer")
        if type(self.max_tool_calls) is not int or self.max_tool_calls <= 0:
            raise ValueError("max_tool_calls must be a positive integer")


@dataclass(frozen=True, slots=True)
class PtcExecutionResult:
    """Structured outcome returned by a PtcExecutor provider."""

    output: str
    truncated: bool
    tool_calls_executed: int
    exit_code: int
    enforcement: Literal["full", "restricted_inprocess", "container_shell"]
    timed_out: bool = False
    error_type: str | None = None


class PtcExecutor(Protocol):
    """Port for executing one validated read-only PTC script."""

    async def execute(
        self,
        script: str,
        *,
        limits: PtcLimits,
    ) -> PtcExecutionResult: ...


def validate_ptc_script(script: str, *, max_script_bytes: int = 16_384) -> ast.Module:
    """Parse and validate a PTC script against read-only AST safety rules."""
    if not isinstance(script, str) or not script.strip():
        raise ValueError("script must be a non-empty string")
    if len(script.encode("utf-8")) > max_script_bytes:
        raise ValueError(f"script exceeds {max_script_bytes} byte limit")
    try:
        tree = ast.parse(script, filename="ptc_script.py", mode="exec")
    except SyntaxError as error:
        raise ValueError(f"SyntaxError: {error.msg} (line {error.lineno})") from error

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".", 1)[0]
                if root not in _ALLOWED_IMPORTS:
                    raise ValueError(f"import '{alias.name}' is not allowed in read-only PTC")
        elif isinstance(node, ast.ImportFrom):
            if node.level != 0 or not node.module:
                raise ValueError("relative imports are not allowed in read-only PTC")
            root = node.module.split(".", 1)[0]
            if root not in _ALLOWED_IMPORTS:
                raise ValueError(f"import from '{node.module}' is not allowed in read-only PTC")
        elif isinstance(node, ast.Attribute):
            if node.attr.startswith("__") and node.attr.endswith("__"):
                raise ValueError(f"dunder attribute '{node.attr}' is not allowed in read-only PTC")
        elif isinstance(node, ast.Name):
            if node.id.startswith("__") and node.id.endswith("__"):
                raise ValueError(f"dunder name '{node.id}' is not allowed in read-only PTC")
        elif isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name) and node.func.id in _FORBIDDEN_CALLS:
                raise ValueError(f"builtin '{node.func.id}' is not allowed in read-only PTC")
    return tree


def _normalize_rel_path(raw: str) -> str:
    if not isinstance(raw, str) or "\\" in raw:
        raise ValueError("path must be a POSIX relative path")
    pure = PurePosixPath(raw)
    if pure.is_absolute() or ".." in pure.parts:
        raise ValueError("path must stay inside workspace")
    cleaned = pure.as_posix()
    return "" if cleaned == "." else cleaned


def _safe_builtins() -> dict[str, object]:
    import builtins

    allowed_names = (
        "abs", "all", "any", "bool", "dict", "enumerate", "filter", "float",
        "frozenset", "int", "isinstance", "len", "list", "map", "max", "min",
        "print", "range", "reversed", "round", "set", "sorted", "str", "sum",
        "tuple", "zip", "Exception", "ValueError", "KeyError", "IndexError",
        "TypeError",
    )
    safe: dict[str, object] = {name: getattr(builtins, name) for name in allowed_names}

    def _restricted_import(name: str, globals_=None, locals_=None, fromlist=(), level=0):
        if level != 0 or name.split(".", 1)[0] not in _ALLOWED_IMPORTS:
            raise ImportError(f"import '{name}' is not allowed in read-only PTC")
        return __import__(name, globals_, locals_, fromlist, level)

    safe["__import__"] = _restricted_import
    return safe


class InMemoryPtcExecutor:
    """Deterministic offline PtcExecutor backed by an immutable in-memory workspace."""

    def __init__(self, files: Mapping[str, str]) -> None:
        normalized: dict[str, str] = {}
        for path, content in files.items():
            key = _normalize_rel_path(path)
            if not key:
                raise ValueError("workspace file path must not be empty")
            normalized[key] = content
        self._files: Mapping[str, str] = MappingProxyType(normalized)

    async def execute(
        self,
        script: str,
        *,
        limits: PtcLimits,
    ) -> PtcExecutionResult:
        tree = validate_ptc_script(script, max_script_bytes=limits.max_script_bytes)
        calls = 0

        def _count_call() -> None:
            nonlocal calls
            calls += 1
            if calls > limits.max_tool_calls:
                raise RuntimeError(f"exceeded max_tool_calls ({limits.max_tool_calls})")

        def read_file(path: str, start_line: int = 1, end_line: int | None = None) -> str:
            _count_call()
            key = _normalize_rel_path(path)
            if key not in self._files:
                raise FileNotFoundError(f"file not found: {key}")
            lines = self._files[key].splitlines()
            start = max(1, int(start_line))
            stop = len(lines) if end_line is None else min(len(lines), int(end_line))
            return "\n".join(f"{idx}: {lines[idx - 1]}" for idx in range(start, stop + 1))

        def list_dir(prefix: str = "") -> list[str]:
            _count_call()
            norm = _normalize_rel_path(prefix)
            lead = f"{norm}/" if norm else ""
            entries: set[str] = set()
            for key in self._files:
                if lead and not key.startswith(lead):
                    continue
                rest = key[len(lead):]
                entries.add(rest.split("/", 1)[0])
            return sorted(entries)

        def find_files(pattern: str = "*") -> list[str]:
            _count_call()
            return sorted(
                key for key in self._files
                if fnmatch.fnmatch(key, pattern) or fnmatch.fnmatch(PurePosixPath(key).name, pattern)
            )

        def grep(pattern: str, path_glob: str = "*", max_matches: int = 100) -> list[dict[str, object]]:
            _count_call()
            regex = re.compile(pattern)
            matches: list[dict[str, object]] = []
            for key in sorted(self._files):
                if not (fnmatch.fnmatch(key, path_glob) or fnmatch.fnmatch(PurePosixPath(key).name, path_glob)):
                    continue
                for line_no, line in enumerate(self._files[key].splitlines(), start=1):
                    if regex.search(line):
                        matches.append({"path": key, "line": line_no, "text": line})
                        if len(matches) >= max_matches:
                            return matches
            return matches

        def _run_sync() -> tuple[str, int, str | None]:
            buf = io.StringIO()
            env: dict[str, object] = {
                "__builtins__": _safe_builtins(),
                "read_file": read_file,
                "list_dir": list_dir,
                "find_files": find_files,
                "grep": grep,
            }
            try:
                with redirect_stdout(buf):
                    exec(compile(tree, "ptc_script.py", "exec"), env, env)
                out = buf.getvalue()
                if not out and "result" in env:
                    out = json.dumps(env["result"], ensure_ascii=False, sort_keys=True)
                return out, 0, None
            except Exception as error:
                partial = buf.getvalue()
                msg = f"{type(error).__name__}: {error}"
                return (f"{partial}\n{msg}".strip() if partial else msg), 1, type(error).__name__

        try:
            async with asyncio.timeout(limits.timeout_seconds):
                raw_out, exit_code, error_type = await asyncio.to_thread(_run_sync)
        except TimeoutError:
            return PtcExecutionResult(
                output=f"PTC script timed out after {limits.timeout_seconds}s.",
                truncated=False,
                tool_calls_executed=calls,
                exit_code=124,
                enforcement="restricted_inprocess",
                timed_out=True,
                error_type="TimeoutError",
            )

        truncated = len(raw_out) > limits.max_output_chars
        bounded = raw_out[: limits.max_output_chars]
        return PtcExecutionResult(
            output=bounded,
            truncated=truncated,
            tool_calls_executed=calls,
            exit_code=exit_code,
            enforcement="restricted_inprocess",
            error_type=error_type,
        )


_CONTAINER_PTC_RUNNER = r'''
import builtins, fnmatch, io, json, pathlib, re, sys
from contextlib import redirect_stdout

root = pathlib.Path(sys.argv[1]).resolve()
payload = json.loads(sys.argv[2])
script = payload["script"]
max_calls = int(payload["max_tool_calls"])
max_output = int(payload["max_output_chars"])
allowed_imports = {"collections", "functools", "itertools", "json", "math", "re", "statistics"}
calls = 0

def _count():
    global calls
    calls += 1
    if calls > max_calls:
        raise RuntimeError(f"exceeded max_tool_calls ({max_calls})")

def _resolve_file(rel):
    if not isinstance(rel, str) or "\\" in rel:
        raise ValueError("path must be a POSIX relative path")
    pure = pathlib.PurePosixPath(rel)
    if pure.is_absolute() or ".." in pure.parts:
        raise ValueError("path must stay inside workspace")
    target = (root / str(pure)).resolve(strict=True)
    if not target.is_relative_to(root):
        raise ValueError("path escapes workspace")
    return target

def read_file(path, start_line=1, end_line=None):
    _count()
    target = _resolve_file(path)
    if not target.is_file():
        raise FileNotFoundError(f"not a file: {path}")
    lines = target.read_text(encoding="utf-8", errors="replace").splitlines()
    start = max(1, int(start_line))
    stop = len(lines) if end_line is None else min(len(lines), int(end_line))
    return "\n".join(f"{i}: {lines[i - 1]}" for i in range(start, stop + 1))

def list_dir(prefix=""):
    _count()
    target = root if not prefix or prefix == "." else _resolve_file(prefix)
    if not target.is_dir():
        raise NotADirectoryError(f"not a directory: {prefix}")
    return sorted(p.name for p in target.iterdir() if p.name != ".git")

def find_files(pattern="*"):
    _count()
    out = []
    for p in sorted(root.rglob("*")):
        if ".git" in p.parts or not p.is_file():
            continue
        rel = p.relative_to(root).as_posix()
        if fnmatch.fnmatch(rel, pattern) or fnmatch.fnmatch(p.name, pattern):
            out.append(rel)
    return out

def grep(pattern, path_glob="*", max_matches=100):
    _count()
    regex = re.compile(pattern)
    matches = []
    for p in sorted(root.rglob("*")):
        if ".git" in p.parts or not p.is_file():
            continue
        rel = p.relative_to(root).as_posix()
        if not (fnmatch.fnmatch(rel, path_glob) or fnmatch.fnmatch(p.name, path_glob)):
            continue
        if p.stat().st_size > 1_000_000:
            continue
        for idx, line in enumerate(p.read_text(encoding="utf-8", errors="replace").splitlines(), start=1):
            if regex.search(line):
                matches.append({"path": rel, "line": idx, "text": line})
                if len(matches) >= max_matches:
                    return matches
    return matches

safe_names = (
    "abs", "all", "any", "bool", "dict", "enumerate", "filter", "float",
    "frozenset", "int", "isinstance", "len", "list", "map", "max", "min",
    "print", "range", "reversed", "round", "set", "sorted", "str", "sum",
    "tuple", "zip", "Exception", "ValueError", "KeyError", "IndexError", "TypeError",
)
safe_b = {n: getattr(builtins, n) for n in safe_names}
def _imp(name, g=None, l=None, fl=(), lvl=0):
    if lvl != 0 or name.split(".", 1)[0] not in allowed_imports:
        raise ImportError(f"import '{name}' is not allowed in read-only PTC")
    return __import__(name, g, l, fl, lvl)
safe_b["__import__"] = _imp

buf = io.StringIO()
env = {"__builtins__": safe_b, "read_file": read_file, "list_dir": list_dir, "find_files": find_files, "grep": grep}
exit_code = 0
error_type = None
try:
    with redirect_stdout(buf):
        exec(compile(script, "ptc_script.py", "exec"), env, env)
    out = buf.getvalue()
    if not out and "result" in env:
        out = json.dumps(env["result"], ensure_ascii=False, sort_keys=True)
except Exception as err:
    exit_code = 1
    error_type = type(err).__name__
    partial = buf.getvalue()
    msg = f"{error_type}: {err}"
    out = f"{partial}\n{msg}".strip() if partial else msg

truncated = len(out) > max_output
print("_PI_PTC_RESULT_" + json.dumps({
    "output": out[:max_output],
    "truncated": truncated,
    "tool_calls_executed": calls,
    "exit_code": exit_code,
    "error_type": error_type,
}, ensure_ascii=False))
sys.exit(exit_code)
'''


def _parse_runner_output(
    stdout: str,
    stderr: str,
    exit_code: int,
    *,
    enforcement: Literal["full", "container_shell"],
    max_output_chars: int,
) -> PtcExecutionResult:
    for line in reversed(stdout.splitlines()):
        if line.startswith("_PI_PTC_RESULT_"):
            try:
                record = json.loads(line.removeprefix("_PI_PTC_RESULT_"))
                if isinstance(record, dict):
                    raw_out = str(record.get("output", ""))
                    truncated = bool(record.get("truncated", False)) or len(raw_out) > max_output_chars
                    return PtcExecutionResult(
                        output=raw_out[:max_output_chars],
                        truncated=truncated,
                        tool_calls_executed=int(record.get("tool_calls_executed", 0)),
                        exit_code=int(record.get("exit_code", exit_code)),
                        enforcement=enforcement,
                        error_type=(
                            str(record["error_type"])
                            if isinstance(record.get("error_type"), str)
                            else None
                        ),
                    )
            except (ValueError, TypeError):
                break
    combined = (stdout + ("\n" + stderr if stderr else "")).strip()
    return PtcExecutionResult(
        output=combined[:max_output_chars] or "(no output)",
        truncated=len(combined) > max_output_chars,
        tool_calls_executed=0,
        exit_code=exit_code if exit_code != 0 else 1,
        enforcement=enforcement,
        error_type="RunnerProtocolError",
    )


class ProcessSandboxPtcExecutor:
    """Runs validated read-only PTC scripts inside a ProcessSandbox with mode='read-only'."""

    def __init__(
        self,
        sandbox: ProcessSandbox,
        *,
        workspace_root: str = "/workspace",
        python_executable: str = "python3",
        require_full_enforcement: bool = True,
    ) -> None:
        self._sandbox = sandbox
        self._workspace_root = workspace_root
        self._python_executable = python_executable
        self._require_full_enforcement = require_full_enforcement

    async def execute(
        self,
        script: str,
        *,
        limits: PtcLimits,
    ) -> PtcExecutionResult:
        validate_ptc_script(script, max_script_bytes=limits.max_script_bytes)
        payload = json.dumps({
            "script": script,
            "max_tool_calls": limits.max_tool_calls,
            "max_output_chars": limits.max_output_chars,
        })
        try:
            result = await self._sandbox.run(
                SandboxProcessRequest(
                    argv=(
                        self._python_executable,
                        "-I",
                        "-c",
                        _CONTAINER_PTC_RUNNER,
                        self._workspace_root,
                        payload,
                    ),
                    mode="read-only",
                    timeout_seconds=limits.timeout_seconds,
                )
            )
        except SandboxTimeoutError:
            return PtcExecutionResult(
                output=f"PTC script timed out after {limits.timeout_seconds}s.",
                truncated=False,
                tool_calls_executed=0,
                exit_code=124,
                enforcement="full",
                timed_out=True,
                error_type="SandboxTimeoutError",
            )
        if self._require_full_enforcement and result.enforcement != "full":
            raise SandboxUnavailableError(
                "process sandbox reported only partial enforcement for PTC"
            )
        return _parse_runner_output(
            result.stdout,
            result.stderr,
            result.exit_code,
            enforcement="full",
            max_output_chars=limits.max_output_chars,
        )


class ShellPtcExecutor:
    """Runs validated read-only PTC scripts inside an evaluation container ShellExecutor."""

    def __init__(
        self,
        executor: ShellExecutor,
        *,
        workspace_root: str = "/testbed",
        python_executable: str = "python",
    ) -> None:
        self._executor = executor
        self._workspace_root = workspace_root
        self._python_executable = python_executable

    async def execute(
        self,
        script: str,
        *,
        limits: PtcLimits,
    ) -> PtcExecutionResult:
        validate_ptc_script(script, max_script_bytes=limits.max_script_bytes)
        payload = json.dumps({
            "script": script,
            "max_tool_calls": limits.max_tool_calls,
            "max_output_chars": limits.max_output_chars,
        })
        command = (
            f"{shlex.quote(self._python_executable)} -I -c "
            f"{shlex.quote(_CONTAINER_PTC_RUNNER)} "
            f"{shlex.quote(self._workspace_root)} "
            f"{shlex.quote(payload)}"
        )
        spec = self._executor.resolve(
            ShellExecRequest(command, timeout_seconds=limits.timeout_seconds)
        )
        result = await self._executor.execute(spec)
        if result.timed_out:
            return PtcExecutionResult(
                output=f"PTC script timed out after {limits.timeout_seconds}s.",
                truncated=False,
                tool_calls_executed=0,
                exit_code=124,
                enforcement="container_shell",
                timed_out=True,
                error_type="TimeoutError",
            )
        return _parse_runner_output(
            result.stdout.text,
            result.stderr.text,
            result.exit_code if result.exit_code is not None else 1,
            enforcement="container_shell",
            max_output_chars=limits.max_output_chars,
        )


class PtcScriptTool:
    """Model-facing read-only Programmatic Tool Calling tool."""

    def __init__(
        self,
        executor: PtcExecutor,
        *,
        limits: PtcLimits | None = None,
        name: str = "ptc_run",
        requires_approval: bool = False,
    ) -> None:
        if not isinstance(name, str) or not name.strip():
            raise ValueError("tool name must be a non-empty string")
        self._executor = executor
        self._limits = limits or PtcLimits()
        self._definition = ToolDefinition(
            name=name,
            description=(
                "Run a bounded read-only Python script with helpers "
                "read_file(path, start_line=1, end_line=None), list_dir(prefix=''), "
                "find_files(pattern='*'), and grep(pattern, path_glob='*', max_matches=100). "
                "Filter and aggregate in code and print only concise findings."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "script": {"type": "string"},
                    "timeout_seconds": {"type": "number"},
                },
                "required": ["script"],
                "additionalProperties": False,
            },
            side_effects="read",
            requires_approval=requires_approval,
            retry_safe=True,
            replay_safe=True,
        )

    @property
    def definition(self) -> ToolDefinition:
        return self._definition

    async def execute(
        self,
        arguments: JSONObject,
        context: ToolExecutionContext,
    ) -> ToolOutput:
        del context
        script = arguments.get("script")
        if not isinstance(script, str):
            return ToolOutput(
                "PTC validation error: script must be a string.",
                {"error_type": "ValueError", "accepted": False},
                is_error=True,
            )
        req_timeout = arguments.get("timeout_seconds")
        effective_timeout = self._limits.timeout_seconds
        if req_timeout is not None:
            if (
                isinstance(req_timeout, bool)
                or not isinstance(req_timeout, (int, float))
                or not math.isfinite(req_timeout)
                or req_timeout <= 0.0
            ):
                return ToolOutput(
                    "PTC validation error: timeout_seconds must be positive and finite.",
                    {"error_type": "ValueError", "accepted": False},
                    is_error=True,
                )
            effective_timeout = min(float(req_timeout), self._limits.timeout_seconds)

        effective_limits = PtcLimits(
            timeout_seconds=effective_timeout,
            max_script_bytes=self._limits.max_script_bytes,
            max_output_chars=self._limits.max_output_chars,
            max_tool_calls=self._limits.max_tool_calls,
        )
        try:
            validate_ptc_script(script, max_script_bytes=effective_limits.max_script_bytes)
        except ValueError as error:
            return ToolOutput(
                f"PTC policy rejected script: {error}",
                {"error_type": "ValueError", "accepted": False},
                is_error=True,
            )

        result = await self._executor.execute(script, limits=effective_limits)
        content = result.output or "(no output)"
        if result.truncated:
            content += "\n[ptc output truncated]"
        return ToolOutput(
            content=content,
            structured_content={
                "exit_code": result.exit_code,
                "tool_calls_executed": result.tool_calls_executed,
                "output_truncated": result.truncated,
                "timed_out": result.timed_out,
                "enforcement": result.enforcement,
                "error_type": result.error_type,
            },
            is_error=result.exit_code != 0 or result.timed_out,
        )
