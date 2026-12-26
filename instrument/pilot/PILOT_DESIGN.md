# Phase 02B Minimal Corrected Pilot Design

Status: **DESIGNED, NOT LAUNCHED** (no benchmark inference until acceptance
gates pass; pilot remains gated after this report).

## Pilot matrix

One model, one task, three languages, one repetition each:

| Order | Session | Model | Language | Max attempts |
|---:|---|---|---|---:|
| 1 | `flint-1.1__python__pilot` | `flint-1.1` (`recursive/flint-v1.1:free`) | Python | 3 |
| 2 | `flint-1.1__rust__pilot` | `flint-1.1` | Rust | 3 |
| 3 | `flint-1.1__blood__pilot` | `flint-1.1` | Blood | 3 |

Frozen order: `instrument/runs/pilot_order.json` (seed `20261226`). Maximum
inference requests: `3 sessions x 3 attempts = 9`.

Model choice rationale: in the recovered Phase 02 evidence, Flint 1.1 completed
9/12 recorded attempts with `finish_reason=stop` (5 parseable submissions),
whereas Nemotron 3.5 Lightning hit `length` in 15/15 attempts and produced no
parseable submission. The pilot is not a model comparison; it is an instrument
shakedown with the model that can finish bounded responses.

Task: frozen `specs/task_spec.md` v1.0 (Agent Budget Governor), all 4 public
cases and 15 hidden cases in the gate-validated reference harness.

## Launch preconditions (not yet satisfied for launch)

- Gate run `gates_results.json` `ok=true`.
- `BLOOD_HIDDEN_CASES_B64` secret hash matches `473d9f8a...`.
- Free endpoint verification passes for `recursive/flint-v1.1:free`.
- A separate explicit launch authorization is required; this report does not
  launch it.
- Pilot artifacts must go to a new output directory, not overwrite Phase 02 or
  Phase 02B gate evidence.

## Bounded request policy

- `max_tokens=32768` for Flint 1.1 (recorded endpoint completion limit 235929,
  bounded lower for cost/latency safety).
- `max_attempts_per_session=3`; `max_inference_requests=9`.
- Provider `allow_fallbacks=false`, `max_price.prompt=0`,
  `max_price.completion=0`; non-`:free` slugs refused.
- A positive `usage.cost` is fatal.
- Truncation, provider error, parse error, compile error, and test failure are
  recorded separately; infrastructure/provider failures are not disguised as
  model parse failures.
