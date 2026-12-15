"""Tests for the streamlined evaluation package."""

from __future__ import annotations

import asyncio
import json
import warnings
from dataclasses import asdict, replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from pi_agent_py.application.evaluation import (
    BudgetConfig,
    CodingTask,
    ContextConfig,
    EvalConfig,
    GradeResult,
    OfficialGrader,
    SharedRequestLimiter,
    classify_outcome,
    compare_batches,
    run_batch,
    run_task,
)
from pi_agent_py.application.evaluation import cli
from pi_agent_py.application.evaluation.cli import _load_or_cache_dataset, _slice_rows, main
from pi_agent_py.application.evaluation.grading import write_linux_artifact
from pi_agent_py.application.evaluation.docker import CommandResult
from pi_agent_py.domain import (
    Finish,
    ModelRequestTarget,
    ProviderState,
    ShellCollectedOutput,
    ShellExecRequest,
    ShellExecSpec,
    ShellRunResult,
    TextDelta,
    TokenUsage,
    ToolCall,
)
from pi_agent_py.testing import FakeProvider, WaitUntilCancelled
from pi_agent_py.ports import ProviderCandidate
from pi_agent_py.providers.runtime import DefaultRetryPolicy, FullJitterBackoff, ResilientModelRuntime


def _task(iid: str = "django__django-1001") -> CodingTask:
    return CodingTask(iid, "django/django", "a" * 40, f"Fix bug in {iid}.", "swebench/test:latest")


class FakeEnvironment:
    def __init__(self, patch: str = "diff --git a/a.py b/a.py\n-old\n+new\n") -> None:
        self._patch = patch
        self.closed = False

    async def start(self, task: CodingTask) -> str:
        return "sha256:" + "1" * 64

    def resolve(self, request: ShellExecRequest) -> ShellExecSpec:
        return ShellExecSpec(request.command, "/testbed", request.timeout_seconds or 30)

    async def execute(self, spec: ShellExecSpec) -> ShellRunResult:
        return ShellRunResult(0, None, False, False, spec.timeout_seconds, ShellCollectedOutput("ok"), ShellCollectedOutput(""))

    async def export_patch(self) -> str:
        return self._patch

    async def restore_patch(self, patch: str) -> None:
        self._patch = patch

    async def close(self) -> None:
        self.closed = True


class FakeGrader:
    def __init__(self, resolved_ids: set[str], *, gold_ok: bool = True) -> None:
        self.resolved_ids = resolved_ids
        self.gold_ok = gold_ok
        self.calls: list[tuple[str, bool]] = []

    async def evaluate(
        self, task: CodingTask, prediction: Path | None, output: Path, *, gold: bool = False
    ) -> GradeResult:
        self.calls.append((task.instance_id, gold))
        if gold:
            return GradeResult("graded", self.gold_ok, str(output / "gold.json"), True)
        if prediction is None:
            return GradeResult("no_prediction", False, "", False)
        return GradeResult("graded", task.instance_id in self.resolved_ids, str(output / "report.json"), True)


def test_eval_config_from_yaml(tmp_path: Path) -> None:
    cfg_path = tmp_path / "eval.yaml"
    cfg_path.write_text(
        "model:\n  config_path: agent.yaml\n  model_name: gpt-4o\n"
        "budget:\n  max_requests: 25\n  timeout_seconds: 300\n"
        "context:\n  preset: g4_observation_masking\n  mask_stride: 2\n",
        encoding="utf-8",
    )
    cfg = EvalConfig.from_yaml(cfg_path)
    assert cfg.model.model_name == "gpt-4o"
    assert cfg.model.config_path == str((tmp_path / "agent.yaml").resolve())
    assert cfg.budget.max_requests == 25
    assert cfg.budget.enable_verify is False
    assert cfg.budget.gold_preflight is False
    assert cfg.context.context_mode == "observation_masking"
    assert cfg.context.mask_stride == 2


def test_run_task_default_tools_single_log_and_git_diff(tmp_path: Path) -> None:
    env = FakeEnvironment()
    provider = FakeProvider([
        [ToolCall("c1", "bash", {"command": "pytest"}), TokenUsage(100, 20, 120), Finish("tool_calls")],
        [TextDelta("Fixed."), TokenUsage(80, 10, 90), Finish()],
    ])
    report = asyncio.run(run_task(
        _task(),
        env,
        provider,
        ModelRequestTarget("openai", "gpt-4o"),
        tmp_path / "out",
        source={"dataset": "lite", "split": "dev"},
        code_commit="deadbeef",
    ))
    assert report["status"] == "completed"
    assert env.closed is True
    assert (tmp_path / "out" / "patch.diff").read_text(encoding="utf-8").startswith("diff --git")
    assert (tmp_path / "out" / "predictions.jsonl").is_file()
    assert (tmp_path / "out" / "requests").is_dir()
    assert not (tmp_path / "out" / "physical-requests").exists()
    assert not (tmp_path / "out" / "verification.json").exists()
    # Default tools exclude verify
    tool_names = {t.name for t in provider.requested_tools[0]}
    assert tool_names == {"bash", "read", "edit"}


def test_run_task_optional_verify_tool_enabled(tmp_path: Path) -> None:
    provider = FakeProvider([[TextDelta("Done."), Finish()]])
    report = asyncio.run(run_task(
        _task(),
        FakeEnvironment(),
        provider,
        ModelRequestTarget("openai", "gpt-4o"),
        tmp_path / "out",
        source={"dataset": "lite", "split": "dev"},
        code_commit="deadbeef",
        budget=BudgetConfig(enable_verify=True),
        environment_factory=FakeEnvironment,
    ))
    assert report["status"] == "completed"
    assert (tmp_path / "out" / "verification.json").is_file()
    assert "verify" in {t.name for t in provider.requested_tools[0]}


def test_run_task_counts_requests_without_usage_and_rejects_reused_output(tmp_path: Path) -> None:
    output = tmp_path / "out"
    report = asyncio.run(run_task(
        _task(),
        FakeEnvironment(),
        FakeProvider([[TextDelta("Done."), Finish()]]),
        ModelRequestTarget("openai", "gpt-4o"),
        output,
        source={"dataset": "lite", "split": "dev"},
        code_commit="deadbeef",
    ))
    assert report["consumed_requests"] == 1
    assert report["reported_usage"]["total_tokens"] == 0  # type: ignore[index]

    previous_prediction = (output / "predictions.jsonl").read_text(encoding="utf-8")
    with pytest.raises(FileExistsError):
        asyncio.run(run_task(
            _task("django__django-1002"),
            FakeEnvironment(),
            FakeProvider([]),
            ModelRequestTarget("openai", "gpt-4o"),
            output,
            source={"dataset": "lite", "split": "dev"},
            code_commit="deadbeef",
        ))
    assert (output / "predictions.jsonl").read_text(encoding="utf-8") == previous_prediction


def test_retry_dispatches_are_rate_limited_and_reported(tmp_path: Path) -> None:
    class RetryableFailure(Exception):
        retryable = True

    class FlakyProvider:
        def __init__(self) -> None:
            self.calls = 0

        async def stream(self, messages, tools=(), *, context):
            self.calls += 1
            if self.calls == 1:
                raise RetryableFailure()
            yield TextDelta("Done.")
            yield Finish()

    now = [0.0]
    waits: list[float] = []

    async def sleep(delay: float) -> None:
        waits.append(delay)
        now[0] += delay

    limiter = SharedRequestLimiter(5, clock=lambda: now[0], sleep=sleep)
    raw_provider = FlakyProvider()
    provider = ResilientModelRuntime(
        (ProviderCandidate("openai", raw_provider),),
        retry_policy=DefaultRetryPolicy(max_attempts_per_provider=2),
        backoff=FullJitterBackoff(base_delay_seconds=0, max_delay_seconds=0),
        max_total_attempts=2,
    )
    report = asyncio.run(run_task(
        _task(),
        FakeEnvironment(),
        provider,
        ModelRequestTarget("openai", "gpt-4o"),
        tmp_path / "out",
        source={"dataset": "lite", "split": "dev"},
        code_commit="deadbeef",
        limiter=limiter,
    ))

    assert raw_provider.calls == 2
    assert waits == [5]
    assert report["consumed_requests"] == 1
    assert report["retry_count"] == 1


def test_official_grader_rejects_mismatched_or_changed_data(tmp_path: Path) -> None:
    task = _task()
    dataset = tmp_path / "grader-data.json"
    dataset.write_text(json.dumps([asdict(replace(task, base_commit="b" * 40))]), encoding="utf-8")
    calls: list[tuple[str, ...]] = []

    async def runner(argv: tuple[str, ...], timeout: float) -> CommandResult:
        calls.append(argv)
        return CommandResult(0)

    grader = OfficialGrader(dataset, "test", runner=runner)
    with pytest.raises(ValueError, match="disagree"):
        asyncio.run(grader.evaluate(task, None, tmp_path / "mismatch", gold=True))

    dataset.write_text("[]", encoding="utf-8")
    with pytest.raises(ValueError, match="changed"):
        asyncio.run(grader.evaluate(task, None, tmp_path / "changed", gold=True))
    assert calls == []


def test_resume_rejects_task_revision_change(tmp_path: Path) -> None:
    task = _task()
    output = tmp_path / "batch"
    asyncio.run(run_batch(
        [task], FakeEnvironment, FakeProvider([[TextDelta("Done."), Finish()]]),
        ModelRequestTarget("openai", "gpt-4o"), FakeGrader(set()), output,
        source={"dataset": "lite", "split": "dev"}, code_commit="deadbeef",
    ))
    with pytest.raises(ValueError, match="task data changed"):
        asyncio.run(run_batch(
            [replace(task, base_commit="b" * 40)],
            FakeEnvironment,
            FakeProvider([]),
            ModelRequestTarget("openai", "gpt-4o"),
            FakeGrader(set()),
            output,
            source={"dataset": "lite", "split": "dev"},
            code_commit="deadbeef",
            resume=True,
        ))


def test_resume_accumulates_usage_from_interrupted_attempt(tmp_path: Path) -> None:
    task = _task()
    output = tmp_path / "batch"
    provider = FakeProvider([
        [TextDelta("First."), TokenUsage(100, 10, 110), Finish()],
        [TextDelta("Second."), TokenUsage(20, 5, 25), Finish()],
    ])

    class CancellingGrader:
        async def evaluate(self, task, prediction, output, *, gold=False) -> GradeResult:
            raise asyncio.CancelledError()

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(run_batch(
            [task], FakeEnvironment, provider, ModelRequestTarget("openai", "gpt-4o"),
            CancellingGrader(), output,
            source={"dataset": "lite", "split": "dev"}, code_commit="deadbeef",
        ))

    summary = asyncio.run(run_batch(
        [task], FakeEnvironment, provider, ModelRequestTarget("openai", "gpt-4o"),
        FakeGrader(set()), output,
        source={"dataset": "lite", "split": "dev"}, code_commit="deadbeef", resume=True,
    ))
    row = summary["rows"][task.instance_id]
    assert (output / "cases" / task.instance_id / "report.json").is_file()
    assert Path(row["case_path"]) != output / "cases" / task.instance_id
    assert row["consumed_requests"] == 2
    assert row["reported_usage"] == {
        "input_tokens": 120,
        "output_tokens": 15,
        "cached_input_tokens": 0,
        "total_tokens": 135,
    }


def test_eval_config_rejects_string_booleans(tmp_path: Path) -> None:
    config = tmp_path / "eval.yaml"
    config.write_text('budget:\n  enable_verify: "false"\n', encoding="utf-8")
    with pytest.raises(ValueError, match="enable_verify"):
        EvalConfig.from_yaml(config)


def test_batch_task_level_resume_and_record_dont_block(tmp_path: Path) -> None:
    tasks = [_task("django__django-1"), _task("django__django-2")]
    out = tmp_path / "batch"
    grader = FakeGrader({"django__django-1", "django__django-2"})
    provider = FakeProvider([[TextDelta("Done."), Finish()]] * 4)

    summary = asyncio.run(run_batch(
        tasks,
        FakeEnvironment,
        provider,
        ModelRequestTarget("openai", "gpt-4o"),
        grader,
        out,
        source={"dataset": "lite", "split": "dev"},
        code_commit="commit-1",
    ))
    assert summary["resolved_instances"] == 2
    assert summary["resolved_fraction"] == 1.0
    # Default gold_preflight=False -> only grading calls, no gold calls
    assert all(is_gold is False for _, is_gold in grader.calls)

    # Simulate task 2 unfinished and resume with a different code_commit -> warns, does not block
    state = json.loads((out / "state.json").read_text(encoding="utf-8"))
    state["rows"]["django__django-2"]["finished"] = False
    state["rows"]["django__django-2"]["resolved"] = None
    (out / "state.json").write_text(json.dumps(state), encoding="utf-8")

    grader2 = FakeGrader({"django__django-2"})
    provider2 = FakeProvider([[TextDelta("Retried."), Finish()]])
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        resumed = asyncio.run(run_batch(
            tasks,
            FakeEnvironment,
            provider2,
            ModelRequestTarget("openai", "gpt-4o"),
            grader2,
            out,
            source={"dataset": "lite", "split": "dev"},
            code_commit="commit-2",
            resume=True,
        ))
    assert resumed["resolved_instances"] == 2
    assert any("code_commit" in str(w.message) for w in caught)
    assert [iid for iid, _ in grader2.calls] == ["django__django-2"]

    # Changing target model on resume still raises ValueError
    with pytest.raises(ValueError, match="target provider/model changed"):
        asyncio.run(run_batch(
            tasks,
            FakeEnvironment,
            provider2,
            ModelRequestTarget("anthropic", "claude-sonnet"),
            grader2,
            out,
            source={"dataset": "lite", "split": "dev"},
            code_commit="commit-2",
            resume=True,
        ))


def test_batch_optional_gold_preflight_blocks_broken_env(tmp_path: Path) -> None:
    tasks = [_task("django__django-1")]
    grader = FakeGrader(set(), gold_ok=False)
    provider = FakeProvider([])
    summary = asyncio.run(run_batch(
        tasks,
        FakeEnvironment,
        provider,
        ModelRequestTarget("openai", "gpt-4o"),
        grader,
        tmp_path / "batch",
        budget=BudgetConfig(gold_preflight=True),
        source={"dataset": "lite", "split": "dev"},
        code_commit="c1",
    ))
    assert summary["resolved_instances"] == 0
    assert summary["grade_counts"] == {"preflight_failed": 1}
    assert len(provider.requests) == 0


def test_compare_across_different_models(tmp_path: Path) -> None:
    tasks = [_task("django__django-1"), _task("django__django-2")]
    asyncio.run(run_batch(
        tasks,
        FakeEnvironment,
        FakeProvider([[TextDelta("Done."), Finish()]] * 2),
        ModelRequestTarget("openai", "gpt-4o"),
        FakeGrader({"django__django-1"}),
        tmp_path / "gpt4o",
        source={"dataset": "lite", "split": "dev"},
        code_commit="c1",
    ))
    asyncio.run(run_batch(
        tasks,
        FakeEnvironment,
        FakeProvider([[TextDelta("Done."), Finish()]] * 2),
        ModelRequestTarget("anthropic", "claude-sonnet"),
        FakeGrader({"django__django-1", "django__django-2"}),
        tmp_path / "claude",
        context_config=ContextConfig(name="g1_cache_friendly"),
        source={"dataset": "lite", "split": "dev"},
        code_commit="c2",
    ))
    report = compare_batches([("gpt4o", tmp_path / "gpt4o"), ("claude", tmp_path / "claude")])
    assert report["task_count"] == 2
    assert "target" in report["identity_differences"]["claude"]  # type: ignore[index]
    assert report["deltas"]["claude"]["resolved_delta"] == 1  # type: ignore[index]
    assert report["deltas"]["claude"]["gained_instance_ids"] == ["django__django-2"]  # type: ignore[index]


def test_classify_outcome_and_linux_lf_and_cli_helpers(tmp_path: Path) -> None:
    assert classify_outcome({"resolved": True}).category == "resolved"
    assert classify_outcome({"grade_status": "preflight_failed", "resolved": False}).attribution == "harness"
    assert classify_outcome({"execution_status": "completed", "grade_status": "graded", "resolved": False}).category == "wrong_patch"

    lf_file = tmp_path / "eval.sh"
    write_linux_artifact(lf_file, "echo hi\r\necho bye\r\n")
    assert lf_file.read_bytes() == b"echo hi\necho bye\n"

    dataset = tmp_path / "lite.json"
    dataset.write_text(
        json.dumps([
            {"instance_id": "django__django-1", "repo": "django/django", "base_commit": "a" * 40, "problem_statement": "p1"},
            {"instance_id": "sympy__sympy-2", "repo": "sympy/sympy", "base_commit": "b" * 40, "problem_statement": "p2"},
        ]),
        encoding="utf-8",
    )
    rows, cached_path, _ = _load_or_cache_dataset(str(dataset), "dev")
    assert cached_path == dataset.resolve()
    assert len(_slice_rows(rows, slice_spec="0:1")) == 1
    assert len(_slice_rows(rows, filter_spec="sympy")) == 1

    assert main(["demo", "-o", str(tmp_path / "demo-out")]) == 0
    assert (tmp_path / "demo-out" / "report.json").is_file()


def test_compare_rejects_changed_task_data(tmp_path: Path) -> None:
    for arm, task in (("a", _task()), ("b", replace(_task(), problem_statement="Other task"))):
        asyncio.run(run_batch(
            [task], FakeEnvironment, FakeProvider([[Finish()]]), ModelRequestTarget("fake", "m"),
            FakeGrader(set()), tmp_path / arm, source={}, code_commit="test",
        ))
    with pytest.raises(ValueError, match="different task data"):
        compare_batches([("a", tmp_path / "a"), ("b", tmp_path / "b")])


def test_single_run_preflight_and_resilient_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    task = _task()
    provider = FakeProvider([
        [ProviderState("timicc-responses", {"type": "reasoning"}),
         ToolCall("call", "bash", {"command": "test"}), Finish("tool_calls")],
        [TextDelta("Done"), Finish()],
    ])

    async def build(name, config):
        return SimpleNamespace(provider=provider, supports_tools=True, state_owners=frozenset({"timicc-responses"}))

    config = SimpleNamespace(model="scripted")
    resilience = SimpleNamespace(enabled=True, max_attempts_per_provider=2, max_total_attempts=2,
                                 base_delay_seconds=0, max_delay_seconds=0, max_elapsed_seconds=30)
    loaded = SimpleNamespace(provider_name="timicc", provider_config=config,
                             spec=SimpleNamespace(provider=config, resilience=resilience))
    monkeypatch.setattr(cli, "default_provider_catalog", lambda: SimpleNamespace(build=build))
    monkeypatch.setattr(cli, "load_app_config", lambda *a, **kw: loaded)
    monkeypatch.setattr(cli, "_git_info", lambda: ("abc", "false"))
    monkeypatch.setattr(cli, "DockerTaskEnvironment", FakeEnvironment)
    manifest = tmp_path / "tasks.json"
    manifest.write_text(json.dumps({"tasks": [asdict(task)], "source": {}}), encoding="utf-8")
    args = ["run", "--tasks", str(manifest), "--gold-preflight"]
    with pytest.raises(ValueError, match="grader-data"):
        main([*args, "-o", str(tmp_path / "missing")])
    assert not provider.requests

    grader = FakeGrader(set(), gold_ok=False)
    monkeypatch.setattr(cli, "OfficialGrader", lambda *a: grader)
    args.extend(["--grader-data", str(tmp_path / "grader.json")])
    assert main([*args, "-o", str(tmp_path / "failed")]) == 1
    assert not provider.requests
    grader.gold_ok = True
    assert main([*args, "-o", str(tmp_path / "passed")]) == 0
    assert grader.calls == [(task.instance_id, True)] * 2
    assert len(provider.requests) == 2


@pytest.mark.parametrize("yaml_text", [
    'context:\n  enable_ptc: "false"',
    "context:\n  mask_stride: null",
    "budget:\n  gold_preflight: 1",
    "budget:\n  max_requests: true",
    "budget:\n  timeout_seconds: .nan",
    "budget: false",
    "budegt:\n  max_requests: 2",
])
def test_invalid_yaml_fails_before_execution(tmp_path: Path, yaml_text: str) -> None:
    config = tmp_path / "eval.yaml"
    config.write_text(yaml_text, encoding="utf-8")
    with pytest.raises(ValueError):
        EvalConfig.from_yaml(config)


def test_d_trial_shares_budget_and_limits_child_tools(tmp_path: Path) -> None:
    provider = FakeProvider([
        [ToolCall("delegate", "subagent", {"prompt": "Read example.py"}), Finish("tool_calls")],
        [TextDelta("Read-only findings"), Finish()],
        [TextDelta("Done."), Finish()],
    ])
    report = asyncio.run(run_task(
        _task(), FakeEnvironment(), provider, ModelRequestTarget("fake", "m"), tmp_path / "d",
        source={}, code_commit="test", budget=BudgetConfig(max_requests=2), d_trial=True,
    ))
    assert report["status"] == "request_limit"
    assert len(provider.requests) == report["consumed_requests"] == 2
    assert [t.name for t in provider.requested_tools[1]] == ["read"]


def test_official_grader_rejects_duplicates_and_mismatch_before_dispatch(tmp_path: Path) -> None:
    dataset = tmp_path / "data.json"
    dataset.write_text(json.dumps([asdict(_task())] * 2), encoding="utf-8")
    with pytest.raises(ValueError, match="duplicate"):
        OfficialGrader(dataset, "test")
    dataset.write_text(json.dumps([asdict(_task())]), encoding="utf-8")
    provider = FakeProvider([])
    with pytest.raises(ValueError, match="disagree"):
        asyncio.run(run_batch(
            [replace(_task(), base_commit="b" * 40)], FakeEnvironment, provider,
            ModelRequestTarget("fake", "m"), OfficialGrader(dataset, "test"),
            tmp_path / "batch", source={}, code_commit="test",
        ))
    assert not provider.requests


def test_resume_cannot_reset_spent_requests(tmp_path: Path) -> None:
    task = _task()
    provider = FakeProvider([[WaitUntilCancelled()], [Finish()]])
    output = tmp_path / "batch"
    grader = FakeGrader(set())

    async def run(resume: bool):
        return await run_batch(
            [task], FakeEnvironment, provider, ModelRequestTarget("fake", "m"), grader, output,
            source={}, code_commit="test", budget=BudgetConfig(max_requests=1), resume=resume,
        )

    async def cancel_during_dispatch():
        pending = asyncio.create_task(run(False))
        await provider.blocked.wait()
        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending

    asyncio.run(cancel_during_dispatch())
    summary = asyncio.run(run(True))
    assert len(provider.requests) == 1
    assert summary["execution_counts"] == {"budget_exhausted": 1}
    assert summary["rows"][task.instance_id]["consumed_requests"] == 1
    assert not grader.calls


def test_recipe_policy_preserves_controls() -> None:
    from pi_agent_py.application.evaluation.config import parse_recipe_policy

    recipe = Path(__file__).resolve().parents[1] / "evaluation/recipes/qianwen-swebench"
    data = json.loads((recipe / "policy.example.json").read_text(encoding="utf-8"))
    budget, retry = parse_recipe_policy(data)
    assert budget.gold_preflight and budget.enable_verify
    assert budget.min_request_interval_seconds == data["min_request_interval_seconds"]
    assert retry.enabled and retry.max_total_attempts == data["retry_attempts"]
    assert retry.base_delay_seconds == data["retry_base_seconds"]
    assert retry.max_elapsed_seconds == data["retry_elapsed_seconds"]


def test_recipe_report_reads_single_attempt_session(tmp_path: Path) -> None:
    import runpy
    import shutil

    recipe = Path(__file__).resolve().parents[1] / "evaluation/recipes/qianwen-swebench"
    shutil.copyfile(recipe / "report.py", tmp_path / "report.py")
    shutil.copyfile(recipe / "policy.example.json", tmp_path / "policy.json")

    def save(name: str, **data: object) -> None:
        (tmp_path / name).write_text(json.dumps(data), encoding="utf-8")

    ids = [f"demo__task-{i}" for i in range(10)]
    save("selection.json", code_commit="test", source={"revision": "test"}, max_tokens=16000,
         selected=[{"instance_id": k} for k in ids])
    rows = {k: dict(index=i, instance_id=k, execution_status="completed", finished=True, resolved=False)
            for i, k in enumerate(ids)}
    rows[ids[0]]["case_path"] = str(tmp_path)
    save("summary.json", status="finished", resolved_instances=0, finished_instances=10,
         rows=rows, formal_cost_accounting={})
    save("report.json", consumed_requests=2)
    save("session.jsonl", message={"role": "tool", "structured_content": {"timed_out": True}})
    runpy.run_path(str(tmp_path / "report.py"))
    analysis = json.loads((tmp_path / "analysis.json").read_text(encoding="utf-8"))
    assert analysis["summary"]["tool_timeouts"] == 1
    assert analysis["rows"][0]["logical_request_attempts"] == 2
