# Rust 1.100 compact reference (lab docs pack)

Source basis: The Rust Book and std documentation (doc.rust-lang.org, std
1.100). Curated for stdin/stdout command processing; standard library only, no
Cargo crates, no network, no files.

## Program and I/O

```rust
use std::io::{self, Read, Write};

fn main() {
    let mut input = String::new();
    io::stdin().read_to_string(&mut input).unwrap();
    let stdout = io::stdout();
    let mut out = io::BufWriter::new(stdout.lock());
    for line in input.lines() {
        let toks: Vec<&str> = line.split_whitespace().collect();
        if toks.is_empty() { continue; }
        writeln!(out, "...").unwrap();
    }
}
```

Build/run a single file with `rustc -O solution.rs -o solution` then
`./solution`. Input lines exclude the newline with `.lines()`; blank lines split
to an empty vector. `parse::<i64>()` returns `Result<i64, ParseIntError>`;
`parse::<u64>()` rejects negative text. `s.chars().all(|c| c.is_ascii_digit())`
checks decimal digits. `write!` / `writeln!` write formatted text to a
`Write`; flush before exit if using `BufWriter`.

## Language essentials

- Bindings immutable by default: `let x = 5;`; mutable: `let mut x = 5;`.
- Types: `i8..i128`, `u8..u128`, `isize`, `usize` (use `u64`/`i64` for
  protocol integers), `f64`, `bool`, `char`, `String`, `&str`, `Vec<T>`,
  `Option<T>`, `Result<T, E>`, tuples `(A, B)`, arrays `[T; N]`.
- Functions: `fn f(a: u64, b: u64) -> u64 { a + b }`; last expression without
  semicolon is the return value; `return expr;` also works.
- Structs/enums: `struct Agent { remaining: u64, spent: u64 }`,
  `enum Status { Approved, Denied }`; construct with `Agent { remaining: 10, spent: 0 }`.
- Pattern matching: `match value { Some(x) => ..., None => ... }`;
  `if let Some(x) = opt { ... }`.
- Ownership: values move by default; pass references `&T` to borrow or
  `&mut T` to mutate; clone with `.clone()`. Borrow checker rejects use after
  move.
- `String` vs `&str`: `String` owns heap text; `&str` borrows; use
  `.to_string()` or `String::from(s)` to own. Concatenate with `format!`.
- Maps: `use std::collections::{HashMap, BTreeMap};`
  `HashMap::new()`, `.insert(k, v)`, `.get(&k)` returns `Option<&V>`,
  `.contains_key(&k)`, `.entry(k).or_insert(v)`, `.remove(&k)`.
  `BTreeMap` keeps sorted order.
- Vectors: `Vec::new()`, `vec![1, 2]`, `.push(x)`, `.pop()`, `.len()`,
  `.iter()`, `.contains(&x)`, indexing `v[i]` panics if out of range.
- Iterators: `.iter()`, `.into_iter()`, `.map(|x| ...)`, `.filter(...)`,
  `.collect::<Vec<_>>()`, `.sum::<u64>()`, `.enumerate()`.
- Error handling: `Result` with `?` inside functions returning `Result`;
  `unwrap()`, `expect("msg")`, `match`.
- Printing: `println!("{}", x)`, `print!`, `eprintln!`; formatting `{:?}` debug.
- Modules: single-file program needs no `mod`; import std items with `use`.

## Determinism checklist

- No `rand`, `SystemTime`, env or file I/O; preserve input order.
- Use checked arithmetic or widen to `i128` if sums could overflow; protocol
  values fit comfortably in `i64`/`u64`.
- Emit exactly one line per non-blank command, no debug output on stdout.
