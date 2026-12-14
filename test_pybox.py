import asyncio
import unittest
import time
from concurrent.futures import ThreadPoolExecutor
from pybox import PythonSandbox


class TestPybox(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.box = PythonSandbox(max_tool_calls_per_eval=2, max_output_mb=1)

    def test_streams(self):
        with self.box.create_session() as s:
            self.assertEqual(s.eval("print('first')").stdout, "first\n")
            r = s.eval("import sys\nprint('second')\nprint('warn',file=sys.stderr)")
            self.assertEqual((r.stdout,r.stderr), ("second\n","warn\n"))

    def test_reset(self):
        with self.box.create_session() as s:
            self.assertEqual(s.eval("x=21\nimport math").exit_code, 0)
            self.assertEqual(s.eval("print(x*2,int(math.sqrt(16)))").stdout, "42 4\n")
            s.reset()
            self.assertIn("NameError", s.eval("print(x)").stderr)

    def test_recover(self):
        with self.box.create_session() as s:
            self.assertEqual(s.eval("def broken(:").exit_code, 2)
            self.assertIn("ZeroDivisionError", s.eval("1/0").stderr)
            self.assertEqual(s.eval("print(42)").stdout, "42\n")

    def test_timeout(self):
        with self.box.create_session() as s:
            start = time.monotonic()
            r = s.eval("while True: pass", timeout_ms=100)
            self.assertLess(time.monotonic()-start, 1)
            self.assertTrue(r.timed_out, r)
            self.assertEqual(r.exit_code,-1)
            self.assertRaises(RuntimeError,s.reset)
            self.assertRaises(RuntimeError,s.eval,"pass")

    def test_closed(self):
        s = self.box.create_session()
        s.close()
        self.assertRaises(RuntimeError,s.eval,"pass")
        self.assertRaises(RuntimeError,s.reset)

    def test_json(self):
        with self.box.create_session(tools={"add":lambda a,b:a+b,"bad":lambda:1/0}) as s:
            r=s.eval("""import host_tools,json
print(json.loads(host_tools.call("add","[19,23]")))
print(host_tools.call("add",'{"a":1,"b":2}'))""")
            self.assertEqual(r.stdout,"42\n3\n",r)
            self.assertEqual(r.tool_calls_used,2)
            self.assertIn("RuntimeError",s.eval("host_tools.call('bad','{}')").stderr)

    def test_raw(self):
        self.assertRaises(TypeError,self.box.create_session,tools={"bad":123})
        with self.box.create_session(tools={"upper":str.upper},auto_json=False) as s:
            self.assertEqual(s.eval("import host_tools;print(host_tools.call('upper','abc'))").stdout,"ABC\n")

    def test_limits(self):
        with self.box.create_session(tools={"ping":lambda:"pong"}) as s:
            self.assertIn("LookupError",s.eval("import host_tools;host_tools.call('missing','{}')").stderr)
            r=s.eval("for i in range(3): host_tools.call('ping','{}')")
            self.assertIn("PermissionError",r.stderr)
            self.assertEqual(r.tool_calls_used,2)
            self.assertEqual(s.eval("host_tools.call('ping','{}')").exit_code,0)
            r=s.eval("print('x'*1100000)")
            self.assertTrue(r.truncated)
            self.assertEqual(len(r.stdout),1048576)

    def test_parallel(self):
        def run(i):
            with self.box.create_session() as s:
                s.eval(f"x={i}")
                return int(s.eval("print(x)").stdout)
        with ThreadPoolExecutor(4) as pool:
            self.assertEqual(list(pool.map(run,range(8))),list(range(8)))

    def test_async(self):
        async def run(i):
            async with self.box.create_async_session() as s:
                return (await s.eval(f"print({i})")).stdout
        async def main():
            return await asyncio.gather(run(1),run(2))
        self.assertEqual(asyncio.run(main()),["1\n","2\n"])



    def test_pool_isolation(self):
        box = PythonSandbox(max_concurrent_instances=1)
        for i in range(8):
            with box.create_session() as s:
                self.assertEqual(s.eval(f"secret={i};print(secret)").stdout, f"{i}\n")
                self.assertTrue(s.numeric)
                self.assertRaises(RuntimeError, box.create_session)
        with box.create_session() as s:
            self.assertIn("NameError", s.eval("print(secret)").stderr)
            s.reset()
            s.eval("n=111")
            s.reset()
            self.assertIn("NameError", s.eval("print(n)").stderr)

    def test_transactional_fallback(self):
        with self.box.create_session() as s:
            self.assertEqual(s.eval("x=9; y=4").exit_code,0)
            r = s.eval("x+=1; print(x); print(str(y))")
            self.assertEqual(r.stdout, "10\n4\n", r)
            self.assertFalse(s.numeric)
            for n in range(11,14):
                self.assertEqual(s.eval("x+=1; print(x)").stdout, f"{n}\n")

    def test_integer_variations(self):
        with self.box.create_session() as s:
            for n in (0,1,3,117,2053):
                r=s.eval(f"v=7\nfor k in range(-2,{n}): v+=k*3-2\nprint(v,k)")
                self.assertEqual(r.stdout,f"{7+sum(k*3-2 for k in range(-2,n))} {n-1}\n")
                self.assertTrue(s.numeric)
            r=s.eval("print(sum([k*k for k in range(13)]),k)")
            self.assertEqual(r.stdout,"650 2052\n")
            self.assertEqual(s.eval("print(9223372036854775807+1)").stdout,"9223372036854775808\n")
            self.assertFalse(s.numeric)

    def test_shadow_and_failure(self):
        with self.box.create_session() as s:
            s.eval("range=3")
            self.assertIn("TypeError",s.eval("for i in range(4): print(i)").stderr)
        with self.box.create_session() as s:
            r=s.eval("x=3;print(x);y=1/0")
            self.assertEqual(r.stdout,"3\n")
            self.assertIn("ZeroDivisionError",r.stderr)
            self.assertEqual(s.eval("print(x)").stdout,"3\n")

    def test_numeric_timeout(self):
        with self.box.create_session() as s:
            r=s.eval("x=0\nfor k in range(1000000000): x+=1", timeout_ms=30)
            self.assertTrue(r.timed_out,r)
            self.assertRaises(RuntimeError,s.reset)



    def test_full_snapshot(self):
        box = PythonSandbox(max_concurrent_instances=1)
        with box.create_session(full=True) as s:
            self.assertFalse(s.restored)
            self.assertEqual(s.eval("import sys;sys.private=3;private=7;print=0").exit_code,0)
        with box.create_session(full=True) as s:
            self.assertTrue(s.restored)
            self.assertEqual(s.eval("import sys;print(hasattr(sys,'private'), 'private' in globals())").stdout,"False False\n")
            self.assertTrue(s.eval("while True: pass",timeout_ms=25).timed_out)
        with box.create_session(full=True) as s:
            self.assertFalse(s.restored)

    def test_guest_callbacks_rebound(self):
        box=PythonSandbox(max_concurrent_instances=1)
        for value in ("one","two"):
            with box.create_session(full=True,tools={"get":lambda v=value:v}) as s:
                r=s.eval("import host_tools;print(host_tools.call('get','{}'))")
                self.assertEqual(r.stdout,value+"\n",r)

    def test_literal_companion(self):
        box=PythonSandbox(max_concurrent_instances=1)
        for word in ("first","second"):
            with box.create_session() as s:
                s.eval("k=7")
                self.assertEqual(s.eval(f"print('{word}'.upper())").stdout,word.upper()+"\n")
                self.assertIsNotNone(s.companion)
                self.assertEqual(s.eval("print(k*2)").stdout,"14\n")
                self.assertEqual(s.eval("x='ok';print(x,k)").stdout,"ok 7\n")
                self.assertFalse(s.numeric)
                self.assertIsNone(s.companion)
        with box.create_session() as s:
            s.eval("print=123")
            self.assertIn("TypeError",s.eval("print('hello')").stderr)

    def test_full_memory_growth(self):
        box=PythonSandbox(max_concurrent_instances=1)
        with box.create_session(full=True) as s:
            self.assertEqual(s.eval("large='X'*4000000").exit_code,0)
        with box.create_session(full=True) as s:
            self.assertFalse(s.restored)
            self.assertIn("NameError",s.eval("print(large)").stderr)



    def test_prewarm_full_concurrent(self):
        box=PythonSandbox(max_concurrent_instances=2)
        box.prewarm_full_sessions(2)
        self.assertRaises(ValueError,box.prewarm_full_sessions,3)
        with box.create_session(full=True) as a, box.create_session(full=True) as b:
            self.assertTrue(a.restored and b.restored)
            self.assertEqual(a.eval("x=1;print(x)").stdout,"1\n")
            self.assertEqual(b.eval("x=2;print(x)").stdout,"2\n")
            self.assertEqual(a.eval("print(x)").stdout,"1\n")
            self.assertEqual(b.eval("print(x)").stdout,"2\n")



    def test_lazy_and_trim(self):
        box = PythonSandbox()
        self.assertFalse(box._modules)
        with box.create_session() as active:
            self.assertEqual(active.eval("a=9").exit_code, 0)
            self.assertEqual(set(box._modules), {"numeric"})
            box.prewarm_full_sessions(2)
            self.assertEqual(box.trim(), 2)
            self.assertEqual(active.eval("print(a)").stdout, "9\n")
        self.assertEqual(box.trim(), 1)
        self.assertEqual(box.trim(), 0)
        with box.create_session(full=True) as s:
            self.assertEqual(s.eval("print('ok')").stdout,"ok\n")

    def test_alternating_compiled_programs(self):
        with self.box.create_session(full=True) as s:
            s.eval("value=0")
            for n in range(3):
                for k in range(1,9):
                    r=s.eval(f"value+={k};print(value)")
                    self.assertEqual(r.stdout,f"{n*36+k*(k+1)//2}\n")

    def test_parallel_full_workloads(self):
        box=PythonSandbox()
        def call(i):
            with box.create_session(full=True) as s:
                self.assertEqual(s.eval(f"owner={i}").exit_code,0)
                for _ in range(10):
                    r=s.eval("print(owner, sum([x*x for x in range(25)]))")
                    self.assertEqual(r.stdout,f"{i} 4900\n")
        with ThreadPoolExecutor(4) as pool:
            list(pool.map(call,range(12)))
        self.assertGreaterEqual(box.trim(),1)


if __name__ == "__main__":
    unittest.main()
