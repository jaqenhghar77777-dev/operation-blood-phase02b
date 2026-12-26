#!/usr/bin/env python3
"""Trusted Phase 02B Python reference implementation.

Implements the frozen Agent Budget Governor specification using only the
standard library and ASCII whitespace/digit rules from the specification.
"""
from __future__ import annotations

import re
import sys

ASCII_WS = " \t\n\r\v\f"
WS_RE = re.compile(r"[ \t\n\r\v\f]+")
ID_RE = re.compile(r"^[A-Za-z0-9_.-]+$")
MAX_INT = 1_000_000_000
MAX_ATTEMPTS = 3


def valid_id(s: str) -> bool:
    return ID_RE.match(s) is not None


def parse_positive_int(s: str) -> int | None:
    if not s or any(ch < "0" or ch > "9" for ch in s):
        return None
    n = int(s)
    if n < 1 or n > MAX_INT:
        return None
    return n


class Governor:
    def __init__(self) -> None:
        self.agents: dict[str, dict[str, int]] = {}
        self.requests: dict[str, dict[str, object]] = {}

    def status_line(self, agent: str) -> str:
        a = self.agents[agent]
        recs = [r for r in self.requests.values() if r["agent"] == agent]
        total_attempts = sum(int(r["attempts"]) for r in recs)
        return f"STATUS {a['remaining']} {a['spent']} {total_attempts} {len(recs)}"

    def handle(self, line: str) -> str | None:
        s = line.strip(ASCII_WS)
        if not s:
            return None
        toks = [t for t in WS_RE.split(s) if t]
        if not toks:
            return None
        cmd = toks[0]
        if cmd not in {"INIT", "FUND", "SUBMIT", "RETRY", "STATUS"}:
            return "ERROR unknown_command"

        expect = {"INIT": 3, "FUND": 3, "SUBMIT": 4, "RETRY": 3, "STATUS": 2}[cmd]
        if len(toks) != expect:
            return "ERROR invalid"

        if cmd == "INIT":
            _, agent, budget_s = toks
            budget = parse_positive_int(budget_s)
            if not valid_id(agent) or budget is None:
                return "ERROR invalid"
            if agent in self.agents:
                return "ERROR agent_exists"
            self.agents[agent] = {"remaining": budget, "spent": 0}
            return "OK"

        if cmd == "FUND":
            _, agent, amount_s = toks
            amount = parse_positive_int(amount_s)
            if not valid_id(agent) or amount is None:
                return "ERROR invalid"
            if agent not in self.agents:
                return "ERROR unknown_agent"
            self.agents[agent]["remaining"] += amount
            return f"OK {self.agents[agent]['remaining']}"

        if cmd == "SUBMIT":
            _, req, agent, cost_s = toks
            cost = parse_positive_int(cost_s)
            if not valid_id(req) or not valid_id(agent) or cost is None:
                return "ERROR invalid"
            if req in self.requests:
                return "DUPLICATE"
            if agent not in self.agents:
                return "ERROR unknown_agent"
            self.requests[req] = {"agent": agent, "attempts": 0, "status": "DENIED"}
            if cost > self.agents[agent]["remaining"]:
                return "BUDGET_DENIED"
            self.agents[agent]["remaining"] -= cost
            self.agents[agent]["spent"] += cost
            self.requests[req]["attempts"] = 1
            self.requests[req]["status"] = "APPROVED"
            return f"APPROVED {self.agents[agent]['remaining']} 1"

        if cmd == "RETRY":
            _, req, cost_s = toks
            cost = parse_positive_int(cost_s)
            if not valid_id(req) or cost is None:
                return "ERROR invalid"
            if req not in self.requests:
                return "ERROR unknown_request"
            r = self.requests[req]
            if int(r["attempts"]) >= MAX_ATTEMPTS:
                return "RETRY_LIMIT"
            agent = str(r["agent"])
            if cost > self.agents[agent]["remaining"]:
                return "BUDGET_DENIED"
            self.agents[agent]["remaining"] -= cost
            self.agents[agent]["spent"] += cost
            r["attempts"] = int(r["attempts"]) + 1
            r["status"] = "APPROVED"
            return f"APPROVED {self.agents[agent]['remaining']} {r['attempts']}"

        _, agent = toks
        if not valid_id(agent):
            return "ERROR invalid"
        if agent not in self.agents:
            return "ERROR unknown_agent"
        return self.status_line(agent)


def process(text: str) -> str:
    g = Governor()
    out: list[str] = []
    for line in text.splitlines():
        r = g.handle(line)
        if r is not None:
            out.append(r)
    return "\n".join(out) + ("\n" if out else "")


def main() -> int:
    sys.stdout.write(process(sys.stdin.read()))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
