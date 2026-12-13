"""Value generators for each scenario. Pure functions of (rng, node, tick): no database access.

All "valid" scenarios stay inside the CHECK ranges; only `faulty` deliberately
produces invalid values (see simulate.py), so the database is what rejects them.
"""

from __future__ import annotations

import math
import random
from dataclasses import dataclass


@dataclass
class Values:
    temperature_c: float
    humidity_pct: float
    wind_kmh: float
    smoke_ppm: float

    def as_tuple(self):
        return (self.temperature_c, self.humidity_pct, self.wind_kmh, self.smoke_ppm)


def _clamp(value: float, low: float, high: float) -> float:
    return round(max(low, min(high, value)), 1)


def day_cycle(sim_hour: float) -> float:
    """-1 at 03:00, +1 at 15:00: drives the slow day/night drift."""
    return math.sin(2 * math.pi * (sim_hour - 9) / 24)


def normal(rng: random.Random, sim_hour: float, node_offset: float) -> Values:
    """Safe ranges with noise: warm afternoons, cool damp nights, light wind, trace smoke."""
    cycle = day_cycle(sim_hour)
    return Values(
        temperature_c=_clamp(22 + 5 * cycle + node_offset + rng.gauss(0, 1.0), -30, 32),
        humidity_pct=_clamp(58 - 10 * cycle - node_offset + rng.gauss(0, 3.0), 35, 95),
        wind_kmh=_clamp(abs(rng.gauss(8, 3)), 0, 25),
        smoke_ppm=_clamp(abs(rng.gauss(8, 4)), 0, 40),
    )


def heatwave(rng: random.Random, sim_hour: float, node_offset: float) -> Values:
    """Hot and dry (meets the Watch rule) but calm and smoke-free (stays below Warning)."""
    cycle = day_cycle(sim_hour)
    return Values(
        temperature_c=_clamp(38.5 + 1.5 * cycle + node_offset / 2 + rng.gauss(0, 0.8), 35.5, 44),
        humidity_pct=_clamp(22 - 3 * cycle + rng.gauss(0, 2.0), 12, 29),
        wind_kmh=_clamp(abs(rng.gauss(8, 2)), 2, 13),
        smoke_ppm=_clamp(abs(rng.gauss(20, 8)), 2, 60),
    )


# Fire phases by progress through the run (0..1). Each phase is chosen so that
# exactly one rule is the highest match, giving Watch -> Warning -> Critical.
FIRE_PHASES = [
    # (starts at, label, temperature, humidity, wind, smoke)
    (0.00, "smouldering", (29, 33), (32, 40), (5, 10),  (5, 25)),    # nothing fires
    (0.15, "heating",     (36, 39), (20, 28), (6, 12),  (20, 90)),   # Watch only (wind < 15, smoke < 120)
    (0.40, "smoke",       (37, 41), (15, 25), (16, 26), (130, 230)), # Warning (smoke < 250 -> not Critical)
    (0.65, "fire front",  (41, 48), (8, 15),  (20, 35), (280, 450)), # Critical
]


def fire_phase(progress: float) -> tuple:
    phase = FIRE_PHASES[0]
    for candidate in FIRE_PHASES:
        if progress >= candidate[0]:
            phase = candidate
    return phase


def fire(rng: random.Random, progress: float) -> tuple[Values, str]:
    _, label, t, h, w, s = fire_phase(progress)
    return Values(
        temperature_c=round(rng.uniform(*t), 1),
        humidity_pct=round(rng.uniform(*h), 1),
        wind_kmh=round(rng.uniform(*w), 1),
        smoke_ppm=round(rng.uniform(*s), 1),
    ), label


# Invalid values the faulty scenario injects (field, value). All violate a CHECK.
FAULTS = [
    ("humidity_pct", 150.0),
    ("temperature_c", 85.0),
    ("wind_kmh", -4.0),
    ("smoke_ppm", 6200.0),
]
