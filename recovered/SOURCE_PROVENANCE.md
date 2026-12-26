# Recovered Phase 02 Source Provenance

Repository: `https://github.com/jaqenhghar77777-dev/operation-blood-phase02`
Commit: `6980e70e2df76538881d3a897939859c78c282c9`
Commit author/date: `jaqenhghar77777-dev <jaqenhghar77777-dev@users.noreply.github.com>`, `Sat Dec 26 18:29:36 2026 +0000`
Commit subject: `Place Blood cache on writable /cache tmpfs outside /work checkout`

Exact tree snapshot: `recovered/phase02-6980e70/` (created with `git archive 6980e70... | tar -x`).

Workflow run metadata (`evidence/github_run_51990058797.json`):

- Run ID: `51990058797`
- Workflow: `Operation BLOOD Phase 02`
- Event: `workflow_dispatch`
- Job: `phase02`, `ubuntu-24.04-arm`, `timeout-minutes: 180` (from recovered workflow YAML)
- Job started: `2026-12-26T18:29:47Z`
- Benchmark step started: `2026-12-26T18:30:40Z`
- Benchmark step canceled: `2026-12-26T21:30:00Z` (after ~3 h)
- Job canceled: `2026-12-26T21:30:03Z`
- Conclusion: `cancelled`

Recovered source SHA-256 values:

| File | SHA-256 |
|---|---|
| `harness/bench_runner.py` | `52e64ea9790cddc0ddd198fe493e89624b07f30f21ed054259ba2661a49b79f7` |
| `.github/workflows/phase02.yml` | `ef6f11cc52a6c93bad121b78aed7ad5a1c2ca973cc4aa25acd5b51dc80e590f1` |
| `harness/config.json` | `863d1e96d27b1458982fc3859f8874d16fa991b4ac5468dd457eb741d5d3b643` |
| `specs/task_spec.md` | `c80513b7d6e73d48297592f89d62583c48078390a192fa1e2d52b6339c04d3eb` |
| `specs/public_cases.json` | `fb487cf65500d64b954a7b5c5f965c0a0e4bf8b2fdb7ead9d04370776624a5ee` |
| `runs/trial_order.json` | `7abac351acd330de0fb3723193cd3317c10f0784c063e098810aba7f8cd6f49f` |

Root-cause finding in the recovered source: in `sandbox_run()` the Docker command is built as `docker run --rm --name ...` without `-i` / `--interactive`. The host writes `stdin_data` through `Popen.communicate()`, but Docker does not attach that input stream to the container, so candidate processes reading stdin receive EOF, exit 0, and emit empty stdout. This exactly matches the Phase 02 audit record for `flint-1.1__python__rep1` attempt 3.
