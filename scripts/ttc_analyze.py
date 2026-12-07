#!/usr/bin/env python3
# Analyze a klippy.log for "Timer too close" and other mcu timing shutdowns
#
# Copyright (C) 2026  supercrossed
#
# This file may be distributed under the terms of the GNU GPLv3 license.
"""Usage: ttc_analyze.py [--markdown] klippy.log[.gz|.zip] [...]

For every mcu shutdown in the log it lists the per-second link statistics
of the seconds before it and a likely cause (link saturated, link errors,
host stall, mcu overloaded, ...).  The same analysis runs live in
klippy/extras/timing_guard.py; this script works on any Klipper log
(mainline, forks), with more detail on logs from this fork.
"""
import argparse, gzip, io, os, re, sys, zipfile

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                "..", "klippy", "extras"))
import timing_verdict as tv  # noqa: E402

TIMING_REASONS = ("Timer too close", "Rescheduled timer in the past",
                  "Missed scheduling of next", "Stepper too far in past",
                  "Move queue overflow", "Lost communication",
                  "Timeout with MCU")
HOST_KEYS = ("print_time", "buffer_time", "print_stall", "sysload",
             "cputime", "memavail")
WINDOW = 10.            # seconds of history before a shutdown


def open_log(path):
    if path.endswith(".gz"):
        return io.TextIOWrapper(gzip.open(path, "rb"), errors="replace")
    if path.endswith(".zip"):
        zf = zipfile.ZipFile(path)
        names = [n for n in zf.namelist() if not n.endswith("/")]
        logs = [n for n in names if "klippy" in os.path.basename(n)] or names
        return io.TextIOWrapper(zf.open(sorted(logs)[-1]), errors="replace")
    return open(path, errors="replace")


def parse_stats(line):
    """'Stats 123.4: a: k=v ... b: k=v' -> (t, {section: {k: v}}, host)."""
    head, _, rest = line.partition(":")
    try:
        t = float(head.split()[1])
    except (IndexError, ValueError):
        return None
    sections = {}
    host = {}
    cur = None
    for tok in rest.split():
        if tok.endswith(":") and "=" not in tok:
            cur = sections.setdefault(tok[:-1], {})
            continue
        k, eq, v = tok.partition("=")
        if not eq:
            continue
        try:
            val = float(v)
        except ValueError:
            continue
        if k in HOST_KEYS:
            host[k] = val
        elif cur is not None:
            cur[k] = val
    return t, sections, host


class Session:
    def __init__(self, start_line, header):
        self.start_line = start_line
        self.header = header
        self.version = None
        self.config_lines = []
        self.mcu_constants = {}
        self.samples = []
        self.shutdowns = []        # (line_no, mcu, reason, transition)
        self.last_stats_t = None


def parse_log(fh):
    sessions = []
    cur = Session(0, "(log start)")
    sessions.append(cur)
    in_config = False
    pending_transition = None
    for n, line in enumerate(fh, 1):
        line = line.rstrip("\n")
        if line.startswith("Start printer at"):
            cur = Session(n, line)
            sessions.append(cur)
            in_config = False
            continue
        if line.startswith("Git version:"):
            cur.version = line.split(":", 1)[1].strip()
        elif line == "===== Config file =====":
            in_config = True
            cur.config_lines = []
            continue
        elif in_config:
            if line.startswith("======================="):
                in_config = False
            else:
                cur.config_lines.append(line)
            continue
        if line.startswith("Stats "):
            p = parse_stats(line)
            if p is None:
                continue
            t, sections, host = p
            mcus = dict((name, st) for name, st in sections.items()
                        if "bytes_write" in st)
            lag = None
            if cur.last_stats_t is not None:
                # Stats come once a second; a longer gap means the main
                # loop was blocked
                lag = max(0., t - cur.last_stats_t - 1.)
            cur.last_stats_t = t
            cur.samples.append({"t": t, "host_lag": lag, "sg_ahead": None,
                                "mcus": mcus, "host": host, "line": n})
            continue
        m = re.match(r"MCU '([^']+)' config: (.*)", line)
        if m:
            consts = dict(kv.split("=", 1) for kv in m.group(2).split()
                          if "=" in kv)
            cur.mcu_constants[m.group(1)] = consts
            continue
        if line.startswith("Transition to shutdown state:"):
            pending_transition = (n, line.split(":", 1)[1].strip())
            if "MCU" not in pending_transition[1]:
                cur.shutdowns.append((n, None, pending_transition[1],
                                      pending_transition[1]))
                pending_transition = None
            continue
        m = re.match(r"MCU '([^']+)' shutdown: (.*)", line)
        if m and pending_transition is not None:
            cur.shutdowns.append((pending_transition[0], m.group(1),
                                  m.group(2).strip() or "(no reason)",
                                  pending_transition[1]))
            pending_transition = None
    return [s for s in sessions if s.samples or s.shutdowns]


def config_sections(lines):
    """The [section] option = value pairs of the config dump."""
    secs = {}
    cur = None
    for line in lines:
        text = line.strip()
        if not text or text[0] in "#;":
            continue
        m = re.match(r"\[([^\]]+)\]", text)
        if m:
            cur = secs.setdefault(m.group(1).strip(), {})
            continue
        m = re.match(r"([^:=\s][^:=]*?)\s*[:=]\s*(.*)$", text)
        if cur is not None and m and not line[:1].isspace():
            cur[m.group(1).strip().lower()] = m.group(2).strip()
    return secs


def link_info(session):
    """{mcu: (kind, description, capacity)} from the config dump."""
    secs = config_sections(session.config_lines)
    out = {}
    names = set(session.mcu_constants)
    for s in session.samples[-1:]:
        names.update(s["mcus"])
    for name in sorted(names):
        # [mcu name] sections, or a probe with its own mcu ([beacon] ...)
        sec = (secs.get("mcu" if name == "mcu" else "mcu " + name)
               or secs.get(name) or {})
        consts = session.mcu_constants.get(name, {})
        if "canbus_uuid" in sec:
            br = consts.get("CANBUS_FREQUENCY")
            br = float(br) if br else None
            kind = "can"
            desc = "CAN %s%s" % (sec.get("canbus_interface", "can0"),
                                 " @ %.0f kbit/s" % (br / 1000.)
                                 if br else "")
            cap = tv.link_capacity("can", br)
        else:
            port = sec.get("serial", "")
            if "usb" in port.lower() or "ttyACM" in port:
                kind, desc = "usb", "USB"
            elif port.startswith("/tmp/klipper_host_") \
                    or port.startswith("/dev/rpmsg_"):
                kind, desc = "local", "host process"
            elif port:
                kind, desc = "uart", "UART %s baud" % (sec.get("baud",
                                                              "250000"),)
            else:
                kind, desc = "?", "unknown (no [mcu] section in log)"
            baud = float(sec.get("baud", 250000) or 250000)
            cap = tv.link_capacity(kind, baud=baud) if kind != "?" else None
        chip = consts.get("MCU", "?")
        out[name] = (kind, "%s (%s)" % (desc, chip), cap)
    return out


def is_timing(reason):
    return any(r.lower() in (reason or "").lower() for r in TIMING_REASONS)


def analyze_session(session, md):
    out = []
    links = link_info(session)
    caps = dict((k, v[2]) for k, v in links.items())
    w = out.append
    w(("### " if md else "== ") + session.header)
    if session.version:
        w("Klipper: %s" % (session.version,))
    if links:
        w("MCU links:" if not md else "| MCU | Link | Est. capacity |\n"
          "|---|---|---|")
        for name, (kind, desc, cap) in sorted(links.items()):
            capt = "%.1f KB/s" % (cap / 1000.) if cap else "-"
            w(("| %s | %s | %s |" if md else "  %s: %s, ~%s")
              % (name, desc, capt))
    has_slack = any("min_slack" in st for s in session.samples
                    for st in s["mcus"].values())
    if not session.shutdowns:
        w("No mcu shutdown in this session.")
    for (n, mcu, reason, transition) in session.shutdowns:
        w("")
        w(("#### " if md else "-- ") + "Shutdown at log line %d: %s%s" % (
            n, reason, " (mcu '%s')" % (mcu,) if mcu else ""))
        before = [s for s in session.samples if s["line"] < n]
        if before:
            t_end = before[-1]["t"]
            before = [s for s in before if s["t"] >= t_end - WINDOW]
        if not is_timing(reason):
            w("Not a timing shutdown (%s) - nothing to analyze." % (
                transition,))
            continue
        if len(before) < 3:
            w("Too few statistics before the shutdown to analyze.")
            continue
        findings = tv.classify(before, caps, mcu, resolution=1.)
        if findings:
            w("**Likely cause:** " + findings[0][3] if md
              else "Likely cause: " + findings[0][3])
            for f in findings[1:4]:
                w(("- Also seen: " if md else "  also seen: ") + f[3])
        else:
            w("No clear cause in the statistics before the shutdown.")
        names = [x for x in [mcu] if x in links]
        busy = sorted(((tv.mcu_summary(before, x, caps.get(x), 1.)["rate"],
                        x) for x in links if x != mcu), reverse=True)
        names += [x for r, x in busy[:2] if r > 500.]
        if md:
            w("")
            w("<details><summary>Last %d s of link statistics</summary>\n"
              % (WINDOW,))
            w("```")
        w(tv.format_table(before, names, step=1.))
        if md:
            w("```")
            w("margin = time before its deadline that the most urgent motion"
              " message left the host%s.\n</details>" % (
                  "" if has_slack else " (only in logs from"
                  " klipper-timing-guard)"))
    return out


def analyze(path, md=False):
    with open_log(path) as fh:
        sessions = parse_log(fh)
    out = []
    timing = [(s, sd) for s in sessions for sd in s.shutdowns
              if is_timing(sd[2])]
    if md:
        out.append("## klippy.log analysis: %s\n" % (os.path.basename(path),))
        out.append("%d session(s), %d mcu timing shutdown(s).\n" % (
            len(sessions), len(timing)))
    show = [s for s in sessions if any(is_timing(sd[2])
                                       for sd in s.shutdowns)]
    if not show and sessions:
        show = sessions[-1:]
    for s in show:
        out.extend(analyze_session(s, md))
        out.append("")
    return "\n".join(out)


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("logs", nargs="+")
    ap.add_argument("--markdown", action="store_true")
    a = ap.parse_args()
    for p in a.logs:
        print(analyze(p, a.markdown))


if __name__ == "__main__":
    main()
