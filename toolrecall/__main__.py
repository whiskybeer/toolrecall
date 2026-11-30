"""Allow ``python -m toolrecall <command>`` — the same CLI as the ``toolrecall``
executable.

Delegates to ``toolrecall.cli.main()`` (see ``docs/CLI.md``). Useful where the
console script is not on ``PATH``, e.g. inside a venv or a cron job:
``/path/to/venv/bin/python -m toolrecall status``.
"""

from toolrecall.cli import main

if __name__ == "__main__":
    main()
