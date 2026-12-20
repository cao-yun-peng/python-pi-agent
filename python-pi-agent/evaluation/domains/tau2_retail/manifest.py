"""Immutable experimental inputs, separate from per-process launch controls."""
from __future__ import annotations

from argparse import Namespace
from collections.abc import Mapping, Sequence
from hashlib import sha256
import json
from pathlib import Path
import subprocess
from typing import Any

from tau2_retail.dataset import dataset_info
from tau2_retail.prompts import DATASET, PERSONA_SEED, OfficialTaskPrompts


def digest(value: object) -> str:
    return sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                             separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def code_hashes(names: Sequence[str]) -> dict[str, str]:
    """Fingerprint adapter sources and local experiment fixtures."""
    return {name: sha256(Path(__file__).with_name(name).read_bytes()).hexdigest() for name in names}


def check_model(loaded: Any, reference: Mapping[str, Any]) -> None:
    """Both replay experiments must use the recorded provider and sampling settings."""
    cfg = loaded.provider_config
    if (reference["model"] != f"{loaded.provider_name}/{cfg.model}"
            or reference["endpoint_sha256"] != digest(cfg.base_url)
            or any(getattr(cfg, k, None) != v for k, v in reference["sampling"].items())):
        raise ValueError("Use the same provider, endpoint and sampling settings as the reference run")


def _commit(root: Path) -> str | None:
    if not (root / ".git").exists():
        return None
    result = subprocess.run(["git", "-C", str(root), "rev-parse", "HEAD"],
                            capture_output=True, text=True, check=True)
    return result.stdout.strip()


def make_manifest(
    args: Namespace, tasks: Sequence[Any], prompts: Mapping[str, OfficialTaskPrompts],
    loaded: Any, verifier_prompt: str, gold: Mapping[str, Any],
) -> dict[str, Any]:
    config = loaded.provider_config
    # Whitelist non-secret sampling parameters. Never serialize credentials or headers.
    task_ids = [str(t.id) for t in tasks]
    if len(set(task_ids)) != len(task_ids):
        raise ValueError("duplicate task ID")
    return {
        "schema_version": 1,
        **dataset_info(getattr(args, "dataset", DATASET)),
        "project_commit": _commit(Path(__file__).resolve().parents[4]),
        "adapter_sha256": digest(code_hashes((
            "official_runner.py", "grading.py", "prompts.py", "common.py",
            "dataset.py", "batch.py", "references.py", "resolution.py",
            *(("shared_prefix.py", "prewrite.py", "write_checks.py", "amounts.py",
               "verifier_schema.py", "verifier.py", "safety.py") if args.arm_mode == "prewrite" else ()),
        ))),
        "tau2_commit": _commit(args.tau2_repo.resolve()),
        "protocol": "retail-en-114-prewrite-v10" if args.arm_mode == "prewrite" else "retail-en-114-v1",
        "model": f"{loaded.provider_name}/{getattr(config, 'model', 'unknown')}",
        "endpoint_sha256": digest(getattr(config, "base_url", None)),
        "sampling": {k: getattr(config, k, None) for k in (
            "thinking", "reasoning_effort", "max_tokens", "temperature", "top_p", "seed"
        )},
        "split": args.split, "start": args.start, "limit": args.limit, "task_ids": task_ids,
        "tasks_sha256": digest([t.model_dump(mode="json") if hasattr(t, "model_dump")
                                else {"id": str(t.id)} for t in tasks]),
        "gold_sha256": digest(gold),
        "arm_mode": args.arm_mode, "k": args.k, "max_turns": args.max_turns,
        "max_rework_rounds": args.max_rework_rounds,
        "prices": [args.input_price, args.cached_input_price, args.output_price],
        "persona_seed": PERSONA_SEED,
        "user_prompt_sha256": digest({k: [p.user_sha256, p.user_persona_id] for k, p in prompts.items()}),
        "agent_prompt_sha256": digest({str(t.id): [prompts[str(t.id)].agent_sha256,
            t.agent_opener if getattr(t, "agent_opener", None) is not None else prompts[str(t.id)].greeting]
            for t in tasks}),
        "verifier_prompt_sha256": digest(verifier_prompt),
        "judge": "tau2-semantic-via-configured-provider",
    }


def check_manifest(directory: Path, expected: dict[str, Any], *, resume: bool) -> None:
    path = directory / "manifest.json"
    has_results = any((directory / name).exists() for name in (
        "trials.jsonl", "results.json", "traces", "REPORT.md", "launches.jsonl",
    ))
    if path.exists():
        if not resume and has_results:
            raise ValueError("Existing experiment manifest. Use --resume or a new --output.")
        saved = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(saved, dict):
            raise ValueError("Invalid experiment manifest")
        if saved != expected:
            fields = [key for key, value in expected.items() if saved.get(key) != value]
            raise ValueError(f"Experiment manifest mismatch: {fields}. Use a new --output.")
        return
    if has_results:
        raise ValueError("Missing experiment manifest for prior results. Use a new --output.")
    with path.open("x", encoding="utf-8") as file:
        json.dump(expected, file, indent=2, ensure_ascii=False)
        file.write("\n")
