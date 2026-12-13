"""Reviewable configuration changes shared by the service adapters."""

from dataclasses import dataclass, field


class SetupError(Exception):
    """An actionable message containing no private or untrusted values."""


@dataclass(frozen=True)
class Change:
    setting: str
    current: str = field(repr=False)
    proposed: str = field(repr=False)
    reason: str
    private: bool = False
