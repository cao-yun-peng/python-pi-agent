"""Drive production supervisor deadlines with fake time and fake process I/O."""
import io
import json
import signal
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from pi_agent_py.application.evaluation._command import COMMAND_SUPERVISOR


class Pipe:
    def __init__(self, fd, chunks):
        self.fd, self.chunks, self.closed = fd, list(chunks), False

    def fileno(self):
        return self.fd

    def close(self):
        self.closed = True


class SupervisorTests(unittest.TestCase):
    def run_supervisor(self, *, hang=False, unkillable_pipe=False, chunks=(b'progress before timeout\n',)):
        now = [0.0]
        signals = []
        process = SimpleNamespace(pid=4321, returncode=None,
            stdout=Pipe(10, chunks), stderr=Pipe(11, (b'diagnostic\n',)))

        def poll():
            if not hang and now[0] >= 0.15 and process.returncode is None:
                process.returncode = 0
            return process.returncode

        process.poll = poll
        process.wait = lambda timeout: process.returncode

        def killpg(pid, sig):
            self.assertEqual(pid, process.pid)
            signals.append(sig)
            if sig == 9 and process.returncode is None:
                process.returncode = -sig

        class Selector:
            def __init__(self):
                self.keys = {}

            def register(self, stream, events, name):
                self.keys[stream.fd] = SimpleNamespace(fileobj=stream, data=name)

            def unregister(self, stream):
                del self.keys[stream.fd]

            def get_map(self):
                return self.keys

            def select(self, timeout):
                now[0] += timeout
                poll()
                return [(key, None) for key in self.keys.values()
                        if key.fileobj.chunks or (process.returncode is not None and not unkillable_pipe)]

            def close(self):
                pass

        def read(fd, maximum):
            pipe = process.stdout if fd == 10 else process.stderr
            return pipe.chunks.pop(0) if pipe.chunks else b''

        output = io.StringIO()
        with patch('subprocess.Popen', return_value=process), patch('selectors.DefaultSelector', Selector), \
             patch('os.set_blocking'), patch('os.killpg', side_effect=killpg, create=True), \
             patch('signal.SIGKILL', 9, create=True), \
             patch('os.read', side_effect=read), patch('time.monotonic', side_effect=lambda: now[0]), \
             patch('sys.argv', ['supervisor', json.dumps({'command': 'fixture', 'timeout_seconds': 1})]), \
             patch('sys.stdout', output):
            exec(compile(COMMAND_SUPERVISOR, 'command-supervisor', 'exec'), {})
        self.assertTrue(process.stdout.closed and process.stderr.closed)
        return json.loads(output.getvalue()), signals

    def test_timeout_kills_ignoring_process_group_and_preserves_partial_output(self):
        result, signals = self.run_supervisor(hang=True)
        self.assertTrue(result['timed_out'])
        self.assertTrue(result['cleanup_complete'])
        self.assertIn(signal.SIGTERM, signals)
        self.assertIn(9, signals)
        self.assertEqual(result['stdout'], 'progress before timeout\n')
        self.assertEqual(result['stderr'], 'diagnostic\n')

    def test_normal_completion_and_bounded_output_tail(self):
        result, _ = self.run_supervisor(chunks=(b'a' * 65536, b'b' * 65536, b'last output'))
        self.assertFalse(result['timed_out'])
        self.assertEqual(result['exit_code'], 0)
        self.assertTrue(result['stdout_truncated'])
        self.assertEqual(len(result['stdout']), 65536)
        self.assertTrue(result['stdout'].endswith('last output'))

    def test_unclosed_pipes_are_not_reported_as_confirmed_cleanup(self):
        result, _ = self.run_supervisor(hang=True, unkillable_pipe=True)
        self.assertTrue(result['timed_out'])
        self.assertFalse(result['cleanup_complete'])
