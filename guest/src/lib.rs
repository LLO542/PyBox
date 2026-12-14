use rustpython::InterpreterBuilderExt;
use rustpython_vm::{
    Interpreter, PyResult, VirtualMachine, compiler::Mode, pymodule, scope::Scope,
};

#[link(wasm_import_module = "pybox_host")]
unsafe extern "C" {
    fn host_call(
        name: *const u8,
        n: usize,
        args: *const u8,
        m: usize,
        out: *mut u8,
        cap: usize,
    ) -> i32;
}

#[pymodule]
mod host_tools {
    use super::*;
    #[pyfunction]
    fn call(name: String, args_json: String, vm: &VirtualMachine) -> PyResult<String> {
        let mut result = vec![0u8; 65536];
        let n = unsafe {
            host_call(
                name.as_ptr(),
                name.len(),
                args_json.as_ptr(),
                args_json.len(),
                result.as_mut_ptr(),
                result.len(),
            )
        };
        let msg = String::from_utf8_lossy(&result[..n.unsigned_abs() as usize]);
        if n >= 0 {
            return Ok(msg.into_owned());
        }
        let text = msg[1..].to_owned();
        Err(match msg.as_bytes()[0] {
            b'L' => vm.new_lookup_error(text),
            b'P' => {
                vm.new_exception_msg(vm.ctx.exceptions.permission_error.to_owned(), text.into())
            }
            _ => vm.new_runtime_error(text),
        })
    }
}

thread_local! {
    static SESSION:(Interpreter,Scope)={
        let builder=Interpreter::builder(Default::default());
        let module=host_tools::module_def(&builder.ctx);
        let interp=builder.init_stdlib().add_native_module(module).build();
        let scope=interp.enter(|vm|vm.new_scope_with_builtins());
        (interp,scope)
    };
    // Small session-local working set for alternating scripts.
    static CACHE:std::cell::RefCell<Vec<(Vec<u8>,rustpython_vm::PyRef<rustpython_vm::builtins::PyCode>)>>=const {std::cell::RefCell::new(Vec::new())};
    static SOURCE:std::cell::RefCell<Vec<u8>>=const {std::cell::RefCell::new(Vec::new())};
}

#[unsafe(no_mangle)]
pub extern "C" fn init() {
    SESSION.with(|_| {});
}

#[unsafe(no_mangle)]
pub extern "C" fn source(len: usize) -> *mut u8 {
    SOURCE.with_borrow_mut(|buf| {
        buf.resize(len, 0);
        buf.as_mut_ptr()
    })
}

#[unsafe(no_mangle)]
pub extern "C" fn eval_py() -> i32 {
    SESSION.with(|(interp, scope)| {
        interp.enter(|vm| {
            let code = SOURCE.with_borrow(|buf| {
                if let Some(hit) = CACHE.with_borrow(|cache| {
                    cache
                        .iter()
                        .rev()
                        .find(|(src, _)| src == buf)
                        .map(|(_, obj)| obj.clone())
                }) {
                    return Ok(hit);
                }
                let result = vm.compile(
                    std::str::from_utf8(buf).unwrap(),
                    Mode::Exec,
                    "<session>".to_owned(),
                );
                if let Ok(obj) = &result {
                    if buf.len() <= 16384 {
                        CACHE.with_borrow_mut(|cache| {
                            if cache.len() == 8 {
                                cache.remove(0);
                            }
                            cache.push((buf.clone(), obj.clone()));
                        });
                    }
                }
                result
            });
            let obj = match code {
                Ok(obj) => obj,
                Err(err) => {
                    eprintln!("SyntaxError: {err}");
                    return 2;
                }
            };
            let status = match vm.run_code_obj(obj, scope.clone()) {
                Ok(_) => 0,
                Err(exc) => {
                    let mut msg = String::new();
                    let _ = vm.write_exception(&mut msg, &exc);
                    eprint!("{msg}");
                    1
                }
            };
            for name in ["stdout", "stderr"] {
                if let Ok(stream) = vm.sys_module.get_attr(name, vm) {
                    let _ = vm.call_method(&stream, "flush", ());
                }
            }
            status
        })
    })
}
