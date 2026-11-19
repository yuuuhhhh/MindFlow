"""Conservative display hints; not an impedance measurement or automatic EEG rejection.

Only unique, unambiguous samples are eligible. Durations based on sample counts
use the nominal rate, while host receipt time and freshness guard against a burst
or replay being mistaken for a full observation. No filtering or saved-signal
modification is performed here.
"""
from collections import deque
import math
from statistics import median

from .protocol import ADC_MIN, ADC_MAX


ALGORITHM_VERSION = "signal-quality-heuristic-v1"
DEFAULTS = {
    "algorithm_version": ALGORITHM_VERSION,
    "window_seconds": 5,
    "drift_window_seconds": 30,
    "minimum_observation_seconds": 5,
    "minimum_window_coverage_ratio": .9,
    "jump_uv": 200,
    "drift_uv": 200,
    "flat_range_uv": 0.1,
    "flat_min_seconds": 1,
    "rms_ac_uv": 200,
}


class SignalQuality:
    def __init__(self, settings):
        self.config = {**DEFAULTS, **settings.get("signal_quality", {})}
        self.rate = float(settings["nominal_sample_rate"])
        self.scale = float(settings["uv_scale"])
        self.enabled = settings.get("uv_verified") is True
        self.timeout = float(settings.get("data_timeout_seconds", 1))
        self.ratio = float(settings.get("saturation_ratio", .98))
        self.lower = math.ceil(ADC_MIN * self.ratio)
        self.upper = math.floor(ADC_MAX * self.ratio)
        self.reset(0)

    def reset(self, now_ns):
        self._samples = deque(maxlen=max(2, math.ceil(self.rate * self.config["drift_window_seconds"])))
        self._last_valid_ns = None
        self._last_receive_ns = None
        self._last_raw = None
        self._epoch = None
        self._index = 0
        self._flat_start = [0, 0]
        self._mins = [deque(), deque()]
        self._maxs = [deque(), deque()]
        self._sample_times = {}
        self._segment_started_ns = None
        self._segment_sample_count = 0
        self._segment_first_batch_count = 0
        self._reset_ns = now_ns
        self._excluded = 0
        self._discontinuities = 0
        self._cache = None
        self._cache_key = None

    def _break_continuity(self):
        self._samples.clear()
        self._last_raw = None
        self._flat_start = [self._index, self._index]
        self._mins = [deque(), deque()]
        self._maxs = [deque(), deque()]
        self._sample_times.clear()
        self._segment_started_ns = None
        self._segment_sample_count = 0
        self._segment_first_batch_count = 0
        self._discontinuities += 1

    def ingest(self, frame, info, now_ns):
        if self._last_receive_ns is not None and now_ns < self._last_receive_ns:
            raise ValueError("Signal-quality receipt times cannot move backwards")
        self._last_receive_ns = now_ns
        self._cache_key = None
        if info.get("frame_status") == "duplicate":
            self._excluded += 1
            return
        epoch = info.get("stream_epoch_id")
        gap = (info.get("missing_frames", 0) or info.get("anomaly_reason")
               or (self._epoch is not None and epoch != self._epoch)
               or (self._last_valid_ns is not None and now_ns-self._last_valid_ns > self.timeout*1e9))
        self._epoch = epoch
        if gap or info.get("frame_status") != "normal":
            self._break_continuity()
        if info.get("frame_status") != "normal":
            self._excluded += 1
            return
        raw = (frame["channel_0_raw"], frame["channel_1_raw"])
        if any(type(value) is not int or not ADC_MIN <= value <= ADC_MAX for value in raw):
            raise ValueError("Invalid raw ADC count for signal quality")
        if self._segment_started_ns is None:
            self._segment_started_ns = now_ns
        self._segment_sample_count += 1
        if now_ns == self._segment_started_ns:
            self._segment_first_batch_count += 1
        steps = tuple(abs(raw[ch]-self._last_raw[ch])*self.scale if self._last_raw is not None else 0.0
                      for ch in (0, 1))
        flat = []
        self._sample_times[self._index] = now_ns
        earliest_flat_index = self._index-math.ceil(self.rate*self.config["window_seconds"])
        self._sample_times.pop(earliest_flat_index-1, None)
        tolerance_counts = self.config["flat_range_uv"] / self.scale
        for ch, value in enumerate(raw):
            low, high = self._mins[ch], self._maxs[ch]
            while low and low[0][0] < earliest_flat_index:
                low.popleft()
            while high and high[0][0] < earliest_flat_index:
                high.popleft()
            while low and low[-1][1] >= value:
                low.pop()
            while high and high[-1][1] <= value:
                high.pop()
            low.append((self._index, value))
            high.append((self._index, value))
            while high[0][1]-low[0][1] > tolerance_counts:
                self._flat_start[ch] = min(low[0][0], high[0][0])+1
                while low and low[0][0] < self._flat_start[ch]:
                    low.popleft()
                while high and high[0][0] < self._flat_start[ch]:
                    high.popleft()
            self._flat_start[ch] = max(self._flat_start[ch], earliest_flat_index)
            # A repeated-value burst is not a second of sustained flatness.
            # Require the run itself (not earlier normal samples) to cover time.
            host_flat = (now_ns-self._sample_times[self._flat_start[ch]])/1e9+1/self.rate
            flat.append(min((self._index-self._flat_start[ch])/self.rate, host_flat))
        clipped = tuple(value <= self.lower or value >= self.upper for value in raw)
        self._samples.append((now_ns, raw, steps, tuple(flat), clipped))
        cutoff = now_ns-self.config["drift_window_seconds"]*1e9
        while self._samples and self._samples[0][0] < cutoff:
            self._samples.popleft()
        self._index += 1
        self._last_raw = raw
        self._last_valid_ns = now_ns

    def snapshot(self, now_ns):
        key = (now_ns, self._index, self._excluded, self._discontinuities)
        if self._cache_key == key:
            # Callers archive snapshots, so do not expose the internal cache.
            import copy
            return copy.deepcopy(self._cache)
        age = None if self._last_valid_ns is None else max(0, (now_ns-self._last_valid_ns)/1e9)
        available = self.enabled and age is not None and age <= self.timeout and bool(self._samples)
        samples = [item for item in self._samples
                   if now_ns-item[0] <= self.config["drift_window_seconds"]*1e9]
        recent = [item for item in samples if now_ns-item[0] <= self.config["window_seconds"]*1e9]
        recent = recent[-max(1, math.ceil(self.rate*self.config["window_seconds"])):]
        available = available and bool(recent)
        # A BLE notification can contain multiple samples with one host time.
        # Credit the partial first batch at the nominal rate, capped at 100 ms:
        # a single huge replay still cannot count as five seconds of observation.
        first_batch_count = sum(item[0] == recent[0][0] for item in recent) if recent else 0
        observed = min(len(recent)/self.rate, (recent[-1][0]-recent[0][0])/1e9
                       + min(first_batch_count/self.rate, .1)) if recent else 0
        # Warm-up belongs to the continuous segment, not to the exact edges of
        # every sliding window. Normal BLE jitter can leave 4.96 s in a 5 s
        # window, including at the fixed 30 s baseline cutoff. Require adequate
        # recent coverage separately so sparse or replayed samples stay invalid.
        segment_observed = min(self._segment_sample_count/self.rate,
            (self._last_valid_ns-self._segment_started_ns)/1e9
            + min(self._segment_first_batch_count/self.rate, .1)) if self._segment_started_ns is not None else 0
        coverage = min(1.0, observed/self.config["window_seconds"])
        sufficient = (segment_observed+1/self.rate >= self.config["minimum_observation_seconds"]
                      and coverage >= self.config["minimum_window_coverage_ratio"])
        result = {
            "algorithm_version": ALGORITHM_VERSION, "unit": "µV",
            "status": "unavailable" if not available else "ok" if sufficient else "warming_up",
            "threshold_status": "engineering_initial_values",
            "rms_method": "demeaned_unfiltered",
            "time_basis": "nominal_sample_count_with_host_receipt_coverage_guard",
            "max_batch_coverage_seconds": .1,
            "window_seconds": self.config["window_seconds"],
            "actual_window_seconds": observed,
            "window_coverage_ratio": coverage,
            "continuous_observation_seconds": segment_observed,
            "drift_window_seconds": self.config["drift_window_seconds"],
            "sample_count": len(recent), "excluded_frames": self._excluded,
            "discontinuities": self._discontinuities, "last_valid_age_seconds": age,
            "data_insufficient": not available or not sufficient,
            "thresholds": {**self.config, "saturation_ratio": self.ratio,
                           "saturation_lower_adc": self.lower, "saturation_upper_adc": self.upper},
            "channels": [],
        }
        for ch in (0, 1):
            metrics = dict(channel=ch, mean_uv=None, rms_ac_uv=None, peak_to_peak_uv=None,
                           max_step_uv=None, drift_uv=None, flat_seconds=None, clipping_pct=None,
                           warnings=[])
            if available:
                values = [item[1][ch]*self.scale for item in recent]
                center = math.fsum(values)/len(values)
                rms = math.sqrt(math.fsum((value-center)**2 for value in values)/len(values))
                end_bin = max(1, round(self.rate))
                drift = (median(item[1][ch] for item in samples[-end_bin:])
                         - median(item[1][ch] for item in samples[:end_bin]))*self.scale if sufficient else None
                # Do not report flat duration longer than the inspected window.
                flat = min(self.config["window_seconds"], max(item[3][ch] for item in recent))
                metrics.update(mean_uv=center, rms_ac_uv=rms, peak_to_peak_uv=max(values)-min(values),
                               max_step_uv=max(item[2][ch] for item in recent), drift_uv=drift,
                               flat_seconds=flat, clipping_pct=100*sum(item[4][ch] for item in recent)/len(recent))
                rules = [
                    (metrics["max_step_uv"] >= self.config["jump_uv"], "jump", "发现突跳，请检查动作或接触"),
                    (drift is not None and abs(drift) >= self.config["drift_uv"], "drift", "基线缓慢变化较大，请复查佩戴"),
                    (flat >= self.config["flat_min_seconds"], "flat", "信号持续近乎平直，请检查接触与数据"),
                    (metrics["clipping_pct"] > 0, "clipping", "接近 ADC 上下限，疑似削顶"),
                    (sufficient and rms >= self.config["rms_ac_uv"], "high_rms", "去均值 RMS 偏大，请结合波形复查"),
                ]
                metrics["warnings"] = [dict(code=code, message=message) for active, code, message in rules if active]
                if metrics["warnings"]:
                    result["status"] = "warning"
            result["channels"].append(metrics)
        self._cache_key, self._cache = key, result
        import copy
        return copy.deepcopy(result)
