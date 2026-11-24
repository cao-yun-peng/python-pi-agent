"""Linux in-container command supervisor; no host process starts on import."""

# Executed by the image's python3, outside the untrusted shell's process group.
# This is process-group cleanup, not containment of deliberately detached jobs.
COMMAND_SUPERVISOR = r'''
import json, os, selectors, signal, subprocess, sys, time
args = json.loads(sys.argv[1])
deadline = time.monotonic() + args['timeout_seconds']
environment = dict(os.environ, PI_AGENT_EXECUTION_DEADLINE=str(deadline))
process = subprocess.Popen(['/bin/bash', '-lc', args['command']],
    start_new_session=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=environment)
selector = selectors.DefaultSelector()
buffers = {'stdout': bytearray(), 'stderr': bytearray()}
truncated = {'stdout': False, 'stderr': False}
limit = 65536
for name, stream in (('stdout', process.stdout), ('stderr', process.stderr)):
    os.set_blocking(stream.fileno(), False)
    selector.register(stream, selectors.EVENT_READ, name)
timed_out, cleanup_complete = False, True
kill_at = None
drain_until = None
def stop(sig):
    try:
        os.killpg(process.pid, sig)
    except ProcessLookupError:
        pass
try:
    while True:
        now = time.monotonic()
        if not timed_out and now >= deadline:
            timed_out = True
            stop(signal.SIGTERM)
            kill_at = now + 0.5
        if kill_at is not None and now >= kill_at:
            stop(signal.SIGKILL)
            kill_at = None
            drain_until = now + 2
        for key, _ in selector.select(0.05):
            data = os.read(key.fileobj.fileno(), 65536)
            if not data:
                selector.unregister(key.fileobj)
                key.fileobj.close()
                continue
            output = buffers[key.data]
            output.extend(data)
            if len(output) > limit:
                del output[:-limit]
                truncated[key.data] = True
        if process.poll() is not None and not selector.get_map():
            break
        if drain_until is not None and time.monotonic() >= drain_until:
            cleanup_complete = False
            break
finally:
    stop(signal.SIGKILL)
    for key in list(selector.get_map().values()):
        key.fileobj.close()
    selector.close()
    try:
        process.wait(timeout=2)
    except subprocess.TimeoutExpired:
        cleanup_complete = False
print(json.dumps({'exit_code': process.returncode, 'timed_out': timed_out,
    'cleanup_complete': cleanup_complete,
    'stdout': bytes(buffers['stdout']).decode('utf-8', errors='replace'),
    'stderr': bytes(buffers['stderr']).decode('utf-8', errors='replace'),
    'stdout_truncated': truncated['stdout'], 'stderr_truncated': truncated['stderr']}), flush=True)
'''
