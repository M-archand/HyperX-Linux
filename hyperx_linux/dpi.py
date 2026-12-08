"""DPI stage tables (NGENUITY's Sensor page), shared by the mouse drivers, the CLI and the app.

A table is the value of a controls.DpiStages:
    {"active": index, "stages": [{"enabled": bool, "dpi": int, "color": (r, g, b)}, ...]}
"active" is the stage the mouse uses; the mouse's DPI button cycles through the enabled stages. Every
function here returns a new table and never changes the one it is given.

The slider puts the control's stops evenly on a 0-100 track and is linear between two stops, so it is
piecewise-linear, not logarithmic (NGENUITY's SensorSlider).
"""
from __future__ import annotations

from .controls import DpiStages

TRACK = 100.0
# NGENUITY 3.2 defaults (ISensorConfiguration, SensorStorageData.Init)
STOPS = (200, 400, 800, 1600, 2400, 3200, 6400, 9600, 12800, 16000, 26000)
PALETTE = ("#ff0000", "#ff6600", "#f7b500", "#6dd400", "#44d7b6", "#32c5ff", "#0091ff", "#6236ff", "#b620e0")
DEFAULT_COLORS = ((255, 0, 0), (0, 0, 255), (255, 255, 0), (0, 255, 0), (255, 255, 255))


# ------------------------------------------------------------------ the slider
def _stops(c: DpiStages) -> tuple[int, ...]:
    return c.stops if len(c.stops) >= 2 else (c.min, c.max)


def normalize(c: DpiStages, dpi: float) -> int:
    """Clamped to the range; rounded to the step unless it is one end of the range."""
    d = max(c.min, min(c.max, int(round(dpi))))
    if d in (c.min, c.max):
        return d
    d = (d + c.step // 2) // c.step * c.step
    return max(c.min, min(c.max, d))


def position(c: DpiStages, dpi: float) -> float:
    """Where a DPI value sits on the 0-100 track."""
    s = _stops(c)
    seg = TRACK / (len(s) - 1)
    d = max(s[0], min(s[-1], dpi))
    for k in range(len(s) - 1):
        if d < s[k + 1]:
            return k * seg + (d - s[k]) / (s[k + 1] - s[k]) * seg
    return TRACK


def dpi_at(c: DpiStages, pos: float) -> int:
    """The DPI value at a place on the 0-100 track, normalized."""
    s = _stops(c)
    seg = TRACK / (len(s) - 1)
    pos = max(0.0, min(TRACK, pos))
    k = min(int(pos / seg), len(s) - 2)
    return normalize(c, s[k] + round((pos - k * seg) / seg * (s[k + 1] - s[k])))


def parse_text(c: DpiStages, text: str, old: int) -> int:
    """What was typed in the DPI box, normalized; the old value when it isn't a number."""
    try:
        return normalize(c, int(text.strip()))
    except ValueError:
        return old


# ------------------------------------------------------------------- the table
def mask(t: dict) -> int:
    return sum(1 << i for i, s in enumerate(t["stages"]) if s["enabled"])


def enabled_count(t: dict) -> int:
    return sum(1 for s in t["stages"] if s["enabled"])


def first_enabled(t: dict) -> int:
    return next((i for i, s in enumerate(t["stages"]) if s["enabled"]), 0)


def _with_stage(t: dict, i: int, **changes) -> dict:
    stages = [dict(s, **changes) if n == i else dict(s) for n, s in enumerate(t["stages"])]
    return {"active": t["active"], "stages": stages}


def set_active(t: dict, i: int) -> dict:
    """Use stage i now. Only an enabled stage can be the active one."""
    if not t["stages"][i]["enabled"]:
        return t
    return {"active": i, "stages": [dict(s) for s in t["stages"]]}


def can_disable(t: dict, i: int) -> bool:
    """At least one stage stays enabled."""
    return t["stages"][i]["enabled"] and enabled_count(t) > 1


def toggle_enabled(t: dict, i: int) -> dict:
    """Enable or disable stage i. The last enabled stage stays; disabling the active stage makes the first
    enabled stage active."""
    if t["stages"][i]["enabled"]:
        if not can_disable(t, i):
            return t
        new = _with_stage(t, i, enabled=False)
        if new["active"] == i:
            new["active"] = first_enabled(new)
        return new
    return _with_stage(t, i, enabled=True)


def set_dpi(c: DpiStages, t: dict, i: int, dpi: float) -> dict:
    return _with_stage(t, i, dpi=normalize(c, dpi))


def reset(c: DpiStages, t: dict, i: int) -> dict:
    """Stage i back to its default DPI (enabled stages only, as NGENUITY)."""
    if not t["stages"][i]["enabled"] or i >= len(c.defaults):
        return t
    return set_dpi(c, t, i, c.defaults[i])


def set_color(t: dict, i: int, rgb) -> dict:
    return _with_stage(t, i, color=tuple(int(x) for x in rgb))


def checked(c: DpiStages, value, lo: int | None = None, hi: int | None = None) -> dict:
    """A table from outside (app, saved file), made safe to write: as many stages as the control has
    defaults, DPI clamped to the control's range narrowed to [lo, hi], colours 0-255, at least one stage
    enabled (else ValueError), and an active stage that is enabled (else the first enabled one)."""
    lo = max(c.min, lo if lo is not None else c.min)
    hi = min(c.max, hi if hi is not None else c.max)
    try:
        active = int(value["active"])
        stages = [{"enabled": bool(s["enabled"]), "dpi": max(lo, min(hi, int(s["dpi"]))),
                   "color": tuple(max(0, min(255, int(x))) for x in s["color"])} for s in value["stages"]]
    except (TypeError, KeyError, ValueError) as e:
        raise ValueError("a DPI stage table needs 'active' and 'stages' with enabled, dpi and color") from e
    if len(stages) != len(c.defaults) or any(len(s["color"]) != 3 for s in stages):
        raise ValueError(f"a DPI stage table has {len(c.defaults)} stages with an (r, g, b) colour each")
    t = {"active": active, "stages": stages}
    if not enabled_count(t):
        raise ValueError("at least one DPI stage must stay enabled")
    if not (0 <= active < len(stages) and stages[active]["enabled"]):
        t["active"] = first_enabled(t)
    return t


def describe(t: dict) -> str:
    """One line for the CLI: 1:400 #ff0000, *2:800 #0000ff, 3:1600 off #ffff00, … (* = active)."""
    return ", ".join(f"{'*' if i == t['active'] else ''}{i + 1}:{s['dpi']}{'' if s['enabled'] else ' off'} "
                     + "#%02x%02x%02x" % tuple(s["color"]) for i, s in enumerate(t["stages"]))
