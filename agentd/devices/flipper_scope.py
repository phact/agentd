"""What a narrow Flipper session may do: the scope a human approved once for a workflow.

    scope = Scope.from_dict({
        "send": [{"file": "/ext/subghz/Sauna_button.sub", "sha256": "9f2c…"}],
        "listen": [433.92],
        "sends": 5, "minutes": 2,
    })
    session = flipper.scoped(scope)    # agentd.devices.flipper.Flipper

- ``send``: the saved captures it may send, each by its path on the Flipper and the sha256
  of its content (of the file ``flipper_pull`` copies): a capture that changed since isn't sent.
- ``listen``: the frequencies (MHz) it may listen on.
- ``sends`` / ``minutes``: how many sends and how long, at most.
- ``cli = true``: its whole command line instead, as under a lease (an app it opens, a
  file it writes), and flipper_push of the skill's own files: the approved script is
  what holds it to its task.

A scoped session has flipper_cli alone, for those sends (``subghz tx_from_file``) and
listens (``subghz rx``), or for anything with ``cli``: it needs no lease and asks nobody
for anything.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

_KEYS = {"send", "listen", "sends", "minutes", "cli"}
_SHA = re.compile(r"[0-9a-f]{64}")


@dataclass(frozen=True)
class Scope:
    send: tuple[tuple[str, str], ...] = ()   # (path on the Flipper, sha256 of its content)
    listen: tuple[float, ...] = ()           # MHz
    sends: int | None = None
    minutes: float | None = None
    cli: bool = False                        # the whole command line, and pushing the skill's files

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "Scope":
        from agentd.devices.flipper import capture_path, frequency_hz

        unknown = set(d) - _KEYS
        if unknown:
            raise ValueError(f"unknown keys in a Flipper scope: {sorted(unknown)} (it has: {sorted(_KEYS)})")
        send = []
        for entry in d.get("send") or []:
            if not isinstance(entry, dict) or set(entry) != {"file", "sha256"}:
                raise ValueError("a Flipper scope's send is a list of {file, sha256}")
            sha = str(entry["sha256"]).lower()
            if not _SHA.fullmatch(sha):
                raise ValueError(f"{entry['file']}: sha256 is the 64 hex digits flipper_pull reports")
            send.append((capture_path(str(entry["file"])), sha))
        listen = []
        for mhz in d.get("listen") or []:
            if isinstance(mhz, bool) or not isinstance(mhz, (int, float)):
                raise ValueError("a Flipper scope's listen is a list of frequencies in MHz")
            frequency_hz(mhz)
            listen.append(float(mhz))
        cli = d.get("cli", False)
        if not isinstance(cli, bool):
            raise ValueError("a Flipper scope's cli is true or false")
        if not send and not listen and not cli:
            raise ValueError("a Flipper scope says what to send, where to listen, or cli = true")
        sends, minutes = d.get("sends"), d.get("minutes")
        if sends is not None and (isinstance(sends, bool) or not isinstance(sends, int) or sends < 1):
            raise ValueError("a Flipper scope's sends is a whole number, 1 or more")
        if minutes is not None and (isinstance(minutes, bool) or not isinstance(minutes, (int, float)) or minutes <= 0):
            raise ValueError("a Flipper scope's minutes is a number above 0")
        return cls(tuple(send), tuple(listen), sends, minutes, cli)

    def to_dict(self) -> dict[str, Any]:
        return {**({"send": [{"file": f, "sha256": s} for f, s in self.send]} if self.send else {}),
                **({"listen": list(self.listen)} if self.listen else {}),
                **({"sends": self.sends} if self.sends is not None else {}),
                **({"minutes": self.minutes} if self.minutes is not None else {}),
                **({"cli": True} if self.cli else {})}

    def describe(self) -> list[str]:
        """What a session may do, a line each, for the human approving it."""
        lines = ["Use the Flipper's whole command line, transmitting included, and copy the skill's own "
                 "files onto it"] if self.cli else []
        lines += [f"Send the Flipper's saved capture {file} (as it is now: {sha[:12]})" for file, sha in self.send]
        if self.send and self.sends is not None:
            lines.append(f"At most {self.sends} send{'s' if self.sends != 1 else ''} a run")
        if self.listen:
            lines.append("Listen with the Flipper at " + ", ".join(f"{mhz:g} MHz" for mhz in self.listen))
        if self.minutes is not None:
            lines.append(f"At most {self.minutes:g} min a run")
        return lines
