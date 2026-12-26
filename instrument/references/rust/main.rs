use std::collections::{HashMap, HashSet};
use std::io::{self, Read, Write};

const MAX_INT: u64 = 1_000_000_000;
const MAX_ATTEMPTS: u64 = 3;

struct Agent {
    remaining: u64,
    spent: u64,
    records: u64,
    attempts: u64,
}

struct Request {
    agent: String,
    attempts: u64,
}

fn valid_id(s: &str) -> bool {
    !s.is_empty()
        && s.bytes().all(|b| b.is_ascii_alphanumeric() || b == b'_' || b == b'.' || b == b'-')
}

fn parse_positive(s: &str) -> Option<u64> {
    if s.is_empty() || !s.bytes().all(|b| b.is_ascii_digit()) {
        return None;
    }
    let n: u64 = s.parse().ok()?;
    if n == 0 || n > MAX_INT {
        None
    } else {
        Some(n)
    }
}

fn main() {
    let mut input = String::new();
    io::stdin().read_to_string(&mut input).unwrap();
    let stdout = io::stdout();
    let mut out = io::BufWriter::new(stdout.lock());
    let mut agents: HashMap<String, Agent> = HashMap::new();
    let mut requests: HashMap<String, Request> = HashMap::new();
    let mut seen_requests: HashSet<String> = HashSet::new();

    for line in input.split('\n') {
        let trimmed = line.trim_matches(|c| matches!(c, ' ' | '\t' | '\r' | '\u{0b}' | '\u{0c}'));
        if trimmed.is_empty() {
            continue;
        }
        let toks: Vec<&str> = trimmed.split_ascii_whitespace().collect();
        if toks.is_empty() {
            continue;
        }
        let cmd = toks[0];
        if !matches!(cmd, "INIT" | "FUND" | "SUBMIT" | "RETRY" | "STATUS") {
            writeln!(out, "ERROR unknown_command").unwrap();
            continue;
        }
        let expect = match cmd {
            "INIT" | "FUND" | "RETRY" => 3,
            "SUBMIT" => 4,
            "STATUS" => 2,
            _ => 0,
        };
        if toks.len() != expect {
            writeln!(out, "ERROR invalid").unwrap();
            continue;
        }

        match cmd {
            "INIT" => {
                let (aid, budget_s) = (toks[1], toks[2]);
                let budget = parse_positive(budget_s);
                if !valid_id(aid) || budget.is_none() {
                    writeln!(out, "ERROR invalid").unwrap();
                } else if agents.contains_key(aid) {
                    writeln!(out, "ERROR agent_exists").unwrap();
                } else {
                    agents.insert(aid.to_string(), Agent {
                        remaining: budget.unwrap(), spent: 0, records: 0, attempts: 0,
                    });
                    writeln!(out, "OK").unwrap();
                }
            }
            "FUND" => {
                let (aid, amount_s) = (toks[1], toks[2]);
                let amount = parse_positive(amount_s);
                if !valid_id(aid) || amount.is_none() {
                    writeln!(out, "ERROR invalid").unwrap();
                } else if !agents.contains_key(aid) {
                    writeln!(out, "ERROR unknown_agent").unwrap();
                } else {
                    let a = agents.get_mut(aid).unwrap();
                    a.remaining += amount.unwrap();
                    writeln!(out, "OK {}", a.remaining).unwrap();
                }
            }
            "SUBMIT" => {
                let (rid, aid, cost_s) = (toks[1], toks[2], toks[3]);
                let cost = parse_positive(cost_s);
                if !valid_id(rid) || !valid_id(aid) || cost.is_none() {
                    writeln!(out, "ERROR invalid").unwrap();
                } else if seen_requests.contains(rid) {
                    writeln!(out, "DUPLICATE").unwrap();
                } else if !agents.contains_key(aid) {
                    writeln!(out, "ERROR unknown_agent").unwrap();
                } else {
                    seen_requests.insert(rid.to_string());
                    let cost = cost.unwrap();
                    let (approved, remaining) = {
                        let a = agents.get_mut(aid).unwrap();
                        a.records += 1;
                        if cost > a.remaining {
                            (false, a.remaining)
                        } else {
                            a.remaining -= cost;
                            a.spent += cost;
                            a.attempts += 1;
                            (true, a.remaining)
                        }
                    };
                    if approved {
                        requests.insert(rid.to_string(), Request {
                            agent: aid.to_string(), attempts: 1,
                        });
                        writeln!(out, "APPROVED {} 1", remaining).unwrap();
                    } else {
                        requests.insert(rid.to_string(), Request {
                            agent: aid.to_string(), attempts: 0,
                        });
                        writeln!(out, "BUDGET_DENIED").unwrap();
                    }
                }
            }
            "RETRY" => {
                let (rid, cost_s) = (toks[1], toks[2]);
                let cost = parse_positive(cost_s);
                if !valid_id(rid) || cost.is_none() {
                    writeln!(out, "ERROR invalid").unwrap();
                } else if !requests.contains_key(rid) {
                    writeln!(out, "ERROR unknown_request").unwrap();
                } else {
                    let attempts = requests.get(rid).unwrap().attempts;
                    if attempts >= MAX_ATTEMPTS {
                        writeln!(out, "RETRY_LIMIT").unwrap();
                    } else {
                        let aid = requests.get(rid).unwrap().agent.clone();
                        let cost = cost.unwrap();
                        let enough = {
                            let a = agents.get_mut(&aid).unwrap();
                            if cost > a.remaining {
                                false
                            } else {
                                a.remaining -= cost;
                                a.spent += cost;
                                a.attempts += 1;
                                true
                            }
                        };
                        if !enough {
                            writeln!(out, "BUDGET_DENIED").unwrap();
                        } else {
                            let r = requests.get_mut(rid).unwrap();
                            r.attempts += 1;
                            let remaining = agents.get(&aid).unwrap().remaining;
                            writeln!(out, "APPROVED {} {}", remaining, r.attempts).unwrap();
                        }
                    }
                }
            }
            "STATUS" => {
                let aid = toks[1];
                if !valid_id(aid) {
                    writeln!(out, "ERROR invalid").unwrap();
                } else if !agents.contains_key(aid) {
                    writeln!(out, "ERROR unknown_agent").unwrap();
                } else {
                    let a = agents.get(aid).unwrap();
                    writeln!(out, "STATUS {} {} {} {}", a.remaining, a.spent, a.attempts, a.records).unwrap();
                }
            }
            _ => unreachable!(),
        }
    }
}
