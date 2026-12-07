# Timing guard

This fork of Klipper adds `[timing_guard]`: it measures how close every
micro-controller (MCU) is to a **"Timer too close"** shutdown while the
printer runs, warns before it happens, explains it when it does, and can
optionally slow down or send steps further ahead instead of shutting down.

## Why "Timer too close" is hard to track down

Every command Klipper sends to an MCU carries the exact MCU time at which it
must run. If it arrives (or is scheduled) after that time, the MCU refuses
it and shuts down with "Timer too close". Many different problems end in
that one message:

| Cause | What happens |
|---|---|
| Link saturated | More data than the USB/CAN/UART link carries; the host's send queue grows until a command is late |
| Link errors | Retransmits, corrupt data (cabling, termination, EMI, USB hubs) |
| Host stall | The computer running Klipper pauses (CPU, SD card, swap, another process) |
| MCU overloaded | More steps per second than the chip executes |

Mainline Klipper logs load once a second and never says how close it came,
so the cause usually has to be reconstructed from the log by hand.

## What it measures

**Timing margin.** For every MCU, the time between a motion message leaving
the host and the moment it must run at the MCU (its deadline), for the most
urgent message of the last 1-2 seconds, minus half the round trip time.
Measured in the host's send queue (`serialqueue.c`) for the stepper move
queue. Normal values:

* **0.45-0.7 s** while moving fast: steps are generated that far ahead and a
  busy link sends them at once.
* **~100 ms** on a quiet link: Klipper holds small amounts of data until
  100 ms before their deadline so it can batch them. This is by design.
* **Well below 100 ms** only when messages are held up by the link or the
  host. Below 0 the MCU shuts down.

The raw value is also written to klippy.log in every `Stats` line of each
MCU: `min_slack` (seconds; 999 = no motion sent recently), `slack_low`
(messages sent with less than 50 ms to spare) and `slack_late` (sent after
their deadline).

**Send queue** (`ready_bytes`): bytes due but not yet sent. A busy, healthy
link shows short bursts after each step batch (every 0.25 s); a queue whose
*lowest* value keeps rising means the link cannot keep up.

**Host loop lag**: how late Klipper's main loop runs (10 times a second).

**Step lead**: how far ahead of the MCUs steps are generated.

## Setup

Install the fork in place of Klipper (host software only, **no MCU
firmware changes**):

```
cd ~/klipper
git remote add timing-guard https://github.com/supercrossed/klipper-timing-guard.git
git fetch timing-guard
git checkout -b timing-guard timing-guard/timing-guard
sudo systemctl restart klipper
```

Add to printer.cfg:

```
[timing_guard]
```

To go back to mainline: `cd ~/klipper && git checkout master && sudo
systemctl restart klipper` (and remove the `[timing_guard]` section).
Moonraker's update manager shows Klipper as modified while the fork is
checked out.

## Configuration

```
[timing_guard]
#sample_interval: 0.1
#   Seconds between samples of every MCU link.
#history: 10
#   Seconds of history kept for the shutdown analysis.
#warn_margin: 0.060
#critical_margin: 0.025
#   Timing margin (seconds) below which an MCU is "warn" / "critical".
#   Keep both below 0.1: a quiet, healthy link sits at ~0.1 by design.
#warn_interval: 60
#   Minimum seconds between "low margin" messages per MCU (critical: 10).
#stall_warn: 0.200
#   Main loop lag (seconds) reported as a host stall.
#can_bytes_per_bit: 0.028
#   CAN capacity estimate: Klipper payload bytes per second per bit/s of
#   bus rate (1 Mbit/s -> 28 KB/s, measured on an MCP2515 HAT).
#bytes_per_step: 0.04
#   Step data per step for the startup estimate (stock step compression).
#capacity_warn: 0.7
#   Warn at startup when the estimated step data at full speed exceeds
#   this part of a link's capacity.
#backpressure: False
#   Lower the velocity limit while an MCU's margin is critical (see below).
#backpressure_min_velocity: 50
#backpressure_factor: 0.7
#backpressure_recover_time: 5
#adaptive_lead: False
#   Generate steps further ahead while a margin is low (see below).
#adaptive_lead_max: 0.950
#adaptive_lead_step: 0.1
#adaptive_lead_relax_time: 30
```

## Commands

* `TIMING_GUARD_STATUS`: per-MCU level, margin, rate, capacity, queue and
  the lowest margin seen.
* `TIMING_GUARD_REPORT`: link capacity estimates and this session's peaks.
* `TIMING_GUARD_DUMP`: write the last seconds of history to klippy.log.
* `TIMING_GUARD_SET BACKPRESSURE=0|1 ADAPTIVE_LEAD=0|1`: switch the opt-in
  parts at runtime.

The status object `timing_guard` holds the same numbers for Mainsail,
Fluidd or Moonraker clients.

## On a shutdown

The last 10 seconds of every MCU link and a likely cause are written to
klippy.log, and the cause is shown in the console, for example:

```
timing_guard: likely cause: Link to 'mcu' saturated: 6.8 KB waiting to be
sent and growing (up to 32.6 KB/s, ~116% of an estimated 28.0 KB/s), no
retransmit storm - the link is simply full
```

## Backpressure (opt-in)

With `backpressure: True`, when an MCU's margin turns critical while
printing, the velocity limit is lowered (by `backpressure_factor`, at most
every 2 s, not below `backpressure_min_velocity`). Slower moves need fewer
steps per second, so the link catches up. After
`backpressure_recover_time` seconds without a warning it steps back up by
20% every 2 s to the original limit. A `SET_VELOCITY_LIMIT` from you while
it is active takes precedence.

Limits: only moves planned after the change are slower; up to about a
second of queued moves is not affected. It does not help when data does not
scale with speed (for example an add-on whose data peaks at mid speeds).

## Adaptive lead (opt-in)

With `adaptive_lead: True`, steps are generated further ahead of the MCUs
(in 0.1 s steps, up to 0.95 s instead of 0.7 s) while a margin is low, so a
slow or bursty link has more time to deliver them. It relaxes after 30 s
without warnings. The lead never goes below stock and stays inside the 1 s
the toolhead keeps queued, so pause/cancel latency does not change.

## Reports

Please send logs with timing shutdowns:
[open a TTC report](https://github.com/supercrossed/klipper-timing-guard/issues/new?template=ttc_report.yml).
The attached klippy.log is analyzed automatically. The same analysis runs
locally:

```
python3 ~/klipper/scripts/ttc_analyze.py ~/printer_data/logs/klippy.log
```

It works on logs from mainline Klipper too (from the per-second `Stats`
lines); logs from this fork add the timing margin.
