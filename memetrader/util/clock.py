import time


class Clock:
    """Orologio reale. Nei test/replay viene sostituito da SimClock."""

    def now(self) -> float:
        return time.time()


class SimClock(Clock):
    def __init__(self, start: float = 1_700_000_000.0):
        self.t = start

    def now(self) -> float:
        return self.t

    def advance(self, dt: float) -> None:
        self.t += dt

    def set(self, t: float) -> None:
        if t > self.t:
            self.t = t
