# Python 3.13 compact reference (lab docs pack)

Source basis: Python 3.13 language and standard-library documentation
(docs.python.org/3.13). Curated for stdin/stdout command processing; no
external packages, no network, no files.

## Program skeleton

```python
import sys

def main() -> int:
    data = sys.stdin.read()          # one string, all input
    lines = data.splitlines()        # no newline characters
    out = []
    for line in lines:
        toks = line.strip().split()  # whitespace split; [] for blank line
        if not toks:
            continue
        out.append("...")
    sys.stdout.write("\n".join(out))
    if out:
        sys.stdout.write("\n")
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
```

`input()` reads one line from stdin without the trailing newline; `sys.stdin`
supports iteration over lines. `print(*values, sep=" ", end="\n")` writes to
stdout. Integers are arbitrary precision; `int("123")` parses decimal, raising
`ValueError` on bad text. `s.isdigit()` is True only for digit characters;
check `s.isascii()` too if needed.

## Core types and operations

- `str`: immutable text. Methods include `strip()`, `split()`, `split(sep)`,
  `startswith`, `endswith`, `isdigit`, `isalpha`, `lower`, `upper`, `join`,
  `replace`, `find`, slicing `s[a:b]`, indexing `s[i]`, `len(s)`.
- `int`: `+ - * // % **`; `divmod(a, b)`; comparisons; `int(s)`;
  `str(n)`; formatting f"{n}".
- `dict[K, V]`: preserves insertion order; `d[k] = v`, `d.get(k)`,
  `k in d`, `d.keys()`, `d.values()`, `d.items()`, `len(d)`.
- `list[T]`: dynamic array; `append`, `extend`, `pop`, indexing, iteration,
  `len`, `in`, `sort`.
- `set[T]`: membership and uniqueness; `add`, `remove`, `in`, `len`.
- `tuple[T, ...]`: immutable sequence; use for small records.
- `bool`: `True`, `False`; `and`, `or`, `not`.
- `None`: absence sentinel.

## Functions, classes, errors

```python
def parse_int(token: str) -> int | None:
    if not token.isdigit():
        return None
    n = int(token)
    return n

class Agent:
    def __init__(self, budget: int) -> None:
        self.remaining = budget
        self.spent = 0
```

Use `try: ... except ValueError: ...` for parsing and `raise` for errors.
`assert condition` raises AssertionError. Type annotations are optional and do
not enforce types at runtime.

## Standard-library essentials

- `sys`: `argv`, `stdin`, `stdout`, `stderr`, `exit(code)`.
- `re`: `re.fullmatch(r"[A-Za-z0-9_.-]+", s)` for identifier validation.
- `collections`: `defaultdict`, `deque`, `Counter`.
- `dataclasses`: `@dataclass` mutable record classes.
- `json`: `json.loads`, `json.dumps` (if needed; task protocol is line text).
- `pathlib`, `os`: avoid for this task (no filesystem access needed).

## Determinism checklist

- No `random` unless seeded; no time, network, environment or file reads.
- Preserve input order; emit exactly one line per non-blank input line.
- Handle blank/whitespace lines and invalid tokens explicitly.
