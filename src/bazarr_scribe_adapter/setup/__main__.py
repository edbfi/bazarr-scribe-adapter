"""Run the optional setup wizard in a private terminal."""

import argparse
import logging
import os

from bazarr_scribe_adapter.setup.terminal import Terminal, require_terminal
from bazarr_scribe_adapter.setup.wizard import run


class Options(argparse.Namespace):
    check: bool = False
    report: bool = False


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    _ = parser.add_argument(
        "--check", action="store_true", help="Inspect and preview only. Never apply changes."
    )
    _ = parser.add_argument(
        "--report",
        action="store_true",
        help="Emit a redacted JSON summary on stdout. Prompts stay on the terminal.",
    )
    options = Options()
    _ = parser.parse_args(namespace=options)
    require_terminal()
    _ = os.umask(0o077)
    logging.disable(logging.CRITICAL)
    ui = Terminal()
    result = run(ui, check_only=options.check)
    if options.report:
        print(ui.summary.json())
    return result


if __name__ == "__main__":
    raise SystemExit(main())
