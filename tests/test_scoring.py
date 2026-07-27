#!/usr/bin/env python3
"""Validate the tmc_autopa scoring math against synthetic StallGuard traces.

Runs without Klipper or hardware: builds a TMCAutoPACalibrate instance via
__new__ and drives _score()/_interpolate() directly.
"""
import math
import os
import random
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'extras'))
import tmc_autopa  # noqa: E402


SLOW, FAST = 1.0, 10.0
SEG_TIME = 0.6
CYCLES = 3
SAMPLE_HZ = 250.0

# Synthetic model constants
SG_UNLOADED = 250.0     # SG_RESULT with no load
LOAD_PER_RATE = 8.0     # SG drop per mm/s of steady flow
PA_GAIN = 900.0         # SG deviation per unit of PA error
TAU = 0.12              # transient decay time constant (s)


def build(transient_frac=0.35, settle_frac=0.35):
    obj = tmc_autopa.TMCAutoPACalibrate.__new__(
        tmc_autopa.TMCAutoPACalibrate)
    obj.transient_frac = transient_frac
    obj.settle_frac = settle_frac
    obj._samples = []
    return obj


def synth(pa_error, noise=0.0, seed=1):
    """Generate (edges, samples) for a run at the given PA error.

    Physical convention: SG_RESULT falls as extruder load rises.
      pa_error > 0 (too much PA) -> extruder overdrives into the velocity
                                    step -> extra load -> SG dips low.
      pa_error < 0 (too little)  -> pressure lags -> less load than steady
                                    -> SG sits high.
    """
    rng = random.Random(seed)
    edges, samples = [], []
    t = 10.0
    for _ in range(CYCLES):
        for rate in (SLOW, FAST):
            t0, t1 = t, t + SEG_TIME
            settle_sg = SG_UNLOADED - LOAD_PER_RATE * rate
            n = int(SEG_TIME * SAMPLE_HZ)
            for i in range(n):
                ts = t0 + (i / SAMPLE_HZ)
                # transient decays toward the settled value
                dev = -pa_error * PA_GAIN * math.exp(-(ts - t0) / TAU)
                sg = settle_sg + dev
                if noise:
                    sg += rng.gauss(0.0, noise)
                samples.append((ts, sg))
            edges.append((rate, t0, t1))
            t = t1
    return edges, samples


def score_at(pa_error, noise=0.0, seed=1):
    obj = build()
    edges, obj._samples = synth(pa_error, noise, seed)
    return obj._score(edges)


class TestScoring(unittest.TestCase):

    def test_correct_pa_is_flat(self):
        signed, magnitude, n = score_at(0.0)
        self.assertEqual(n, CYCLES * 2)
        self.assertAlmostEqual(signed, 0.0, places=6)
        self.assertAlmostEqual(magnitude, 0.0, places=6)

    def test_sign_distinguishes_over_and_under(self):
        over, _, _ = score_at(+0.01)
        under, _, _ = score_at(-0.01)
        self.assertGreater(over, 0.0, "too much PA must read as overshoot")
        self.assertLess(under, 0.0, "too little PA must read as undershoot")

    def test_magnitude_minimised_at_truth(self):
        errs = [-0.02, -0.01, 0.0, 0.01, 0.02]
        mags = [score_at(e)[1] for e in errs]
        self.assertEqual(min(range(len(mags)), key=lambda i: mags[i]),
                         errs.index(0.0))

    def test_magnitude_monotonic_in_error(self):
        mags = [score_at(e)[1] for e in (0.0, 0.005, 0.01, 0.02)]
        for a, b in zip(mags, mags[1:]):
            self.assertLess(a, b)

    def test_interpolation_recovers_true_pa(self):
        true_pa = 0.0425
        results = []
        for i in range(8):
            pa = 0.0 + 0.100 * i / 7.0
            signed, magnitude, n = score_at(pa - true_pa)
            results.append((pa, signed, magnitude, n))
        obj = build()
        found = obj._interpolate(results)
        self.assertIsNotNone(found)
        self.assertAlmostEqual(found, true_pa, delta=0.002)

    def test_interpolation_beats_nearest_sample(self):
        true_pa = 0.0425
        results = []
        for i in range(8):
            pa = 0.0 + 0.100 * i / 7.0
            signed, magnitude, n = score_at(pa - true_pa)
            results.append((pa, signed, magnitude, n))
        obj = build()
        nearest = min(results, key=lambda r: r[2])[0]
        interp = obj._interpolate(results)
        self.assertLess(abs(interp - true_pa), abs(nearest - true_pa))

    def test_survives_noise(self):
        true_pa = 0.0425
        for seed in range(5):
            results = []
            for i in range(8):
                pa = 0.100 * i / 7.0
                signed, magnitude, n = score_at(pa - true_pa, noise=3.0,
                                                seed=seed * 100 + i)
                results.append((pa, signed, magnitude, n))
            found = build()._interpolate(results)
            self.assertIsNotNone(found)
            self.assertAlmostEqual(found, true_pa, delta=0.006)

    def test_no_samples_returns_none(self):
        obj = build()
        obj._samples = []
        signed, magnitude, n = obj._score([(FAST, 0.0, 1.0)])
        self.assertIsNone(signed)
        self.assertEqual(n, 0)

    def test_zero_length_segment_ignored(self):
        obj = build()
        edges, obj._samples = synth(0.01)
        edges.append((FAST, 5.0, 5.0))   # degenerate
        signed, magnitude, n = obj._score(edges)
        self.assertEqual(n, CYCLES * 2)


if __name__ == '__main__':
    unittest.main(verbosity=2)
