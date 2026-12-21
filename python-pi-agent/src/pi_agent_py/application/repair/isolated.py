"""Execute only the trusted parser driver inside a disposable offline container."""

import json
from pathlib import Path
from uuid import uuid4

from ...errors import SandboxUnavailableError
from ..evaluation.docker import CommandResult, run_command
from .contracts import AcceptanceProfile, Phase
from .grading import LocalCleanGrader

# Only application-selected filenames are staged. No host mounts or shell.
_BOOT = """
import json, pathlib, subprocess, sys
data = json.load(sys.stdin)
root = pathlib.Path('/tmp/case')
root.mkdir()
for name, content in data['files'].items():
    path = root / name
    path.parent.mkdir(exist_ok=True)
    path.write_text(content, encoding='utf-8')
result = subprocess.run([sys.executable, '-I', '-B', 'driver.py', str(root),
                         'unittest', data['target']], cwd=root,
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
print((root / 'result.json').read_text(encoding='utf-8'))
sys.exit(result.returncode)
"""


class IsolatedParserGrader(LocalCleanGrader):
    """Also isolate verification and reproduction, before independent grading."""

    async def _execute_suite(
        self, root: Path, profile: AcceptanceProfile, phase: Phase
    ) -> CommandResult:
        files = {
            name: (root / name).read_text(encoding="utf-8")
            for name in (self.workspace.source, *profile.files)
        }
        files["driver.py"] = (
            Path(__file__).with_name("_local_driver.py").read_text(encoding="utf-8")
        )
        payload = json.dumps(
            {"files": files, "target": profile.target if phase == "reproduce" else ""}
        )
        name = "pi-repair-" + uuid4().hex
        try:
            result = await run_command(
                (
                    "docker",
                    "run",
                    "--rm",
                    "--name",
                    name,
                    "--pull=never",
                    "--network=none",
                    "--read-only",
                    "--tmpfs",
                    "/tmp:rw,noexec,nosuid,size=32m,mode=1777",
                    "--user",
                    "65534:65534",
                    "--cap-drop=ALL",
                    "--security-opt",
                    "no-new-privileges",
                    "--memory=256m",
                    "--cpus=1",
                    "--pids-limit=32",
                    "-i",
                    "--entrypoint",
                    "python",
                    "python:3.12-slim",
                    "-I",
                    "-B",
                    "-c",
                    _BOOT,
                ),
                self.timeout,
                stdin=payload.encode(),
            )
        except BaseException as exc:
            try:
                cleanup = await run_command(("docker", "rm", "--force", name), 15)
                if cleanup.code and "No such container" not in cleanup.stderr:
                    exc.add_note("Docker cleanup failed")
            except Exception:
                exc.add_note("Docker cleanup unavailable")
            raise
        if result.code not in (0, 1) or result.truncated or not result.stdout.strip():
            raise SandboxUnavailableError("isolated driver unavailable")
        (root / "result.json").write_text(result.stdout, encoding="utf-8")
        return CommandResult(result.code)
