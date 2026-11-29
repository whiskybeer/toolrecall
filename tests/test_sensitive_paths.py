"""The sensitive-file blocklist must cover the credential stores that live in $HOME.

Review 2026-11-18: the packaged allowlist is ["~"], and a probe of this machine
found ~/.claude/.credentials.json, ~/.claude.json, ~/.hermes/auth.json,
~/.copilot/config.json and ~/.bash_history readable through ToolRecall — the
blocklist was a slip-catcher with holes (the old `credentials.json` pattern does
not match `.credentials.json`). Paths here are synthetic; no real file is read.
"""

import pytest

from toolrecall._db import _is_sensitive_path

BLOCKED = [
    # the five found readable on a real home
    "/home/u/.claude/.credentials.json",
    "/home/u/.claude.json",
    "/home/u/.hermes/auth.json",
    "/home/u/.copilot/config.json",
    "/home/u/.bash_history",
    # same class, other agents/tools
    "/home/u/.codex/auth.json",
    "/home/u/.gemini/oauth_creds.json",
    "/home/u/.local/share/opencode/auth.json",
    "/home/u/.git-credentials",
    "/home/u/.pgpass",
    "/home/u/.pypirc",
    "/home/u/.vault-token",
    "/home/u/.kube/config",
    "/home/u/.config/rclone/rclone.conf",
    "/home/u/.gnupg/private-keys-v1.d/x.key",
    "/home/u/.password-store/site.gpg",
    "/home/u/.local/share/keyrings/login.keyring",
    "/home/u/.config/google-chrome/Default/Login Data",
    "/home/u/.mozilla/firefox/abc.default/cookies.sqlite",
    "/home/u/.zsh_history",
    "/home/u/.python_history",
    # already covered before — must stay covered
    "/home/u/.ssh/id_ed25519",
    "/home/u/.aws/credentials",
    "/home/u/.netrc",
    "/home/u/project/.env",
    "/home/u/.config/toolrecall/toolrecall.toml",
]

READABLE = [
    "/home/u/projects/app/main.py",
    "/home/u/projects/app/credentials_helper.py",
    "/home/u/projects/app/history.md",  # not a dotfile history
    "/home/u/.claude/commands/review.md",
    "/home/u/.claude/projects/x/session.jsonl",
    "/home/u/.hermes/skills/foo/SKILL.md",
    "/home/u/.hermes/config.yaml",
    "/home/u/.copilot/instructions.md",
    "/home/u/.config/nvim/init.lua",
    "/home/u/notes/kube-config-howto.md",
]


@pytest.mark.parametrize("path", BLOCKED)
def test_blocked(path):
    assert _is_sensitive_path(path), path


@pytest.mark.parametrize("path", READABLE)
def test_ordinary_files_stay_readable(path):
    assert not _is_sensitive_path(path), path
