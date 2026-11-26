"""Static guard: the CLI depends on the public API, not runtime internals."""

from __future__ import annotations

import ast
import unittest
from pathlib import Path

_PACKAGE = Path(__file__).resolve().parents[1] / "src" / "pi_agent_py"
_CLI = _PACKAGE / "cli"
_CLI_MODULES = {
    "approval",
    "assembly",
    "console",
    "entrypoint",
    "errors",
    "sessions",
}
_FORBIDDEN = {
    "application",
    "context",
    "domain",
    "execution_domain",
    "observability",
    "plugins",
    "providers",
    "runtime",
    "storage",
    "tools",
}


class CliArchitectureTests(unittest.TestCase):
    def test_cli_files_only_import_public_api_or_cli_submodules(self) -> None:
        for path in sorted(_CLI.glob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                if not isinstance(node, ast.ImportFrom) or node.level == 0:
                    continue
                module = node.module or ""
                root = module.split(".", 1)[0]
                with self.subTest(path=path.name, module=module, level=node.level):
                    if node.level == 2:
                        self.assertEqual(root, "api")
                    elif node.level == 1:
                        self.assertIn(root, _CLI_MODULES)
                    else:
                        self.fail(f"unexpected relative import level {node.level}")
                    self.assertNotIn(root, _FORBIDDEN)

    def test_core_package_does_not_import_the_cli(self) -> None:
        for path in sorted(_PACKAGE.rglob("*.py")):
            if _CLI in path.parents:
                continue
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom) and node.level == 0:
                    self.assertFalse(
                        (node.module or "").startswith("pi_agent_py.cli"),
                        f"{path} imports the CLI",
                    )
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        self.assertFalse(
                            alias.name.startswith("pi_agent_py.cli"),
                            f"{path} imports the CLI",
                        )