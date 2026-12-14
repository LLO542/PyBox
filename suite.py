"""Trusted local fixtures only. Never pass user code to the Node runner."""
import csv, json, os, platform, statistics, subprocess, sys, time
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from threading import Barrier

ROOT = Path(__file__).resolve().parent
TOOLS = ["Pybox 0.3","Pybox 0.4","Monty","Pyodide"]
CASES = {
    "Records": """records=[{'id':i,'score':i%13} for i in range(80)]
print(sum(r['score'] for r in records if r['id']%2==0))""",
    "Text": """words='red blue red green blue red'.split()
counts={}
for word in words:
    counts[word]=counts.get(word,0)+1
print(sorted(counts.items()))""",
    "Functions": """def fib(n):
    a,b=0,1
    for _ in range(n):
        a,b=b,a+b
    return a
print(fib(24))""",
    "Sorting": """pairs=[(i%7,i) for i in range(70)]
print(sorted(pairs,key=lambda x: -x[0])[:3])""",
    "Exceptions": """def parse_num(v):
    try:
        return int(v)
    except ValueError:
        return -1
print([parse_num(s) for s in ['12','bad','34']])""",
    "JSON": """import json
doc=json.loads('{"items":[2,3,5,7]}')
print(sum(doc['items']))""",
    "Regex": r"""import re
print(re.findall(r'[a-z]+', 'a12b abc99 test'))""",
    "Math": """import math
print(math.gcd(128,48), math.isqrt(123456))""",
    "Dates": """from datetime import date
print((date(2025,3,1)-date(2024,3,1)).days)""",
    "Classes": """class Counter:
    def __init__(self):
        self.n=0
    def inc(self):
        self.n+=1
c=Counter()
for _ in range(20):
    c.inc()
print(c.n)""",
}
EXPECTED = {
    "Records":str(sum(i%13 for i in range(0,80,2))),
    "Text":"[('blue', 2), ('green', 1), ('red', 3)]","Functions":"46368",
    "Sorting":"[(6, 6), (6, 13), (6, 20)]","Exceptions":"[12, -1, 34]",
    "JSON":"17","Regex":"['a', 'b', 'abc', 'test']","Math":"16 351",
    "Dates":"365","Classes":"20",
}
MIX = ["Records","Text","Functions","Sorting"]

def engine(tool, n, stack):
    if tool.startswith('Pybox') or tool=='Portable':
        if tool=='Pybox 0.3':
            prior=ROOT/'build'/'previous'
            if not (prior/'pybox_local_wasm-0.3.0.dist-info'/'METADATA').is_file():
                raise RuntimeError("Extract the v0.3 wheel into build/previous first")
            sys.path.insert(0,str(prior))
        import pybox
        b=pybox.PythonSandbox()
        if tool=="Pybox 0.4" and not b._prepared:
            raise RuntimeError("Run python -m pybox.prepare before comparing prepared startup")
        if tool=="Portable":
            b._prepared={}
        def create():
            s=stack.enter_context(b.create_session())
            def run(code):
                r=s.eval(code,timeout_ms=30000)
                if r.exit_code: raise RuntimeError(r.stderr[-250:])
                return r.stdout
            return run
        return create, b
    if tool=='Monty':
        from pydantic_monty import CollectString,Monty
        pool=stack.enter_context(Monty(max_processes=n))
        def create():
            m=stack.enter_context(pool.checkout())
            def run(code):
                out=CollectString()
                m.feed_run(code,print_callback=out)
                return out.output
            return run
        return create,None
    def create():
        p=subprocess.Popen(['node',str(ROOT/'pyodide_runner.cjs')],stdin=subprocess.PIPE,
                           stdout=subprocess.PIPE,text=True,encoding='utf-8')
        def close():
            p.stdin.close()
            try: p.wait(timeout=5)
            except subprocess.TimeoutExpired: p.kill(); p.wait()
            p.stdout.close()
        stack.callback(close)
        def run(code):
            p.stdin.write(json.dumps(code)+'\n')
            p.stdin.flush()
            ok,value=json.loads(p.stdout.readline())
            if not ok: raise RuntimeError(value)
            return value
        return run
    return create,None


def check(fn, case):
    actual=fn(CASES[case])
    if actual!=EXPECTED[case]+'\n':
        raise ValueError(repr(actual)[:200])


def workloads(tool):
    rows={}
    with ExitStack() as stack:
        create,_=engine(tool,1,stack)
        run=create()
        for case in CASES:
            try:
                for _ in range(3): check(run,case)
                ns=[]
                for _ in range(60):
                    t=time.perf_counter_ns()
                    check(run,case)
                    ns.append(time.perf_counter_ns()-t)
                rows[case]=ns
            except Exception as exc:
                rows[case]=str(exc)[-220:]
        print(json.dumps(rows),flush=True)

def load_test(tool,n,seconds):
    import psutil
    proc=psutil.Process()
    def memory():
        return round(sum(p.memory_info().rss for p in [proc]+proc.children(recursive=True) if p.is_running())/2**20,2)
    with ExitStack() as stack:
        create,box=engine(tool,n,stack)
        clients=[create() for _ in range(n)]
        for run in clients:
            for case in MIX: check(run,case)
        rss=[memory()]
        barrier=Barrier(n+1)
        def worker(run):
            ticks=[]
            barrier.wait()
            while time.perf_counter_ns()<deadline:
                t=time.perf_counter_ns()
                check(run,MIX[len(ticks)%len(MIX)])
                ticks.append(time.perf_counter_ns()-t)
            return ticks,time.perf_counter_ns()
        with ThreadPoolExecutor(n) as pool:
            jobs=[pool.submit(worker,fn) for fn in clients]
            start=time.perf_counter_ns()
            deadline=start+int(seconds*1e9)
            barrier.wait()
            while not all(j.done() for j in jobs):
                time.sleep(.25)
                rss.append(memory())
            results=[j.result() for j in jobs]
        duration=(max(t for _,t in results)-start)/1e9
        samples=sorted(t for ticks,_ in results for t in ticks)
        info=dict(workers=n,requests=len(samples),seconds=duration,rps=len(samples)/duration,
                  median_ms=statistics.median(samples)/1e6,p95_ms=samples[(95*len(samples)+99)//100-1]/1e6,
                  rss_mib=rss,peak_mib=max(rss),steady_mib=statistics.median(rss),
                  worker_counts=[len(ticks) for ticks,_ in results])
    if box is not None:
        info["idle_mib"]=memory()
        if hasattr(box,'trim'):
            info["trimmed_stores"]=box.trim()
            info["trimmed_mib"]=memory()
    print(json.dumps(info),flush=True)


def main():
    import psutil
    from importlib.metadata import version
    data={'host':platform.platform(),'python':sys.version,'node':subprocess.check_output(['node','-v'],text=True).strip(),
          'pyodide':json.loads(Path('node_modules/pyodide/package.json').read_text())['version'],
          'packages':{k:version(k) for k in ['pydantic-monty','wasmtime','psutil']},
          'cases':{},'cold':{},'load':{},'mix':MIX}
    def save():
        Path('suite-results.json').write_text(json.dumps(data,indent=2))
    def invoke(*args):
        return [sys.executable,'-u',str(ROOT/'suite.py'),*map(str,args)]
    for tool in TOOLS:
        data['cases'][tool]=json.loads(subprocess.check_output(invoke('cases',tool),text=True,timeout=90))
        print(tool,'cases',sum(isinstance(x,list) for x in data['cases'][tool].values()),flush=True)
        save()
    choices=TOOLS+['Portable']
    for i in range(5):
        for tool in choices[i:]+choices[:i]:
            t=time.perf_counter_ns()
            with subprocess.Popen(invoke('cold',tool),stdout=subprocess.PIPE,text=True) as proc:
                line=proc.stdout.readline()
                elapsed=(time.perf_counter_ns()-t)/1e6
                if line.strip()!='checked' or proc.wait(timeout=15)!=0: raise RuntimeError((tool,line))
            data['cold'].setdefault(tool,[]).append(elapsed)
        save()
        print('Cold round',i+1,flush=True)
    for index,n in enumerate((1,4,8)):
        for tool in TOOLS[index:]+TOOLS[:index]:
            entry=json.loads(subprocess.check_output(invoke('load',tool,n,12),text=True,timeout=105))
            data['load'].setdefault(tool,[]).append(entry)
            save()
            print(tool,n,round(entry['rps']),entry['peak_mib'],flush=True)

if __name__=='__main__':
    if len(sys.argv)==1: main()
    elif sys.argv[1]=='cases': workloads(sys.argv[2])
    elif sys.argv[1]=='load': load_test(sys.argv[2],int(sys.argv[3]),float(sys.argv[4]))
    elif sys.argv[1]=='cold':
        with ExitStack() as stack:
            create,_=engine(sys.argv[2],1,stack)
            check(create(),'Functions')
            print('checked',flush=True)
