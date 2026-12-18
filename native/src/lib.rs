//! Rust owns the Wasmtime execution path. Python is entered only for explicit tools.
use anyhow::{Context, Result, ensure};
use pyo3::{
    exceptions::{PyRuntimeError, PyValueError},
    prelude::*,
};
use sha2::{Digest, Sha256};
use std::{
    fs,
    path::PathBuf,
    sync::{Arc, Mutex, OnceLock},
    time::{Duration, Instant},
};
use wasmtime::{
    Caller, Config, Engine, Instance, Linker, Memory, Module as Wasm, Store, StoreLimits,
    StoreLimitsBuilder, TypedFunc, UpdateDeadline,
};
use wasmtime_wasi::{
    WasiCtxBuilder,
    p1::{self, WasiP1Ctx},
};

fn error(e: impl std::fmt::Display) -> PyErr {
    PyRuntimeError::new_err(e.to_string())
}

#[pyclass(frozen, get_all, module = "pybox")]
#[derive(Default)]
struct ExecutionResult {
    exit_code: i32,
    stdout: String,
    stderr: String,
    timed_out: bool,
    tool_calls_used: usize,
    truncated: bool,
}

#[derive(Default)]
struct Output {
    stdout: Vec<u8>,
    stderr: Vec<u8>,
    truncated: bool,
    calls: usize,
}
impl Output {
    fn push(&mut self, fd: i32, bytes: &[u8], limit: usize) {
        let n = bytes
            .len()
            .min(limit.saturating_sub(self.stdout.len() + self.stderr.len()));
        self.truncated |= n < bytes.len();
        let dest = if fd == 1 {
            &mut self.stdout
        } else {
            &mut self.stderr
        };
        dest.extend_from_slice(&bytes[..n]);
    }
    fn result(&self, status: i32) -> ExecutionResult {
        ExecutionResult {
            exit_code: status,
            stdout: String::from_utf8_lossy(&self.stdout).into_owned(),
            stderr: String::from_utf8_lossy(&self.stderr).into_owned(),
            timed_out: false,
            tool_calls_used: self.calls,
            truncated: self.truncated,
        }
    }
}
struct State {
    wasi: WasiP1Ctx,
    limits: StoreLimits,
    output: Output,
    cap: usize,
    quota: usize,
    tools: Option<Arc<Py<PyAny>>>,
    deadline: Instant,
}

fn fd_write(mut c: Caller<'_, State>, fd: i32, ptr: u32, count: u32, written: u32) -> i32 {
    if fd != 1 && fd != 2 {
        return 8;
    }
    let Some(mem) = c.get_export("memory").and_then(|e| e.into_memory()) else {
        return 21;
    };
    let (bytes, state) = mem.data_and_store_mut(&mut c);
    let start = ptr as usize;
    let Some(vectors) = bytes.get(start..start + 8 * count as usize) else {
        return 21;
    };
    let mut total = 0u32;
    for pair in vectors.chunks_exact(8) {
        let pos = u32::from_le_bytes(pair[..4].try_into().unwrap()) as usize;
        let len = u32::from_le_bytes(pair[4..].try_into().unwrap());
        let Some(buf) = bytes.get(pos..pos + len as usize) else {
            return 21;
        };
        state.output.push(fd, buf, state.cap);
        let Some(n) = total.checked_add(len) else {
            return 61;
        };
        total = n;
    }
    let offset = written as usize;
    let Some(dest) = bytes.get_mut(offset..offset + 4) else {
        return 21;
    };
    dest.copy_from_slice(&total.to_le_bytes());
    0
}

fn host_call(
    mut c: Caller<'_, State>,
    p: u32,
    n: u32,
    q: u32,
    m: u32,
    dest: u32,
    cap: u32,
) -> wasmtime::Result<i32> {
    let mem = c
        .get_export("memory")
        .and_then(|e| e.into_memory())
        .unwrap();
    let (bytes, state) = mem.data_and_store_mut(&mut c);
    let read = |ptr: u32, len: u32| {
        bytes
            .get(ptr as usize..ptr as usize + len as usize)
            .and_then(|s| std::str::from_utf8(s).ok())
    };
    let (failed, mut reply) = match (read(p, n), read(q, m), state.tools.as_ref()) {
        _ if n > 1024 || m > 1048576 => (true, "Rtool input too large".to_string()),
        (_, _, None) => (true, "Lunknown tool".into()),
        (Some(name), Some(args), Some(tools)) => {
            let allowed = state.output.calls < state.quota;
            let result = Python::attach(|py| {
                tools
                    .call1(py, (name, args, allowed))?
                    .extract::<(bool, bool, String)>(py)
            });
            match result {
                Ok((charge, err, msg)) => {
                    state.output.calls += charge as usize;
                    (err, msg)
                }
                Err(_) => (true, "Rtool callback failed".into()),
            }
        }
        _ => (true, "Rinvalid tool input".into()),
    };
    let mut err = failed;
    if reply.len() > cap as usize {
        reply = "Rtool output too large".into();
        err = true;
    }
    mem.write(&mut c, dest as usize, reply.as_bytes())
        .map_err(|_| wasmtime::format_err!("tool output bounds"))?;
    Ok(if err {
        -(reply.len() as i32)
    } else {
        reply.len() as i32
    })
}

struct Template {
    prefix: Vec<u8>,
    tail: Vec<u8>,
    offset: usize,
}
impl Template {
    fn len(&self) -> usize {
        self.offset + self.tail.len()
    }
    fn restore(&self, store: &mut Store<State>, mem: Memory) -> Result<()> {
        let current = mem.data_size(&*store);
        ensure!(
            current <= self.len() && self.len() % 65536 == 0,
            "invalid template size"
        );
        if current < self.len() {
            mem.grow(&mut *store, ((self.len() - current) / 65536) as u64)?;
        }
        let data = mem.data_mut(store);
        data[..self.prefix.len()].copy_from_slice(&self.prefix);
        data[self.offset..].copy_from_slice(&self.tail);
        Ok(())
    }
}
struct Vm {
    store: Store<State>,
    mem: Memory,
    api: Api,
}
enum Api {
    Integer {
        input: usize,
        run: TypedFunc<u32, i64>,
        snapshot: TypedFunc<(), i64>,
        clear: TypedFunc<(), ()>,
    },
    Full {
        source: TypedFunc<u32, u32>,
        run: TypedFunc<(), i32>,
        last: Option<Vec<u8>>,
        ptr: usize,
    },
}
impl Vm {
    fn full(&mut self, code: &[u8]) -> Result<i32> {
        let Api::Full {
            run,
            source,
            last,
            ptr,
        } = &mut self.api
        else {
            unreachable!()
        };
        if last.as_deref() != Some(code) {
            if last.as_ref().map(Vec::len) != Some(code.len()) {
                *ptr = source.call(&mut self.store, code.len() as u32)? as usize;
            }
            self.mem.write(&mut self.store, *ptr, code)?;
            let buf = last.get_or_insert_with(Vec::new);
            buf.clear();
            buf.extend_from_slice(code);
        }
        Ok(run.call(&mut self.store, ())?)
    }
    fn packet(&self, packet: i64) -> Result<&[u8]> {
        let ptr = packet as u32 as usize;
        let len = ((packet as u64) >> 32) as usize;
        self.mem
            .data(&self.store)
            .get(ptr..ptr + len)
            .context("guest result bounds")
    }
    fn begin(&mut self, deadline: Instant) {
        let state = self.store.data_mut();
        state.deadline = deadline;
        state.output = Output::default();
        self.store.set_epoch_deadline(1);
    }
}
struct Runtime {
    engine: Engine,
    path: PathBuf,
    prepared: bool,
    memory: usize,
    cap: usize,
    quota: usize,
    modules: [OnceLock<Wasm>; 2],
    template: OnceLock<Template>,
    init: Mutex<()>,
    pools: [Mutex<Vec<Vm>>; 3],
    max: usize,
}
const INTEGER: usize = 0;
const FULL: usize = 1;
const LITERAL: usize = 2;
const LAYOUT: &str = include_str!("../../pybox/layout.json");
fn hash(data: &[u8]) -> String {
    format!("{:x}", Sha256::digest(data))
}
impl Runtime {
    fn new(
        path: PathBuf,
        memory: usize,
        cap: usize,
        quota: usize,
        max: usize,
        prepared: bool,
    ) -> Result<Arc<Self>> {
        let mut config = Config::new();
        config.epoch_interruption(true);
        let engine = Engine::new(&config)?;
        let rt = Arc::new(Self {
            engine,
            path,
            prepared,
            memory,
            cap,
            quota,
            max,
            modules: Default::default(),
            template: OnceLock::new(),
            init: Mutex::new(()),
            pools: Default::default(),
        });
        let weak = Arc::downgrade(&rt);
        std::thread::Builder::new()
            .name("pybox-clock".into())
            .spawn(move || {
                loop {
                    std::thread::sleep(Duration::from_millis(3));
                    let Some(rt) = weak.upgrade() else { break };
                    rt.engine.increment_epoch();
                }
            })?;
        Ok(rt)
    }
    fn load(&self, index: usize) -> Result<&Wasm> {
        let cell = &self.modules[index];
        if let Some(m) = cell.get() {
            return Ok(m);
        }
        let name = if index == 0 { "numeric" } else { "guest" };
        let layout: serde_json::Value = serde_json::from_str(LAYOUT)?;
        let dir = self.path.join("_native_cache");
        if self.prepared
            && dir.join("ready").is_file()
            && fs::read_to_string(dir.join("ready"))? == LAYOUT
        {
            // Native code is executable. Only the package-local preparation
            // command may populate this trusted installation directory.
            let module =
                unsafe { Wasm::deserialize_file(&self.engine, dir.join(format!("{name}.cwasm"))) };
            if let Ok(m) = module {
                if index == FULL {
                    let data = fs::read(dir.join("template.bin"))?;
                    let lo = layout["start"].as_u64().unwrap() as usize;
                    let hi = layout["end"].as_u64().unwrap() as usize;
                    ensure!(
                        data.len() >= lo && hash(&data) == fs::read_to_string(dir.join("digest"))?,
                        "invalid template"
                    );
                    let _ = self.template.set(Template {
                        prefix: data[..lo].to_vec(),
                        tail: data[lo..].to_vec(),
                        offset: hi,
                    });
                }
                let _ = cell.set(m);
                return Ok(cell.get().unwrap());
            }
        }
        let bytes = fs::read(self.path.join(format!("{name}.wasm")))?;
        if index == FULL {
            ensure!(hash(&bytes) == layout["sha256"], "guest layout mismatch");
        }
        let _ = cell.set(Wasm::new(&self.engine, bytes)?);
        Ok(cell.get().unwrap())
    }
    fn checkout(&self, kind: usize) -> Result<Vm> {
        let cached = self.pools[kind].lock().unwrap().pop();
        if let Some(mut vm) = cached {
            if kind == FULL {
                self.template
                    .get()
                    .unwrap()
                    .restore(&mut vm.store, vm.mem)?;
            }
            return Ok(vm);
        }
        let _guard = self.init.lock().unwrap();
        let module = self.load(kind.min(FULL))?;
        let mut store = Store::new(
            &self.engine,
            State {
                wasi: WasiCtxBuilder::new().build_p1(),
                limits: StoreLimitsBuilder::new().memory_size(self.memory).build(),
                output: Output::default(),
                cap: self.cap,
                quota: self.quota,
                tools: None,
                deadline: Instant::now() + Duration::from_secs(30),
            },
        );
        store.limiter(|s| &mut s.limits);
        store.epoch_deadline_callback(|ctx| {
            Ok(if Instant::now() >= ctx.data().deadline {
                UpdateDeadline::Interrupt
            } else {
                UpdateDeadline::Continue(1)
            })
        });
        store.set_epoch_deadline(1);
        if kind == INTEGER {
            let i = Instance::new(&mut store, module, &[])?;
            let mem = i.get_memory(&mut store, "memory").unwrap();
            let api = Api::Integer {
                input: i
                    .get_typed_func::<(), u32>(&mut store, "input")?
                    .call(&mut store, ())? as usize,
                run: i.get_typed_func(&mut store, "execute")?,
                snapshot: i.get_typed_func(&mut store, "snapshot")?,
                clear: i.get_typed_func(&mut store, "clear")?,
            };
            return Ok(Vm { store, mem, api });
        }
        let mut linker = Linker::new(&self.engine);
        p1::add_to_linker_sync(&mut linker, |s: &mut State| &mut s.wasi)?;
        linker.allow_shadowing(true);
        linker.func_wrap("wasi_snapshot_preview1", "fd_write", fd_write)?;
        linker.func_wrap("pybox_host", "host_call", host_call)?;
        let i = linker.instantiate(&mut store, module)?;
        let mem = i.get_memory(&mut store, "memory").unwrap();
        let api = Api::Full {
            source: i.get_typed_func(&mut store, "source")?,
            run: i.get_typed_func(&mut store, "eval_py")?,
            last: None,
            ptr: 0,
        };
        let mut vm = Vm { store, mem, api };
        if let Some(t) = self.template.get() {
            t.restore(&mut vm.store, mem)?
        } else {
            i.get_typed_func::<(), ()>(&mut vm.store, "init")?
                .call(&mut vm.store, ())?;
            ensure!(vm.full(b"pass")? == 0, "RustPython compiler startup failed");
            let layout: serde_json::Value = serde_json::from_str(LAYOUT)?;
            let lo = layout["start"].as_u64().unwrap() as usize;
            let hi = layout["end"].as_u64().unwrap() as usize;
            let data = mem.data(&vm.store);
            ensure!(lo < hi && hi <= data.len(), "invalid layout");
            let _ = self.template.set(Template {
                prefix: data[..lo].to_vec(),
                tail: data[hi..].to_vec(),
                offset: hi,
            });
        }
        Ok(vm)
    }
    fn recycle(&self, kind: usize, mut vm: Vm) {
        vm.store.data_mut().tools = None;
        vm.begin(Instant::now() + Duration::from_secs(10));
        match &mut vm.api {
            Api::Integer { clear, .. } => {
                if clear.call(&mut vm.store, ()).is_err() {
                    return;
                }
            }
            Api::Full { last, .. } => {
                *last = None;
                if vm.mem.data_size(&vm.store) != self.template.get().unwrap().len() {
                    return;
                }
            }
        }
        let mut pool = self.pools[kind].lock().unwrap();
        if pool.len() < self.max {
            pool.push(vm);
        }
    }
}
struct Active {
    main: Vm,
    kind: usize,
    literal: Option<Vm>,
}
impl Active {
    fn release(self, rt: &Runtime) {
        rt.recycle(self.kind, self.main);
        if let Some(vm) = self.literal {
            rt.recycle(LITERAL, vm);
        }
    }
    fn run(
        &mut self,
        rt: &Runtime,
        tools: &Option<Arc<Py<PyAny>>>,
        code: &[u8],
        deadline: Instant,
    ) -> Result<ExecutionResult> {
        self.main.begin(deadline);
        if let Api::Integer {
            input,
            run,
            snapshot,
            ..
        } = &self.main.api
        {
            let vm = &mut self.main.store;
            let packet = if code.len() <= 4096 && code.is_ascii() {
                self.main.mem.write(&mut *vm, *input, code)?;
                run.call(&mut *vm, code.len() as u32)?
            } else {
                -1
            };
            if packet >= 0 {
                let data = self.main.packet(packet)?;
                let n = data.len().min(rt.cap);
                return Ok(ExecutionResult {
                    stdout: String::from_utf8_lossy(&data[..n]).into_owned(),
                    truncated: n < data.len(),
                    ..Default::default()
                });
            }
            if packet == -2 {
                if self.literal.is_none() {
                    self.literal = Some(rt.checkout(LITERAL)?)
                }
                let lit = self.literal.as_mut().unwrap();
                lit.begin(deadline);
                let status = lit.full(code)?;
                return Ok(lit.store.data().output.result(status));
            }
            let range = snapshot.call(&mut *vm, ())?;
            let mut full = rt.checkout(FULL)?;
            full.begin(deadline);
            let state = self.main.packet(range)?;
            if !state.is_empty() {
                ensure!(full.full(state)? == 0, "binding restoration failed");
            }
            rt.recycle(INTEGER, std::mem::replace(&mut self.main, full));
            self.kind = FULL;
            if let Some(vm) = self.literal.take() {
                rt.recycle(LITERAL, vm)
            }
        }
        self.main.store.data_mut().tools = tools.clone();
        let status = self.main.full(code)?;
        Ok(self.main.store.data().output.result(status))
    }
}

#[pyclass(frozen, module = "pybox._native")]
struct Host {
    rt: Arc<Runtime>,
}
#[pymethods]
impl Host {
    #[new]
    fn new(path: PathBuf, memory: usize, cap: usize, quota: usize, max: usize) -> PyResult<Self> {
        Ok(Self {
            rt: Runtime::new(path, memory, cap, quota, max, true).map_err(error)?,
        })
    }
    fn open(&self, py: Python<'_>, full: bool, tools: Option<Py<PyAny>>) -> PyResult<Session> {
        let kind = if full { FULL } else { INTEGER };
        let main = py.detach(|| self.rt.checkout(kind)).map_err(error)?;
        Ok(Session {
            rt: self.rt.clone(),
            tools: tools.map(Arc::new),
            active: Mutex::new(Some(Active {
                main,
                kind,
                literal: None,
            })),
        })
    }
    fn trim(&self, py: Python<'_>) -> usize {
        py.detach(|| {
            self.rt
                .pools
                .iter()
                .map(|p| {
                    let cached = std::mem::take(&mut *p.lock().unwrap());
                    cached.len()
                })
                .sum()
        })
    }
}

#[pyclass(frozen, module = "pybox._native")]
struct Session {
    rt: Arc<Runtime>,
    tools: Option<Arc<Py<PyAny>>>,
    active: Mutex<Option<Active>>,
}
#[pymethods]
impl Session {
    fn close(&self, py: Python<'_>) -> PyResult<()> {
        py.detach(|| {
            let mut slot = self.active.try_lock().map_err(|_| error("session busy"))?;
            if let Some(active) = slot.take() {
                active.release(&self.rt);
            }
            Ok(())
        })
    }
    fn eval(&self, py: Python<'_>, code: &str, timeout_ms: u64) -> PyResult<ExecutionResult> {
        if code.len() > 1048576 || !(1..=86400000).contains(&timeout_ms) {
            return Err(PyValueError::new_err(
                "invalid timeout or source exceeds 1 MiB",
            ));
        }
        py.detach(|| {
            let mut slot = self.active.try_lock().map_err(|_| error("session busy"))?;
            let active = slot.as_mut().ok_or_else(|| error("session closed"))?;
            let deadline = Instant::now() + Duration::from_millis(timeout_ms);
            match active.run(&self.rt, &self.tools, code.as_bytes(), deadline) {
                Ok(out) => Ok(out),
                Err(e) => {
                    let timed_out = Instant::now() >= deadline;
                    let vm = active.literal.as_ref().unwrap_or(&active.main);
                    let mut out = vm.store.data().output.result(-1);
                    out.timed_out = timed_out;
                    out.stderr.push_str(&e.to_string());
                    *slot = None;
                    Ok(out)
                }
            }
        })
    }
}

fn prepare_inner(path: PathBuf) -> Result<()> {
    let rt = Runtime::new(path.clone(), 128 << 20, 2 << 20, 0, 1, false)?;
    let dir = path.join("_native_cache");
    fs::create_dir_all(&dir)?;
    let _vm = rt.checkout(FULL)?;
    let _num = rt.checkout(INTEGER)?;
    let t = rt.template.get().unwrap();
    let mut data = t.prefix.clone();
    data.extend_from_slice(&t.tail);
    let marker = dir.join("ready");
    if marker.is_file() {
        fs::remove_file(&marker)?;
    }
    for (k, name) in ["numeric", "guest"].iter().enumerate() {
        fs::write(
            dir.join(format!("{name}.cwasm")),
            rt.modules[k].get().unwrap().serialize()?,
        )?;
    }
    fs::write(dir.join("template.bin"), &data)?;
    fs::write(dir.join("digest"), hash(&data))?;
    fs::write(marker, LAYOUT)?;
    Ok(())
}
#[pyfunction]
fn prepare(py: Python<'_>, path: PathBuf) -> PyResult<()> {
    py.detach(|| prepare_inner(path)).map_err(error)
}

#[pymodule]
fn _native(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_class::<Host>()?;
    m.add_class::<Session>()?;
    m.add_class::<ExecutionResult>()?;
    m.add_function(wrap_pyfunction!(prepare, m)?)?;
    Ok(())
}
