"""Offline static dependency contracts, including type-only and local imports."""

from __future__ import annotations

import ast
import unittest
from unittest.mock import patch
from importlib.util import resolve_name
from pathlib import Path


_PACKAGE = Path(__file__).resolve().parents[1] / "src" / "pi_agent_py"
_DEFAULTS = {
    "pi_agent_py.runtime.components": {
        "pi_agent_py.context.strategies",
        "pi_agent_py.tools.policy.approval",
        "pi_agent_py.tools.policy.gates",
        "pi_agent_py.tools.policy.schema",
    },
    "pi_agent_py.runtime.compaction_orchestration": {
        "pi_agent_py.context.compaction",
    },
    # Vendor-neutral dispatch helper, already used by these run owners (ADR 0054).
    "pi_agent_py.runtime.session": {"pi_agent_py.providers.dispatch"},
    "pi_agent_py.runtime.distributed_execution": {"pi_agent_py.providers.dispatch"},
    # Injectable clock defaults, not permission to depend on Redis/PG (ADR 0053).
    "pi_agent_py.runtime.lease_heartbeat": {"pi_agent_py.lease_clock"},
    "pi_agent_py.runtime.recovery": {"pi_agent_py.lease_clock"},
}

_DOMAIN_CONTRACTS = ("pi_agent_py.domain", "pi_agent_py.execution_domain")


def _within(module: str, prefix: str) -> bool:
    return module == prefix or module.startswith(prefix + ".")


def _dependencies(source: str, module: str, *, package: bool = False) -> list[tuple[int, str]]:
    """Resolve static imports without importing or executing application code."""
    result = []
    parent = module if package else module.rpartition(".")[0]
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            result.extend((node.lineno, alias.name) for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            base = (
                resolve_name("." * node.level + (node.module or ""), parent)
                if node.level else node.module or ""
            )
            # Include member paths to catch `from package import submodule`.
            package_path = _PACKAGE.parent.joinpath(*base.split("."))
            if not package_path.is_dir():
                result.append((node.lineno, base))
            result.extend((node.lineno, base + "." + alias.name) for alias in node.names)
    return result


def _violations(source: str, module: str, *, package: bool = False) -> list[str]:
    failures = []
    for line, target in _dependencies(source, module, package=package):
        if not _within(target, "pi_agent_py"):
            continue
        allowed = True
        if module in {"pi_agent_py.domain", "pi_agent_py._metadata"}:
            allowed = any(_within(target, name) for name in (
                "pi_agent_py.domain", "pi_agent_py._metadata",
            ))
        elif module == "pi_agent_py.execution_domain":
            # Execution builds on message identities; foundational domain cannot
            # import execution_domain back. No ports, runtime or storage here.
            allowed = any(_within(target, name) for name in (
                "pi_agent_py.domain", "pi_agent_py.errors",
            ))
        elif module == "pi_agent_py.errors":
            allowed = _within(target, "pi_agent_py.errors")
        elif module == "pi_agent_py.ports":
            allowed = any(_within(target, name) for name in _DOMAIN_CONTRACTS)
        elif module == "pi_agent_py.providers.dispatch":
            allowed = any(_within(target, name) for name in ("pi_agent_py.domain", "pi_agent_py.ports"))
        elif module == "pi_agent_py.lease_clock":
            allowed = any(_within(target, name) for name in (
                "pi_agent_py.domain", "pi_agent_py.ports", "pi_agent_py.errors",
            ))
        elif module == "pi_agent_py.runtime.loop_contracts":
            allowed = any(_within(target, name) for name in (
                "pi_agent_py.domain", "pi_agent_py.ports",
            ))
        elif module == "pi_agent_py.runtime.tool_execution":
            allowed = any(_within(target, name) for name in (
                "pi_agent_py.domain", "pi_agent_py.ports", "pi_agent_py.errors",
                "pi_agent_py.runtime.invocation", "pi_agent_py.runtime.middleware",
                "pi_agent_py.runtime.tool_scheduler", "pi_agent_py.observability.events",
                "pi_agent_py.observability._session_events",
            ))
        elif _within(module, "pi_agent_py.runtime"):
            if module == "pi_agent_py.runtime.control" and _within(target, "pi_agent_py.runtime.loop"):
                allowed = False
            elif target == "pi_agent_py" or any(_within(target, name) for name in (
                "pi_agent_py.api", "pi_agent_py.application", "pi_agent_py.testing",
            )):
                allowed = False
            elif _within(target, "pi_agent_py.providers"):
                allowed = _within(target, "pi_agent_py.providers.runtime") or any(
                    _within(target, name) for name in _DEFAULTS.get(module, set()))
            elif any(_within(target, name) for name in (
                "pi_agent_py.tools", "pi_agent_py.context",
            )):
                allowed = any(_within(target, name) for name in _DEFAULTS.get(module, set()))
            elif target.startswith("pi_agent_py."):
                # Root public objects are not an internal dependency surface.
                allowed = target.split(".")[1] in {
                    "runtime", "domain", "execution_domain", "ports", "errors", "_metadata",
                    "plugins", "storage", "observability",
                } or any(_within(target, name) for name in _DEFAULTS.get(module, set()))
        if not allowed:
            failures.append(f"{module}:{line} -> {target}")
    return failures


class ArchitectureTests(unittest.TestCase):
    def test_tool_executor_cannot_own_loop_session_or_storage(self) -> None:
        module = 'pi_agent_py.runtime.tool_execution'
        for source in (
            'from .loop import Agent',
            'from . import session',
            'from .distributed_execution import _Outcome',
            'from ..storage._writer import _SessionWriter',
            'from .components import AgentComponents',
        ):
            with self.subTest(source=source):
                self.assertTrue(_violations(source, module))
        self.assertEqual(_violations('from .invocation import ExecutionScope', module), [])

    def test_loop_collaboration_contracts_do_not_depend_on_implementations(self) -> None:
        self.assertEqual(_violations(
            'from .loop_contracts import _SteeringInstruction', 'pi_agent_py.runtime.control',
        ), [])
        for source, module in (
            ('from .loop import _SteeringInstruction', 'pi_agent_py.runtime.control'),
            ('from . import loop', 'pi_agent_py.runtime.control'),
            ('from .loop import Agent', 'pi_agent_py.runtime.loop_contracts'),
            ('from ..storage.memory import InMemorySessionStore', 'pi_agent_py.runtime.loop_contracts'),
        ):
            with self.subTest(source=source, module=module):
                self.assertTrue(_violations(source, module))

    def test_execution_contracts_and_narrow_runtime_defaults_are_allowed(self) -> None:
        examples = (
            ('pi_agent_py.ports', 'from .execution_domain import ExecutionGrant'),
            ('pi_agent_py.ports', 'from . import execution_domain'),
            ('pi_agent_py.runtime.execution_writer', 'from ..execution_domain import CommitPrompt'),
            ('pi_agent_py.execution_domain', 'from .domain import Message'),
            ('pi_agent_py.execution_domain', 'from .errors import SessionValidationError'),
            ('pi_agent_py.runtime.session', 'from ..providers.dispatch import bind_model_dispatch'),
            ('pi_agent_py.runtime.distributed_execution', 'from ..providers import dispatch'),
            ('pi_agent_py.runtime.lease_heartbeat', 'from ..lease_clock import SystemLeaseClock'),
            ('pi_agent_py.runtime.recovery', 'from .. import lease_clock'),
        )
        for module, source in examples:
            with self.subTest(module=module, source=source):
                self.assertEqual(_violations(source, module), [])

    def test_execution_domain_and_helpers_cannot_reverse_dependencies(self) -> None:
        examples = (
            ('pi_agent_py.domain', 'from .execution_domain import RunRecord'),
            ('pi_agent_py.execution_domain', 'from .ports import SessionStore'),
            ('pi_agent_py.execution_domain', 'from .runtime import session'),
            ('pi_agent_py.execution_domain', 'from .storage.postgres import session'),
            ('pi_agent_py.execution_domain', 'from .application import builder'),
            ('pi_agent_py.execution_domain', 'from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n from .providers import deepseek'),
            ('pi_agent_py.errors', 'from .runtime import session'),
            ('pi_agent_py.providers.dispatch', 'from ..providers.deepseek import DeepSeekProvider'),
            ('pi_agent_py.providers.dispatch', 'from ..runtime.session import AgentSession'),
            ('pi_agent_py.lease_clock', 'from .storage.redis_lease import RedisSessionLeaseManager'),
            ('pi_agent_py.runtime.loop', 'from ..providers.dispatch import bind_model_dispatch'),
            ('pi_agent_py.runtime.loop', 'from ..lease_clock import SystemLeaseClock'),
            ('pi_agent_py.runtime.session', 'from ..providers import deepseek'),
            ('pi_agent_py.runtime.lease_heartbeat', 'from .. import testing_clock'),
        )
        for module, source in examples:
            with self.subTest(module=module, source=source):
                self.assertTrue(_violations(source, module))

    def test_scan_includes_execution_domain_and_allowed_helper_implementations(self) -> None:
        scanned = []
        def inspect(source, module, **kwargs):
            scanned.append(module)
            return []
        with patch(__name__ + '._violations', side_effect=inspect):
            ArchitectureTests('test_core_dependencies_respect_boundaries').test_core_dependencies_respect_boundaries()
        for module in ('pi_agent_py.execution_domain', 'pi_agent_py.errors',
                       'pi_agent_py.lease_clock', 'pi_agent_py.providers.dispatch'):
            self.assertIn(module, scanned)

    def test_core_dependencies_respect_boundaries(self) -> None:
        paths = [_PACKAGE / name for name in (
            "domain.py", "_metadata.py", "execution_domain.py", "errors.py", "ports.py",
            "lease_clock.py", "providers/dispatch.py",
        )]
        paths.extend(sorted((_PACKAGE / "runtime").rglob("*.py")))
        failures = []
        for path in paths:
            parts = path.relative_to(_PACKAGE.parent).with_suffix("").parts
            package = parts[-1] == "__init__"
            module = ".".join(parts[:-1] if package else parts)
            failures.extend(_violations(path.read_text(encoding="utf-8-sig"), module, package=package))
        self.assertEqual(failures, [])

    def test_rejects_absolute_relative_type_only_and_local_imports(self) -> None:
        examples = (
            ("pi_agent_py.domain", "import pi_agent_py.runtime.loop"),
            ("pi_agent_py.ports", "from .providers.runtime import AttemptFailure"),
            ("pi_agent_py.ports", "from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n from .runtime.session_spec import SessionSpec"),
            ("pi_agent_py.runtime.loop", "def f():\n from ..application.builder import AgentRuntimeBuilder"),
            ("pi_agent_py.runtime.loop", "from ..providers import deepseek"),
            ("pi_agent_py.runtime.loop", "from pi_agent_py import DeepSeekProvider"),
            ("pi_agent_py.runtime.loop", "import pi_agent_py.api as api"),
            ("pi_agent_py.runtime.loop", "import pi_agent_py"),
            ("pi_agent_py.runtime.loop", "from ..tools.function import FunctionTool"),
            ("pi_agent_py.runtime.components", "from ..tools.shell import BashTool"),
        )
        for module, source in examples:
            with self.subTest(module=module, source=source):
                self.assertTrue(_violations(source, module))

    def test_allows_contracts_and_exact_default_exceptions(self) -> None:
        examples = (
            ("pi_agent_py.ports", "from .domain import Message"),
            ("pi_agent_py.ports", "from . import domain"),
            ("pi_agent_py.runtime.loop", "from ..ports import ModelProvider"),
            ("pi_agent_py.runtime.loop", "from ..providers.runtime import DirectModelRuntime"),
            ("pi_agent_py.runtime.loop", "from ..providers import runtime"),
            ("pi_agent_py.runtime.components", "from ..tools.policy.schema import SubsetSchemaValidator"),
            ("pi_agent_py.runtime.components", "from ..tools.policy import schema"),
            ("pi_agent_py.runtime.compaction_orchestration", "from ..context.compaction import prepare_compaction"),
        )
        for module, source in examples:
            with self.subTest(module=module, source=source):
                self.assertEqual(_violations(source, module), [])

    def test_resolves_package_relative_imports(self) -> None:
        self.assertEqual(_violations(
            "from .loop import Agent", "pi_agent_py.runtime", package=True,
        ), [])
        self.assertTrue(_violations(
            "from ..application import builder", "pi_agent_py.runtime", package=True,
        ))


if __name__ == "__main__":
    unittest.main()
