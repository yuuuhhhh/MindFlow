"""Offline review of one frozen baseline. Input samples are never replaced."""
import numpy as np
from scipy.signal import butter, iirnotch, sosfiltfilt, tf2sos


def review(samples, settings, summary):
    rate = settings['nominal_sample_rate']
    reasons = []
    policy = settings['signal_quality']
    if not settings['uv_verified']:
        reasons.append('微伏换算未确认')
    if len(samples) < rate * 30 * policy['minimum_window_coverage_ratio']:
        reasons.append('有效样本覆盖不足')
    if any(p['signal_gap'] for p in samples):
        reasons.append('存在丢帧、重复或不连续采样')
    if summary['status'] in ('unavailable', 'warming_up'):
        reasons.append('连续有效信号不足')
    for ch in summary['channels']:
        reasons.extend(f"通道 {ch['channel']}：{w['message']}" for w in ch['warnings'])

    if rate <= 100:
        reasons.append('采样率不足以进行 50 Hz 陷波')
    elif samples:
        sos = np.vstack((butter(4, [0.5, 45], fs=rate, btype='bandpass', output='sos'),
                         tf2sos(*iirnotch(50, 30, fs=rate))))
        data = np.array([[p['channel_0'], p['channel_1']] for p in samples])
        filtered = np.full_like(data, np.nan, dtype=float)
        cuts = [0] + [i for i, p in enumerate(samples) if i and p['signal_gap']] + [len(data)]
        for start, end in zip(cuts, cuts[1:]):
            if end-start > 3*(2*len(sos)+1):
                filtered[start:end] = sosfiltfilt(sos, data[start:end], axis=0)
        for sample, values in zip(samples, filtered):
            for ch, value in enumerate(values):
                sample[f'filtered_{ch}'] = float(value) if np.isfinite(value) else None
        if not np.isfinite(filtered).all():
            reasons.append('连续片段太短，无法完整滤波')
    return dict(passed=not reasons, reasons=reasons, samples=len(samples), sample_rate=rate,
                filter='Butterworth bandpass order 4, 0.5–45 Hz; notch 50 Hz Q=30; forward-backward')
