# shortcuts/humanize_cfg.py
import random
from camoucat.humanize import myuri  # old package name: from camoufox.humanize import myuri

HUMANIZE_SETTINGS = {
    "variation": 0.2,
    "mouse": {"speed_factor": 1.4},          # was 1.0; 2.0 = half the time
    "overshoot": {
        "threshold": 350,                     # px; small overshoot on longer moves
        "radius": 40,                         # keep drops safe on the 380x252 board
        "correction_speed_factor": 1.0,
        "dwell": {"min_ms": 25, "max_ms": 70},
    },
    "typing": {
        "wpm": 115,                           # fast; no pauses would act like ~130
        "mistake_multiplier": 0,              # no typos
        "pauses": {"rate": 0.7, "length": 0.7},
    },
    "scroll": {
        "device": "mouse",                    # IMPORTANT: default trackpad does not survive Camoufox wheel notches
        "speed_factor": 1.5,
        "finish_position": 0.5,
        "realism": {"speed_irregularity": 0.08},
        "wheel": {"style": "notched", "px_per_notch": 100},
    },
}


def humanize_dict():
    return {
        "mouse": myuri(),
        "keyboard": myuri(),
        "scroll": myuri(),
        "seed": random.randrange(0, 2**32),   # NEW random seed per account; never reuse one seed
        "settings": HUMANIZE_SETTINGS,
    }
