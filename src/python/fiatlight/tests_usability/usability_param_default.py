"""Hand-run check: a parameter at its default value shows its widget at once.

Suggested checks:

1. `load_ohm`, `n`, `mode` and `verbose` show their widget at once, set to the default.
   Their label is grey, and followed by a "d" badge; hovering the badge says "Using the default value".
2. Drag `load_ohm`: the value becomes explicit (the label changes color, a "-" button
   appears). Hover "-": "Reset to the default value (10)". Click it: back to the default.
3. `label` (a str, default "cell") and `offset` (an Optional) show their default in grey,
   with the badge and a "+": their editors keep a state of their own (`edit_is_stateless` is False).
   Hover "+": "Edit (starts at the default value: cell)".
4. `comment` (a str, default ""): same as `label`; its empty default shows as "" in grey.
5. `gain` (a float), `name` and `title` (str, `title` keyword-only, last) have no default:
   "Unspecified", and a "+". Hover "+": "Set a value (starts at 0)", or (starts at "") for a str.
   The function runs once all three are set.
"""

from enum import Enum

import fiatlight as fl


class Mode(Enum):
    fast = 1
    precise = 2


@fl.with_fiat_attributes(load_ohm__range=(0.1, 20.0))
def measure(
    gain: float,
    name: str,
    load_ohm: float = 10.0,
    n: int = 3,
    mode: Mode = Mode.fast,
    verbose: bool = False,
    label: str = "cell",
    comment: str = "",
    offset: float | None = None,
    *,
    title: str,
) -> str:
    return f"{title} {name} {label}: gain={gain}, {load_ohm:.1f} ohm, n={n}, {mode.name}, {verbose=}, {comment=}, {offset=}"


fl.run(measure, app_name="usability_param_default")
