"""timing_verdict and timing_guard decision logic with fake objects.

    python3 test/timing_guard/test_guard_logic.py
"""
import os, sys, unittest

KLIPPY = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                      "..", "..", "klippy")
sys.path.insert(0, KLIPPY)
from extras import timing_verdict as tv          # noqa: E402
from extras import timing_guard as tg            # noqa: E402


def mk(t, rate_total, ready, slack=0.45, srtt=0.002, retx=0, invalid=0,
       lag=0.0, ahead=0.5, mcu="mcu", upcoming=0, awake=0.02):
    return {"t": t, "host_lag": lag, "sg_ahead": ahead,
            "mcus": {mcu: {"bytes_write": rate_total, "ready_bytes": ready,
                           "upcoming_bytes": upcoming, "srtt": srtt,
                           "rto": 0.025, "bytes_retransmit": retx,
                           "bytes_invalid": invalid, "min_slack": slack,
                           "slack_low": 0, "slack_late": 0,
                           "mcu_awake": awake}}}


def series(seconds, rate, ready_fn, step=0.1, **kw):
    out = []
    n = int(seconds / step)
    for i in range(n + 1):
        t = i * step
        out.append(mk(t, rate * t, ready_fn(t, i), **kw))
    return out


class VerdictTest(unittest.TestCase):
    def test_capacity(self):
        self.assertAlmostEqual(tv.link_capacity("can", 1000000.), 28000.)
        self.assertAlmostEqual(tv.link_capacity("can", 500000.), 14000.)
        self.assertAlmostEqual(tv.link_capacity("uart", baud=250000.), 22500.)
        self.assertEqual(tv.link_capacity("usb"), 500000.)
        self.assertIsNone(tv.link_capacity("local"))

    def test_margin(self):
        self.assertIsNone(tv.margin({"min_slack": 999.}))
        self.assertAlmostEqual(tv.margin({"min_slack": 0.1, "srtt": 0.004}),
                               0.1 - 0.002 - tv.CLOCK_BIAS)

    def test_healthy_busy_link(self):
        # Flush bursts: 3 KB right after each 0.25 s flush, drained quickly
        s = series(10., 22000., lambda t, i: 3000 if i % 3 == 0 else 0)
        self.assertEqual(tv.classify(s, {"mcu": 28000.}), [])

    def test_saturated_link(self):
        # The TTC pattern: the floor of the queue climbs at ~2 KB/s
        s = series(10., 32000., lambda t, i: int(500 + 2000 * t),
                   slack=0.2)
        f = tv.classify(s, {"mcu": 28000.}, "mcu")
        self.assertTrue(f)
        self.assertEqual(f[0][1], "link_saturated")
        self.assertIn("no retransmit storm", f[0][3])

    def test_standing_queue_not_saturation(self):
        # Flat 2 KB that does not grow (seen on the Voron, harmless)
        s = series(10., 13000., lambda t, i: 2000)
        codes = [x[1] for x in tv.classify(s, {"mcu": 28000.})]
        self.assertNotIn("link_saturated", codes)

    def test_link_errors(self):
        s = series(5., 10000., lambda t, i: 0)
        s[-1]["mcus"]["mcu"]["bytes_retransmit"] = 900
        f = tv.classify(s, {}, "mcu")
        self.assertEqual(f[0][1], "link_errors")

    def test_host_stall(self):
        s = series(5., 10000., lambda t, i: 0)
        s[-3]["host_lag"] = 0.45
        f = tv.classify(s, {}, "mcu")
        self.assertEqual(f[0][1], "host_stall")

    def test_mcu_busy(self):
        s = series(5., 10000., lambda t, i: 0, awake=0.93)
        self.assertEqual(tv.classify(s, {}, "mcu")[0][1], "mcu_busy")

    def test_unknown(self):
        s = series(5., 10000., lambda t, i: 0)
        f = tv.classify(s, {}, "mcu")
        self.assertEqual(f[0][1], "unknown")

    def test_table(self):
        s = series(3., 20000., lambda t, i: 100)
        txt = tv.format_table(s, ["mcu"])
        self.assertIn("KB/s", txt)
        self.assertEqual(len(txt.splitlines()), 1 + 7)


# --- timing_guard decisions with fakes -------------------------------------

class FakeToolhead:
    def __init__(self):
        self.max_velocity = 500.

    def set_max_velocities(self, v, a, s, m):
        if v is not None:
            self.max_velocity = v


class FakeMQ:
    def __init__(self):
        self.lead = (0.7, 0.45)
        self.need_step_gen_time = 0.
        self.last_step_gen_time = 0.

    def get_step_gen_lead(self):
        return self.lead

    def set_step_gen_lead(self, h=None, l=None):
        if h is None:
            h, l = 0.7, 0.45
        self.lead = (h, l)
        return self.lead


class FakeWatch(tg.McuWatch):
    def __init__(self, name):
        self.name = name
        self.capacity = 28000.
        self.level = "ok"
        self.last_warn = -1e9
        self.summary = {"rate": 20000.}
        self.peak_rate = 0.
        self.min_margin = None
        self.time_warn = self.time_critical = 0.


def make_guard(**opts):
    g = tg.TimingGuard.__new__(tg.TimingGuard)
    g.toolhead = FakeToolhead()
    g.motion_queuing = FakeMQ()
    g.watches = [FakeWatch("mcu")]
    g.backpressure = opts.get("backpressure", True)
    g.bp_min_velocity = 50.
    g.bp_factor = 0.7
    g.bp_recover_time = 5.
    g.bp_active = False
    g.bp_user_velocity = g.bp_applied = None
    g.bp_last_change = -1e9
    g.calm_since = None
    g.adaptive_lead = opts.get("adaptive_lead", True)
    g.lead_max = 0.95
    g.lead_step = 0.1
    g.lead_relax_time = 30.
    g.lead_last_change = -1e9
    g.messages = []
    g._message = lambda t, k, m, force=False: g.messages.append(m)
    return g


class BackpressureTest(unittest.TestCase):
    def test_engage_and_recover(self):
        g = make_guard()
        g._backpressure(0., "critical", "mcu")
        self.assertAlmostEqual(g.toolhead.max_velocity, 350.)
        g._backpressure(1., "critical", "mcu")          # < 2 s: hold
        self.assertAlmostEqual(g.toolhead.max_velocity, 350.)
        g._backpressure(2., "critical", "mcu")
        self.assertAlmostEqual(g.toolhead.max_velocity, 245.)
        # calm: needs recover_time, then +20 % per 2 s up to the user value
        t = 3.
        for _ in range(40):
            g._backpressure(t, "ok", None)
            t += 1.
        self.assertAlmostEqual(g.toolhead.max_velocity, 500.)
        self.assertFalse(g.bp_active)

    def test_floor(self):
        g = make_guard()
        g.toolhead.max_velocity = 60.
        g._backpressure(0., "critical", "mcu")
        self.assertAlmostEqual(g.toolhead.max_velocity, 50.)
        g._backpressure(3., "critical", "mcu")
        self.assertAlmostEqual(g.toolhead.max_velocity, 50.)

    def test_user_change_respected(self):
        g = make_guard()
        g._backpressure(0., "critical", "mcu")
        g.toolhead.max_velocity = 200.                  # SET_VELOCITY_LIMIT
        g._backpressure(5., "ok", None)
        self.assertFalse(g.bp_active)
        for t in range(6, 40):
            g._backpressure(float(t), "ok", None)
        self.assertAlmostEqual(g.toolhead.max_velocity, 200.)

    def test_not_moving(self):
        g = make_guard()
        g.watches[0].summary = {"rate": 100.}
        g._backpressure(0., "critical", "mcu")
        self.assertAlmostEqual(g.toolhead.max_velocity, 500.)

    def test_warn_does_not_slow(self):
        g = make_guard()
        g._backpressure(0., "warn", "mcu")
        self.assertAlmostEqual(g.toolhead.max_velocity, 500.)

    def test_disabled(self):
        g = make_guard(backpressure=False)
        g._backpressure(0., "critical", "mcu")
        self.assertAlmostEqual(g.toolhead.max_velocity, 500.)


class LeadTest(unittest.TestCase):
    def test_raise_and_relax(self):
        g = make_guard()
        g._adapt_lead(0., "warn")
        self.assertAlmostEqual(g.motion_queuing.lead[0], 0.8)
        self.assertAlmostEqual(g.motion_queuing.lead[1], 0.55)
        g._adapt_lead(1., "warn")                         # < 2 s
        self.assertAlmostEqual(g.motion_queuing.lead[0], 0.8)
        for t in (2., 4., 6., 8.):
            g._adapt_lead(t, "critical")
        self.assertAlmostEqual(g.motion_queuing.lead[0], 0.95)
        g._adapt_lead(20., "ok")                          # < relax time
        self.assertAlmostEqual(g.motion_queuing.lead[0], 0.95)
        t = 40.
        for _ in range(5):
            g._adapt_lead(t, "ok")
            t += 31.
        self.assertAlmostEqual(g.motion_queuing.lead[0], 0.7)


class MotionQueuingLeadTest(unittest.TestCase):
    """The real set_step_gen_lead(): never below stock, capped, logged."""

    def setUp(self):
        from extras import motion_queuing as mqm
        self.mqm = mqm
        mq = mqm.PrinterMotionQueuing.__new__(mqm.PrinterMotionQueuing)
        mq.sg_high, mq.sg_low = mqm.BGFLUSH_SG_HIGH_TIME, \
            mqm.BGFLUSH_SG_LOW_TIME
        self.mq = mq

    def test_defaults_unchanged(self):
        self.assertEqual(self.mq.get_step_gen_lead(), (0.7, 0.45))

    def test_bounds(self):
        mq = self.mq
        self.assertEqual(mq.set_step_gen_lead(0.5, 0.2), (0.7, 0.45))
        h, l = mq.set_step_gen_lead(2.0, 1.9)
        self.assertAlmostEqual(h, self.mqm.SG_LEAD_MAX)
        self.assertAlmostEqual(l, self.mqm.SG_LEAD_MAX - self.mqm.SG_BATCH_MIN)
        h, l = mq.set_step_gen_lead(0.9)
        self.assertAlmostEqual(h, 0.9)
        self.assertAlmostEqual(l, 0.65)              # stock batch 0.25 s
        self.assertEqual(mq.set_step_gen_lead(None, None), (0.7, 0.45))



class EvaluateTest(unittest.TestCase):
    """_evaluate() on sample streams: levels, warnings, backpressure."""

    def make(self):
        import collections
        g = make_guard()
        g.interval = 0.1
        g.samples = collections.deque(maxlen=101)
        g.warn_margin, g.critical_margin = 0.060, 0.025
        g.warn_interval = 60.
        g.stall_warn = 0.2
        g.last_stall_msg = -1e9
        g.host_lag_max = 0.
        w = g.watches[0]
        w.summary = {}
        return g

    def feed(self, g, t0, seconds, rate, ready_fn, slack_fn, lag=0.):
        t = t0
        n = int(seconds / 0.1)
        for i in range(n):
            t = t0 + i * 0.1
            g.samples.append(mk(t, rate * t, ready_fn(t), slack=slack_fn(t),
                                lag=lag))
            if i % 10 == 9:
                g._evaluate(t)
        return t

    def test_healthy(self):
        g = self.make()
        self.feed(g, 0., 10., 20000., lambda t: 0, lambda t: 0.45)
        self.assertEqual(g.watches[0].level, "ok")
        self.assertEqual(g.messages, [])
        self.assertAlmostEqual(g.toolhead.max_velocity, 500.)

    def test_quiet_link_100ms_is_ok(self):
        g = self.make()
        self.feed(g, 0., 10., 3000., lambda t: 0, lambda t: 0.098)
        self.assertEqual(g.watches[0].level, "ok")

    def test_saturation_escalates_and_slows(self):
        g = self.make()
        t = self.feed(g, 0., 5., 20000., lambda t: 0, lambda t: 0.45)
        # the TTC pattern: queue floor climbing, margin collapsing
        self.feed(g, t + 0.1, 6., 32000.,
                  lambda x: int(2000 * (x - t)),
                  lambda x: max(0.01, 0.45 - 0.08 * (x - t)))
        self.assertEqual(g.watches[0].level, "critical")
        self.assertLess(g.toolhead.max_velocity, 500.)
        warns = [m for m in g.messages if "timing margin" in m]
        self.assertTrue(warns)
        self.assertIn("saturated", warns[0])
        self.assertLessEqual(len(warns), 3)       # rate limited

    def test_host_stall_reported_once(self):
        g = self.make()
        self.feed(g, 0., 10., 20000., lambda t: 0, lambda t: 0.45, lag=0.3)
        stalls = [m for m in g.messages if "host stall" in m]
        self.assertEqual(len(stalls), 1)


if __name__ == "__main__":
    unittest.main()
