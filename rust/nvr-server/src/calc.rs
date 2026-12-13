//! Calculated tags: the Python-style expressions of plant.yaml (`expr:`), e.g. "flow * pd / 36" or
//! "clip(100 - 0.045 * (stack - 25) - 0.6 * o2, 0, 100)".
//!
//! Supported: numbers, names of tags on the same equipment (template keys), + - * / ** with Python
//! precedence (** binds tighter than unary minus and is right associative), parentheses, and the
//! functions clip, sqrt, log, exp, abs, minimum, maximum, where.

#[derive(Debug, Clone)]
pub enum Expr {
    Num(f64),
    Var(usize),
    Neg(Box<Expr>),
    Bin(char, Box<Expr>, Box<Expr>),
    Call(Func, Vec<Expr>),
}

#[derive(Debug, Clone, Copy)]
pub enum Func {
    Clip,
    Sqrt,
    Log,
    Exp,
    Abs,
    Minimum,
    Maximum,
    Where,
}

/// A parsed expression and the names its variables refer to (index = Var slot).
#[derive(Debug, Clone)]
pub struct Compiled {
    pub expr: Expr,
    pub names: Vec<String>,
}

pub fn compile(src: &str) -> Result<Compiled, String> {
    let toks = lex(src)?;
    let mut p = Parser { toks, pos: 0, names: Vec::new() };
    let expr = p.sum()?;
    if p.pos != p.toks.len() {
        return Err(format!("unexpected {:?} in {src:?}", p.toks[p.pos]));
    }
    Ok(Compiled { expr, names: p.names })
}

pub fn eval(e: &Expr, vars: &[f64]) -> f64 {
    match e {
        Expr::Num(v) => *v,
        Expr::Var(i) => vars[*i],
        Expr::Neg(a) => -eval(a, vars),
        Expr::Bin(op, a, b) => {
            let (x, y) = (eval(a, vars), eval(b, vars));
            match op {
                '+' => x + y,
                '-' => x - y,
                '*' => x * y,
                '/' => x / y,
                _ => x.powf(y),
            }
        }
        Expr::Call(f, args) => {
            let a: Vec<f64> = args.iter().map(|x| eval(x, vars)).collect();
            match f {
                // numpy semantics: clip(x, lo, hi) = minimum(maximum(x, lo), hi), nan propagates
                Func::Clip => a[0].max(a[1]).min(a[2]),
                Func::Sqrt => a[0].sqrt(),
                Func::Log => a[0].ln(),
                Func::Exp => a[0].exp(),
                Func::Abs => a[0].abs(),
                Func::Minimum => if a[0].is_nan() || a[1].is_nan() { f64::NAN } else { a[0].min(a[1]) },
                Func::Maximum => if a[0].is_nan() || a[1].is_nan() { f64::NAN } else { a[0].max(a[1]) },
                Func::Where => if a[0] != 0.0 { a[1] } else { a[2] },
            }
        }
    }
}

#[derive(Debug, Clone, PartialEq)]
enum Tok {
    Num(f64),
    Name(String),
    Op(char),
    Pow,
    LParen,
    RParen,
    Comma,
}

fn lex(s: &str) -> Result<Vec<Tok>, String> {
    let c: Vec<char> = s.chars().collect();
    let mut out = Vec::new();
    let mut i = 0;
    while i < c.len() {
        let ch = c[i];
        if ch.is_whitespace() {
            i += 1;
        } else if ch.is_ascii_digit() || (ch == '.' && c.get(i + 1).is_some_and(|d| d.is_ascii_digit())) {
            let start = i;
            while i < c.len() && (c[i].is_ascii_digit() || c[i] == '.') {
                i += 1;
            }
            if i < c.len() && (c[i] == 'e' || c[i] == 'E') {
                i += 1;
                if i < c.len() && (c[i] == '+' || c[i] == '-') {
                    i += 1;
                }
                while i < c.len() && c[i].is_ascii_digit() {
                    i += 1;
                }
            }
            let t: String = c[start..i].iter().collect();
            out.push(Tok::Num(t.parse().map_err(|_| format!("bad number {t:?} in {s:?}"))?));
        } else if ch.is_alphabetic() || ch == '_' {
            let start = i;
            while i < c.len() && (c[i].is_alphanumeric() || c[i] == '_') {
                i += 1;
            }
            out.push(Tok::Name(c[start..i].iter().collect()));
        } else if ch == '*' && c.get(i + 1) == Some(&'*') {
            out.push(Tok::Pow);
            i += 2;
        } else {
            out.push(match ch {
                '+' | '-' | '*' | '/' => Tok::Op(ch),
                '(' => Tok::LParen,
                ')' => Tok::RParen,
                ',' => Tok::Comma,
                _ => return Err(format!("unexpected {ch:?} in {s:?}")),
            });
            i += 1;
        }
    }
    Ok(out)
}

struct Parser {
    toks: Vec<Tok>,
    pos: usize,
    names: Vec<String>,
}

impl Parser {
    fn peek(&self) -> Option<&Tok> {
        self.toks.get(self.pos)
    }
    fn next(&mut self) -> Option<Tok> {
        let t = self.toks.get(self.pos).cloned();
        self.pos += 1;
        t
    }
    fn expect(&mut self, t: Tok) -> Result<(), String> {
        match self.next() {
            Some(ref x) if *x == t => Ok(()),
            x => Err(format!("expected {t:?}, got {x:?}")),
        }
    }

    // sum := term (('+'|'-') term)*
    fn sum(&mut self) -> Result<Expr, String> {
        let mut e = self.term()?;
        while let Some(Tok::Op(op @ ('+' | '-'))) = self.peek().cloned() {
            self.pos += 1;
            e = Expr::Bin(op, Box::new(e), Box::new(self.term()?));
        }
        Ok(e)
    }

    // term := unary (('*'|'/') unary)*
    fn term(&mut self) -> Result<Expr, String> {
        let mut e = self.unary()?;
        while let Some(Tok::Op(op @ ('*' | '/'))) = self.peek().cloned() {
            self.pos += 1;
            e = Expr::Bin(op, Box::new(e), Box::new(self.unary()?));
        }
        Ok(e)
    }

    // unary := ('-'|'+') unary | power
    fn unary(&mut self) -> Result<Expr, String> {
        match self.peek() {
            Some(Tok::Op('-')) => {
                self.pos += 1;
                Ok(Expr::Neg(Box::new(self.unary()?)))
            }
            Some(Tok::Op('+')) => {
                self.pos += 1;
                self.unary()
            }
            _ => self.power(),
        }
    }

    // power := atom ('**' unary)?
    fn power(&mut self) -> Result<Expr, String> {
        let base = self.atom()?;
        if self.peek() == Some(&Tok::Pow) {
            self.pos += 1;
            return Ok(Expr::Bin('^', Box::new(base), Box::new(self.unary()?)));
        }
        Ok(base)
    }

    fn atom(&mut self) -> Result<Expr, String> {
        match self.next() {
            Some(Tok::Num(v)) => Ok(Expr::Num(v)),
            Some(Tok::LParen) => {
                let e = self.sum()?;
                self.expect(Tok::RParen)?;
                Ok(e)
            }
            Some(Tok::Name(n)) => {
                if self.peek() == Some(&Tok::LParen) {
                    self.pos += 1;
                    let (f, arity) = match n.as_str() {
                        "clip" => (Func::Clip, 3),
                        "sqrt" => (Func::Sqrt, 1),
                        "log" => (Func::Log, 1),
                        "exp" => (Func::Exp, 1),
                        "abs" => (Func::Abs, 1),
                        "minimum" => (Func::Minimum, 2),
                        "maximum" => (Func::Maximum, 2),
                        "where" => (Func::Where, 3),
                        _ => return Err(format!("unknown function {n}")),
                    };
                    let mut args = vec![self.sum()?];
                    while self.peek() == Some(&Tok::Comma) {
                        self.pos += 1;
                        args.push(self.sum()?);
                    }
                    self.expect(Tok::RParen)?;
                    if args.len() != arity {
                        return Err(format!("{n} takes {arity} arguments"));
                    }
                    Ok(Expr::Call(f, args))
                } else {
                    let i = match self.names.iter().position(|x| *x == n) {
                        Some(i) => i,
                        None => {
                            self.names.push(n);
                            self.names.len() - 1
                        }
                    };
                    Ok(Expr::Var(i))
                }
            }
            t => Err(format!("unexpected {t:?}")),
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn run(src: &str, names: &[(&str, f64)]) -> f64 {
        let c = compile(src).unwrap();
        let vars: Vec<f64> = c.names.iter().map(|n| names.iter().find(|x| x.0 == n).unwrap().1).collect();
        eval(&c.expr, &vars)
    }

    #[test]
    fn plant_expressions() {
        assert_eq!(run("flow * pd / 36", &[("flow", 72.0), ("pd", 10.0)]), 20.0);
        assert!((run("fc * 1.163e-3 * (tco - tci)", &[("fc", 1000.0), ("tco", 60.0), ("tci", 40.0)]) - 23.26).abs() < 1e-9);
        assert_eq!(run("-x ** 2", &[("x", 3.0)]), -9.0);
        assert_eq!(run("2 ** 3 ** 2", &[]), 512.0);
        assert_eq!(run("clip(35 - 2 * (r - 6), 0, 100)", &[("r", 30.0)]), 0.0);
        assert_eq!(run("power / maximum(sqrt(power ** 2 + react ** 2), 0.001)", &[("power", 3.0), ("react", 4.0)]), 0.6);
        assert!(run("log(maximum(x, 1.0001))", &[("x", -5.0)]) > 0.0);
    }
}
