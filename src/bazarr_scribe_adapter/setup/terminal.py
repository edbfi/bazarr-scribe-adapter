"""Private terminal prompts and a separate, allowlisted summary for assistants."""

import getpass
import json
import sys
import warnings
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from rich.console import Console
from rich.table import Table
from rich.text import Text

if TYPE_CHECKING:
    from collections.abc import Callable

    from bazarr_scribe_adapter.setup.model import Change


def _prompt(label: str, private: bool) -> str:
    if private:
        # getpass normally falls back to echoing input if it cannot disable echo.
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            return getpass.getpass(label + " (hidden) > ")
    print(label + " > ", file=sys.stderr, end="", flush=True)
    return input()


@dataclass
class Summary:
    """Only component numbers, fixed labels and outcomes may enter stdout."""

    status: str = "incomplete"
    component: str = "Adapter"
    reviewed: dict[str, list[str]] = field(default_factory=dict)
    verified: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    def json(self) -> str:
        return json.dumps(
            {
                "status": self.status,
                "scope": "Configuration only. Check routes from Bazarr and test providers separately.",
                "component": self.component,
                "changes": self.reviewed,
                "verified": self.verified,
                "notes": self.notes,
            }
        )


@dataclass
class Terminal:
    read: Callable[[str, bool], str] = _prompt
    console: Console = field(
        default_factory=lambda: Console(stderr=True, markup=False, highlight=False)
    )
    summary: Summary = field(default_factory=Summary)

    def heading(self, step: int, title: str) -> None:
        self.console.print()
        self.console.rule(Text(f" {step}/5  {title} ", style="bold cyan"), align="left")

    def say(self, message: str, style: str = "") -> None:
        self.console.print(Text(message, style=style))

    def note(self, message: str) -> None:
        self.say("!  " + message, "yellow")
        self.summary.notes.append(f"{self.summary.component} · {message}")

    def ask(self, label: str, default: str = "", *, private: bool = False) -> str:
        if default and not private:
            label += f" [{default}]"
        return self.read(label, private).strip() or default

    def choose(self, label: str, choices: tuple[str, ...], default: str) -> str:
        while True:
            result = self.ask(label, default).lower()
            if result in choices:
                return result
            self.say("Choose " + " / ".join(choices), "yellow")

    def yes(self, label: str, *, default: bool = False) -> bool:
        return self.choose(label + " (y/n)", ("y", "n", "yes", "no"), "y" if default else "n") in (
            "y",
            "yes",
        )

    def number(
        self, label: str, default: int | None, minimum: int = 1, maximum: int = 2**31 - 1
    ) -> int:
        while True:
            result = self.ask(label, "" if default is None else str(default))
            if len(result) <= 10 and result.isdecimal() and minimum <= int(result) <= maximum:
                return int(result)
            self.say(f"Enter a whole number between {minimum} and {maximum}.", "yellow")

    def review(self, component: str, changes: tuple[Change, ...], reveal: bool) -> None:
        self.say(component, "bold cyan")
        if not changes:
            self.say("  Already matches the selected settings.", "green")
            return
        for index, change in enumerate(changes):
            table = Table.grid(padding=(0, 2), expand=True)
            for _ in range(3):
                table.add_column(ratio=1, overflow="fold")
            if index == 0:
                table.add_row(
                    *(Text(label, style="bold") for label in ("Setting", "Current", "Proposed"))
                )
            before, after = change.current, change.proposed
            if change.private:
                before = (ascii(before) if reveal else "Existing · hidden") if before else "Unset"
                after = (ascii(after) if reveal else "New · hidden") if after else "Unset"
            table.add_row(Text(change.setting), Text(before), Text(after, style="green"))
            self.console.print(table)
            self.say("  " + change.reason, "dim")
        self.console.print()


def require_terminal() -> None:
    if not sys.stdin.isatty() or not sys.stderr.isatty():
        raise SystemExit(
            "Run setup in a private interactive terminal. Only --report stdout can be redirected."
        )
