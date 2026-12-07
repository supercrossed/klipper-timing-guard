"""serialqueue timing margin (min_slack) against a fake mcu on a pty.

The fake mcu acknowledges every message block (optionally late, to model
a slow link).  Messages on a "timed" command queue carry a req_clock
deadline; serialqueue must report how long before that deadline the most
urgent one left the host.

    python3 test/timing_guard/test_serialqueue_slack.py
"""
import os, sys, threading, time, unittest, re

KLIPPY = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                      "..", "..", "klippy")
sys.path.insert(0, KLIPPY)
import chelper  # noqa: E402

FREQ = 1000000.   # fake mcu clock: 1 MHz
CLOCK0 = 10000000  # clock at the start (keeps "late" deadlines positive)
# 8 messages of 8 bytes: more than a block payload (59 bytes) waiting


def crc16(data):
    crc = 0xffff
    for b in data:
        b ^= crc & 0xff
        b ^= (b << 4) & 0xff
        crc = ((b << 8) | (crc >> 8)) ^ (b >> 4) ^ (b << 3)
        crc &= 0xffff
    return crc


class FakeMcu(threading.Thread):
    """Reads blocks, answers each with an ack after `delay` seconds."""

    def __init__(self, fd, delay=0.):
        threading.Thread.__init__(self)
        self.daemon = True
        self.fd = fd
        self.delay = delay
        self.blocks = 0
        self.running = True

    def run(self):
        buf = b""
        while self.running:
            try:
                data = os.read(self.fd, 4096)
            except OSError:
                return
            buf += data
            while True:
                i = buf.find(b"\x7e")
                if i < 0:
                    break
                block, buf = buf[:i + 1], buf[i + 1:]
                if len(block) < 5:
                    continue
                seq = block[1] & 0x0f
                self.blocks += 1
                if self.delay:
                    time.sleep(self.delay)
                ack = bytes([5, 0x10 | ((seq + 1) & 0x0f)])
                crc = crc16(ack)
                ack += bytes([crc >> 8, crc & 0xff, 0x7e])
                try:
                    os.write(self.fd, ack)
                except OSError:
                    return


def stats(ffi, lib, sq):
    buf = ffi.new("char[4096]")
    lib.serialqueue_get_stats(sq, buf, len(buf))
    s = ffi.string(buf).decode()
    return dict((k, float(v)) for k, v in re.findall(r"(\w+)=([-\d.]+)", s))


class SlackTest(unittest.TestCase):
    def setUp(self):
        self.ffi, self.lib = chelper.get_ffi()
        self.master, slave = os.openpty()
        import tty
        tty.setraw(self.master)
        tty.setraw(slave)
        self.slave = slave
        self.sq = self.lib.serialqueue_alloc(slave, b"u", 0, b"test")
        self.lib.serialqueue_set_wire_frequency(self.sq, 250000.)
        self.lib.serialqueue_set_receive_window(self.sq, 192)
        self.t0 = self.lib.get_monotonic()
        self.lib.serialqueue_set_clock_est(self.sq, FREQ, self.t0, CLOCK0)
        self.mcu = None

    def tearDown(self):
        if self.mcu is not None:
            self.mcu.running = False
        self.lib.serialqueue_exit(self.sq)
        self.lib.serialqueue_free(self.sq)
        os.close(self.master)
        os.close(self.slave)

    def start_mcu(self, delay=0.):
        self.mcu = FakeMcu(self.master, delay)
        self.mcu.start()

    def clock_at(self, t):
        return int((t - self.t0) * FREQ) + CLOCK0

    def send(self, cq, deadline, req=None, n=1, size=8):
        msg = self.ffi.new("uint8_t[]", bytes([1] * size))
        for _ in range(n):
            self.lib.serialqueue_send(
                self.sq, cq, msg, size, 0,
                self.clock_at(deadline) if req is None else req, 0)

    def test_full_block_sent_at_once(self):
        # A full block waiting is sent immediately: margin ~ the lead
        self.start_mcu()
        cq = self.lib.serialqueue_alloc_commandqueue()
        self.lib.serialqueue_commandqueue_set_timed(cq, 1)
        now = self.lib.get_monotonic()
        self.send(cq, now + 0.5, n=8)
        time.sleep(0.2)
        st = stats(self.ffi, self.lib, self.sq)
        self.assertAlmostEqual(st["min_slack"], 0.5, delta=0.03)
        self.assertEqual(st["slack_low"], 0)
        self.assertEqual(st["slack_late"], 0)
        time.sleep(0.45)    # let the batched remainder go out
        self.lib.serialqueue_free_commandqueue(cq)

    def test_small_message_batched_until_100ms(self):
        # Less than a block is held until MIN_REQTIME_DELTA (100 ms) before
        # its deadline: the normal margin of a quiet link
        self.start_mcu()
        cq = self.lib.serialqueue_alloc_commandqueue()
        self.lib.serialqueue_commandqueue_set_timed(cq, 1)
        now = self.lib.get_monotonic()
        self.send(cq, now + 0.5)
        time.sleep(0.6)
        st = stats(self.ffi, self.lib, self.sq)
        self.assertAlmostEqual(st["min_slack"], 0.100, delta=0.015)
        self.assertEqual(st["slack_late"], 0)
        self.lib.serialqueue_free_commandqueue(cq)

    def test_untimed_and_background_ignored(self):
        self.start_mcu()
        cq = self.lib.serialqueue_alloc_commandqueue()       # not timed
        tcq = self.lib.serialqueue_alloc_commandqueue()
        self.lib.serialqueue_commandqueue_set_timed(tcq, 1)
        now = self.lib.get_monotonic()
        self.send(cq, now - 1.)                            # late, untimed
        self.send(tcq, None, req=0x7fffffff00000000)       # background
        self.send(tcq, None, req=0)                        # "asap"
        time.sleep(0.2)
        st = stats(self.ffi, self.lib, self.sq)
        self.assertGreaterEqual(st["min_slack"], 900.)
        self.assertEqual(st["slack_late"], 0)
        self.lib.serialqueue_free_commandqueue(cq)
        self.lib.serialqueue_free_commandqueue(tcq)

    def test_late_message_counted(self):
        self.start_mcu()
        cq = self.lib.serialqueue_alloc_commandqueue()
        self.lib.serialqueue_commandqueue_set_timed(cq, 1)
        now = self.lib.get_monotonic()
        self.send(cq, now + 0.02)      # under SLACK_LOW (50 ms)
        self.send(cq, now - 0.01)      # already late
        time.sleep(0.2)
        st = stats(self.ffi, self.lib, self.sq)
        self.assertLess(st["min_slack"], 0.)
        self.assertGreater(st["min_slack"], -0.05)
        self.assertEqual(st["slack_low"], 2)
        self.assertEqual(st["slack_late"], 1)
        self.lib.serialqueue_free_commandqueue(cq)

    def test_slow_link_margin_shrinks(self):
        # Acks take 40 ms: with a 192 byte receive window the link carries
        # only ~3 blocks per 40 ms.  600 messages due within 1 s queue up and
        # their margin shrinks well below the 0.6 s they started with.
        self.start_mcu(delay=0.040)
        cq = self.lib.serialqueue_alloc_commandqueue()
        self.lib.serialqueue_commandqueue_set_timed(cq, 1)
        now = self.lib.get_monotonic()
        for i in range(600):
            self.send(cq, now + 0.6 + i * 0.0015)
        time.sleep(1.0)
        st = stats(self.ffi, self.lib, self.sq)
        self.assertGreater(st["ready_bytes"], 1000)
        self.assertLess(st["min_slack"], 0.3)
        self.lib.serialqueue_free_commandqueue(cq)

    def test_window_expires(self):
        self.start_mcu()
        cq = self.lib.serialqueue_alloc_commandqueue()
        self.lib.serialqueue_commandqueue_set_timed(cq, 1)
        now = self.lib.get_monotonic()
        self.send(cq, now + 0.3, n=8)
        time.sleep(0.2)
        self.assertLess(stats(self.ffi, self.lib, self.sq)["min_slack"], 1.)
        time.sleep(2.2)
        self.assertGreaterEqual(
            stats(self.ffi, self.lib, self.sq)["min_slack"], 900.)
        self.lib.serialqueue_free_commandqueue(cq)


if __name__ == "__main__":
    unittest.main()
