"""The software trigger's clock."""

import time

from helpers import wait_until

from octacam.trigger import PreciseTimer


def test_a_slow_timer_stops_and_takes_a_new_rate_at_once():
    ticks = []
    timer = PreciseTimer(lambda: ticks.append(time.monotonic()))
    timer.set_frequency(0.01)  # the next tick is 100 s away
    timer.start()
    wait_until(lambda: ticks)
    timer.set_frequency(50.0)
    wait_until(lambda: len(ticks) > 5, timeout=2.0)
    timer.set_frequency(0.01)
    time.sleep(0.1)
    began = time.monotonic()
    timer.stop()
    assert time.monotonic() - began < 1.0


def test_a_finite_run_fires_its_count_at_its_rate():
    for hz, count in ((200.0, 100), (10.0, 5)):  # sleeps alone, and event waits
        ticks = []
        timer = PreciseTimer(lambda ticks=ticks: ticks.append(time.monotonic()))
        timer.set_frequency(hz)
        timer.start(duration=(count - 0.5) / hz)
        wait_until(lambda timer=timer: not timer.running, timeout=5.0)
        assert len(ticks) == count
        lasted = ticks[-1] - ticks[0]
        # Late ticks do not add up, however busy the machine is.
        assert (count - 1) / hz - 0.005 <= lasted <= 1.5 * (count - 1) / hz + 0.1
