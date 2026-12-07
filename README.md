# klipper-timing-guard

A fork of [Klipper](https://github.com/Klipper3d/klipper) that works on one
problem: **"Timer too close"** and related MCU timing shutdowns.

"Timer too close" means a command reached a micro-controller after the
moment it had to run. Many different things end in that same message: a
link (USB, CAN, UART) that cannot carry the data, a host that stalled, link
errors, an overloaded MCU. Klipper only reports load once a second and
shuts down without saying how close it got or why, so these are hard to
track down.

## Report a "Timer too close"

**[Open a TTC report](../../issues/new?template=ttc_report.yml)** and attach
your `klippy.log` (zipped or gzipped) from the session that crashed. Reports
are used to build and check the analysis in this project; you get back what
the log shows about the cause.

## What this fork is building

1. **Timing margin**: how close each MCU is to a "Timer too close", measured
   continuously, with warnings before it happens and a likely-cause verdict
   in the log when it does.
2. **Link capacity check**: at startup and during prints, what each MCU link
   can carry against what the printer sends over it.
3. **Backpressure** (opt-in): slow motion down for a moment instead of a
   shutdown when a link falls behind.
4. **Adaptive lead time** (opt-in): send steps further ahead when a link is
   slow or jittery.

Status: first version, being tested on real printers. Host software only
(no MCU firmware changes). See [docs/Timing_Guard.md](docs/Timing_Guard.md)
for setup, options and how to read the numbers. The default branch is
`timing-guard`; `master` mirrors upstream Klipper.

---

Welcome to the Klipper project!

[![Klipper](docs/img/klipper-logo-small.png)](https://www.klipper3d.org/)

https://www.klipper3d.org/

The Klipper firmware controls 3d-Printers. It combines the power of a
general purpose computer with one or more micro-controllers. See the
[features document](https://www.klipper3d.org/Features.html) for more
information on why you should use the Klipper software.

Start by [installing Klipper software](https://www.klipper3d.org/Installation.html).

Klipper software is Free Software. See the [license](COPYING) or read
the [documentation](https://www.klipper3d.org/Overview.html). We
depend on the generous support from our
[sponsors](https://www.klipper3d.org/Sponsors.html).
