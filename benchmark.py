"""Run directly from the project root with the bench extra installed."""
import csv
import hashlib
import json
import platform
import statistics
import sys
from importlib.metadata import version
from pathlib import Path
from time import perf_counter_ns
from pydantic_monty import CollectString, Monty
from pybox import PythonSandbox

cases = [
    ("Fresh session", "print(6*7)", "42\n", 30),
    ("Warm arithmetic", "print(6*7)", "42\n", 200),
    ("List comprehension", "print(sum([x*x for x in range(100)]))", "328350\n", 100),
    ("Loop, 1,000 steps", "total=0\nfor i in range(1000): total+=i\nprint(total)", "499500\n", 100),
    ("Fresh string", "print('hello'.upper())", "HELLO\n", 30),
    ("Warm string", "print('hello'.upper())", "HELLO\n", 100),
    ("Loop after string", "total=0\nfor i in range(1000): total+=i\nprint(total)", "499500\n", 100),
]


def trial():
    rows = []
    start = perf_counter_ns()
    box = PythonSandbox()
    init_ms = (perf_counter_ns()-start)/1e6
    with Monty(max_processes=2) as pool, pool.checkout() as m, box.create_session() as p:
        for label,code,expected,count in cases:
            def pybox_run():
                if label.startswith("Fresh"):
                    r = box.eval(code)
                else:
                    r = p.eval(code)
                if r.exit_code or r.stderr:
                    raise RuntimeError(r)
                return r.stdout

            def monty_run():
                out = CollectString()
                if label.startswith("Fresh"):
                    with pool.checkout() as other:
                        other.feed_run(code, print_callback=out)
                else:
                    m.feed_run(code, print_callback=out)
                return out.output

            pair = [('Pybox',pybox_run),('Monty',monty_run)]
            for i in range(-5,count):
                for name,fn in pair[::1 if i%2 else -1]:
                    start = perf_counter_ns()
                    actual = fn()
                    elapsed = perf_counter_ns()-start
                    if actual != expected:
                        raise ValueError((name,code,actual,expected))
                    if i>=0:
                        rows.append((label,name,i,elapsed))
            print(label,'OK',flush=True)
    return init_ms, rows


def full_startup():
    # Independent sandboxes keep these measurements outside the seven cases.
    rows = []
    for run_id in range(3):
        b = PythonSandbox()
        held = []
        for i in range(6):
            t = perf_counter_ns()
            session = b.create_session(full=True)
            ns = perf_counter_ns()-t
            assert not session.restored
            rows.append(("First full session" if i==0 else "New store",run_id,i,ns))
            held.append(session)
            assert session.eval("print('abc'.upper())").stdout == "ABC\n"
        for session in held:
            session.close()
        for i in range(100):
            t = perf_counter_ns()
            session = b.create_session(full=True)
            ns = perf_counter_ns()-t
            assert session.restored
            rows.append(("Full restore",run_id,i,ns))
            with session:
                r = session.eval("print('k' in globals());k=1")
                assert r.stdout == "False\n" and not r.exit_code
    with open('startup.csv','w',newline='') as f:
        csv.writer(f).writerows([('path','round','iteration','ns'),*rows])
    return {path:statistics.median(ns for key,_,_,ns in rows if key==path)/1e6
            for path in ("First full session","New store","Full restore")}


def run():
    rows = []
    starts = []
    for trial_id in range(3):
        init_ms, timings = trial()
        starts.append(init_ms)
        rows.extend((case,tool,i,ns,trial_id) for case,tool,i,ns in timings)
    with open('samples.csv','w',newline='') as f:
        csv.writer(f).writerows([('case','runtime','iteration','ns','round'),*rows])
    results = {}
    for label,code,expected,count in cases:
        results[label] = {}
        for name in ('Pybox','Monty'):
            values = sorted(ns/1e6 for case,tool,_,ns,_ in rows if case==label and tool==name)
            n = len(values)
            assert n == count * 3
            results[label][name] = dict(n=n,median_ms=statistics.median(values),
                                         p95_ms=values[(95*n+99)//100-1])
    info = dict(os=platform.platform(),cpu=platform.processor(),python=sys.version,
                packages={k:version(k) for k in ('wasmtime','pydantic-monty')},
                guest_sha256=hashlib.sha256(Path('pybox/guest.wasm').read_bytes()).hexdigest(),
                numeric_sha256=hashlib.sha256(Path('pybox/numeric.wasm').read_bytes()).hexdigest(),
                pybox_version="0.4.0", full_startup_median_ms=full_startup(), sandbox_init_ms=starts, results=results)
    Path('results.json').write_text(json.dumps(info,indent=2))
    print(results)


if __name__ == '__main__':
    run()

