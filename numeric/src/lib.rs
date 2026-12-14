//! A transactional integer interpreter. Unsupported operations discard the
//! entire attempt, including captured output, before RustPython takes over.
use ast::{Expr, Number, Operator, Stmt, UnaryOp};
use std::{cell::RefCell, fmt::Write};

#[derive(Default, Clone)]
struct Scope(Vec<(String, i64)>);

fn name(e: &Expr) -> Option<&str> {
    let Expr::Name(v) = e else { return None };
    Some(v.id.as_str())
}
fn operation(a: i64, op: Operator, b: i64) -> Option<i64> {
    match op {
        Operator::Add => a.checked_add(b),
        Operator::Sub => a.checked_sub(b),
        Operator::Mult => a.checked_mul(b),
        Operator::BitAnd => Some(a & b),
        Operator::BitOr => Some(a | b),
        Operator::BitXor => Some(a ^ b),
        _ => None,
    }
}

impl Scope {
    fn get(&self, key: &str) -> Option<i64> {
        self.0.iter().find(|(n, _)| n == key).map(|v| v.1)
    }
    fn set(&mut self, key: &str, value: i64) -> Option<()> {
        if key.starts_with("__") || key.len() > 64 || !key.is_ascii() {
            return None;
        }
        if let Some(pair) = self.0.iter_mut().find(|(n, _)| n == key) {
            pair.1 = value
        } else if self.0.len() < 128 {
            self.0.push((key.to_owned(), value))
        } else {
            return None;
        }
        Some(())
    }
    fn args<'a>(&self, e: &'a Expr, func: &str) -> Option<&'a [Expr]> {
        let Expr::Call(c) = e else { return None };
        if name(&c.func)? != func || self.get(func).is_some() || !c.arguments.keywords.is_empty() {
            return None;
        }
        Some(&c.arguments.args)
    }
    fn range(&self, e: &Expr) -> Option<std::ops::Range<i64>> {
        match self.args(e, "range")? {
            [stop] => Some(0..self.value(stop)?),
            [start, stop] => Some(self.value(start)?..self.value(stop)?),
            _ => None,
        }
    }
    fn value(&self, e: &Expr) -> Option<i64> {
        match e {
            Expr::Name(_) => self.get(name(e)?),
            Expr::NumberLiteral(n) => match &n.value {
                Number::Int(i) => i.as_i64(),
                _ => None,
            },
            Expr::BinOp(b) => operation(self.value(&b.left)?, b.op, self.value(&b.right)?),
            Expr::UnaryOp(u) => match u.op {
                UnaryOp::USub => self.value(&u.operand)?.checked_neg(),
                UnaryOp::UAdd => self.value(&u.operand),
                UnaryOp::Invert => Some(!self.value(&u.operand)?),
                _ => None,
            },
            Expr::Call(_) => {
                let [arg] = self.args(e, "sum")? else {
                    return None;
                };
                let (elt, gens) = match arg {
                    Expr::ListComp(c) => (&c.elt, &c.generators),
                    Expr::Generator(c) => (&c.elt, &c.generators),
                    _ => return None,
                };
                let [g] = gens.as_slice() else { return None };
                if g.is_async || !g.ifs.is_empty() {
                    return None;
                }
                let key = name(&g.target)?;
                let mut local = self.clone();
                let mut result = 0i64;
                for i in self.range(&g.iter)? {
                    local.set(key, i)?;
                    result = result.checked_add(local.value(elt)?)?;
                }
                Some(result)
            }
            _ => None,
        }
    }
    fn run(&mut self, stmts: &[Stmt], out: &mut String) -> Option<()> {
        for stmt in stmts {
            match stmt {
                Stmt::Assign(a) => {
                    let [target] = a.targets.as_slice() else {
                        return None;
                    };
                    self.set(name(target)?, self.value(&a.value)?)?;
                }
                Stmt::AugAssign(a) => {
                    let key = name(&a.target)?;
                    self.set(key, operation(self.get(key)?, a.op, self.value(&a.value)?)?)?;
                }
                Stmt::For(f) if !f.is_async && f.orelse.is_empty() => {
                    let key = name(&f.target)?;
                    for i in self.range(&f.iter)? {
                        self.set(key, i)?;
                        self.run(&f.body, out)?;
                    }
                }
                Stmt::Expr(s) => {
                    for (i, arg) in self.args(&s.value, "print")?.iter().enumerate() {
                        if i > 0 {
                            out.push(' ')
                        }
                        write!(out, "{}", self.value(arg)?).ok()?;
                    }
                    out.push('\n');
                    if out.len() > 65536 {
                        return None;
                    }
                }
                _ => return None,
            }
        }
        Some(())
    }
}

#[derive(Default)]
struct State {
    scope: Scope,
    out: String,
}
thread_local! {
    static STATE:RefCell<State>=RefCell::default();
    static INPUT:RefCell<[u8;4096]>=const {RefCell::new([0;4096])};
}

#[unsafe(no_mangle)]
pub extern "C" fn input() -> *mut u8 {
    INPUT.with_borrow_mut(|b| b.as_mut_ptr())
}

// A print of pure string operations can use a companion RustPython
// interpreter without transferring or invalidating integer bindings.
fn literal_string(e: &Expr) -> bool {
    match e {
        Expr::StringLiteral(_) => true,
        Expr::Call(c) if c.arguments.args.is_empty() && c.arguments.keywords.is_empty() => {
            let Expr::Attribute(a) = c.func.as_ref() else {
                return false;
            };
            matches!(
                a.attr.as_str(),
                "lower"
                    | "upper"
                    | "strip"
                    | "lstrip"
                    | "rstrip"
                    | "capitalize"
                    | "casefold"
                    | "swapcase"
                    | "title"
            ) && literal_string(&a.value)
        }
        _ => false,
    }
}

fn packet(out: &str) -> i64 {
    ((out.len() as i64) << 32) | out.as_ptr() as i64
}

#[unsafe(no_mangle)]
pub extern "C" fn execute(len: usize) -> i64 {
    STATE.with_borrow_mut(|s| {
        INPUT.with_borrow(|buf| {
            let mut next = s.scope.clone();
            s.out.clear();
            let Some(tree) = std::str::from_utf8(&buf[..len])
                .ok()
                .and_then(|code| parser::parse_module(code).ok())
            else {
                return -1;
            };
            let body = &tree.syntax().body;
            if !body.is_empty()
                && body.iter().all(|stmt| {
                    let Stmt::Expr(expr) = stmt else { return false };
                    next.args(&expr.value, "print")
                        .is_some_and(|args| !args.is_empty() && args.iter().all(literal_string))
                })
            {
                return -2;
            }
            if next.run(body, &mut s.out).is_none() {
                return -1;
            }
            s.scope = next;
            packet(&s.out)
        })
    })
}

#[unsafe(no_mangle)]
pub extern "C" fn snapshot() -> i64 {
    STATE.with_borrow_mut(|s| {
        s.out.clear();
        for (key, value) in &s.scope.0 {
            writeln!(s.out, "{key}={value}").unwrap();
        }
        packet(&s.out)
    })
}

/// Reset all session-visible state before this instance is pooled.
#[unsafe(no_mangle)]
pub extern "C" fn clear() {
    STATE.with_borrow_mut(|s| *s = State::default());
    INPUT.with_borrow_mut(|buf| buf.fill(0));
}
