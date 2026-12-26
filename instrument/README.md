# Phase 02B — Corrected Instrument v1.0.0

This directory is an independently versioned repair of the recovered Phase 02
instrument. It does not modify the original Phase 02 experiment, its recovered
responses, or `remote-results/`.

## What changed

- **Stdin delivery fixed:** Docker sandbox invocation includes `-i`, so
  `stdin_data` reaches candidate/reference processes. The recovered Phase 02
  runner omitted it.
- **Deterministic submission protocol:** line-oriented fenced-block parser with
  exact filenames, safe normalization, explicit ambiguity/truncation errors,
  and precise retry feedback. See `harness/parser_protocol.py`.
- **Parser regressions:** tests cover valid, malformed, truncated, duplicate,
  ambiguous, and recovered real-model response fixtures.
- **Bounded inference metadata:** per-model `max_tokens`, request timeout,
  provider guard, and token classification into prompt/completion/reasoning/
  output/truncation/provider-error fields. No inference is run by gates.
- **Per-session checkpoints and resume:** `sessions/<order>_<id>/checkpoint.json`
  records completed attempts, next attempt, conversation, in-flight marker,
  and evidence; a resumed run skips completed sessions and completed attempts.
- **Evidence preservation:** exact raw response bytes, request metadata (no
  credentials), extracted submission files, compile logs, per-case results,
  hidden-input hashes only, and an evidence manifest.
- **Trusted references:** Python, Rust, and Blood implementations of the frozen
  Agent Budget Governor specification in `references/`.

## Gates

The gate suite runs in `instrument/harness/gates.py`; it performs **no model
inference**. It verifies:

1. 27 local unit/regression tests pass.
2. Docker sandbox isolation probe passes.
3. Old Phase 02 Docker invocation reproduces empty stdout; corrected invocation
   delivers exact stdin to the process.
4. Exit-code/stderr propagation and timeout cleanup work.
5. Trusted Python, Rust, and Blood references pass all 4 public + 15 hidden
   cases (19/19 each) through the corrected sandbox.
6. Interrupted sessions resume without repeating completed work.
7. Evidence is complete and contains no hidden-case input/expected plaintext.

Run:

```sh
python3 -m unittest discover -s instrument/tests -p 'test_*.py' -v
python3 -m instrument.harness.gates \
  --out-dir out --tools-dir "$PHASE02B_TOOLS"
```

The GitHub Actions workflow is `.github/workflows/phase02b-gates.yml`.
