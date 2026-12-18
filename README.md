# PyBox 0.5.0

PyBox runs Python code in stateful WebAssembly sessions. Each session keeps its own variables between calls and can invoke host functions you explicitly register.

## Native execution

The PyO3 extension in native/src/lib.rs owns Wasmtime engines, stores, guest calls, memory limits, output capture, host call quotas, timeouts and pooling. Each evaluation releases the Python GIL for WebAssembly execution. Registered Python tools reacquire it. The Python facade provides the session API, capacity checks, JSON conversion and async helpers. The runtime wheel no longer needs Python Wasmtime bindings.

## Performance

With four workers, PyBox 0.5.0 sustained **37,467 requests per second** over 60 seconds with **0.217 ms p95 latency**. Each worker reused a session and rotated through record processing, text operations, functions and sorting. Each request checked the output and exit status.

![PyBox startup time and throughput by worker count](performance.svg)

These local results used Windows 11 ARM64 with x64 CPython 3.13.4. Startup measurements used prepared source checkouts. The four programs fit in the compiled code cache. Unique scripts, callbacks and fresh sessions can have different costs.

## Execution paths

A session checks out a cleared integer guest or allocates one on demand. It parses up to 4 KiB of ASCII Python using the RustPython Ruff parser and handles checked signed 64-bit arithmetic, assignments, range loops, print and selected sum comprehensions. It limits state to 128 bindings and 64 KiB of temporary output. Changes are committed only on success. Numeric stores return to the pool after clearing bindings, output and input. Trapped stores are discarded.

For a print of string literals and selected zero-argument string methods, the parser can route the call to a separate pooled RustPython interpreter. It only accepts literal expressions with an unshadowed print and cannot access user bindings. That pool retains interpreter state and compiled bytecode across calls. It is never used to run arbitrary Python programs. Integer bindings remain available for subsequent operations.

For unsupported code or overflow, PyBox copies committed integer names and values into a new RustPython store and runs the original submission there. This preserves integer values, not object identity. RustPython stays active until reset or close. It caches up to eight small compiled programs per interpreter and executes its bytecode on every call. This experimental subset can differ from full Python in syntax checking and resource behavior. In particular the sum reduction streams terms without materializing a list.

## Full RustPython sessions

~~~python
from pybox import PythonSandbox
box = PythonSandbox()
box.prewarm_full_sessions(2)
with box.create_session(full=True) as session:
    print(session.eval("import math; print(math.sqrt(81))"))
~~~

Without local preparation, the first full build initializes the VM and compiler, then snapshots mutable linear memory. Subsequent new stores can use that template. Pooled full sessions restore the snapshot on checkout. Build-generated layout.json associates the immutable linker section with the guest SHA-256. Full stores that grew their memory are discarded. Sessions restored from a template share initialization seeds, including across processes using the same prepared template. The snapshot is specific to this guest and assumes immutable read-only data, unchanged function tables and balanced stack usage. It does not snapshot WASI host resources. Use independent processes for different trust boundaries.

## Use

For Windows x64 with CPython 3.11+, install the release wheel from outside the source checkout. It includes the native runtime and both WebAssembly guests. For other platforms, see [Build the native wheel](#build-the-native-wheel).

~~~powershell
python -m pip install https://github.com/LLO542/PyBox/releases/download/v0.5.0/pybox_local_wasm-0.5.0-cp311-abi3-win_amd64.whl
~~~

~~~python
from pybox import PythonSandbox

box = PythonSandbox()
with box.create_session(tools={"add": lambda a,b: a+b}) as s:
    print(s.eval("x = 21"))
    print(s.eval("print(x * 2)").stdout)
    print(s.eval("import host_tools; print(host_tools.call('add','[3,4]'))").stdout)
    s.reset()
~~~

Use async with box.create_async_session() as s and await s.eval(code) for asynchronous use. Each session serializes access. Errors return exit code 1, syntax errors 2, and traps -1. Discard a trapped session. Reset creates a new instance. Capture results using print. The return value of a bare expression is discarded.

## Startup and idle memory

Both WebAssembly modules load on demand. The platform wheel contains the Rust extension and portable WebAssembly guests. For repeat launches on a trusted local installation, run the following once from the directory where the package is imported. A source checkout shadows an installed wheel. Prepare the actual installation you intend to use.

~~~powershell
python -m pybox.prepare
~~~

Preparation creates native Wasmtime code and a clean RustPython memory template under pybox/_native_cache. Treat these files like executables. Use only a private, trusted package directory. Never accept these files from callers, share them between machines or publish them. Stop active workers before preparing. Rebuild after changes to the module, Wasmtime, CPU or interpreter. Prepared artifacts are excluded from the wheel and Git. A portable deployment can run without preparation. The template does not include application inputs.

Call box.trim() after a traffic burst to close all idle stores. It returns the count released and leaves active sessions, the compiled modules and clean template in place. Subsequent calls may need new stores. Use with-statements for deterministic session release.

## Limits

Default 16 sessions per sandbox, 128 MiB guest linear memory per store (a session can use two stores plus retained pool memory), 2 MiB combined captured output per evaluation, 16 calls per evaluation and 5 s approximate execution timeout. Stream data beyond the limit is discarded. The timeout is approximate. Promotion to RustPython can spend tens of milliseconds initializing before a deadline is checked again. It cannot interrupt blocking host tools. Tools run with host privileges. Register only trusted bounded functions. No preopened host directories or inherited environment. The interpreter and supported libraries differ from CPython. This runs in process and has not been audited for hostile workloads. Use separate OS isolation for untrusted code.

## Build the native wheel

Maturin builds the extension for Python 3.11+ using the stable CPython ABI. On this Windows ARM64 host the Python executable is x64. The following PowerShell commands target the matching architecture with the installed Visual Studio cross tools. Other systems can use a matching native Rust and Python pair.

~~~powershell
rustup target add --toolchain 1.99.0 x86_64-pc-windows-msvc
python -m pip install maturin
$env:RUSTUP_TOOLCHAIN = "1.99.0"
$env:PYO3_CROSS_LIB_DIR = python -c "import sys, pathlib; print(pathlib.Path(sys.base_prefix) / 'libs')"
maturin build --release --locked --target x86_64-pc-windows-msvc --out dist
~~~

For in-tree Windows development copy the compiled _native.dll into pybox/_native.pyd after building. To use an installed wheel from the repository root use python -I so the source directory cannot mask the installation. Prepare each installation separately with python -I -m pybox.prepare.

## Rebuild the guest

~~~powershell
rustup toolchain install 1.99.0 --profile minimal --target wasm32-wasip1,wasm32-unknown-unknown
python build_guest.py
python -m pip wheel . --no-deps -w dist
~~~

Keep guest/Cargo.lock for RustPython parser compatibility. On Windows ARM a failed rustpython-doc build may leave index.rs absent. The build helper uses the upstream generator with Python LZMA compression in that case. Reinstall the wheel after rebuilding.
