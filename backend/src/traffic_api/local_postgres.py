"""Scope a native loopback PostgreSQL cluster to a Windows dashboard task.

VS Code can terminate the entire terminal tree without running Python finally
blocks. A short launcher gives the database supervisor its own process group.
Its only connection to the dashboard is a private pipe. EOF also occurs on
forced exit, so it can request a PostgreSQL checkpoint and clean shutdown.
"""
from contextlib import contextmanager
import os
from pathlib import Path
import subprocess
import sys


_FLAGS = getattr(subprocess, 'CREATE_NO_WINDOW', 0) | getattr(subprocess, 'CREATE_NEW_PROCESS_GROUP', 0)


def _identity(data, port):
    # PostgreSQL's first four lines identify a particular server incarnation.
    lines = (data / 'postmaster.pid').read_text(encoding='utf-8').splitlines()
    if (len(lines) < 6 or Path(lines[1]).resolve() != data
            or int(lines[3]) != port or lines[5] != '127.0.0.1'
            or int(lines[0]) <= 0 or int(lines[2]) <= 0):
        raise RuntimeError(f'Unexpected PostgreSQL identity for {data} on port {port}')
    return tuple(lines[:4])


@contextmanager
def _exclusive(data):
    # Reject a second task while an owned server is starting, active or closing.
    # The OS releases this lock even if its owner exits unexpectedly.
    with (data.parent / (data.name + '.task.lock')).open('a+b') as lock:
        if os.name == 'nt':
            import msvcrt
            lock.seek(0)
            try:
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError as exc:
                raise RuntimeError(f'Another task is using {data}') from exc
        yield


@contextmanager
def _cluster(ctl, data, port, log):
    def control(*args):
        return subprocess.run(
            [str(ctl), '-D', str(data), *args], stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=sys.stderr, creationflags=_FLAGS,
        ).returncode

    with _exclusive(data):
        status = control('status')
        if status == 0:
            _identity(data, port)
            yield
            return  # Manually started server. Only its owner can stop it.
        if status != 3:
            raise RuntimeError(f'pg_ctl status failed for {data} ({status})')
        if control('-l', str(log), '-o', f'-h 127.0.0.1 -p {port}', '-w', '-t', '120', 'start'):
            raise RuntimeError(f'PostgreSQL startup failed. Check {log}')
        owned = _identity(data, port)
        try:
            yield
        finally:
            if (data / 'postmaster.pid').exists():
                if _identity(data, port) != owned:
                    raise RuntimeError('PostgreSQL restarted independently. Leaving the new server running.')
                if control('-m', 'fast', '-w', '-t', '120', 'stop'):
                    raise RuntimeError(f'PostgreSQL shutdown failed. Check {log}')


@contextmanager
def managed_postgres(root, data, port, log):
    """Start an initialized project cluster if needed and clean up only our start."""
    root = Path(root).resolve()
    data, log = Path(data), Path(log)
    if (data.resolve() != data or log.resolve() != log
            or not data.is_relative_to(root / 'data') or not log.is_relative_to(root / 'data')
            or not (data / 'PG_VERSION').is_file()):
        raise RuntimeError('Expected initialized checkout-local PostgreSQL data and log paths')
    ctl = root / '.toolchain/postgresql/pgsql/bin/pg_ctl.exe'
    log.parent.mkdir(parents=True, exist_ok=True)
    # No server or supervisor inherits a VS Code terminal handle. The short
    # launcher exits before we proceed, separating its child from task cleanup.
    args = [sys.executable, '-I', '-S', __file__, 'launch', str(ctl), str(data), str(port), str(log)]
    supervisor_log = log.with_suffix('.supervisor.log')
    if supervisor_log.resolve() != supervisor_log:
        raise RuntimeError('Expected a checkout-local PostgreSQL supervisor log')
    with supervisor_log.open('ab') as errors, subprocess.Popen(
        args, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=errors, creationflags=_FLAGS
    ) as launcher:
        launcher.wait(timeout=15)
        _expect(launcher.stdout, b'ready', log)
        try:
            yield
        finally:
            launcher.stdin.close()
            _expect(launcher.stdout, b'stopped', log)


def _expect(stream, state, log):
    line = stream.readline().strip()
    if line != state:
        reason = line.decode('utf-8', errors='replace') or f"Check {log.with_suffix('.supervisor.log')}"
        raise RuntimeError(f'PostgreSQL task failed. {reason}')


def _notify(message):
    # A terminated terminal closes the reader. Avoid a buffered stdout error
    # on interpreter shutdown when that happens on Windows.
    try:
        os.write(1, (message + '\n').encode('utf-8'))
    except OSError:
        return False
    return True


def _run():
    if sys.argv[1] == 'launch':
        subprocess.Popen(
            [sys.executable, '-I', '-S', __file__, 'supervise', *sys.argv[2:]],
            stdin=sys.stdin, stdout=sys.stdout, stderr=sys.stderr, creationflags=_FLAGS,
        )
        return
    if sys.argv[1] != 'supervise':
        raise SystemExit('Only the local database launcher may invoke this helper.')
    _, _, ctl, data, port, log = sys.argv
    try:
        with _cluster(Path(ctl), Path(data), int(port), Path(log)):
            if _notify('ready'):
                sys.stdin.buffer.read(1)
        _notify('stopped')
    except Exception as exc:
        print(str(exc), file=sys.stderr, flush=True)
        _notify(str(exc))


if __name__ == '__main__':
    _run()
