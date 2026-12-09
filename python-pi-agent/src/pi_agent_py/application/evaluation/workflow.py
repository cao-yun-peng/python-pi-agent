"""Evaluation-only request feedback and tools over the borrowed task container."""

from __future__ import annotations

import ast
import asyncio
from collections.abc import Callable
from dataclasses import replace
import hashlib
import json
import shlex
import time
from typing import Literal, cast
from math import isfinite

from ...domain import ContextPlan, JSONObject, JSONValue, Message, ProviderRequestContext, ShellExecRequest, ShellRunResult, ToolDefinition, ToolExecutionContext, ToolOutput
from ...ports import ShellExecutor
from ...errors import SandboxUnavailableError
from .tasks import CodingTask, TaskEnvironment, RestorableTaskEnvironment
from ._cleanup import join_cleanup


class VerificationStateChangedError(SandboxUnavailableError):
    """A verification script changed its disposable candidate's source files."""


_FILES = r'''
import hashlib, json, os, pathlib, stat, sys, tempfile
root = pathlib.Path(sys.argv[1]).resolve()
args = json.loads(sys.argv[2])
try:
    relative = pathlib.PurePosixPath(args['path'])
    if relative.is_absolute() or '..' in relative.parts or '\\' in args['path']:
        raise ValueError('path must be relative and inside the workspace')
    if args['operation'] == 'edit' and '.git' in relative.parts:
        raise ValueError('editing Git metadata is not permitted')
    path = (root / str(relative)).resolve(strict=True)
    if not path.is_relative_to(root) or not path.is_file():
        raise ValueError('path must resolve to a workspace file')
    if path.stat().st_size > 1000000:
        raise ValueError('file exceeds the 1 MB limit')
    original = path.read_bytes()
    text = original.decode('utf-8')
    version = hashlib.sha256(original).hexdigest()
    changed_line = None
    edits_applied = 0
    excerpt_span = 12
    if args['operation'] == 'edit':
        if version != args['expected_sha256']:
            raise ValueError('stale file version; read the file again')
        has_single = 'old_text' in args or 'new_text' in args
        has_multi = 'edits' in args
        if has_single == has_multi:
            raise ValueError('provide either old_text/new_text or edits, not both')
        if has_multi:
            raw_edits = args['edits']
            if not isinstance(raw_edits, list) or not raw_edits or len(raw_edits) > 50:
                raise ValueError('edits must be a non-empty list of at most 50 replacements')
            hunks = []
            for item in raw_edits:
                if not isinstance(item, dict) or not isinstance(item.get('old_text'), str) or not isinstance(item.get('new_text'), str):
                    raise ValueError('each edit must have string old_text and new_text')
                hunks.append((item['old_text'], item['new_text']))
        else:
            if not isinstance(args.get('old_text'), str) or not isinstance(args.get('new_text'), str):
                raise ValueError('old_text and new_text must be strings')
            hunks = [(args['old_text'], args['new_text'])]
        updated = text
        for idx, (old, new) in enumerate(hunks, start=1):
            if not old or len(old) > 65536 or len(new) > 65536 or updated.count(old) != 1:
                raise ValueError(f'edit #{idx}: old_text must match exactly once; replacement limit is 64 KB')
            line_no = updated[:updated.index(old)].count('\n') + 1
            if changed_line is None or line_no < changed_line:
                changed_line = line_no
            excerpt_span = max(excerpt_span, new.count('\n') + 12)
            updated = updated.replace(old, new, 1)
        edits_applied = len(hunks)
        if path.suffix == '.py':
            try:
                compile(updated, str(path), 'exec')
            except SyntaxError as error:
                raise ValueError('SyntaxError: ' + str(error)) from error
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(dir=path.parent, prefix='.pi-edit-', delete=False) as handle:
                temporary = pathlib.Path(handle.name)
                handle.write(updated.encode('utf-8'))
                handle.flush()
                os.fsync(handle.fileno())
            temporary.chmod(stat.S_IMODE(path.stat().st_mode))
            os.replace(temporary, path)
        finally:
            if temporary is not None and temporary.exists():
                temporary.unlink()
        text = updated
        version = hashlib.sha256(path.read_bytes()).hexdigest()
    start, end = args.get('start_line', 1), args.get('end_line', 160)
    if changed_line is not None:
        start = max(1, changed_line - 5)
        end = start + min(159, excerpt_span)
    if type(start) is not int or type(end) is not int or start < 1 or end < start or end-start >= 500:
        raise ValueError('read range must contain 1 to 500 lines')
    lines = text.splitlines()
    excerpt = '\n'.join(str(i+1) + ': ' + lines[i] for i in range(start-1, min(end, len(lines))))
    print(json.dumps({'path':str(relative), 'sha256':version, 'total_lines':len(lines),
                      'content':excerpt[:20000], 'truncated':len(excerpt)>20000,
                      'changed_start_line':changed_line,
                      'edits_applied':edits_applied,
                      'syntax_checked':args['operation']=='edit' and path.suffix=='.py'}))
except Exception as error:
    print(json.dumps({'error':type(error).__name__, 'details':str(error)}))
    sys.exit(2)
'''

_ASSERTIONS = r'''
import ast, faulthandler, json, os, sys, time, traceback
os.chdir(sys.argv[1])
request = json.loads(sys.argv[2])
source = request['script']
if 'timeout_seconds' in request:
    faulthandler.enable()
    deadline = float(os.environ.get('PI_AGENT_EXECUTION_DEADLINE', time.monotonic() + request['timeout_seconds']))
    faulthandler.dump_traceback_later(max(0.001, deadline - time.monotonic() - 0.25))
seen = set()
metadata = {'passed':False, 'assertions_executed':0, 'error_type':None, 'script_completed':False}
try:
    tree = ast.parse(source, filename='regression_assertions.py')
    lines = {node.lineno for node in ast.walk(tree) if isinstance(node, ast.Assert)}
    if not lines:
        raise ValueError('at least one Python assert is required')
    def trace(frame, event, arg):
        if event == 'line' and frame.f_code.co_filename == 'regression_assertions.py' and frame.f_lineno in lines:
            seen.add(frame.f_lineno)
        return trace
    sys.settrace(trace)
    exec(compile(tree, 'regression_assertions.py', 'exec'), {'__name__':'__main__'})
    metadata['script_completed'] = True
    if not seen:
        raise ValueError('no assertion was executed')
    metadata['passed'] = True
except BaseException as error:
    metadata['error_type'] = type(error).__name__
    traceback.print_exc()
finally:
    faulthandler.cancel_dump_traceback_later()
    sys.settrace(None)
    metadata['assertions_executed'] = len(seen)
    print('\n_PI_ASSERTION_RESULT_' + json.dumps(metadata), flush=True)
sys.exit(0 if metadata['passed'] else 1)
'''


async def _execute(executor: ShellExecutor, helper: str, payload: JSONObject,
                   timeout_seconds: float = 120) -> ShellRunResult:
    command = 'python -c ' + shlex.quote(helper) + ' /testbed ' + shlex.quote(json.dumps(payload))
    return await executor.execute(executor.resolve(ShellExecRequest(command, timeout_seconds=timeout_seconds)))


class ContainerFileTool:
    """Container-only exact edit, with optimistic version and pre-write syntax checks."""

    def __init__(self, executor: ShellExecutor, operation: Literal['read', 'edit']) -> None:
        self._executor, self._operation = executor, operation
        properties: dict[str, JSONValue] = {'path': {'type': 'string'}}
        required: list[JSONValue] = ['path']
        if operation == 'read':
            properties.update(start_line={'type': 'integer'}, end_line={'type': 'integer'})
            description = 'Read a UTF-8 container file with line numbers and its SHA-256 version. Paths are relative to /testbed; default lines 1-160, maximum 500 lines.'
        else:
            properties.update(
                expected_sha256={'type': 'string'},
                old_text={'type': 'string'},
                new_text={'type': 'string'},
                edits={
                    'type': 'array',
                    'items': {
                        'type': 'object',
                        'properties': {'old_text': {'type': 'string'}, 'new_text': {'type': 'string'}},
                        'required': ['old_text', 'new_text'],
                        'additionalProperties': False,
                    },
                },
            )
            required += ['expected_sha256']
            description = 'Atomically replace one region (old_text/new_text) or multiple regions (edits=[{old_text, new_text}, ...]) in a container file. First read its SHA-256. Stale, ambiguous, or syntactically invalid Python edits are rejected without changing the file. Use this instead of line-index or sed edits.'
        self._definition = ToolDefinition(operation, description,
            {'type': 'object', 'properties': properties, 'required': required, 'additionalProperties': False},
            side_effects='read' if operation == 'read' else 'write', requires_approval=True,
            retry_safe=operation == 'read', replay_safe=operation == 'read', timeout_seconds=90)

    @property
    def definition(self) -> ToolDefinition:
        return self._definition

    async def execute(self, arguments: JSONObject, context: ToolExecutionContext) -> ToolOutput:
        del context
        result = await _execute(self._executor, _FILES, {**arguments, 'operation': self._operation})
        try:
            record = json.loads(result.stdout.text)
            if not isinstance(record, dict):
                raise ValueError('expected file result')
        except (ValueError, TypeError):
            return ToolOutput('Container helper returned invalid or truncated output.', is_error=True)
        return ToolOutput(json.dumps(record, ensure_ascii=False), cast(JSONValue, record),
                          is_error=result.exit_code != 0 or result.stdout.truncated)


class AssertionVerifier:
    """Run identical self-contained assertions on original and candidate containers.

    Borrow the workspace. Own/close both disposable verification copies.
    This is regression evidence, not a replacement for official hidden grading.
    """

    def __init__(self, environment: TaskEnvironment, factory: Callable[[], TaskEnvironment] | None,
                 task: CodingTask, image_id: str, *, timeout_seconds: float = 60,
                 on_cleanup_failure: Callable[[], None] | None = None) -> None:
        if not isfinite(timeout_seconds) or timeout_seconds <= 0:
            raise ValueError('verification timeout must be positive and finite')
        self._environment, self._factory, self._task, self._image_id = environment, factory, task, image_id
        self._timeout_seconds = timeout_seconds
        self._on_cleanup_failure = on_cleanup_failure
        self._cleanup_failed = False
        self._verified: str | None = None
        self._records: list[JSONValue] = []
        self._status = 'missing'
        self._definition = ToolDefinition('verify',
            'Execute a self-contained Python regression script containing assert statements in disposable original and patched containers. The SAME script must fail on the original and pass on the patch, with assertions actually executed. Each script has a time limit; timeout returns diagnostics and preserves your working container. Imports must refer to production code, not newly created helper files. Print-only checks are refused. Does not expose official hidden tests.',
            {'type': 'object', 'properties': {'script': {'type': 'string'}}, 'required': ['script'], 'additionalProperties': False},
            side_effects='write', requires_approval=True, retry_safe=False, replay_safe=False)

    @property
    def definition(self) -> ToolDefinition:
        return self._definition

    def snapshot(self, patch: str) -> dict[str, JSONValue]:
        digest = hashlib.sha256(patch.encode()).hexdigest()
        return {'status': self._status, 'current_patch_verified': bool(patch.strip()) and self._verified == digest,
                'verified_patch_sha256': self._verified, 'current_patch_sha256': digest,
                'attempts': list(self._records)}

    async def progress(self) -> dict[str, JSONValue]:
        verified = False
        if self._verified is not None:
            verified = self.snapshot(await self._environment.export_patch())['current_patch_verified'] is True
        return {'status': self._status, 'current_patch_verified': verified}

    async def _copy(self, source: str, patch: str | None) -> ShellRunResult:
        assert self._factory is not None
        copy = self._factory()
        if copy is self._environment:
            raise ValueError('verification factory must not return the working environment')
        try:
            image = await copy.start(self._task)
            if image != self._image_id:
                raise ValueError('verification image identity differs from the workspace')
            if patch is not None:
                if not isinstance(copy, RestorableTaskEnvironment):
                    raise ValueError('verification copy must support patch restoration')
                await copy.restore_patch(patch)
            result = await _execute(copy, _ASSERTIONS,
                {'script': source, 'timeout_seconds': self._timeout_seconds}, self._timeout_seconds)
            if patch is not None and not result.timed_out and await copy.export_patch() != patch:
                raise VerificationStateChangedError('verification script changed candidate files')
            return result
        finally:
            try:
                await join_cleanup(asyncio.create_task(copy.close()))
            except Exception:
                self._cleanup_failed = True
                if self._on_cleanup_failure is not None:
                    self._on_cleanup_failure()
                raise

    async def execute(self, arguments: JSONObject, context: ToolExecutionContext) -> ToolOutput:
        del context
        self._verified, self._status = None, 'failed'
        source = arguments.get('script')
        if not isinstance(source, str) or not source.strip() or len(source) > 65536:
            return ToolOutput('Provide a self-contained assertion script of at most 64 KB.', is_error=True)
        try:
            has_assert = any(isinstance(node, ast.Assert) for node in ast.walk(ast.parse(source)))
        except SyntaxError:
            has_assert = False
        if not has_assert:
            return ToolOutput('A valid Python assert statement is required; print-only checks are not verification.', is_error=True)
        if self._factory is None:
            return ToolOutput('A clean baseline environment factory was not configured.', is_error=True)
        patch = await self._environment.export_patch()
        digest = hashlib.sha256(patch.encode()).hexdigest()
        results: list[ShellRunResult] = []
        for phase, copy_patch in (('baseline', None), ('candidate', patch)):
            try:
                result = await self._copy(source, copy_patch)
            except (TimeoutError, SandboxUnavailableError) as error:
                if self._cleanup_failed:
                    raise
                record: JSONObject = {'status': 'candidate_modified' if isinstance(error, VerificationStateChangedError) else 'execution_failed', 'phase': phase,
                    'timed_out': isinstance(error, TimeoutError), 'accepted': False,
                    'error_type': type(error).__name__, 'workspace_status': 'available',
                    'patch_sha256': digest}
                self._records.append(record)
                return ToolOutput(json.dumps(record) + '\nTemporary verification environment failed. '
                    'The working patch is preserved. Inspect diagnostics before trying a revised script.',
                    record, is_error=True)
            results.append(result)
            if result.timed_out:
                self._status = 'timeout'
                record = {'status': 'timeout', 'phase': phase, 'timed_out': True,
                    'timeout_seconds': result.timeout_seconds, 'accepted': False,
                    'cleanup_status': 'completed', 'workspace_status': 'available',
                    'patch_sha256': digest, 'stdout': result.stdout.text[-12000:],
                    'stderr': result.stderr.text[-12000:],
                    'output_truncated': result.stdout.truncated or result.stderr.truncated}
                self._records.append(record)
                return ToolOutput(json.dumps(record) + '\nVerification did not complete. '
                    'The disposable execution was cleaned up; the working patch is preserved. '
                    'Inspect the last output, narrow or instrument the script, then decide whether to verify again.',
                    record, is_error=True)
        before, after = results
        def metadata(result: ShellRunResult) -> dict[str, JSONValue]:
            lines = [line.removeprefix('_PI_ASSERTION_RESULT_') for line in result.stdout.text.splitlines()
                     if line.startswith('_PI_ASSERTION_RESULT_')]
            try:
                record = json.loads(lines[-1])
                return cast(dict[str, JSONValue], record) if isinstance(record, dict) else {}
            except (IndexError, ValueError):
                return {}
        original, candidate = metadata(before), metadata(after)
        current_patch = await self._environment.export_patch()
        valid = (before.exit_code == 1 and original.get('script_completed') is False
                 and original.get('error_type') in {'AssertionError', 'TypeError', 'AttributeError', 'ValueError'}
                 and after.exit_code == 0 and candidate.get('passed') is True
                 and isinstance(candidate.get('assertions_executed'), int) and cast(int, candidate['assertions_executed']) > 0
                   and bool(patch.strip()) and current_patch == patch
                   and not any(result.stdout.truncated or result.stderr.truncated for result in (before, after)))
        record = {'script_sha256': hashlib.sha256(source.encode()).hexdigest(),
            'baseline': original, 'candidate': candidate, 'baseline_exit_code': before.exit_code,
            'candidate_exit_code': after.exit_code, 'accepted': valid,
            'patch_sha256': digest, 'workspace_unchanged': current_patch == patch}
        self._records.append(record)
        if valid:
            self._verified, self._status = str(record['patch_sha256']), 'red_green'
        content = json.dumps(record) + '\nBASELINE:\n' + (before.stdout.text + before.stderr.text)[-12000:] + '\nCANDIDATE:\n' + (after.stdout.text + after.stderr.text)[-12000:]
        if not valid:
            content += '\nNot verified: the same assertions must detect the original defect and pass on the current nonempty patch. Fix the code or strengthen your regression assertions.'
        return ToolOutput(content, record, is_error=not valid)


BudgetPlacement = Literal["tail_inline", "late_only_tail"]

_LATE_TAIL_REQUESTS = 6
_LATE_TAIL_SECONDS = 180.0


class BudgetFeedback:
    """Request-only feedback; final inputs are persisted by RecordingModelProvider.

    ``late_only_tail`` (default) injects nothing during normal exploration and
    appends the reminder to the last message copy only when finalizing, keeping
    the KV-cache prefix intact. ``tail_inline`` appends the reminder to the last
    message copy on every request. Neither placement ever inserts a mutable
    system message at messages[1], so the role sequence stays provider-valid and
    thinking-mode tool continuations remain intact.
    """

    def __init__(self, max_requests: int, timeout_seconds: float, *,
                 clock: Callable[[], float] = time.monotonic, used_requests: int = 0,
                 deadline: float | None = None, verifier: AssertionVerifier | None = None,
                 placement: BudgetPlacement = 'late_only_tail') -> None:
        if placement not in ('tail_inline', 'late_only_tail'):
            raise ValueError('unknown budget feedback placement')
        self._maximum, self._used, self._clock = max_requests, used_requests, clock
        self._deadline = deadline if deadline is not None else clock() + timeout_seconds
        self._verifier, self._placement = verifier, placement

    async def prepare(self, context: ProviderRequestContext, plan: ContextPlan) -> ContextPlan:
        status: JSONValue = 'missing' if self._verifier is None else await self._verifier.progress()
        remaining = max(0, int(self._deadline - self._clock()))
        after = max(0, self._maximum - context.request_number)
        verified = isinstance(status, dict) and status.get('current_patch_verified') is True
        if self._placement == 'late_only_tail' and not (
            after <= _LATE_TAIL_REQUESTS or remaining <= _LATE_TAIL_SECONDS or verified
        ):
            return plan
        record = {'requests_used_before_this': self._used + context.request_number - 1,
                  'requests_remaining_after_this': after, 'seconds_remaining_at_preparation': remaining,
                  'verification_status': status}
        instruction = 'Batch independent reads in one bash call. Use read/edit for source changes. Run verify with meaningful assertions before finishing; existing tests alone may miss the reported defect.'
        if after <= 4 or remaining <= 150 or self._placement == 'late_only_tail':
            instruction = 'FINALIZATION: reserve remaining requests for verify and a final answer. Stop exploration and Git history searches. Do not discard a working patch as cleanup. ' + instruction
        reminder_content = '[Evaluation feedback at request preparation; wall time includes rate-limit waits]\n' + json.dumps(record) + '\n' + instruction
        messages = plan.messages
        if messages and messages[-1].role in ('user', 'tool'):
            decorated = replace(messages[-1], content=messages[-1].content + '\n\n' + reminder_content)
            return replace(plan, messages=messages[:-1] + (decorated,))
        return replace(plan, messages=messages + (Message('user', reminder_content),))
