"""Keep a single Windows operator while replacing isolated project sessions."""
from concurrent.futures import Future
from contextlib import ExitStack
import json
import queue
import sqlite3
import subprocess
import threading

from .desktop import BINARY, session


class OperatorHost:
    """The launcher owns the pipe and session lifetime, never the web page.

    An already-open recording or a delayed POST must never land in another
    project. Each switch starts a fresh origin with its own owner credential.
    Only retire the original origin after the host has verified its successor.
    """

    def __init__(self, home, state, workspace):
        self.home = home
        self.state = state
        self.workspace = workspace
        self._requests = queue.Queue()
        self._replies = queue.Queue()
        self._gate = threading.Lock()
        self._lifecycle = threading.Lock()
        self._active = None
        self._closed = threading.Event()

    def _destination(self, target):
        project = None
        pane = self.workspace
        if target.parent == self.state / "projects":
            pane, project = "projects", target.name
        elif target.parent == self.state / "imports":
            pane, project = "review", "Import " + target.name[:8]
        elif target != self.home:
            raise ValueError("Choose a project in the local library.")
        if target != self.home and (target.resolve() != target or not (target / "cameras.json").is_file()):
            raise ValueError("Project no longer available.")
        return (self.workspace if target == self.home else pane), project

    def _request(self, source, target):
        # A stale request cannot queue up behind a change of project. The
        # HTTP worker never tries to shut down its own server thread.
        if not self._gate.acquire(blocking=False):
            raise RuntimeError("A project change is already in progress.")
        try:
            with self._lifecycle:
                if self._closed.is_set() or source is not self._active:
                    raise RuntimeError("This workspace is no longer active.")
                result = Future()
                self._requests.put((target, result))
            result.result(timeout=45)
        finally:
            self._gate.release()

    def _prepare(self, resources, target):
        generation = object()

        def select(path):
            self._request(generation, path)

        api = resources.enter_context(session(
            target, state_dir=self.state, select=select,
            return_home=None if target == self.home else lambda: select(self.home),
        ))
        return generation, api

    def _reader(self, stream):
        try:
            for reply in stream:
                self._replies.put(reply.strip())
        finally:
            self._replies.put(None)

    def _switch(self, child, target, current, result):
        with ExitStack() as candidate:
            try:
                pane, label = self._destination(target)
                generation, api = self._prepare(candidate, target)
                # Keep credentials off argv, HTTP responses and the WebView.
                data = dict(port=api.port, token=api._token, project=label, workspace=pane)
                child.stdin.write((json.dumps(data) + "\n").encode("ascii"))
                child.stdin.flush()
                reply = self._replies.get(timeout=15)
                if reply != f"ready:{api.port}".encode("ascii"):
                    raise RuntimeError("The operator rejected the new workspace.")
            except (OSError, ValueError, RuntimeError, sqlite3.Error, queue.Empty):
                result.set_exception(RuntimeError("Could not switch workspace."))
                return current
            self._active = generation
            result.set_result(None)
            current.close()
            return candidate.pop_all()

    def run(self):
        pane, label = self._destination(self.home)
        args = [] if pane == "wall" else ["--" + pane]
        if label:
            args.extend(["--project", label])
        current = ExitStack()
        try:
            self._active, api = self._prepare(current, self.home)
            with subprocess.Popen(
                [str(BINARY), "--port", str(api.port), "--switchable", *args],
                cwd=BINARY.parent, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            ) as child:
                reader = threading.Thread(target=self._reader, args=(child.stdout,), daemon=True)
                reader.start()
                child.stdin.write((api._token + "\n").encode("ascii"))
                child.stdin.flush()
                while child.poll() is None:
                    try:
                        target, result = self._requests.get(timeout=.2)
                    except queue.Empty:
                        continue
                    current = self._switch(child, target, current, result)
                return child.returncode
        finally:
            with self._lifecycle:
                self._closed.set()
                self._active = None
                while not self._requests.empty():
                    _, pending = self._requests.get_nowait()
                    pending.set_exception(RuntimeError("The operator closed."))
            current.close()
