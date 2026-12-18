"""Stateful WebAssembly Python sessions. Execution and isolation live in Rust."""
import os
from _thread import RLock
from ._native import ExecutionResult, Host

__version__ = "0.5.0"


def _dispatcher(tools, auto_json):
    if not tools:
        return None
    if any(not isinstance(k, str) or not callable(v) for k, v in tools.items()):
        raise TypeError("tools must map names to callables")
    import json

    def dispatch(name, raw, allowed):
        if name not in tools:
            return False, True, "Lunknown tool"
        if not allowed:
            return False, True, "Ptool quota exceeded"
        try:
            obj = json.loads(raw) if auto_json else raw
            fn = tools[name]
            if isinstance(obj, dict):
                value = fn(**obj)
            elif isinstance(obj, list):
                value = fn(*obj)
            else:
                value = fn(obj)
            return True, False, value if isinstance(value, str) else json.dumps(value)
        except BaseException as exc:
            return True, True, "R" + str(exc)
    return dispatch


class PythonSandbox:
    def __init__(self, max_concurrent_instances=16, max_memory_mb=128,
                 max_output_mb=2, max_tool_calls_per_eval=16):
        if min(max_concurrent_instances, max_memory_mb, max_output_mb) < 1 or max_tool_calls_per_eval < 0:
            raise ValueError("invalid resource limit")
        self._capacity = self._available = max_concurrent_instances
        self._lock = RLock()
        self._host = Host(os.path.dirname(os.path.abspath(__file__)), max_memory_mb << 20,
                          max_output_mb << 20, max_tool_calls_per_eval, self._capacity)

    def trim(self):
        return self._host.trim()

    def create_session(self, tools=None, auto_json=True, *, full=False):
        return PythonSession(self, dict(tools or {}), auto_json, full)

    def prewarm_full_sessions(self, count=1):
        if not 1 <= count <= self._capacity:
            raise ValueError("count must fit within session capacity")
        from contextlib import ExitStack
        with ExitStack() as stack:
            for _ in range(count):
                stack.enter_context(self.create_session(full=True))

    def create_async_session(self, **kwargs):
        return AsyncPythonSession(self, kwargs)

    def eval(self, code, **kwargs):
        with self.create_session() as session:
            return session.eval(code, **kwargs)


class PythonSession:
    def __init__(self, sandbox, tools, auto_json, full):
        self._lock = RLock()
        self._session = None
        self._busy = False
        self._dispatch = _dispatcher(tools, auto_json)
        self._full = full
        self.box = sandbox
        with sandbox._lock:
            if not sandbox._available:
                raise RuntimeError("session capacity exhausted")
            sandbox._available -= 1
        try:
            self._session = sandbox._host.open(full, self._dispatch)
        except BaseException:
            with sandbox._lock:
                sandbox._available += 1
            raise

    def _check(self):
        if self._session is None or self._busy:
            raise RuntimeError("session closed or busy")

    def eval(self, code, timeout_ms=5000):
        with self._lock:
            self._check()
            if not isinstance(timeout_ms, int) or not 0 < timeout_ms <= 86400000:
                raise ValueError("invalid timeout")
            self._busy = True
            try:
                result = self._session.eval(code, timeout_ms)
            finally:
                self._busy = False
            if result.exit_code == -1:
                self.close()
            return result

    def reset(self):
        with self._lock:
            self._check()
            self._session.close()
            try:
                self._session = self.box._host.open(self._full, self._dispatch)
            except BaseException:
                self.close()
                raise

    def close(self):
        with self._lock:
            if self._busy:
                raise RuntimeError("session busy")
            if self._session is not None:
                self._session.close()
                self._session = self._dispatch = None
                with self.box._lock:
                    self.box._available += 1

    def __del__(self):
        if getattr(self, "_session", None) is not None:
            self.close()

    def __enter__(self):
        self._check()
        return self

    def __exit__(self, *exc):
        self.close()


class AsyncPythonSession:
    def __init__(self, box, kwargs):
        import asyncio
        self._thread = asyncio.to_thread
        self.box, self.kwargs = box, kwargs

    async def __aenter__(self):
        self.session = await self._thread(self.box.create_session, **self.kwargs)
        return self

    async def eval(self, *args, **kwargs):
        return await self._thread(self.session.eval, *args, **kwargs)

    async def reset(self):
        await self._thread(self.session.reset)

    async def close(self):
        await self._thread(self.session.close)

    async def __aexit__(self, *exc):
        await self.close()
