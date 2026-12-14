"""Stateful RustPython sessions running in separate Wasmtime stores."""
import asyncio
import ctypes
import hashlib
from types import SimpleNamespace
from contextlib import ExitStack
from queue import Empty, LifoQueue
import json
import platform
import sysconfig
import threading
import time
import weakref
from dataclasses import dataclass
from pathlib import Path

# Wasmtime 51 selects its DLL using the OS architecture on Windows ARM.
if sysconfig.get_platform() == "win-amd64" and platform.machine() == "ARM64":
    from unittest.mock import patch
    with patch.object(platform, "machine", return_value="AMD64"):
        import wasmtime as w
else:
    import wasmtime as w


@dataclass(frozen=True)
class ExecutionResult:
    exit_code: int
    stdout: str
    stderr: str
    timed_out: bool
    tool_calls_used: int
    truncated: bool = False


def _clock(engine, stop, clock):
    # Windows waits can round up to the OS scheduler tick.
    while not stop.wait(0.005):
        with clock.lock:
            ticks = (time.monotonic_ns() - clock.last) // 5_000_000
            clock.last += ticks * 5_000_000
            for _ in range(ticks):
                engine.increment_epoch()


class PythonSandbox:
    def __init__(self, max_concurrent_instances=16, max_memory_mb=128,
                 max_output_mb=2, max_tool_calls_per_eval=16):
        if min(max_concurrent_instances, max_memory_mb, max_output_mb) < 1 or max_tool_calls_per_eval < 0:
            raise ValueError("invalid resource limit")
        self.idle = LifoQueue(max_concurrent_instances)
        self.slots = threading.BoundedSemaphore(max_concurrent_instances)
        self.memory_limit = max_memory_mb << 20
        self.output_limit = max_output_mb << 20
        self.quota = max_tool_calls_per_eval
        config = w.Config()
        config.epoch_interruption = True
        config.cranelift_opt_level = "speed"
        config.cache = True
        self.engine = w.Engine(config)
        self._load_lock = threading.RLock()
        self._modules = {}
        self._local = Path(__file__).with_name("_local")
        self._layout = json.loads(Path(__file__).with_name("layout.json").read_text())
        self._prepared = {}
        manifest = self._local / "manifest.json"
        if manifest.is_file():
            meta = json.loads(manifest.read_text())
            if meta["layout"] == self._layout and meta["version"] == "0.4.0":
                self._prepared = meta
        stop = threading.Event()
        weakref.finalize(self, stop.set)
        self.literal_idle = LifoQueue(max_concurrent_instances)
        self.template = None
        self.full_idle = LifoQueue(max_concurrent_instances)
        self.rodata = self._layout["start"], self._layout["end"]
        self.clock = SimpleNamespace(lock=threading.Lock(), last=time.monotonic_ns())
        threading.Thread(target=_clock, args=(self.engine, stop, self.clock), daemon=True).start()

    def _load(self, name):
        with self._load_lock:
            if name in self._modules:
                return self._modules[name]
            module = None
            if self._prepared:
                # Only load locally generated native code in the trusted
                # package directory, never user-specified cache paths.
                path = self._local / (name + ".cwasm")
                if path.is_file():
                    try:
                        module = w.Module.deserialize_file(self.engine, str(path))
                    except w.WasmtimeError:
                        pass  # Different CPU or Wasmtime configuration.
            if module is None:
                raw = Path(__file__).with_name(name + ".wasm").read_bytes()
                if name == "guest" and hashlib.sha256(raw).hexdigest() != self._layout["sha256"]:
                    raise RuntimeError("guest layout does not match the linked module")
                module = w.Module(self.engine, raw)
            if name == "guest" and self._prepared:
                blob = (self._local / "template.bin").read_bytes()
                lo, hi = self.rodata
                if (hashlib.sha256(blob).hexdigest() != self._prepared["snapshot"]
                        or len(blob) < lo or (len(blob)-lo+hi) % 65536):
                    raise RuntimeError("invalid local template")
                self.template = ((0, blob[:lo]), (hi, blob[lo:]))
            self._modules[name] = module
            return module

    @property
    def module(self):
        return self._load("guest")

    @property
    def numeric(self):
        return self._load("numeric")

    def trim(self):
        """Release idle stores without disturbing active sessions."""
        count = 0
        for pool in (self.idle, self.full_idle, self.literal_idle):
            while True:
                try:
                    item = pool.get_nowait()
                except Empty:
                    break
                item[0].close()
                count += 1
        return count

    def create_session(self, tools=None, auto_json=True, *, full=False):
        return PythonSession(self, dict(tools or {}), auto_json, full)

    def prewarm_full_sessions(self, count=1):
        """Prepare concurrent RustPython sessions and return them to the pool."""
        if not 1 <= count <= self.full_idle.maxsize:
            raise ValueError("count must fit within session capacity")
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
        self.companion = None
        self.full = full
        if any(not isinstance(k, str) or not callable(v) for k, v in tools.items()):
            raise TypeError("tools must map names to callables")
        self.box, self.tools, self.auto = sandbox, tools, auto_json
        self.lock = threading.RLock()
        self.busy = False
        self.store = None
        if not sandbox.slots.acquire(False):
            raise RuntimeError("session capacity exhausted")
        self.release = weakref.finalize(self, sandbox.slots.release)
        try:
            self._start()
        except BaseException:
            self.close()
            raise

    def _clear(self):
        self.outputs = [bytearray(), bytearray()]
        self.left = self.box.output_limit
        self.truncated = False
        self.calls = 0

    def _write(self, index, data):
        chunk = data[:self.left]
        self.outputs[index].extend(chunk)
        self.left -= len(chunk)
        self.truncated |= len(chunk) < len(data)

    def _start(self):
        self.reusable = False
        if self.full:
            self._start_full()
            return
        self.numeric = True
        self.reusable = False
        try:
            self.store, self.exports, self.ptr = self.box.idle.get_nowait()
            return
        except Empty:
            pass
        try:
            store = self.store = w.Store(self.box.engine)
            store.set_limits(memory_size=self.box.memory_limit)
            store.set_epoch_deadline(6000)
            self.exports = w.Instance(store, self.box.numeric, []).exports(store)
            self.ptr = self.exports["input"](store)
        except BaseException:
            self.close()
            raise

    def _read(self, packet):
        start = packet & 0xffffffff
        return self.exports["memory"].read(self.store, start, start+(packet >> 32))

    def _full_eval(self, data):
        ptr = self.exports["source"](self.store, len(data))
        if data:
            self.exports["memory"].write(self.store, data, ptr)
        return self.exports["eval_py"](self.store)

    def _execute(self, data, deadline):
        if self.numeric:
            if len(data) <= 4096 and data.isascii():
                if data:
                    self.exports["memory"].write(self.store, data, self.ptr)
                packet = self.exports["execute"](self.store, len(data))
                if packet == -2:
                    return self._print_strings(data, deadline)
                if packet != -1:
                    self._write(0, self._read(packet))
                    return 0
            # Only committed integer bindings are transferred. No guest code
            # ever runs in the host, and the original statement runs once.
            state = self._read(self.exports["snapshot"](self.store))
            self.reusable = True
            self._dispose()
            self.reusable = False
            self._start_full()
            self._deadline(deadline)
            if state and self._full_eval(state):
                raise RuntimeError("could not restore integer bindings")
        return self._full_eval(data)

    def _print_strings(self, data, deadline):
        # A checked, literal-only expression has no access to mutable globals.
        # Retain both stores so a later numeric statement needs no migration.
        numeric = self.store, self.exports
        try:
            if self.companion is None:
                self.store = None
                # Only the guest parser can select this store. It never runs
                # user assignments, arbitrary functions, imports or host tools.
                try:
                    self.store, self.exports, self.bridge = self.box.literal_idle.get_nowait()
                    self.bridge.session = weakref.proxy(self)
                except Empty:
                    self._build_full()
                self.companion = self.store, self.exports
            else:
                self.store, self.exports = self.companion
            self._deadline(deadline)
            return self._full_eval(data)
        except BaseException:
            if self.store is not None:
                self.store.close()
            self.companion = None
            raise
        finally:
            self.store, self.exports = numeric
            self.numeric = True

    def _deadline(self, deadline):
        clock = self.box.clock
        with clock.lock:
            delta = deadline - clock.last
            self.store.set_epoch_deadline(max(0, (delta + 4_999_999) // 5_000_000))

    def _start_full(self):
        self.numeric = False
        self._clear()
        box = self.box
        self.restored = False
        try:
            store, exports, bridge, snapshot = box.full_idle.get_nowait()
        except Empty:
            self._build_full()
            return
        self.store, self.exports = store, exports
        self.bridge, self.snapshot = bridge, snapshot
        self._restore(store, exports, snapshot)
        bridge.session = weakref.proxy(self)
        self.restored = True
        self.reusable = True

    @staticmethod
    def _restore(store, exports, snapshot):
        # The store is exclusive until disposal. No WASM is executing here.
        base = ctypes.addressof(exports["memory"].data_ptr(store).contents)
        limit = exports["memory"].data_len(store)
        for offset, buf in snapshot:
            if offset < 0 or offset + len(buf) > limit:
                raise RuntimeError("template exceeds guest memory")
            ctypes.memmove(base + offset, buf, len(buf))

    def _build_full(self):
        box = self.box
        self.reusable = False
        try:
            store = self.store = w.Store(box.engine)
            store.set_limits(memory_size=box.memory_limit)
            store.set_epoch_deadline(6000)
            wasi = w.WasiConfig()
            bridge = self.bridge = SimpleNamespace(session=weakref.proxy(self))
            wasi.stdout_custom = lambda b: bridge.session._write(0, b)
            wasi.stderr_custom = lambda b: bridge.session._write(1, b)
            store.set_wasi(wasi)
            with w.Linker(box.engine) as linker:
                linker.define_wasi()
                i = w.ValType.i32
                linker.define_func("pybox_host", "host_call",
                                   w.FuncType([i() for _ in range(6)], [i()]),
                                   lambda *a: bridge.session._call(*a), access_caller=True)
                self.exports = linker.instantiate(store, box.module).exports(store)
            if "_initialize" in self.exports:
                self.exports["_initialize"](store)
            template = box.template
            if template is not None:
                memory = self.exports["memory"]
                offset, tail = template[-1]
                pages = (offset + len(tail)) // 65536
                memory.grow(store, pages - memory.size(store))
                self._restore(store, self.exports, template)
                self.snapshot = template
                self.reusable = True
                return
            self.exports["init"](store)
            if self._full_eval(b"pass"):
                raise RuntimeError("could not initialize Python compiler")
            mem = self.exports["memory"]
            lo, hi = box.rodata
            end = mem.data_len(store)
            if not 0 < lo < hi <= end:
                raise RuntimeError("invalid guest layout")
            base = ctypes.addressof(mem.data_ptr(store).contents)
            self.snapshot = ((0, ctypes.string_at(base, lo)),
                             (hi, ctypes.string_at(base + hi, end - hi)))
            box.template = self.snapshot
            self.reusable = True
        except BaseException:
            self.reusable = False
            raise

    def _call(self, caller, p, n, q, m, dest, cap):
        mem = caller["memory"]
        error = False
        try:
            if n > 1024 or m > 1048576:
                raise ValueError("tool input too large")
            name = mem.read(caller, p, p+n).decode()
            if name not in self.tools:
                error, reply = True, b"Lunknown tool"
            elif self.calls >= self.box.quota:
                error, reply = True, b"Ptool quota exceeded"
            else:
                self.calls += 1
                arg = mem.read(caller, q, q+m).decode()
                fn = self.tools[name]
                obj = json.loads(arg) if self.auto else arg
                if isinstance(obj, dict):
                    value = fn(**obj)
                elif isinstance(obj, list):
                    value = fn(*obj)
                else:
                    value = fn(obj)
                reply = (value if isinstance(value, str) else json.dumps(value)).encode()
                if len(reply) > cap:
                    raise ValueError("tool output too large")
        except BaseException as exc:
            error, reply = True, b"R" + str(exc).encode(errors="replace")[:cap-1]
        if reply:
            mem.write(caller, reply, dest)
        return -len(reply) if error else len(reply)

    def _check(self):
        if self.store is None or self.busy:
            raise RuntimeError("session closed or busy")

    def eval(self, code, timeout_ms=5000):
        with self.lock:
            self._check()
            if not isinstance(timeout_ms, int) or not 0 < timeout_ms <= 86400000:
                raise ValueError("invalid timeout")
            data = code.encode()
            if len(data) > 1048576:
                raise ValueError("source exceeds 1 MiB")
            self._clear()
            self.reusable = False
            self.busy = True
            timed = False
            try:
                deadline = time.monotonic_ns() + timeout_ms * 1_000_000
                self._deadline(deadline)
                status = self._execute(data, deadline)
                self.reusable = True
            except w.Trap as exc:
                self.reusable = False
                timed = exc.trap_code == w.TrapCode.INTERRUPT
                status = -1
                self._write(1, str(exc).encode())
            except BaseException:
                self.reusable = False
                self.busy = False
                self.close()
                raise
            finally:
                self.busy = False
            if status == -1:
                self.close()
            out, err = (b.decode(errors="replace") for b in self.outputs)
            return ExecutionResult(status, out, err, timed, self.calls, self.truncated)

    def reset(self):
        with self.lock:
            self._check()
            self._dispose()
            try:
                self._start()
            except BaseException:
                self.close()
                raise

    def _dispose(self):
        if self.companion is not None:
            store, exports = self.companion
            self.companion = None
            if self.reusable:
                self.bridge.session = None
                self.box.literal_idle.put_nowait((store, exports, self.bridge))
                self.bridge = None
            else:
                store.close()
        store, self.store = self.store, None
        if not self.numeric:
            self._release_full(store, self.exports)
            self.exports = None
            return
        if self.reusable:
            try:
                store.set_epoch_deadline(6000)
                self.exports["clear"](store)
                self.box.idle.put_nowait((store, self.exports, self.ptr))
                self.exports = None
                return
            except w.Trap:
                pass
        store.close()

    def _release_full(self, store, exports):
        if self.reusable:
            offset, tail = self.snapshot[-1]
            if exports["memory"].data_len(store) == offset + len(tail):
                self.bridge.session = None
                self.box.full_idle.put_nowait((store, exports, self.bridge, self.snapshot))
                self.snapshot = self.bridge = None
                return
        store.close()

    def close(self):
        with self.lock:
            if self.busy:
                raise RuntimeError("session busy")
            if self.store is not None:
                self._dispose()
            self.release()

    def __enter__(self):
        self._check()
        return self

    def __exit__(self, *exc):
        self.close()


class AsyncPythonSession:
    def __init__(self, box, kwargs):
        self.box, self.kwargs = box, kwargs

    async def __aenter__(self):
        self.session = await asyncio.to_thread(self.box.create_session, **self.kwargs)
        return self

    async def eval(self, *args, **kwargs):
        return await asyncio.to_thread(self.session.eval, *args, **kwargs)

    async def reset(self):
        await asyncio.to_thread(self.session.reset)

    async def close(self):
        await asyncio.to_thread(self.session.close)

    async def __aexit__(self, *exc):
        await self.close()
