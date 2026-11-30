"""What a narrow phone session may do (:meth:`agentd.devices.android.Android.scoped`): the
apps it may open and act in, the keys it may press; how many actions and minutes it gets.

    scope = Scope.from_dict({"apps": ["com.amazon.mShop.android.shopping"], "actions": 150, "minutes": 10})
    session = phone.scoped(scope)
    session.open("com.amazon.mShop.android.shopping")
    ...
    session.close()                    # back to the home screen
    session.scope_report()             # what it tapped and pressed, and what was held back

For a deterministic phone workflow a human approved once. What gets tapped is the script's
to say, and the script is what was approved: the scope keeps it in its apps and ends a run
that goes on. A scoped session asks nobody for anything (no lease): what the scope doesn't
allow fails, and is listed in the report.

  * ``apps``: package names. The session reads the screen, taps, types, swipes and presses
    keys only while one of them has the input focus, and only on what belongs to it (not
    another app's window over it). ``phone_open`` opens these alone, and is how the session
    gets back when something else took the screen.
  * ``keys``: default back, enter, delete, tab, search, escape and wakeup: leave it out
    unless the script needs another (home, app_switch, menu, power, the volume keys).
  * ``actions``: taps, swipes, keys, typing and opening an app, all told.

A script that taps by what a control says (``phone_tap_text``) stops when the app changed
and the control isn't there, rather than tapping what's there now; one that taps a point
taps whatever is at it. The report has each tap by what the control said.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

KEYS = ("back", "enter", "delete", "tab", "search", "escape", "wakeup")
_PACKAGE = re.compile(r"[A-Za-z][\w]*(\.[A-Za-z][\w]*)+")


@dataclass(frozen=True)
class Scope:
    apps: tuple[str, ...]
    keys: tuple[str, ...] = KEYS
    actions: int | None = None          # taps, swipes, keys, typing, opening an app
    minutes: float | None = None        # how long it may run, from its first use

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "Scope":
        from agentd.devices.android import KEYS as known

        unknown = set(d) - {"apps", "keys", "actions", "minutes"}
        if unknown:
            raise ValueError(f"unknown keys in a phone scope: {sorted(unknown)}")
        apps = tuple(str(a).strip() for a in d.get("apps") or ())
        if not apps or not all(_PACKAGE.fullmatch(a) for a in apps):
            raise ValueError(f"a phone scope names its apps by package: apps = [\"com.example.app\"] ({list(apps)})")
        keys = tuple(str(k).lower() for k in d["keys"]) if d.get("keys") is not None else KEYS
        if set(keys) - set(known):
            raise ValueError(f"unknown keys {sorted(set(keys) - set(known))} (there are: {sorted(known)})")
        for key in ("actions", "minutes"):
            if d.get(key) is not None and not d[key] > 0:
                raise ValueError(f"{key} is a positive number")
        return cls(apps, keys, d.get("actions"), d.get("minutes"))

    def to_dict(self) -> dict[str, Any]:
        return {"apps": list(self.apps), "keys": list(self.keys),
                **{k: v for k in ("actions", "minutes") if (v := getattr(self, k)) is not None}}

    def describe(self) -> list[str]:
        """What it allows, a line each, for the human approving it."""
        limits = [f"{self.actions} actions"] * (self.actions is not None) + \
                 [f"{self.minutes:g} min"] * (self.minutes is not None)
        more = [k for k in self.keys if k not in KEYS]  # the ordinary ones go without saying
        return [f"the phone: open and use {', '.join(self.apps)}",
                *([f"also the keys: {', '.join(more)}"] if more else []),
                *([f"at most {', '.join(limits)}"] if limits else [])]
