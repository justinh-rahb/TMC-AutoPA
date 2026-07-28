# TMC-AutoPA

An attempt at automatic pressure-advance calibration for Klipper driven by **TMC
StallGuard load feedback** instead of printed test patterns.

> **This does not work.** Both air and on-bed pattern modes were tested on real
> hardware. On-bed produces a ~10× stronger signal, confirming that back
> pressure matters — but the response is monotonic with no optimum, and
> cycle-to-cycle scatter swamps it. Kept as a documented negative result, and
> for the surrounding tooling, which is sound. See
> [Status](#%EF%B8%8F-status-does-not-work).

Runs on **stock Klipper** — host-side Python only. No MCU firmware changes, no
forked klippy, no patches.

## Why

Pressure advance is normally tuned by printing a tower or a line pattern and
picking the nicest-looking band. That is slow, subjective, wastes filament, and
has to be redone per material.

The thing PA models — the lag between commanded extrusion and actual melt-zone
pressure — is a *mechanical* effect, so the idea was that it should show up as
load on the extruder motor, which any TMC2209/2240 in UART mode already reports
for free in its StallGuard register.

That idea turned out to be wrong in practice: StallGuard4 averages across full
steps, and PA's signature is too brief and too small to survive that averaging.

## How it was supposed to work

> The hypothesis below is what the module implements. **Hardware testing did not
> support it** — see [Status](#-status-the-core-method-does-not-work). It is kept
> here so the negative result is legible.

Step the extruder between two very different flow rates and watch the load
across the transition:

| PA setting | Behaviour at a velocity step | StallGuard shows |
|---|---|---|
| Too low | pressure lags the commanded move | load **undershoots** |
| Correct | pressure arrives with the velocity change | flat |
| Too high | extruder over-drives the transition | load **overshoots** |

For each candidate PA the module compares the load immediately after the step
against the settled load at the end of the same segment. That difference is
signed: **negative below the correct value, positive above it.** Sweep across a
range, find where it crosses zero, and interpolate.

Because the deviation is signed and continuous, the optimum can be located
*between* sampled points rather than snapping to the nearest one.

A few details that matter:

- **Extrudes in air.** Nozzle back pressure exists regardless of bed proximity,
  so there's no test pattern, no bed geometry, and no machine-specific setup.
- **Nothing is hardcoded to particular hardware.** Only the *relative* transient
  is used, never an absolute StallGuard threshold, so nothing is tied to a
  specific extruder, run current, or `SGTHRS`.
- **Segments are specified in time, not length**, so both flow rates yield the
  same number of samples.

## Requirements

- **TMC2209 or TMC2240** driving the extruder, wired for **UART** — you need a
  real `[tmc2209 extruder]` section with `uart_pin` set.
- Extruder loaded, and hot enough to extrude.

### About StealthChop

StallGuard4 is **only valid in StealthChop** — in SpreadCycle the register
returns meaningless values, and a sweep over them would produce a confident
wrong answer rather than an obvious failure.

In practice most printers run their extruder in SpreadCycle. On the first real
machine this was installed on, `GCONF` read `en_spreadcycle=1` — so assume this
applies to you unless you've explicitly configured otherwise.

The module therefore **switches the driver into StealthChop for the duration of
a run and restores the previous state afterwards**, in a `finally` so an abort
or error still puts it back. Set `force_stealthchop: False` to disable that, in
which case it only warns.

If a restore ever fails, `INIT_TMC STEPPER=<name>` re-applies your config, and a
Klipper restart definitely does.

## Install

```bash
git clone https://github.com/justinh-rahb/TMC-AutoPA.git
ln -s ~/TMC-AutoPA/extras/tmc_autopa.py ~/klipper/klippy/extras/tmc_autopa.py
```

Add `[tmc_autopa]` to `printer.cfg` and restart Klipper.

## Configuration

All values are optional; the defaults below are the built-in ones.

```ini
[tmc_autopa]
#extruder: extruder
#   Extruder to calibrate.
#driver: tmc2209 extruder
#   StallGuard-capable driver. Auto-detected from the extruder name if omitted.

#slow_rate: 1.0
#fast_rate: 10.0
#   Flow rates in mm/s of FILAMENT (not toolhead travel). The ratio between
#   them is the stimulus -- a bigger gap gives a stronger signal.

#segment_time: 0.6
#   Seconds per segment. Length is derived as rate * segment_time.
#cycles: 3
#   Slow/fast pairs per candidate. More cycles average out noise.

#pa_min: 0.0
#pa_max: 0.100
#pa_steps: 8
#   Search range and resolution.

#sample_period: 0.004
#   Seconds between StallGuard reads. The achievable rate is bounded by
#   Klipper's host round-trip, so this is a floor, not a guarantee.

#mode: air
#   'air' extrudes in mid-air -- no bed geometry needed, works anywhere, but
#   develops little back pressure. 'bed' draws a line on the plate at layer
#   height, which is what pressure advance actually acts on. Air mode measured
#   no PA response; bed mode is the untested alternative.

# --- bed mode only ---
#bed_x: 20.0
#bed_y: 20.0
#   Start of the test line. The line runs +X for cycles * 2 * bed_segment_mm.
#bed_z: 0.25
#   Layer height the line is drawn at.
#bed_segment_mm: 25.0
#   Length of each constant-flow-rate segment along the line.
#line_width: 0.6
#   Extrusion width. With bed_z this sets mm of filament per mm of travel,
#   which in turn sets the head speed needed for a given flow rate.
#travel_z: 5.0
#travel_speed: 150.0
#prime_mm: 2.0
#   Filament primed before the first segment so it isn't fighting a void.

#force_stealthchop: True
#   Switch the driver into StealthChop for the run and restore afterwards.
#   StallGuard4 is meaningless in SpreadCycle -- leave this on unless you
#   have already configured permanent StealthChop.

#transient_frac: 0.35
#settle_frac: 0.35
#   Fraction of each segment treated as post-step transient, and as settled
#   plateau. They must not overlap.
```

See [`sample-tmc_autopa.cfg`](sample-tmc_autopa.cfg) for a copy-paste block.

## Usage

### 1. Check the signal responds

```
TMC_AUTOPA_QUERY
```

Reports a single StallGuard reading. Run it with the extruder idle, then again
while extruding. **The value must move measurably under load.** If it doesn't,
nothing downstream can work — almost always this means the driver is in
SpreadCycle.

### 2. Capture a trace and check it's usable

```
TMC_AUTOPA_TRACE PA=0.04 FILE=/tmp/trace.csv
```

Runs one test pattern, writes every raw sample to CSV, and prints a signal
quality report (example below is illustrative — real hardware did not reach
SNR 3):

```
tmc_autopa: wrote 900 samples to /tmp/trace.csv
tmc_autopa: 900 samples over 3.60s (250 Hz effective)
  per segment: 150..150 samples, ~52 in the transient window
  settled noise sd 1.42, transient amplitude 5.08, SNR 3.6
tmc_autopa: signal looks usable for calibration
```

Inspect it offline — no printer needed:

```bash
python3 tools/analyze_trace.py /tmp/trace.csv
```

This renders an ASCII plot, breaks down each segment (transient mean vs settled
mean, over- or undershoot), and ends with a verdict. Exit code `0` if the signal
is usable, `2` if it isn't, so it can gate a script.

**What the numbers need to be:**

| Metric | Want | If it falls short |
|---|---|---|
| Transient-window samples | ≥ 5 | raise `segment_time`, lower `sample_period` |
| SNR (transient ÷ settled noise) | ≥ 3 | widen the `slow_rate`/`fast_rate` gap, raise `cycles` |
| Transient amplitude | > 0 | check StealthChop; check filament is loaded |

These are heuristics, not hard limits — but below them a sweep is guesswork.

### 3. Calibrate

```
TMC_AUTOPA_CALIBRATE
```

Parameters: `PA_MIN`, `PA_MAX`, `STEPS`, and `APPLY=0` to measure without
changing anything.

```
tmc_autopa: sweeping 8 values 0.0000..0.1000 on 'extruder' using SG_RESULT
  PA 0.0000 : deviation -0.0412  |dev| 0.0412  (6 edges, 412 samples)
  PA 0.0143 : deviation -0.0271  |dev| 0.0271  (6 edges, 408 samples)
  ...
  PA 0.0571 : deviation +0.0104  |dev| 0.0104  (6 edges, 405 samples)
tmc_autopa: best sampled PA 0.0429 (|dev| 0.0038)
tmc_autopa: interpolated zero-crossing PA 0.0417
```

The `deviation` column should sweep monotonically from negative to positive. If
it jumps around without a clean crossing, the signal is too noisy — go back to
step 2.

The result is **not** persisted by `SAVE_CONFIG`. Add it to `[extruder]`
yourself.

### Bed mode

```
TMC_AUTOPA_TRACE MODE=bed FILE=/tmp/trace.csv
```

Draws a single line at `bed_z`, alternating flow rate along its length, instead
of extruding into air. Requires **X, Y and Z homed**, and refuses otherwise —
it moves the nozzle to the plate.

Head speed is derived, not configured: `travel = flow_rate / (line_width *
bed_z / filament_area)`. A thin line plus a high `fast_rate` can demand an
impossible head speed, so the geometry check refuses up front rather than
clipping silently. Widen `line_width`, raise `bed_z`, or lower `fast_rate`.

The line span is validated against machine limits before any motion, and Z is
lifted at the end so the nozzle never parks on the plate.

**Untested.** This exists because air mode measured no PA response and missing
back pressure is the leading suspect. Use a build plate you don't mind marking.

### Toolchangers

`G1 E...` drives whichever extruder is **active**, not the one named in config.
The module refuses to run when its configured extruder isn't the active one,
rather than silently measuring and rewriting the pressure advance of a
different toolhead:

```
tmc_autopa: configured for 'extruder1' but 'extruder' is currently active.
Select the target tool first (ACTIVATE_EXTRUDER EXTRUDER=extruder1, or your
tool-change macro), then re-run.
```

It refuses rather than switching tools itself, since that's a physical
operation.

## Commands

| Command | Purpose |
|---|---|
| `TMC_AUTOPA_QUERY` | Report one StallGuard reading |
| `TMC_AUTOPA_TRACE [PA=] [FILE=]` | Run one pattern, dump samples, report signal quality |
| `TMC_AUTOPA_CALIBRATE [PA_MIN=] [PA_MAX=] [STEPS=] [APPLY=]` | Sweep and pick the best PA |

## ⚠️ Status: does not work

Both pattern modes were tested on real hardware (TMC2209, ~170 Hz sampling,
StealthChop forced). **Neither produces a usable pressure advance measurement.**
This is published as a documented negative result.

### Air mode — no response at all

Signed transient deviation across a 5× PA range, on an extruder whose true PA
was independently expected to be ≈0.025:

| PA | transient deviation |
|---|---|
| 0.00 | +0.0020 |
| 0.03 | +0.0034 |
| 0.06 | +0.0060 |
| 0.10 | +0.0022 |

Non-monotonic, all under 0.6%, indistinguishable from noise. Varying flow rates
didn't help — signal and noise scale together, SNR stayed ≈1 for every pair from
`1→10` to `8→16`. Stretching `pressure_advance_smooth_time` 0.01 → 0.200 also
changed nothing.

### Bed mode — ~10× stronger, still not usable

Drawing on the plate confirmed the main hypothesis about air mode: **back
pressure matters a great deal.** Settled `SG_RESULT` response to PA:

| PA | air mode | bed mode |
|---|---|---|
| 0.00 | 190.5 | 187.5 |
| 0.03 | 188.6 | 204.1 |
| 0.06 | 187.3 | 218.3 |
| 0.10 | 186.6 | 228.6 |
| **swing** | **3.9 counts** | **41 counts** |

Ten times the response, and opposite in sign. Extruding into air really was
suppressing the signal.

But it still can't calibrate anything, for two reasons.

**It's monotonic.** More PA simply means more load. There's no minimum, so
nothing marks a correct value.

**Cycle-to-cycle scatter swamps the trend.** Re-run with longer fast segments
(`slow=1 fast=4`, 23 samples in the transient window instead of 9):

| PA | mean deviation | individual cycles |
|---|---|---|
| 0.00 | +0.031 | +0.021, +0.028, +0.045 |
| 0.03 | +0.043 | +0.032, +0.002, +0.093 |
| 0.06 | +0.109 | +0.155, +0.034, +0.139 |
| 0.10 | +0.092 | +0.130, −0.027, +0.172 |

Within a single run at one PA value the cycles scatter by ±0.06 — comparable to
the entire ~0.08 spread across the full PA range.

### What was not tried

Two things could still be wrong with the *implementation* rather than the idea:

**Sequential segments.** All cycles are drawn along one continuous line, so the
last cycle prints after ~100 mm of nozzle drag and material buildup. They are
not independent repeats. A known-shipping implementation gives each candidate
its own fresh row.

**Sample rate.** This resolves ~5.9 ms. A shipping implementation of the same
idea analyses a 40–75 ms feature at roughly 0.5 ms resolution — **10× finer**.
Sub-millisecond sampling is not reachable through Klipper's host-initiated
register reads; it needs an MCU-side bulk poller (see issue #1).

Neither was pursued. The project stops here.

### One explanation

StallGuard4 is not an instantaneous load sensor — it derives a value across full
steps with internal filtering, reporting something close to *average* mechanical
load. Pressure advance's signature is brief and small. The bed-mode result shows
the signal is not entirely destroyed by that averaging, but what survives is a
monotonic load-versus-PA relationship rather than anything with an optimum.

### What still works

The infrastructure is sound and may be useful for other purposes: bulk
StallGuard capture, trace tooling, StealthChop save/restore, toolchanger-safe
extruder targeting, and fork-compatibility testing. The *measurement* is what
failed, not the plumbing.

<details>
<summary>Original status table (plumbing verification)</summary>

Be precise about what has and hasn't been exercised:

| | |
|---|---|
| ✅ Loads on real hardware | Installed on a live Klipper machine, module registers, commands available |
| ✅ StallGuard read path | `TMC_AUTOPA_QUERY` returns real `SG_RESULT` over TMC UART |
| ✅ Safety guards | Cold-extruder and wrong-tool checks refuse before touching driver state or commanding motion |
| ✅ Driver state left clean | Registers verified byte-for-byte unchanged after an aborted run |
| ✅ Scoring math | Unit tested against synthetic traces |
| ❌ **End-to-end calibration** | **No trace captured under real extrusion yet. The PA number this produces is unproven.** |

So: the plumbing works and won't damage anything. Whether the *number* is any
good is still open. Cross-check against a manual PA tower before trusting it.

```bash
python3 tests/test_scoring.py            # scoring math
python3 tests/test_load.py <klipper-dir> # loads against a given Klipper tree
```

`test_scoring.py` covers: correct PA reads flat; over/under produce the right
signs; deviation magnitude is monotonic in PA error; interpolation recovers a
known optimum within 0.002 (0.006 with noise) and beats nearest-sample
selection.

`test_load.py` introspects the *real* `MCU_TMC_uart` of whatever tree you point
it at, rather than trusting the test's own stubs — which is how the
`get_mcu()` incompatibility below was found.

</details>

### Fork compatibility

Klipper forks sometimes drop methods that upstream has. `MCU_TMC_uart.get_mcu()`
is one such case — present upstream, absent in at least one vendor fork. The
module falls back (`get_mcu` → `mcu_uart.get_mcu` → primary MCU; the
`print_time` domain is shared, so it's equivalent for sample correlation).

If you run a fork, `python3 tests/test_load.py /path/to/your/klipper` will
report its method surface before you install anything.

## Limitations

- **Sample rate is the weak point.** Stock Klipper reads TMC registers over
  host-initiated round trips, giving order-of-100 Hz. If the transient turns out
  to be under-resolved on real hardware, the fix is an MCU-side bulk register
  poller built on Klipper's existing `sensor_bulk` framework — the same shape as
  `adxl345`. The trace tooling exists specifically to decide whether that work
  is necessary, rather than assuming it.
- **StallGuard updates at full-step rate**, so very low flow rates are
  inherently sample-starved. Don't set `slow_rate` too low.
- **No temperature or velocity compensation.** Calibrate at the temperature and
  material you actually print with.
- **Readings aren't comparable across machines.** Absolute StallGuard values
  depend on `SGTHRS`, run current, and mechanics. Only relative transients are
  used, so this doesn't affect correctness — but don't compare raw numbers
  between printers.
- **TMC2209/2240 only.** TMC2130/5160 expose StallGuard differently and aren't
  wired up yet.

## Contributing

Traces are the most useful thing you can contribute — especially from hardware
where it *doesn't* work. Open an issue with the CSV from `TMC_AUTOPA_TRACE`, the
`analyze_trace.py` output, and your extruder/driver details.

## License

GPLv3, matching Klipper. See [LICENSE](LICENSE).
