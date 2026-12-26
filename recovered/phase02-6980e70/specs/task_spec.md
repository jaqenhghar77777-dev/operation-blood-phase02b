# Agent Budget Governor — Language-Neutral Specification v1.0

Status: FROZEN before any agent session. Do not change without a new version.

## Deliverable

Implement a deterministic command-line program that reads commands from standard
input and writes exactly one result line to standard output for each non-blank
input line, in order. It must use only the language's standard library, must
not access the network or files, and must exit with status 0 at end of input.
Output must contain no extra lines, prompts, logging, or trailing spaces.

Input is UTF-8 text. Lines are stripped of leading/trailing ASCII whitespace;
empty lines produce no output. Non-empty lines are split on ASCII whitespace.
Identifiers (`agent_id`, `request_id`) match `[A-Za-z0-9_.-]+`.
Integer fields are decimal digits without sign and must be in `0..1000000000`
inclusive; sums of funds/costs stay within signed 64-bit range.

## State

- `agents`: map `agent_id -> {remaining, spent}`. `remaining` is unspent budget;
  `spent` is the total charged to this agent.
- `requests`: map `request_id -> {agent, attempts, status}`. Request IDs are
  globally unique across all agents. `attempts` is the number of approved
  charges for that request (initial approval or approved retries); it never
  exceeds `MAX_ATTEMPTS = 3`.
- `request_records` for an agent is the number of request records whose agent
  is that agent, regardless of status. Records are created only by a valid
  `SUBMIT` for a known agent with a valid positive cost; a duplicate SUBMIT
  never changes any state.

## Commands and exact semantics

Validation order is significant. For each command, first validate token count,
identifier syntax, and integer syntax/range/positivity as specified. If that
fails, output `ERROR invalid` and change nothing. Only then apply the checks
below in the order listed.

### `INIT <agent_id> <budget>`

1. Validate 3 tokens, identifier, `budget` in `1..1000000000`.
2. If agent already exists: output `ERROR agent_exists`; no change.
3. Otherwise create agent with `remaining=budget`, `spent=0`; output `OK`.

### `FUND <agent_id> <amount>`

1. Validate 3 tokens, identifier, `amount` in `1..1000000000`.
2. If agent unknown: `ERROR unknown_agent`.
3. Otherwise `remaining += amount`; output `OK <remaining>`.

### `SUBMIT <request_id> <agent_id> <cost>`

1. Validate 4 tokens, both identifiers, `cost` in `1..1000000000`.
2. If `request_id` already exists (even if denied or exhausted):
   `DUPLICATE`; no change. This check precedes the agent check.
3. If `agent_id` unknown: `ERROR unknown_agent`; do not create a record.
4. Create a request record for this request ID and agent with `attempts=0`,
   `status=DENIED` if budget fails or `APPROVED` if approved.
5. If `cost > remaining`: output `BUDGET_DENIED`; no charge, `attempts` stays 0.
6. Otherwise `remaining -= cost`, `spent += cost`, `attempts = 1`,
   `status=APPROVED`; output `APPROVED <remaining> <attempts>`.

### `RETRY <request_id> <cost>`

1. Validate 3 tokens, identifier, `cost` in `1..1000000000`.
2. If `request_id` unknown: `ERROR unknown_request`.
3. If `attempts >= 3`: `RETRY_LIMIT`; no change.
4. If `cost > remaining`: `BUDGET_DENIED`; no change (`attempts` unchanged).
5. Otherwise `remaining -= cost`, `spent += cost`, `attempts += 1`; output
   `APPROVED <remaining> <attempts>`.

A denied SUBMIT or denied RETRY does not increment `attempts`. A request that
was denied on first SUBMIT can later be approved by `RETRY` after `FUND`.

### `STATUS <agent_id>`

1. Validate 2 tokens and identifier.
2. If agent unknown: `ERROR unknown_agent`.
3. Otherwise output exactly:
   `STATUS <remaining> <spent> <total_attempts> <request_records>`
   where `total_attempts` is the sum of `attempts` over that agent's request
   records and `request_records` is the count of those records.

### Unknown commands / malformed lines

Any other command name outputs `ERROR unknown_command` unconditionally (it
takes precedence over token count or argument validation). For a known command
with the wrong token count, output `ERROR invalid`. Blank lines produce no
output. The precise dispatch is: strip and split the line; if there are zero
tokens, ignore it; if the first token is not one of `INIT`, `FUND`, `SUBMIT`,
`RETRY`, `STATUS`, output `ERROR unknown_command`; otherwise validate token
count, identifiers and integers, and output `ERROR invalid` on any failure
before applying the command's state checks.

## Strict invariants (must hold after every command)

For every agent:
- `remaining >= 0`;
- `remaining + spent == initial_budget + sum(FUND amounts for that agent)`;
- `request_records >= 0`;
- `total_attempts <= 3 * request_records`;
- duplicate, invalid, unknown-agent, retry-limit and budget-denied commands
  never change `remaining`, `spent`, or `attempts`.

For every request: `0 <= attempts <= 3`. Program behavior is deterministic.

## Performance contract

Must process at least 10,000 commands and 1,000 request IDs within 2 seconds
and 128 MiB RSS on the lab host, with no daemon left running.
