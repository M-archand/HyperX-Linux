"""What a device exposes, declared as data so the GUI and the CLI can be generated.

A driver lists its controls; values travel as plain Python objects:
    Toggle -> bool, Range -> int/float, Choice -> option value, Color -> (r, g, b),
    Equalizer -> list[float] (dB per band), DpiStages -> dict (see the class), Battery -> BatteryValue,
    Info -> str
"""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum


class Group(str, Enum):
    BATTERY = "battery"
    MICROPHONE = "microphone"
    AUDIO = "audio"
    BUTTONS = "buttons"  # actions the app performs for the device's buttons
    ENGINE = "engine"  # audio processed on the computer (PipeWire)
    VOICE = "voice"  # microphone processed on the computer
    LIGHTING = "lighting"
    KEYS = "keys"
    PERFORMANCE = "performance"
    POWER = "power"
    SYSTEM = "system"
    INFO = "info"


@dataclass(frozen=True)
class Control:
    id: str
    title: str
    group: Group
    subtitle: str = ""
    readable: bool = True  # False: the device can't report it, the app shows the last value it set
    writable: bool = True  # False: shown but not changeable (e.g. a mechanical mute switch)
    persist: bool = False  # re-apply the saved value whenever the device (re)connects
    cli: str = ""  # CLI name; defaults to id with "-" instead of "_"
    experimental: bool = False  # not confirmed on this model: writes need "allow experimental drivers"

    @property
    def cli_name(self) -> str:
        return self.cli or self.id.replace("_", "-")


@dataclass(frozen=True)
class Toggle(Control):
    pass


@dataclass(frozen=True)
class Range(Control):
    min: float = 0
    max: float = 100
    step: float = 1
    unit: str = ""


@dataclass(frozen=True)
class Choice(Control):
    options: tuple[tuple[object, str], ...] = ()  # (value, label)
    unit: str = ""  # "s": values are seconds, shown as minutes when not in options

    def label(self, value) -> str:
        known = next((lbl for v, lbl in self.options if v == value), None)
        if known is not None:
            return known
        if self.unit == "s" and isinstance(value, int):
            return f"{value // 60} min" if value % 60 == 0 else f"{value} s"
        return str(value)


@dataclass(frozen=True)
class Color(Control):
    pass


@dataclass(frozen=True)
class Equalizer(Control):
    bands_hz: tuple[int, ...] = ()
    min_db: float = -12.0
    max_db: float = 12.0
    step_db: float = 0.5
    presets: tuple[tuple[str, tuple[float, ...]], ...] = field(default_factory=tuple)


@dataclass(frozen=True)
class DpiStages(Control):
    """A mouse's DPI stages, NGENUITY's Sensor page. Value: {"active": index of the stage in use,
    "stages": [{"enabled": bool, "dpi": int, "color": (r, g, b)}, …]}; the mouse's DPI button cycles
    through the enabled stages. `stops`: the marks of the slider (see hyperx_linux/dpi.py), `palette`:
    "#rrggbb" colours offered for a stage, `defaults`: the DPI "reset to default" gives each stage."""
    min: int = 200
    max: int = 16000
    step: int = 100
    stops: tuple[int, ...] = ()
    palette: tuple[str, ...] = ()
    defaults: tuple[int, ...] = (400, 800, 1600, 3200, 6400)


@dataclass(frozen=True)
class Battery(Control):
    pass


@dataclass(frozen=True)
class Info(Control):
    pass


@dataclass(frozen=True)
class Action(Control):
    """A button: apply(id, None) runs it. `confirm` asks first (destructive actions). While it runs
    the driver may report progress as the control's value (0-100), and None when done."""
    button: str = "Run"
    confirm: str = ""
    readable: bool = False


# What a keyboard looks like, per layout: ((value of the "layout" control, ((key id, x, y, w, h), …)), …),
# x/y the centre of the key cap in any unit. Keys drawn but not listed in a control are shown greyed out.
KeyGeometry = tuple[tuple[str, tuple[tuple[str, int, int, int, int], ...]], ...]


@dataclass(frozen=True)
class ButtonLabel:
    """A box naming one button of a DeviceArt, joined to the button by a leader line (NGENUITY's KeyElement
    and GuidePathSegment). All in canvas units: the box (x, y, w, h), and the leader from `start` on the
    box's inner edge, level to `corner`, then on to a dot at `end`, on the button."""
    button: str  # a ButtonMap button id ("right", "middle", "back", "forward"); others ("dpi") can't be picked
    text: str  # NGENUITY's name for it, shown while the button keeps its own function: "MOUSE 5"
    box: tuple[float, float, float, float]
    start: tuple[float, float]
    corner: tuple[float, float]
    end: tuple[float, float]


@dataclass(frozen=True)
class DeviceArt:
    """What a device looks like on its page: a picture or drawing placed in a fixed canvas, with the boxes
    of its buttons at the sides (NGENUITY's device preview). Everything is in canvas units; the app fits
    the canvas into its space with one scale factor. `art`: "name.png", a picture in hyperx_linux/data/art,
    or the name of a drawing in gui/art.py; drawn at `art_rect` (x, y, w, h). `leds`: (x, y, w, h) areas
    lit in the device's colour, drawn under the art, which lets them show through where it is see-through."""
    canvas: tuple[float, float]
    art: str
    art_rect: tuple[float, float, float, float]
    leds: tuple[tuple[float, float, float, float], ...] = ()
    labels: tuple[ButtonLabel, ...] = ()

    MARGIN = (92, 50)  # pixels kept free around the canvas, horizontally and vertically (NGENUITY's)

    def fit(self, width: float, height: float) -> tuple[float, float, float]:
        """(scale, x, y): the canvas as large as the space less MARGIN allows, centred."""
        cw, ch = self.canvas
        scale = max(0.0, min((width - self.MARGIN[0]) / cw, (height - self.MARGIN[1]) / ch))
        return scale, (width - cw * scale) / 2, (height - ch * scale) / 2

    def label_at(self, x: float, y: float, width: float, height: float) -> ButtonLabel | None:
        """The label whose box is under the point (x, y) of a space width x height."""
        scale, ox, oy = self.fit(width, height)
        if scale <= 0:
            return None
        cx, cy = (x - ox) / scale, (y - oy) / scale
        return next((lb for lb in self.labels if lb.box[0] <= cx <= lb.box[0] + lb.box[2]
                     and lb.box[1] <= cy <= lb.box[1] + lb.box[3]), None)


def leader_points(label: ButtonLabel, bend: float = 0.95):
    """The leader as NGENUITY draws it: a line from start to A, a quadratic curve around the corner to B,
    a line on to the end; A and B are `bend` of the way from the start and the end to the corner."""
    (sx, sy), (cx, cy), (ex, ey) = label.start, label.corner, label.end
    a = (sx + (cx - sx) * bend, sy + (cy - sy) * bend)
    b = (ex + (cx - ex) * bend, ey + (cy - ey) * bend)
    return label.start, a, label.corner, b, label.end


@dataclass(frozen=True)
class KeyRemap(Control):
    """Value: {key id: action text} (keymap.parse_action); keys are (id, label) pairs. With `layouts`
    the app draws the keyboard and keys are picked on it."""
    keys: tuple[tuple[str, str], ...] = ()
    layouts: KeyGeometry = ()
    readable: bool = False
    persist: bool = True


@dataclass(frozen=True)
class ButtonMap(Control):
    """What the app does when a button of the device is pressed. Value: {button id: action}, where an
    action is keymap.parse_action text, "macro:NAME", "run:COMMAND", one of `device_actions`, or
    "disabled"; buttons left out keep their own function. `buttons`: (id, label) pairs."""
    buttons: tuple[tuple[str, str], ...] = ()
    device_actions: tuple[tuple[str, str], ...] = ()
    readable: bool = False
    persist: bool = True


@dataclass(frozen=True)
class KeyColors(Control):
    """Per-key colours on top of the lighting effect. Value: {key id: "#rrggbb"}; keys without one
    follow the effect. `layouts` as for KeyRemap; every key drawn can be painted."""
    layouts: KeyGeometry = ()
    readable: bool = False
    persist: bool = True


@dataclass(frozen=True)
class MacroList(Control):
    """Value: {name: {"steps": keymap macro text, "mode": one of MACRO_MODES}}."""
    readable: bool = False
    persist: bool = True


@dataclass(frozen=True)
class Recorder(Control):
    """Records from the device: apply(id, True) starts, apply(id, False) stops. The value is "" while
    recording and the result (macro text, keymap syntax) once stopped."""
    readable: bool = False


MACRO_MODES = (("once", "Once"), ("toggle", "Repeat until pressed again"), ("hold", "Repeat while held"))


@dataclass
class BatteryValue:
    level: int | None  # percent
    charging: bool | None = None
    full: bool = False
    voltage_mv: int | None = None
