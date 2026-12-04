# `toolrecall security-audit` — Posture Self-Check

A read-only command that scores this installation against a nine-item agent-risk
checklist (prompt injection, excessive permissions, runaway loops, data leakage,
tool exploitation, side channels, goal misalignment, cascading failures, weak
auditing) using **live configuration plus row counts from `cache.db`**.

The point is not reassurance. Every verdict carries the value behind it, so the
output can be checked, argued with, or shown to be wrong.

```
toolrecall security-audit
toolrecall security-audit --json          # machine-readable, same verdicts
toolrecall security-audit --strict        # CI: also fail on WARN (exit 2)
toolrecall security-audit --db /backup/cache.db
```

It opens the database with `mode=ro`, never writes, never invalidates, and never
talks to the daemon socket. It reads secrets only to answer "is one set?" — a
token value is never printed.

## Verdicts

| Verdict | Meaning |
|---|---|
| `OK` | The control is present **and** the measurement agrees |
| `WARN` | A real gap, acceptable for a local single-user daemon, unsafe once shared |
| `CRITICAL` | Exploitable or leaking as configured — fix before exposing this install |
| `SCOPE-OUT` | A risk this layer does not address. Stated, not silently counted as safe |
| `NOT-IMPLEMENTED` | A known gap with a tracked fix. Never reported as `OK` |

`SCOPE-OUT` and `NOT-IMPLEMENTED` exist so the table cannot round up to "all
green". A checklist that someone else wrote is exactly where rounding up is most
tempting.

Exit codes: `0` no `CRITICAL`, `1` at least one `CRITICAL`, `2` `--strict` and at
least one `WARN`.

## The crosswalk

| # | Risk | What the audit reads | Honest position |
|---|---|---|---|
| 1 | Prompt injection / malicious tool output | cognitive scan, AST scan, `egress_mode`, sensitive-file blocklist | three layers, all on by default; not a proof |
| 2 | Excessive permissions | `allowed_paths`, `tool_access_control`, `allow_terminal`, symlink policy | broad-but-local is `WARN`; the same gate behind `[network]` is `CRITICAL` |
| 3 | Runaway loops | repeat counts from `access_log`, absence of a call/token budget | **`NOT-IMPLEMENTED`** — caching makes loops cheaper, it does not stop them |
| 4 | Data leakage | `cache.db` mode, `file_cache` age/bytes, `api_cache` rows, libSQL sync | `file_cache` keeps file bodies until the file changes; no age purge yet |
| 5 | Tool exploitation (poisoned replay) | `require_validator`, sharing state, ETag coverage | one poisoned output becomes a *durable* one if it is cached — hence validate-before-serve |
| 6 | Side channels | `[network]` token/TLS, `access_log` client attribution | a shared cache is itself a side channel: hit/miss reveals another agent's activity |
| 7 | Goal misalignment | — | `SCOPE-OUT`: the cache layer never chooses objectives |
| 8 | Cascading failures | — | `SCOPE-OUT`: no agent-to-agent fan-out in this process |
| 9 | Weak auditing | `security_events` rows, per-access and per-write provenance | attribution exists; it is a cost/IO trail, not tamper-evident |

## Severity follows the threat model

The same setting is graded differently depending on who can reach it:

- `allowed_paths = ["~"]` + `allow_terminal = true` behind the local unix socket
  is `WARN` — it is the documented tradeoff for a single-user daemon
  ([SECURITY.md §1.B](../SECURITY.md#b-directory-traversal-default-deny-path-allowlist--sensitive-file-blocklist)).
- The identical configuration with `[network] enabled = true` is `CRITICAL` —
  remote clients now reach a broad gate.

Grading the config alone would produce a table that screams on every normal
install and is quiet on the one that matters. Grading the exposure is what makes
the output worth reading.

## What it deliberately does not do

- **No encryption-at-rest claim.** The cache is a plain SQLite file with `0600`
  permissions. Moving it to an encrypted volume via `TOOLRECALL_CACHE_DB` is the
  supported answer today; an encryption extra is not shipped.
- **No sandbox claim.** ToolRecall is a library plus a daemon in your user
  account. It is not a process isolation boundary.
- **No injection-detection score.** The cognitive and AST scans are regex and
  AST heuristics; their measured accuracy is what [SECURITY.md](../SECURITY.md)
  reports, no more.
- **No tamper-evident log.** `security_events` and `access_log` are ordinary
  tables. They show what happened; they cannot prove nothing was deleted.
- **No loop protection.** Risk 3 stays `NOT-IMPLEMENTED` until a call budget
  ships. Do not read the token savings as a safety property.

## Why the command exists

A generic risk checklist is easy to dismiss and easy to wave away. A command that
reads your actual configuration and your actual database is neither: if the
posture is bad, the output says so in the same breath as the fix. That trade —
being falsifiable on demand — is the whole design.
