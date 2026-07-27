# TMC-AutoPA

Automatic pressure-advance calibration for Klipper, driven by **TMC StallGuard
load feedback** instead of by printing test patterns and judging them by eye.

Runs on **stock Klipper** — host-side Python only. No MCU firmware changes, no
forked klippy, no patches.

## Why

Pressure advance is normally tuned by printing a tower or a line pattern and
picking the nicest-looking band. That is slow, subjective, wastes filament, and
has to be redone per material.

But the thing PA models — the lag between commanded extrusion and actual
melt-zone pressure — is a *mechanical* effect, and it shows up directly as load
on the extruder motor. Any TMC2209 or TMC2240 in UART mode already reports that
load, for free, in its StallGuard register. So we can measure PA instead of
looking at it.

## How it works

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
- The driver must be in **StealthChop** across the test flow rates. StallGuard4
  is StealthChop-only on the TMC2209; in SpreadCycle the register reads
  meaningless values. The module warns if it detects SpreadCycle.
- Extruder loaded, and hot enough to extrude.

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
quality report:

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

## Commands

| Command | Purpose |
|---|---|
| `TMC_AUTOPA_QUERY` | Report one StallGuard reading |
| `TMC_AUTOPA_TRACE [PA=] [FILE=]` | Run one pattern, dump samples, report signal quality |
| `TMC_AUTOPA_CALIBRATE [PA_MIN=] [PA_MAX=] [STEPS=] [APPLY=]` | Sweep and pick the best PA |

## Status

**Not yet validated on hardware.** The scoring math is covered by unit tests
against synthetic traces, but the end-to-end path has not been exercised on a
real printer. Treat results as provisional and cross-check against a manual PA
tower before trusting them.

```bash
python3 tests/test_scoring.py
```

Covers: correct PA reads flat; over/under produce the right signs; deviation
magnitude is monotonic in PA error; interpolation recovers a known optimum
within 0.002 (0.006 with noise) and beats nearest-sample selection.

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
