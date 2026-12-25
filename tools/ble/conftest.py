"""Fixtures for more than one test file."""
import asyncio

import pytest


class SimulatedTime(asyncio.SelectorEventLoop):
    """Its clock stands still while there is something to do, and jumps to the next timer when all
    tasks wait: time limits as long as the real ones, in no time, on a computer of any speed."""

    def __init__(self):
        super().__init__()
        self.now = 0.0
        select = self._selector.select

        def jump(timeout=None):
            assert timeout is not None, "every task waits for something that never comes"
            self.now += timeout
            return select(0)
        self._selector.select = jump

    def time(self):
        return self.now


@pytest.fixture
def simulated_time(monkeypatch):
    """For all that suota_upload.run() runs. ``passed()``: how long its last call took."""
    class Loops(list):
        def new(self):
            self.append(SimulatedTime())
            return self[-1]

        def passed(self):
            return self[-1].now
    loops = Loops()
    monkeypatch.setattr(asyncio, "new_event_loop", loops.new)
    return loops
