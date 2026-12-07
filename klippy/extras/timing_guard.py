# Timing margin monitoring, link capacity checks, backpressure and adaptive
# step lead to prevent "Timer too close" shutdowns
#
# Copyright (C) 2026  supercrossed
#
# This file may be distributed under the terms of the GNU GPLv3 license.
#
# [timing_guard] watches every mcu link while Klipper runs:
#  1. Timing margin: how long before its deadline the most urgent motion
#     message left the host (min_slack from serialqueue), the send queue,
#     link rate, retransmits, how late Klipper's main loop runs and how far
#     ahead steps are generated.  Warns when the margin gets small and, on
#     a shutdown, writes the last seconds and a likely cause to the log.
#  2. Link capacity: what each mcu link can carry against what is sent.
#  3. Backpressure (opt-in): lower the velocity limit for a while instead of
#     a shutdown when the margin collapses.
#  4. Adaptive lead (opt-in): generate steps further ahead of the mcus when
#     the margin gets small, so a slow link has more time.
#
# Monitoring only reads statistics; only the opt-in parts change behaviour.
#
# About the margin: serialqueue sends a message at once when a full block
# (59 bytes) is waiting; smaller amounts are held until MIN_REQTIME_DELTA
# (100ms) before their deadline so they can be batched.  A healthy busy
# link therefore shows margins of ~0.45-0.7s (the step generation lead),
# a healthy quiet one ~100ms.  Only margins well below 100ms mean messages
# are being held up by the link or the host.
import collections, logging, math
from . import timing_verdict as tv

LEVELS = ("ok", "warn", "critical")


class McuWatch:
    def __init__(self, mcu, capacity, link):
        self.mcu = mcu
        self.name = mcu.get_name()
        self.capacity = capacity
        self.link = link
        self.level = "ok"
        self.last_warn = -1e9
        self.summary = {}
        # Session statistics
        self.peak_rate = 0.
        self.min_margin = None
        self.time_warn = self.time_critical = 0.
        self.steppers = []
        self.step_rate = 0.
        self.est_rate = 0.


class TimingGuard:
    def __init__(self, config):
        self.printer = printer = config.get_printer()
        self.reactor = printer.get_reactor()
        self.name = config.get_name()
        # Monitoring
        self.interval = config.getfloat('sample_interval', 0.1,
                                        minval=0.02, maxval=1.)
        self.history = config.getfloat('history', 10., minval=2., maxval=60.)
        self.warn_margin = config.getfloat('warn_margin', 0.060, minval=0.)
        self.critical_margin = config.getfloat('critical_margin', 0.025,
                                               minval=0., below=1.)
        if self.critical_margin > self.warn_margin:
            raise config.error("critical_margin must not exceed warn_margin")
        self.warn_interval = config.getfloat('warn_interval', 60., minval=0.)
        self.stall_warn = config.getfloat('stall_warn', 0.200, above=0.)
        # Capacity
        self.can_bytes_per_bit = config.getfloat(
            'can_bytes_per_bit', tv.CAN_BYTES_PER_BIT, above=0.)
        self.bytes_per_step = config.getfloat('bytes_per_step', 0.04,
                                              above=0.)
        self.capacity_warn = config.getfloat('capacity_warn', 0.7,
                                             above=0., maxval=1.)
        # Backpressure (#3)
        self.backpressure = config.getboolean('backpressure', False)
        self.bp_min_velocity = config.getfloat('backpressure_min_velocity',
                                               50., above=0.)
        self.bp_factor = config.getfloat('backpressure_factor', 0.7,
                                         above=0.1, below=1.)
        self.bp_recover_time = config.getfloat('backpressure_recover_time',
                                               5., minval=1.)
        # Adaptive lead (#4)
        self.adaptive_lead = config.getboolean('adaptive_lead', False)
        self.lead_max = config.getfloat('adaptive_lead_max', 0.950,
                                        minval=0.7, maxval=0.95)
        self.lead_step = config.getfloat('adaptive_lead_step', 0.1,
                                         above=0., maxval=0.25)
        self.lead_relax_time = config.getfloat('adaptive_lead_relax_time',
                                               30., minval=5.)
        # State
        self.watches = []
        self.samples = collections.deque(
            maxlen=int(math.ceil(self.history / self.interval)) + 1)
        self.timer = None
        self.next_wake = None
        self.last_eval = 0.
        self.host_lag_max = 0.
        self.last_stall_msg = -1e9
        self.frozen = False
        self.last_verdict = None
        self.toolhead = self.motion_queuing = None
        self.bp_active = False
        self.bp_user_velocity = None
        self.bp_applied = None
        self.bp_last_change = -1e9
        self.calm_since = None
        self.lead_last_change = -1e9
        self.messages = []
        # Events and commands
        printer.register_event_handler("klippy:connect", self._handle_connect)
        printer.register_event_handler("klippy:ready", self._handle_ready)
        printer.register_event_handler("klippy:shutdown",
                                       self._handle_shutdown)
        printer.register_event_handler("klippy:analyze_shutdown",
                                       self._handle_analyze_shutdown)
        gcode = printer.lookup_object('gcode')
        gcode.register_command('TIMING_GUARD_STATUS', self.cmd_STATUS,
                               desc=self.cmd_STATUS_help)
        gcode.register_command('TIMING_GUARD_REPORT', self.cmd_REPORT,
                               desc=self.cmd_REPORT_help)
        gcode.register_command('TIMING_GUARD_DUMP', self.cmd_DUMP,
                               desc=self.cmd_DUMP_help)
        gcode.register_command('TIMING_GUARD_SET', self.cmd_SET,
                               desc=self.cmd_SET_help)
    # Setup
    def _handle_connect(self):
        self.toolhead = self.printer.lookup_object('toolhead')
        self.motion_queuing = self.printer.lookup_object('motion_queuing')
        for name, mcu in self.printer.lookup_objects('mcu'):
            if not hasattr(mcu, 'get_link_info'):
                continue
            link = mcu.get_link_info()
            bitrate = None
            if link["kind"] == "can":
                try:
                    bitrate = mcu.get_constant_float('CANBUS_FREQUENCY')
                except Exception:
                    bitrate = None
                link["bitrate"] = bitrate
            capacity = tv.link_capacity(link["kind"], bitrate, link["baud"],
                                        self.can_bytes_per_bit)
            self.watches.append(McuWatch(mcu, capacity, link))
        self._assign_steppers()
    def _is_fileoutput(self):
        return self.printer.get_start_args().get('debugoutput') is not None
    def _handle_ready(self):
        self._capacity_check(log_only=False)
        if self._is_fileoutput() or not self.watches:
            return
        self.timer = self.reactor.register_timer(self._sample, self.reactor.NOW)
    def _handle_shutdown(self):
        # Keep the history as it was at the shutdown
        self.frozen = True
        if self.timer is not None:
            self.reactor.update_timer(self.timer, self.reactor.NEVER)
    # Sampling
    def _sample(self, eventtime):
        if self.frozen:
            return self.reactor.NEVER
        lag = None
        if self.next_wake is not None:
            lag = max(0., eventtime - self.next_wake)
            self.host_lag_max = max(self.host_lag_max, lag)
        sample = {"t": eventtime, "host_lag": lag, "sg_ahead": None,
                  "mcus": {}}
        try:
            est = self.toolhead.mcu.estimated_print_time(eventtime)
            mq = self.motion_queuing
            if mq.need_step_gen_time > est:
                # Steps pending: how far ahead of the mcu they are generated
                sample["sg_ahead"] = mq.last_step_gen_time - est
            for w in self.watches:
                st = w.mcu.get_serial_stats()
                last = w.mcu.get_status().get('last_stats', {})
                if 'mcu_awake' in last:
                    st['mcu_awake'] = last['mcu_awake']
                sample["mcus"][w.name] = st
        except Exception:
            logging.exception("timing_guard: sample failed")
            return self.reactor.NEVER
        self.samples.append(sample)
        if eventtime - self.last_eval >= 1.:
            self.last_eval = eventtime
            try:
                self._evaluate(eventtime)
            except Exception:
                logging.exception("timing_guard: evaluation failed;"
                                  " backpressure and adaptive lead off")
                self.backpressure = self.adaptive_lead = False
        self.next_wake = eventtime + self.interval
        return self.next_wake
    def _recent(self, seconds):
        if not self.samples:
            return []
        t_end = self.samples[-1]["t"]
        return [s for s in self.samples if s["t"] >= t_end - seconds]
    # Evaluation (once per second)
    def _evaluate(self, eventtime):
        recent = self._recent(3.)
        worst = "ok"
        worst_text = None
        for w in self.watches:
            sm = tv.mcu_summary(recent, w.name, w.capacity, self.interval)
            w.summary = sm
            w.peak_rate = max(w.peak_rate, sm["rate"])
            mg = sm["margin_last"]
            if mg is not None:
                w.min_margin = mg if w.min_margin is None else min(
                    w.min_margin, mg)
            level = "ok"
            if mg is not None and mg < self.critical_margin:
                level = "critical"
            elif mg is not None and mg < self.warn_margin:
                level = "warn"
            saturated = (sm["ready_floor_last"] >= tv.QUEUE_SATURATED
                         and sm["ready_floor_slope"] > tv.QUEUE_GROWTH)
            if saturated and sm["ready_floor_last"] >= 4000:
                level = "critical"
            elif saturated and level == "ok":
                level = "warn"
            if level == "warn":
                w.time_warn += 1.
            elif level == "critical":
                w.time_critical += 1.
            if LEVELS.index(level) > LEVELS.index(w.level):
                self._warn(eventtime, w, level, sm)
            w.level = level
            if LEVELS.index(level) > LEVELS.index(worst):
                worst = level
                worst_text = w.name
        lag = tv.host_summary(self._recent(1.))["lag_max"]
        if (lag is not None and lag >= self.stall_warn
                and eventtime - self.last_stall_msg >= 30.):
            self.last_stall_msg = eventtime
            self._message(eventtime, "host",
                          "Klipper's main loop ran %.0f ms late (host stall)"
                          % (lag * 1000.,))
        self._backpressure(eventtime, worst, worst_text)
        self._adapt_lead(eventtime, worst)
    def _warn(self, eventtime, w, level, sm):
        since = eventtime - w.last_warn
        if since < (10. if level == "critical" else self.warn_interval):
            return
        w.last_warn = eventtime
        # Same window as the level decision, so the cause matches it
        findings = tv.classify(self._recent(3.),
                               dict((x.name, x.capacity)
                                    for x in self.watches),
                               w.name, self.interval, event="warning")
        cause = findings[0][3] if findings else "cause unclear"
        mg = sm["margin_last"]
        self._message(eventtime, w.name,
                      "MCU '%s' timing margin %s (%s): %s" % (
                          w.name, "low" if level == "warn" else "CRITICAL",
                          "-" if mg is None else "%.0f ms" % (mg * 1000.,),
                          cause))
    def _message(self, eventtime, key, msg, force=False):
        logging.warning("timing_guard: %s", msg)
        self.messages.append((eventtime, msg))
        del self.messages[:-20]
        try:
            self.printer.lookup_object('gcode').respond_info(
                "timing_guard: " + msg, log=False)
        except Exception:
            pass
    # Backpressure (#3)
    def _moving(self):
        return any(w.summary.get("rate", 0.) > 1000. for w in self.watches)
    def _backpressure(self, eventtime, worst, worst_mcu):
        if not self.backpressure:
            return
        th = self.toolhead
        cur_v = th.max_velocity
        if self.bp_active and self.bp_applied is not None \
                and abs(cur_v - self.bp_applied) > 1e-6:
            # The velocity limit was changed by someone else: respect it
            self._message(eventtime, "bp", "velocity limit changed to %.0f"
                          " mm/s by a command; backpressure released"
                          % (cur_v,))
            self.bp_active = False
            self.bp_user_velocity = self.bp_applied = None
        if worst == "critical" and self._moving():
            if eventtime - self.bp_last_change < 2.:
                return
            if not self.bp_active:
                self.bp_user_velocity = cur_v
            new_v = max(self.bp_min_velocity, cur_v * self.bp_factor)
            if new_v < cur_v - 1e-6:
                th.set_max_velocities(new_v, None, None, None)
                self.bp_active = True
                self.bp_applied = new_v
                self.bp_last_change = eventtime
                self.calm_since = None
                self._message(eventtime, "bp",
                              "backpressure: velocity limit %.0f -> %.0f mm/s"
                              " (MCU '%s' margin critical)"
                              % (cur_v, new_v, worst_mcu))
            return
        if not self.bp_active:
            return
        if worst != "ok":
            self.calm_since = None
            return
        if self.calm_since is None:
            self.calm_since = eventtime
            return
        if (eventtime - self.calm_since < self.bp_recover_time
                or eventtime - self.bp_last_change < 2.):
            return
        new_v = min(self.bp_user_velocity, cur_v * 1.2)
        th.set_max_velocities(new_v, None, None, None)
        self.bp_applied = new_v
        self.bp_last_change = eventtime
        if new_v >= self.bp_user_velocity - 1e-6:
            self.bp_active = False
            self.bp_user_velocity = self.bp_applied = None
            self._message(eventtime, "bp", "backpressure released: velocity"
                          " limit back to %.0f mm/s" % (new_v,))
    # Adaptive lead (#4)
    def _adapt_lead(self, eventtime, worst):
        if not self.adaptive_lead:
            return
        mq = self.motion_queuing
        high, low = mq.get_step_gen_lead()
        batch = high - low
        if worst != "ok":
            if high < self.lead_max - 1e-6 \
                    and eventtime - self.lead_last_change >= 2.:
                new_high = min(self.lead_max, high + self.lead_step)
                mq.set_step_gen_lead(new_high, new_high - batch)
                self.lead_last_change = eventtime
                self._message(eventtime, "lead", "step lead %.0f -> %.0f ms"
                              % (high * 1000., new_high * 1000.))
            return
        if high > 0.700 + 1e-6 \
                and eventtime - self.lead_last_change >= self.lead_relax_time:
            new_high = max(0.700, high - self.lead_step)
            mq.set_step_gen_lead(new_high, new_high - batch)
            self.lead_last_change = eventtime
    # Shutdown analysis
    def _handle_analyze_shutdown(self, msg, details):
        if not self.samples:
            return
        samples = list(self.samples)
        shut_mcu = details.get("mcu") if details else None
        reason = details.get("reason", msg) if details else msg
        caps = dict((w.name, w.capacity) for w in self.watches)
        findings = tv.classify(samples, caps, shut_mcu, self.interval)
        names = [w.name for w in self.watches]
        if shut_mcu in names:
            names.remove(shut_mcu)
            names.insert(0, shut_mcu)
        moving = [n for n in names
                  if tv.mcu_summary(samples, n, caps.get(n))["rate"] > 500.]
        show = (moving or names)[:4]
        lines = ["timing_guard: shutdown analysis (%s%s)" % (
            reason, " on mcu '%s'" % (shut_mcu,) if shut_mcu else "")]
        if findings:
            lines.append("Likely cause: " + findings[0][3])
            for f in findings[1:4]:
                lines.append("Also seen: " + f[3])
        else:
            lines.append("Likely cause: nothing unusual in the last %.0f s"
                         % (self.history,))
        lines.append("Last %.0f s (0 = shutdown; margin = time before the"
                     " deadline that the most urgent motion message left the"
                     " host):" % (self.history,))
        lines.append(tv.format_table(samples, show))
        logging.info("\n".join(lines))
        self.last_verdict = {"reason": reason, "mcu": shut_mcu,
                             "findings": [(f[1], f[2], f[3])
                                          for f in findings[:4]]}
        if findings:
            text = "timing_guard: likely cause: " + findings[0][3]
            self.reactor.register_callback(
                lambda e: self._respond(text))
    def _respond(self, text):
        try:
            self.printer.lookup_object('gcode').respond_info(text)
        except Exception:
            logging.exception("timing_guard: respond failed")
    # Capacity (#2)
    def _assign_steppers(self):
        try:
            force_move = self.printer.lookup_object('force_move')
            steppers = list(force_move.steppers.values())
        except Exception:
            steppers = []
        by_mcu = dict((w.name, w) for w in self.watches)
        for s in steppers:
            w = by_mcu.get(s.get_mcu().get_name())
            if w is not None:
                w.steppers.append(s)
    def _stepper_speed(self, stepper):
        """Highest speed (mm/s or deg/s) a stepper is expected to run at,
        or None if unknown."""
        th = self.toolhead
        name = stepper.get_name()
        try:
            if name.startswith('extruder'):
                ext = self.printer.lookup_object(name.split()[0], None)
                v = getattr(ext, 'max_e_velocity', None)
                return v
            ax = [a for a in 'xyz' if stepper.is_active_axis(a)]
        except Exception:
            return None
        if not ax:
            return None
        if ax == ['z']:
            return getattr(th.get_kinematics(), 'max_z_velocity',
                           th.max_velocity)
        v = th.max_velocity
        if 'x' in ax and 'y' in ax:
            v *= math.sqrt(2.)          # corexy style: a diagonal move
        return v
    def _capacity_check(self, log_only=True):
        lines = []
        warnings = []
        for w in self.watches:
            rate = 0.
            parts = []
            for s in w.steppers:
                v = self._stepper_speed(s)
                if v is None:
                    continue
                sps = v / s.get_step_dist()
                rate += sps
                parts.append("%s %.0f/s" % (s.get_name(), sps))
            w.step_rate = rate
            w.est_rate = rate * self.bytes_per_step
            link = w.link["kind"]
            if link == "can":
                link = "CAN %s @ %s" % (
                    w.link.get("interface"),
                    "%.0fk" % (w.link["bitrate"] / 1000.)
                    if w.link.get("bitrate") else "?")
            cap = ("%.1f KB/s" % (w.capacity / 1000.)) if w.capacity else "-"
            lines.append("  %s: %s, capacity ~%s, peak step rate ~%.0f"
                         " steps/s (%s), estimated stock step data ~%.1f"
                         " KB/s" % (w.name, link, cap, rate,
                                    ", ".join(parts) or "no steppers",
                                    w.est_rate / 1000.))
            if w.capacity and w.est_rate > self.capacity_warn * w.capacity:
                warnings.append(
                    "MCU '%s': estimated step data at full speed (%.1f KB/s)"
                    " is close to what its link carries (~%.1f KB/s)" % (
                        w.name, w.est_rate / 1000., w.capacity / 1000.))
        logging.info("timing_guard: link capacity\n%s", "\n".join(lines))
        if not log_only:
            for msg in warnings:
                self.printer.lookup_object('configfile').runtime_warning(
                    "timing_guard: " + msg)
        return lines, warnings
    # Status and commands
    def get_status(self, eventtime=None):
        mcus = {}
        for w in self.watches:
            sm = w.summary
            mcus[w.name] = {
                "level": w.level,
                "margin_ms": (None if sm.get("margin_last") is None
                              else round(sm["margin_last"] * 1000., 1)),
                "rate_kbs": round(sm.get("rate", 0.) / 1000., 2),
                "capacity_kbs": (round(w.capacity / 1000., 1)
                                 if w.capacity else None),
                "queue_bytes": int(sm.get("ready_last", 0)),
                "peak_kbs": round(w.peak_rate / 1000., 2),
                "min_margin_ms": (None if w.min_margin is None
                                  else round(w.min_margin * 1000., 1)),
            }
        high, low = (self.motion_queuing.get_step_gen_lead()
                     if self.motion_queuing else (0.7, 0.45))
        return {"mcus": mcus,
                "host_lag_max_ms": round(self.host_lag_max * 1000., 1),
                "backpressure": self.backpressure,
                "backpressure_active": self.bp_active,
                "velocity_limit": self.bp_applied,
                "adaptive_lead": self.adaptive_lead,
                "step_lead_ms": round(high * 1000.),
                "last_verdict": self.last_verdict,
                "messages": [m for t, m in self.messages[-5:]]}
    cmd_STATUS_help = "Show the timing margin of every mcu link"
    def cmd_STATUS(self, gcmd):
        lines = ["%-14s %-8s %9s %8s %9s %8s %10s" % (
            "mcu", "level", "margin", "KB/s", "capacity", "queue",
            "min margin")]
        for w in self.watches:
            sm = w.summary
            mg = sm.get("margin_last")
            lines.append("%-14s %-8s %9s %8.1f %9s %8d %10s" % (
                w.name[:14], w.level,
                "-" if mg is None else "%.0f ms" % (mg * 1000.,),
                sm.get("rate", 0.) / 1000.,
                "-" if not w.capacity else "%.1f" % (w.capacity / 1000.,),
                sm.get("ready_last", 0),
                "-" if w.min_margin is None
                else "%.0f ms" % (w.min_margin * 1000.,)))
        high, low = self.motion_queuing.get_step_gen_lead()
        lines.append("host loop max lag %.0f ms; step lead %.0f ms;"
                     " backpressure %s%s; adaptive lead %s" % (
                         self.host_lag_max * 1000., high * 1000.,
                         "on" if self.backpressure else "off",
                         " (ACTIVE, %.0f mm/s)" % (self.bp_applied,)
                         if self.bp_active else "",
                         "on" if self.adaptive_lead else "off"))
        gcmd.respond_info("\n".join(lines))
    cmd_REPORT_help = "Link capacity and session peaks of every mcu"
    def cmd_REPORT(self, gcmd):
        lines, warnings = self._capacity_check(log_only=True)
        out = ["Link capacity (estimates; step data assumes stock step"
               " compression):"] + lines
        out.append("This session:")
        for w in self.watches:
            out.append("  %s: peak %.1f KB/s%s, min margin %s, %ds warn,"
                       " %ds critical" % (
                           w.name, w.peak_rate / 1000.,
                           " (%.0f%% of capacity)" % (
                               100. * w.peak_rate / w.capacity)
                           if w.capacity else "",
                           "-" if w.min_margin is None
                           else "%.0f ms" % (w.min_margin * 1000.,),
                           w.time_warn, w.time_critical))
        out.extend("WARNING: " + m for m in warnings)
        gcmd.respond_info("\n".join(out))
    cmd_DUMP_help = "Write the recent timing history to klippy.log"
    def cmd_DUMP(self, gcmd):
        samples = list(self.samples)
        caps = dict((w.name, w.capacity) for w in self.watches)
        findings = tv.classify(samples, caps, None, self.interval)
        names = [w.name for w in self.watches]
        logging.info("timing_guard: dump\n%s\nfindings: %s",
                     tv.format_table(samples, names[:6]),
                     "; ".join(f[3] for f in findings) or "none")
        gcmd.respond_info("Timing history written to klippy.log (%d"
                          " findings)" % (len(findings),))
    cmd_SET_help = "Enable/disable backpressure and adaptive lead"
    def cmd_SET(self, gcmd):
        bp = gcmd.get_int('BACKPRESSURE', None, minval=0, maxval=1)
        al = gcmd.get_int('ADAPTIVE_LEAD', None, minval=0, maxval=1)
        if bp is not None:
            self.backpressure = bool(bp)
            if not bp and self.bp_active:
                self.toolhead.set_max_velocities(self.bp_user_velocity,
                                                 None, None, None)
                self.bp_active = False
                self.bp_user_velocity = self.bp_applied = None
        if al is not None:
            self.adaptive_lead = bool(al)
            if not al:
                self.motion_queuing.set_step_gen_lead(None, None)
        gcmd.respond_info("backpressure %s, adaptive lead %s" % (
            "on" if self.backpressure else "off",
            "on" if self.adaptive_lead else "off"))


def load_config(config):
    return TimingGuard(config)
