#!/usr/bin/env python3
"""Analyze a TMC_AUTOPA_TRACE CSV: plot it, and say whether the load
transient is actually resolvable at the achieved sample rate.

    python3 tools/analyze_trace.py /tmp/tmc_autopa_trace.csv

Pure stdlib -- renders an ASCII plot. Pass --csv-only to skip the plot.
"""
import argparse
import collections
import sys

BLOCKS = " .:-=+*#%@"


def read_trace(path):
    rows, header = [], {}
    with open(path) as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            if line.startswith('#'):
                for tok in line.lstrip('# ').split():
                    if '=' in tok:
                        k, v = tok.split('=', 1)
                        header[k] = v
                continue
            if line.startswith('t_rel'):
                continue
            t, sg, seg, rate, phase = line.split(',')
            rows.append((float(t), int(sg), int(seg), float(rate), phase))
    return header, rows


def mean_sd(vals):
    n = len(vals)
    if n < 2:
        return (vals[0] if n else 0.0), 0.0
    m = sum(vals) / float(n)
    var = sum((x - m) ** 2 for x in vals) / float(n - 1)
    return m, var ** 0.5


def ascii_plot(rows, width=100, height=18):
    sgs = [r[1] for r in rows]
    lo, hi = min(sgs), max(sgs)
    if hi == lo:
        hi = lo + 1
    t0, t1 = rows[0][0], rows[-1][0]
    span = (t1 - t0) or 1.0

    # bucket samples by column
    cols = [[] for _ in range(width)]
    segcol = [None] * width
    for (t, sg, seg, rate, phase) in rows:
        c = min(width - 1, int((t - t0) / span * width))
        cols[c].append(sg)
        segcol[c] = seg

    grid = [[' '] * width for _ in range(height)]
    for c, vals in enumerate(cols):
        if not vals:
            continue
        m = sum(vals) / float(len(vals))
        row = int((m - lo) / float(hi - lo) * (height - 1))
        grid[height - 1 - row][c] = '*'

    print("\n  SG_RESULT  (load rises downward: SG falls as load rises)")
    print("  %6d |" % hi + "".join(grid[0]))
    for r in range(1, height - 1):
        print("         |" + "".join(grid[r]))
    print("  %6d |" % lo + "".join(grid[height - 1]))
    print("         +" + "-" * width)

    # segment ruler
    ruler = []
    for c in range(width):
        s = segcol[c]
        ruler.append('.' if s is None else str(s % 10))
    print("  segment  " + "".join(ruler))
    print("  time     %-*.2f%.2fs" % (width - 6, t0, t1))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('csv')
    ap.add_argument('--csv-only', action='store_true')
    args = ap.parse_args()

    header, rows = read_trace(args.csv)
    if not rows:
        print("no samples in %s" % args.csv)
        return 1

    print("=" * 72)
    print("TMC-AutoPA trace: %s" % args.csv)
    if header:
        print("  " + "  ".join("%s=%s" % kv for kv in sorted(header.items())))
    print("=" * 72)

    span = rows[-1][0] - rows[0][0]
    hz = len(rows) / span if span > 0 else 0.
    print("\nsamples %d over %.2fs  ->  %.0f Hz effective"
          % (len(rows), span, hz))

    # per-segment breakdown
    by_seg = collections.OrderedDict()
    for r in rows:
        if r[2] < 0:
            continue
        by_seg.setdefault(r[2], []).append(r)

    print("\nseg  rate      n   transient   settle    delta   note")
    print("-" * 66)
    noises, amps = [], []
    for seg, srows in by_seg.items():
        rate = srows[0][3]
        trans = [r[1] for r in srows if r[4] == 'transient']
        settle = [r[1] for r in srows if r[4] == 'settle']
        if len(trans) < 2 or len(settle) < 2:
            print("%3d  %6.2f  %4d   %-9s %-9s %8s  too few samples"
                  % (seg, rate, len(srows), len(trans), len(settle), '-'))
            continue
        m_t, _ = mean_sd(trans)
        m_s, sd_s = mean_sd(settle)
        delta = m_t - m_s
        noises.append(sd_s)
        amps.append(abs(delta))
        # load deviation: SG falls as load rises, so negate
        note = 'overshoot' if -delta > 0 else 'undershoot'
        print("%3d  %6.2f  %4d   %9.1f %9.1f %8.1f  %s"
              % (seg, rate, len(srows), m_t, m_s, delta, note))

    if not args.csv_only:
        ascii_plot(rows)

    noise = sum(noises) / len(noises) if noises else 0.
    amp = sum(amps) / len(amps) if amps else 0.
    snr = (amp / noise) if noise > 0 else float('inf')
    min_trans = min((len([r for r in s if r[4] == 'transient'])
                     for s in by_seg.values()), default=0)

    print("\n" + "=" * 72)
    print("settled noise sd %.2f   transient amplitude %.2f   SNR %.1f"
          % (noise, amp, snr))
    print("min transient-window samples per segment: %d" % min_trans)

    problems = []
    if min_trans < 5:
        problems.append("too few transient samples (%d, want >=5): the "
                        "velocity step is under-resolved" % min_trans)
    if snr < 3.:
        problems.append("SNR %.1f too low (want >=3): widen the gap between "
                        "slow_rate and fast_rate, or raise cycles" % snr)
    if amp == 0.:
        problems.append("no transient detected: check StealthChop is active "
                        "and the extruder is loaded")

    if problems:
        print("\nVERDICT: host-rate sampling is NOT sufficient here")
        for p in problems:
            print("  - " + p)
        print("\n  If widening the flow-rate gap doesn't fix it, the signal "
              "needs\n  MCU-side bulk polling (see README).")
        return 2
    print("\nVERDICT: signal is usable -- host-rate sampling is sufficient")
    return 0


if __name__ == '__main__':
    sys.exit(main())
