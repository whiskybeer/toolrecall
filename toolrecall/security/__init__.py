"""Security policy — ``gate.SecurityGate``: path allowlist, terminal policy,
sensitive-file blocklist and per-client policy, checked before the daemon
serves a request. Threat model: ``SECURITY.md``.
"""

from toolrecall.security.gate import SecurityGate, _iter_string_values

__all__ = ["SecurityGate", "_iter_string_values"]
