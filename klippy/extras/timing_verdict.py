# Timing margin analysis shared by timing_guard (live) and
# scripts/ttc_analyze.py (klippy.log files)
#
# Copyright (C) 2026  supercrossed
#
# This file may be distributed under the terms of the GNU GPLv3 license.
#
# Nothing here touches the printer: the functions take samples and return
# numbers and findings.
#
# A sample is a dict:
#   t          - host time (seconds)
#   host_lag   - how late the sampling timer ran (s), None if unknown
#   sg_ahead   - how far ahead of the mcus steps were generated (s), or None
#   mcus       - {mcu_name: {key: value}} with the host serial statistics:
#       bytes_write, bytes_retransmit, bytes_invalid (cumulative counters),
#       ready_bytes, upcoming_bytes, srtt, rto, min_slack (seconds, >= 900
#       means "nothing timed sent recently"), slack_low, slack_late
#       (cumulative), mcu_awake (optional)

SLACK_NONE = 900.
# The send-queue clock estimate is deliberately ~1ms late (clocksync
# TRANSMIT_EXTRA), so the raw slack is that much optimistic
CLOCK_BIAS = 0.001

# Link capacity estimates in bytes per second of Klipper payload
CAN_BYTES_PER_BIT = 0.028      # measured: 1 Mbit/s MCP2515 HAT ~ 28-33 KB/s
USB_BYTES = 500000.            # USB full speed, conservative
UART_EFFICIENCY = 0.9

# Verdict thresholds
STALL_LAG = 0.200              # host loop late by this much: a stall
QUEUE_SATURATED = 1500         # bytes waiting that point at a full link
QUEUE_GROWTH = 300.            # bytes/s rise of the queue floor
RETX_ERRORS = 200              # retransmitted bytes in the window
INVALID_ERRORS = 100
MCU_BUSY = 0.85                # mcu_awake fraction


def link_capacity(kind, bitrate=None, baud=None,
                  can_bytes_per_bit=CAN_BYTES_PER_BIT):
    """Bytes/s a link of this kind can carry (an estimate)."""
    if kind == "can":
        return (bitrate or 1000000.) * can_bytes_per_bit
    if kind == "usb":
        return USB_BYTES
    if kind == "uart":
        return (baud or 250000.) / 10. * UART_EFFICIENCY
    return None                 # local pipe: not a limit


def margin(stats):
    """Arrival margin (s) of the most urgent timed message: send slack
    minus half the round trip and the clock bias.  None if no timed
    messages were sent recently."""
    slack = stats.get("min_slack")
    if slack is None or slack >= SLACK_NONE:
        return None
    return slack - 0.5 * (stats.get("srtt") or 0.) - CLOCK_BIAS


def _series(samples, mcu, key):
    out = []
    for s in samples:
        st = s["mcus"].get(mcu)
        if st is not None and st.get(key) is not None:
            out.append((s["t"], st[key]))
    return out


def _delta(series):
    if len(series) < 2:
        return 0.
    d = series[-1][1] - series[0][1]
    return d if d >= 0. else series[-1][1]      # counter reset


def _rate(series):
    if len(series) < 2 or series[-1][0] <= series[0][0]:
        return 0.
    return _delta(series) / (series[-1][0] - series[0][0])


def _slope(series):
    """Least squares slope (units/s)."""
    n = len(series)
    if n < 3:
        return 0.
    mt = sum(t for t, v in series) / n
    mv = sum(v for t, v in series) / n
    den = sum((t - mt) ** 2 for t, v in series)
    if den <= 0.:
        return 0.
    return sum((t - mt) * (v - mv) for t, v in series) / den


def _floor_series(series, bin_s):
    """The smallest value per bin: the part of a queue that does not drain.
    Steps leave in a burst per flush, so a single sample often catches a
    burst on a healthy link; the floor does not."""
    if not series:
        return []
    out = []
    start = series[0][0]
    cur = None
    for t, v in series:
        b = int((t - start) / bin_s)
        if cur is None or b != cur[0]:
            cur = [b, t, v]
            out.append(cur)
        else:
            cur[2] = min(cur[2], v)
    return [(t, v) for b, t, v in out]


def mcu_summary(samples, mcu, capacity=None, resolution=0.1):
    """Numbers for one mcu over the samples."""
    bw = _series(samples, mcu, "bytes_write")
    ready = _series(samples, mcu, "ready_bytes")
    bin_s = max(0.5, resolution)
    floor = _floor_series(ready, bin_s)
    margins = [margin(s["mcus"][mcu]) for s in samples if mcu in s["mcus"]]
    margins = [m for m in margins if m is not None]
    srtt = [v for t, v in _series(samples, mcu, "srtt")]
    awake = [v for t, v in _series(samples, mcu, "mcu_awake")]
    rate = _rate(bw)
    peak_rate = 0.
    for a, b in zip(bw, bw[1:]):
        if b[0] > a[0]:
            peak_rate = max(peak_rate, (b[1] - a[1]) / (b[0] - a[0]))
    return {
        "rate": rate,
        "peak_rate": peak_rate,
        "peak_load": (peak_rate / capacity) if capacity else None,
        "capacity": capacity,
        "load": (rate / capacity) if capacity else None,
        "ready_last": ready[-1][1] if ready else 0.,
        "ready_max": max([v for t, v in ready] or [0.]),
        "ready_floor_last": floor[-1][1] if floor else 0.,
        "ready_jump": (floor[-1][1] - floor[-2][1]) if len(floor) >= 2
                      else 0.,
        "ready_floor_slope": _slope(floor[-6:]),
        "upcoming_last": (_series(samples, mcu, "upcoming_bytes")
                          or [(0., 0.)])[-1][1],
        "retx": _delta(_series(samples, mcu, "bytes_retransmit")),
        "invalid": _delta(_series(samples, mcu, "bytes_invalid")),
        "late": _delta(_series(samples, mcu, "slack_late")),
        "margin_min": min(margins) if margins else None,
        "margin_last": margins[-1] if margins else None,
        "srtt_max": max(srtt) if srtt else None,
        "rto_max": max([v for t, v in _series(samples, mcu, "rto")] or [0.]),
        "awake_max": max(awake) if awake else None,
    }


def host_summary(samples):
    lags = [s.get("host_lag") for s in samples]
    lags = [x for x in lags if x is not None]
    ahead = [s.get("sg_ahead") for s in samples]
    ahead = [x for x in ahead if x is not None]
    return {"lag_max": max(lags) if lags else None,
            "sg_ahead_min": min(ahead) if ahead else None}


def classify(samples, capacities=None, shutdown_mcu=None, resolution=0.1,
             event="shutdown"):
    """Likely causes of a lost timing margin (or a "Timer too close"),
    most likely first.  Each finding: (score 0..1, code, mcu, text)."""
    capacities = capacities or {}
    findings = []
    if not samples:
        return findings
    mcus = sorted(set(m for s in samples for m in s["mcus"]))
    host = host_summary(samples)
    lag = host["lag_max"]
    if lag is not None and lag >= STALL_LAG:
        score = min(1., 0.5 + lag)
        findings.append((score, "host_stall", None,
                         "Host stalled: Klipper's main loop ran %.0f ms late"
                         " (CPU, SD card/USB storage, swap or another"
                         " process)" % (lag * 1000.,)))
    for mcu in mcus:
        sm = mcu_summary(samples, mcu, capacities.get(mcu), resolution)
        bonus = 0.15 if mcu == shutdown_mcu else 0.
        floor_last = sm["ready_floor_last"]
        growing = sm["ready_floor_slope"] > QUEUE_GROWTH
        # With one sample per second (klippy.log) a queue that built up
        # within the last second shows as a single jump
        sudden = resolution >= 1. and sm["ready_jump"] >= 1000.
        if floor_last >= QUEUE_SATURATED and (growing or sudden
                                              or floor_last >= 4000):
            if sm["capacity"]:
                load = (" (up to %.1f KB/s, ~%.0f%% of an estimated %.1f"
                        " KB/s)" % (sm["peak_rate"] / 1000.,
                                    100. * sm["peak_load"],
                                    sm["capacity"] / 1000.))
            else:
                load = " (up to %.1f KB/s)" % (sm["peak_rate"] / 1000.,)
            errs = sm["retx"] < RETX_ERRORS
            findings.append((
                min(1., (0.5 if sudden and not growing else 0.6) + bonus
                    + floor_last / 20000. + (0.1 if errs else 0.)),
                "link_saturated", mcu,
                "Link to '%s' saturated: %.1f KB waiting to be sent and"
                " %s%s%s" % (
                    mcu, floor_last / 1000.,
                    "growing" if growing or floor_last >= 4000
                    else "built up within the last second",
                    load,
                    ", no retransmit storm - the link is simply full"
                    if errs else "")))
        if sm["retx"] >= RETX_ERRORS or sm["invalid"] >= INVALID_ERRORS \
                or sm["rto_max"] >= 0.1:
            findings.append((
                min(1., 0.5 + bonus + sm["retx"] / 5000.),
                "link_errors", mcu,
                "Link errors on '%s': %d B retransmitted, %d invalid bytes"
                " (rto up to %.0f ms) - check wiring, termination, EMI,"
                " USB cable/hub" % (mcu, sm["retx"], sm["invalid"],
                                    sm["rto_max"] * 1000.)))
        if sm["awake_max"] is not None and sm["awake_max"] >= MCU_BUSY:
            findings.append((
                min(1., 0.5 + bonus), "mcu_busy", mcu,
                "MCU '%s' overloaded (awake %.0f%% of the time): too many"
                " steps/s for this chip" % (mcu, 100. * sm["awake_max"])))
        if (sm["margin_min"] is not None and sm["margin_min"] < 0.05
                and floor_last < QUEUE_SATURATED
                and sm["upcoming_last"] > 2000):
            findings.append((
                0.45 + bonus, "movequeue", mcu,
                "'%s': steps waiting for free mcu move queue slots (many"
                " short moves, e.g. high microsteps or fine step"
                " compression)" % (mcu,)))
    if not findings and shutdown_mcu is not None:
        sm = mcu_summary(samples, shutdown_mcu,
                         capacities.get(shutdown_mcu), resolution)
        findings.append((
            0.2, "unknown", shutdown_mcu,
            ("No link, host or load problem visible before the shutdown of"
             " '%s' (queue %d B, %.1f KB/s) - look at power, resets, EMI"
             if event == "shutdown" else
             "No clear link, host or load problem visible for '%s' (queue"
             " %d B, %.1f KB/s)") % (
                shutdown_mcu, sm["ready_last"], sm["rate"] / 1000.)))
    findings.sort(key=lambda f: -f[0])
    return findings


def format_table(samples, mcus, step=0.5):
    """A compact text table of the samples (one line per `step` s)."""
    if not samples:
        return ""
    lines = []
    head = "  t(s)  lag_ms  ahead_ms"
    for m in mcus:
        head += " | %-10s KB/s  queue  margin_ms retx" % (m[:10],)
    lines.append(head)
    t_end = samples[-1]["t"]
    last_t = None
    prev = {}
    for s in samples:
        if last_t is not None and s["t"] - last_t < step - 1e-6:
            continue
        line = "%6.1f %7s %9s" % (
            s["t"] - t_end,
            "-" if s.get("host_lag") is None else "%.0f" % (
                s["host_lag"] * 1000.),
            "-" if s.get("sg_ahead") is None else "%.0f" % (
                s["sg_ahead"] * 1000.))
        for m in mcus:
            st = s["mcus"].get(m)
            if st is None:
                line += " | %-10s %5s %6s %9s %4s" % ("", "-", "-", "-", "-")
                continue
            p = prev.get(m)
            rate = "-"
            retx = 0
            if p is not None and s["t"] > p["t"]:
                rate = "%.1f" % ((st.get("bytes_write", 0.)
                                  - p["bytes_write"]) / (s["t"] - p["t"])
                                 / 1000.)
                retx = st.get("bytes_retransmit", 0.) - p["retx"]
            mg = margin(st)
            line += " | %-10s %5s %6d %9s %4d" % (
                "", rate, st.get("ready_bytes", 0),
                "-" if mg is None else "%.0f" % (mg * 1000.), retx)
            prev[m] = {"t": s["t"], "bytes_write": st.get("bytes_write", 0.),
                       "retx": st.get("bytes_retransmit", 0.)}
        lines.append(line)
        last_t = s["t"]
    return "\n".join(lines)
