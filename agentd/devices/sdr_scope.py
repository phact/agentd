"""What a narrow SDR session may do: the scope a human approved once for a workflow.

    scope = Scope.from_dict({"minutes": 10})
    session = sdr.scoped(scope)    # agentd.devices.sdr.Sdr

An RTL-SDR only receives, so a scoped session has sdr_run, the whole of its container, as
under a lease: the approved script is what holds it to its task. ``minutes``: how long, at
most. It needs no lease and asks nobody for anything.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

_KEYS = {"minutes"}


@dataclass(frozen=True)
class Scope:
    minutes: float | None = None

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "Scope":
        unknown = set(d) - _KEYS
        if unknown:
            raise ValueError(f"unknown keys in an SDR scope: {sorted(unknown)} (it has: {sorted(_KEYS)})")
        minutes = d.get("minutes")
        if minutes is not None and (isinstance(minutes, bool) or not isinstance(minutes, (int, float)) or minutes <= 0):
            raise ValueError("an SDR scope's minutes is a number above 0")
        return cls(minutes)

    def to_dict(self) -> dict[str, Any]:
        return {"minutes": self.minutes} if self.minutes is not None else {}

    def describe(self) -> list[str]:
        """What a session may do, a line each, for the human approving it."""
        return ["Use the RTL-SDR: any command in its container (it only receives)"] + (
            [f"At most {self.minutes:g} min a run"] if self.minutes is not None else [])
