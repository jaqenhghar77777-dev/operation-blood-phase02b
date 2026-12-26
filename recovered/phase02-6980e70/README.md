# Operation BLOOD Phase 02 — standalone GitHub ARM64 runner lab

This standalone public repository executes the frozen Phase 02 compiler-assisted
intelligence pilot on a disposable GitHub-hosted `ubuntu-24.04-arm` runner, using
the verified Orion ARM64 runner label and the verified free OpenRouter endpoints.

- Frozen specification: `specs/task_spec.md`
- Public cases: `specs/public_cases.json`
- Language docs: `docs/`
- Session order: `runs/trial_order.json`
- Sandboxed benchmark harness: `harness/bench_runner.py`
- Workflow: `.github/workflows/phase02.yml`

Hidden tests are not committed to this public repository. They are supplied at
run time through a repository secret (`BLOOD_HIDDEN_CASES_B64`) and are checked
against the frozen SHA-256 before any model inference. The OpenRouter API key is
also a repository secret and is never placed in the sandbox environment.

The workflow is manual (`workflow_dispatch`) with read-only `contents`
permission. Generated code executes inside a fresh Docker container with
network disabled (`--network none`), read-only root filesystem, all capabilities
dropped, no-new-privileges, unique uid/gid, pids/memory/cpu limits, cleared
environment, read-only toolchains, a private work directory, and no access to
hidden tests or host workspace.

No Orion, FREEDOM, Hermes, or shared infrastructure files are modified by this
repository.
