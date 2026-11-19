"""Known synthetic inputs check independent hints, continuity and freshness."""
import copy
import json
import math
from pathlib import Path
import unittest

from app.protocol import ADC_MIN, ADC_MAX
from app.signal_quality import SignalQuality, ALGORITHM_VERSION


class SignalQualityTests(unittest.TestCase):
    def setUp(self):
        self.settings = json.loads((Path(__file__).resolve().parents[1]/'config/settings.json').read_text(encoding='utf-8'))
        self.tracker = SignalQuality(self.settings)
        self.rate = self.settings['nominal_sample_rate']
        self.scale = self.settings['uv_scale']
        self.now = 0
        self.index = 0

    def frame(self, a, b):
        return {'channel_0_raw': a, 'channel_1_raw': b, 'device_seq': self.index % 256}

    def sample(self, a, b, *, info=None, now=None):
        self.now = self.index*4_000_000 if now is None else now
        frame = self.frame(a, b)
        self.tracker.ingest(frame, info or {'frame_status':'normal','stream_epoch_id':1,'missing_frames':0}, self.now)
        self.index += 1
        return frame

    def normal(self, samples=1250, *, batch=False):
        for i in range(samples):
            a = round(25/self.scale*math.sin(2*math.pi*10*i/self.rate))
            b = round(20/self.scale*math.sin(2*math.pi*8*i/self.rate))
            self.sample(a, b, now=(i//9)*36_000_000 if batch else None)
        return self.tracker.snapshot(self.now)

    @staticmethod
    def codes(result, ch=0):
        return {warning['code'] for warning in result['channels'][ch]['warnings']}

    def test_normal_sines_have_correct_units_rms_and_no_warning(self):
        result = self.normal()
        self.assertEqual(result['status'], 'ok')
        self.assertEqual(result['unit'], 'µV')
        self.assertEqual(result['algorithm_version'], ALGORITHM_VERSION)
        self.assertEqual(result['rms_method'], 'demeaned_unfiltered')
        self.assertAlmostEqual(result['channels'][0]['rms_ac_uv'], 25/math.sqrt(2), places=2)
        self.assertAlmostEqual(result['channels'][1]['rms_ac_uv'], 20/math.sqrt(2), places=2)
        self.assertFalse(self.codes(result) | self.codes(result, 1))

    def test_jump_is_channel_specific_and_retained_in_window(self):
        self.normal()
        self.sample(round(500/self.scale), 0)
        self.sample(0, round(10/self.scale))
        result = self.tracker.snapshot(self.now)
        self.assertIn('jump', self.codes(result))
        self.assertNotIn('jump', self.codes(result, 1))
        self.assertGreater(result['channels'][0]['max_step_uv'], 450)

    def test_slow_drift_uses_endpoint_medians_and_not_single_sample_edges(self):
        for i in range(1500):
            ramp = 50*i/self.rate
            self.sample(round((ramp+5*math.sin(2*math.pi*8*i/self.rate))/self.scale),
                        round(20*math.sin(2*math.pi*8*i/self.rate)/self.scale))
        result = self.tracker.snapshot(self.now)
        self.assertIn('drift', self.codes(result))
        self.assertNotIn('jump', self.codes(result))
        self.assertNotIn('drift', self.codes(result, 1))

    def test_clipping_uses_adc_rail_threshold_not_display_scale(self):
        for i in range(300):
            self.sample(ADC_MAX, ADC_MIN)
        result = self.tracker.snapshot(self.now)
        self.assertIn('clipping', self.codes(result))
        self.assertIn('clipping', self.codes(result, 1))
        self.assertEqual(result['channels'][0]['clipping_pct'], 100)
        self.assertEqual(result['thresholds']['saturation_ratio'], .98)
        self.tracker.reset(self.now)
        for i in range(300):
            self.sample(round(1000/self.scale), round(-1000/self.scale))
        self.assertNotIn('clipping', self.codes(self.tracker.snapshot(self.now)))

    def test_flat_requires_range_and_duration(self):
        for i in range(300):
            self.sample(100+(i%3), round(20*math.sin(2*math.pi*8*i/self.rate)/self.scale))
        result = self.tracker.snapshot(self.now)
        self.assertIn('flat', self.codes(result))
        self.assertNotIn('flat', self.codes(result, 1))
        self.assertGreaterEqual(result['channels'][0]['flat_seconds'], 1)

    def test_small_adjacent_steps_do_not_make_a_drifting_signal_flat(self):
        for i in range(1500):
            self.sample(round((i/self.rate)/self.scale), round(-(i/self.rate)/self.scale))
        self.assertNotIn('flat', self.codes(self.tracker.snapshot(self.now)))

    def test_large_ac_variation_can_be_warned_separately_from_dc_offset(self):
        for i in range(1250):
            self.sample(round(400*math.sin(2*math.pi*2*i/self.rate)/self.scale),
                        round((1000+20*math.sin(2*math.pi*8*i/self.rate))/self.scale))
        result = self.tracker.snapshot(self.now)
        self.assertIn('high_rms', self.codes(result))
        self.assertNotIn('high_rms', self.codes(result, 1))
        self.assertAlmostEqual(result['channels'][1]['mean_uv'], 1000, places=2)

    def test_warmup_empty_disabled_and_stale_never_report_ok(self):
        self.assertEqual(self.tracker.snapshot(0)['status'], 'unavailable')
        self.normal(100)
        self.assertEqual(self.tracker.snapshot(self.now)['status'], 'warming_up')
        result = self.tracker.snapshot(self.now+1_100_000_000)
        self.assertEqual(result['status'], 'unavailable')
        self.assertTrue(result['data_insufficient'])
        self.assertIsNone(result['channels'][0]['rms_ac_uv'])
        settings = copy.deepcopy(self.settings)
        settings['uv_verified'] = False
        self.tracker = SignalQuality(settings)
        result = self.normal()
        self.assertEqual(result['status'], 'unavailable')
        self.assertIsNone(result['channels'][0]['mean_uv'])

    def test_batched_notifications_support_nominal_sample_duration(self):
        result = self.normal(1260, batch=True)
        self.assertEqual(result['status'], 'ok')
        self.assertFalse(result['data_insufficient'])
        self.tracker.reset(0)
        self.index = 0
        for i in range(1260):
            self.sample(round(25*math.sin(2*math.pi*10*i/self.rate)/self.scale),
                        round(20*math.sin(2*math.pi*8*i/self.rate)/self.scale), now=(i//10)*40_000_000)
        self.assertEqual(self.tracker.snapshot(self.now)['status'], 'ok')

    def test_huge_instantaneous_batch_is_not_five_seconds_observation(self):
        for i in range(1250):
            self.sample(i%100, -(i%100), now=0)
        result = self.tracker.snapshot(0)
        self.assertEqual(result['status'], 'warming_up')
        self.assertLess(result['actual_window_seconds'], 1)
        self.assertLess(result['continuous_observation_seconds'], 1)

    def test_jittered_batches_and_cutoff_between_batches_are_sufficient(self):
        # 10 samples per nominal 40 ms notification, with bounded arrival jitter.
        jitter_ms = [-10, 0, 10, 0, 5, -5]
        snapshots = []
        for batch in range(1, 751):
            now = batch*40_000_000+jitter_ms[(batch-1)%len(jitter_ms)]*1_000_000
            if now >= 30_000_000_000:
                break
            for _ in range(10):
                i = self.index
                self.sample(round(25*math.sin(2*math.pi*10*i/self.rate)/self.scale),
                            round(20*math.sin(2*math.pi*8*i/self.rate)/self.scale), now=now)
            if batch > 135:
                snapshots.append(self.tracker.snapshot(now+10_000_000))
        final = self.tracker.snapshot(30_000_000_000)
        self.assertLess(final['actual_window_seconds'], 5)
        self.assertGreaterEqual(final['window_coverage_ratio'], .9)
        self.assertGreater(final['continuous_observation_seconds'], 29)
        self.assertEqual(final['status'], 'ok')
        self.assertIsNotNone(final['channels'][0]['drift_uv'])
        self.assertTrue(all(result['status'] == 'ok' for result in snapshots))

    def test_four_hz_sparse_samples_never_satisfy_nominal_250_hz_coverage(self):
        for i in range(120):
            self.sample((i%2)*100, -(i%2)*100, now=i*250_000_000)
        result = self.tracker.snapshot(30_000_000_000)
        self.assertTrue(result['data_insufficient'])
        self.assertEqual(result['status'], 'warming_up')
        self.assertLess(result['window_coverage_ratio'], .1)
        self.assertLess(result['continuous_observation_seconds'], 1)
        self.assertIsNone(result['channels'][0]['drift_uv'])

    def test_gap_resets_cumulative_observation_after_successful_warmup(self):
        self.normal(1500)
        self.sample(10, -10, info={'frame_status':'normal','stream_epoch_id':1,'missing_frames':1})
        result = self.tracker.snapshot(self.now)
        self.assertEqual(result['status'], 'warming_up')
        self.assertLess(result['continuous_observation_seconds'], .01)
        self.assertTrue(result['data_insufficient'])

    def test_constant_burst_does_not_claim_one_second_flat_run(self):
        for i in range(500):
            self.sample(100, 100, now=0)
        result = self.tracker.snapshot(0)
        self.assertEqual(result['status'], 'warming_up')
        self.assertNotIn('flat', self.codes(result))
        self.assertLess(result['channels'][0]['flat_seconds'], 1)
        self.tracker.reset(0)
        self.index = 0
        self.normal()
        fixed_time = self.now+4_000_000
        for i in range(500):
            self.sample(100, 100, now=fixed_time)
        self.assertNotIn('flat', self.codes(self.tracker.snapshot(fixed_time)))

    def test_duplicate_frames_are_excluded_and_do_not_refresh_freshness(self):
        self.normal()
        before = self.tracker.snapshot(self.now)
        for i in range(300):
            self.tracker.ingest(self.frame(ADC_MAX, ADC_MIN),
                                {'frame_status':'duplicate','stream_epoch_id':1}, self.now+(i+1)*4_000_000)
        result = self.tracker.snapshot(self.now+1_200_000_000)
        self.assertEqual(result['status'], 'unavailable')
        self.assertEqual(result['excluded_frames'], 300)
        self.assertEqual(before['sample_count'], 1250)

    def test_gap_resets_step_and_flat_continuity(self):
        for i in range(150):
            self.sample(100, 100)
        self.sample(100000, 100000, info={'frame_status':'normal','stream_epoch_id':1,'missing_frames':3})
        for i in range(150):
            self.sample(100000, 100000)
        result = self.tracker.snapshot(self.now)
        self.assertNotIn('jump', self.codes(result))
        self.assertNotIn('flat', self.codes(result))
        self.assertEqual(result['status'], 'warming_up')
        self.assertEqual(result['discontinuities'], 1)

    def test_ambiguous_frame_excluded_and_reset_clears_history(self):
        self.normal()
        self.sample(ADC_MAX, ADC_MIN, info={'frame_status':'sequence_ambiguous','stream_epoch_id':2,
                                          'anomaly_reason':'sequence_reset'})
        result = self.tracker.snapshot(self.now)
        self.assertEqual(result['status'], 'unavailable')
        self.assertFalse(self.codes(result))
        self.tracker.reset(self.now)
        self.assertEqual(self.tracker.snapshot(self.now)['excluded_frames'], 0)

    def test_snapshot_is_detached_and_json_finite(self):
        result = self.normal()
        json.dumps(result, allow_nan=False)
        result['channels'][0]['warnings'].append({'code':'invented'})
        self.assertNotIn('invented', self.codes(self.tracker.snapshot(self.now)))


if __name__ == '__main__':
    unittest.main()
