"""Check review filtering against known tones and preserve acquired amplitudes."""
import json
from pathlib import Path
import unittest

import numpy as np

from app.baseline_qc import review


class BaselineFilterTests(unittest.TestCase):
    def test_passband_notch_and_raw_preservation(self):
        settings = json.loads((Path(__file__).resolve().parents[1] / 'config/settings.json').read_text(encoding='utf-8'))
        rate = settings['nominal_sample_rate']
        t = np.arange(30*rate) / rate
        raw = 1000 + 10*np.sin(2*np.pi*10*t) + 100*np.cos(2*np.pi*50*t)
        samples = [dict(channel_0=v, channel_1=-v, signal_gap=False) for v in raw]
        review(samples, settings, dict(status='ok', channels=[]))
        np.testing.assert_array_equal([p['channel_0'] for p in samples], raw)
        filtered = np.array([p['filtered_0'] for p in samples])
        np.testing.assert_allclose([p['filtered_1'] for p in samples], -filtered)
        interior = slice(2*rate, -2*rate)
        def amplitude(frequency):
            basis = np.exp(-2j*np.pi*frequency*t[interior])
            return 2*abs(np.mean(filtered[interior]*basis))
        self.assertAlmostEqual(amplitude(10), 10, delta=.05)
        self.assertLess(amplitude(50), .01)
