# Pybox 0.4.0

Local experimental implementation of the [Gemini design](https://share.gemini.google/RyR4vOTzSUwl). Active sessions hold exclusive Wasmtime stores. A small Rust interpreter handles integer operations in WebAssembly. RustPython 0.6 handles other code. The host uses Wasmtime Python bindings instead of a custom PyO3 extension. No Wizer snapshot, native pooling allocator, virtual filesystem, multi-platform CI or public release. Tested locally on Windows 11 ARM64 with x64 CPython 3.13.4.

## Execution paths

A session checks out a cleared integer guest or allocates one on demand. It parses up to 4 KiB of ASCII Python using the RustPython Ruff parser and handles checked signed 64-bit arithmetic, assignments, range loops, print and selected sum comprehensions. It limits state to 128 bindings and 64 KiB of temporary output. Changes are committed only on success. Numeric stores return to the pool after clearing bindings, output and input. Trapped stores are discarded.

For a print of string literals and selected zero-argument string methods, the parser can route the call to a separate pooled RustPython interpreter. It only accepts literal expressions with an unshadowed print and cannot access user bindings. That pool retains interpreter state and compiled bytecode across calls. It is never used to run arbitrary Python programs. Integer bindings remain available for subsequent operations.

For unsupported code or overflow, Pybox copies committed integer names and values into a new RustPython store and runs the original submission there. This preserves integer values, not object identity. RustPython stays active until reset or close. It caches up to eight small compiled programs per interpreter and executes its bytecode on every call. This experimental subset can differ from full Python in syntax checking and resource behavior. In particular the sum reduction streams terms without materializing a list.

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

The guest is included. Install with Python 3.11+ and a supported Wasmtime wheel.

~~~powershell
python -m pip install .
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

Both WebAssembly modules load on demand. The normal wheel contains portable WebAssembly. For repeat launches on a trusted local installation, run the following once from the directory where the package is imported. A source checkout shadows an installed wheel. Prepare the actual installation you intend to use.

~~~powershell
python -m pybox.prepare
~~~

Preparation creates native Wasmtime code and a clean RustPython memory template under pybox/_local. Treat these files like executables. Use only a private, trusted package directory. Never accept these files from callers, share them between machines or publish them. Stop active workers before preparing. Rebuild after changes to the module, Wasmtime, CPU or interpreter. Prepared artifacts are excluded from the wheel and Git. A portable deployment can run without preparation. The template does not include application inputs.

Call box.trim() after a traffic burst to close all idle stores. It returns the count released and leaves active sessions, the compiled modules and clean template in place. Subsequent calls may need new stores. Use with-statements for deterministic session release.

## Limits

Default 16 sessions per sandbox, 128 MiB guest linear memory per store (a session can use two stores plus retained pool memory), 2 MiB combined captured output per evaluation, 16 calls per evaluation and 5 s approximate execution timeout. Stream data beyond the limit is discarded. The timeout is approximate. Promotion to RustPython can spend tens of milliseconds initializing before a deadline is checked again. It cannot interrupt blocking host tools. Tools run with host privileges. Register only trusted bounded functions. No preopened host directories or inherited environment. The interpreter and supported libraries differ from CPython. This runs in process and has not been audited for hostile workloads. Use separate OS isolation for untrusted code.

## Reproduce

~~~powershell
python -m pip install ".[bench]"
python -m unittest -v
python benchmark.py
python graph.py
~~~

Three rounds each load a new sandbox and Monty pool. The benchmark alternates order and discards five warmup pairs per case per round. Each timing covers the synchronous API call including printed output capture. Every result is checked outside the timer. Medians and nearest-rank p95 pool all three rounds. Fresh includes checkout, execution and close on loaded runtimes with warmed pools. Other cases reuse one session per tool within a round. Fresh arithmetic uses a cleared integer instance. Fresh string uses a new logical session with a dedicated warmed RustPython literal interpreter. Both loop cases execute identical source through the integer interpreter in v0.3. In v0.2 the last loop ran on RustPython.

Import, module loading and pool startup are excluded from the seven cases. Separate startup.csv measurements time create_session(full=True) up to return, excluding user code, close and sandbox construction. Each of three independent sandboxes builds its first interpreter, adds five stores from its template, then restores 100 sessions with state checks. The full session measurements use the general interpreter pool. Constructor timings are in results.json. Sub-millisecond startup applies to pool hits only. The first full session includes deferred module loading. The measurements here used local preparation.

Measurements include Monty worker communication and Pybox Wasmtime bindings. The tools have different isolation models. See samples.csv for nanoseconds and results.json for summary data and hashes. The chart checks medians and workload p95 against the raw files. The baseline directory preserves earlier runs.

## Broader comparison

The previous release wheel is required for a side-by-side regression run. Use the v0.3 wheel from dist, and keep build/previous separate from the current package.

~~~powershell
python -m pip install ".[bench]"
npm ci --ignore-scripts
python -m zipfile -e dist/pybox_local_wasm-0.3.0-py3-none-any.whl build/previous
python -m pybox.prepare
python suite.py
python market_graph.py
~~~

The trusted examples in suite.py run on Pybox 0.3 and 0.4, Pydantic Monty and Pyodide with Node. Never expose the Node fixture runner to untrusted code. It is a runtime comparison with JavaScript interoperability, not an isolation guarantee. Monty uses its process pool. Pyodide uses one Node child per worker with a line-based JSON bridge. Pybox runs in the Python process. All timings include the respective host API and transport costs. The tests do not establish which engine is most secure.

* Cold latency is elapsed time from spawning a new Python driver to a checked function result, including imports, runtime setup and execution. Five launches rotate the tool order. The operating system file cache and Wasmtime disk cache were left intact. Portable means the same release without Pybox native preparation. The optional preparation cost is excluded.
* The warm cases use 60 checked calls each after three warmups, sharing a session per tool. The reported results apply only to these scripts. They do not imply full standard library coverage.
* At each worker count, one process runs a 12-second closed-loop test after warmup. Each thread owns one live session. Requests rotate through records, text, functions and sorting. Output is checked on every request. Wall time includes finishing in-flight requests. The run reports requests per second, median, nearest-rank p95, worker totals and process-tree resident memory sampled approximately every 250 ms. Memory includes the driver and child processes, can count shared pages more than once and excludes startup peaks. A single short run per configuration cannot establish long-term leak behavior or production capacity.
* suite-results.json holds cold samples, per-call warm timings, aggregated load timings and memory traces. suite-summary.csv and pybox-market.png are generated from this file.

## Rebuild the guest

~~~powershell
rustup toolchain install 1.99.0 --profile minimal --target wasm32-wasip1,wasm32-unknown-unknown
python build_guest.py
python -m pip wheel . --no-deps -w dist
~~~

Keep guest/Cargo.lock for RustPython parser compatibility. On Windows ARM a failed rustpython-doc build may leave index.rs absent. The build helper uses the upstream generator with Python LZMA compression in that case. Reinstall the wheel after rebuilding.
