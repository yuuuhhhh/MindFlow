"""Server-owned interest experiment with continuous EEG and audited viewing intervals."""
from __future__ import annotations

import asyncio
import copy
import importlib.metadata
import json
import math
import platform
import tempfile
import time
import uuid
from collections import deque
from datetime import datetime, timezone, timedelta
from pathlib import Path

from . import __version__
from .configuration import (DATA_SCHEMA_VERSION, EXPERIMENT_PROTOCOL_ID, TOTAL_ROUNDS, QUESTIONS_PER_BLOCK, QUESTIONS_PER_ROUND,
    assignment_for, group_for, load_settings, media_catalog, plan_for, plan_fingerprint,
    validate_manifest, validate_name, validate_subject)
from .device import RealDevice, SimulatedDevice
from .protocol import FrameParser
from .quality import QualityTracker, ALGORITHM_VERSION
from .signal_quality import SignalQuality
from .recorder import Recorder, recover_sessions
from .baseline_qc import review as review_baseline


class ExperimentError(ValueError):
    pass


CLOCK_SYNC_POLICY = dict(probe_count=5, selection='minimum-rtt', max_rtt_ms=100,
    max_age_seconds=120, refresh_interval_seconds=30, event_clamp_max_ms=100,
    rejected_sample_action='retain_last_good_sample')


def finite(value):
    return type(value) in (float, int) and math.isfinite(value)


def safe_plan(plan):
    result = []
    for block in plan:
        item = {k: copy.deepcopy(v) for k, v in block.items() if k not in ('quiz', 'quiz_answers')}
        item['quiz_count'] = len(block.get('quiz', {}).get('questions', []))
        item['quiz_version'] = block.get('quiz', {}).get('quiz_version')
        result.append(item)
    return result


class Controller:
    def __init__(self, root: Path, simulate=False, clock=time.perf_counter_ns):
        self.root = Path(root)
        self.settings = load_settings(self.root)
        self.simulate, self.mode, self.clock = simulate, 'simulation' if simulate else 'real', clock
        self.anchor_ns, self.anchor_utc = clock(), datetime.now(timezone.utc)
        self.data_root = self.root / ('simulation_data' if simulate else 'data')
        self.data_root.mkdir(exist_ok=True)
        self.recovered = recover_sessions(self.data_root)
        self.parser, self.quality = FrameParser(), QualityTracker(self.settings)
        self.quality.reset(clock())
        self.signal_quality = SignalQuality(self.settings)
        self.baseline_signal_quality = SignalQuality(self.settings)
        clock_info = time.get_clock_info('perf_counter') if clock is time.perf_counter_ns else None
        self.clock_metadata = dict(name='time.perf_counter_ns' if clock_info else 'injected_test_clock',
            implementation=clock_info.implementation if clock_info else None,
            resolution_seconds=clock_info.resolution if clock_info else None,
            monotonic=clock_info.monotonic if clock_info else True)
        self.device_status, self.device_detail = 'disconnected', ''
        self.device = (SimulatedDevice if simulate else RealDevice)(self.settings, self.on_data, self.on_status)
        self.session = self.recorder = None
        self.last_notification_ns = None
        self.row_index = self.notification_id = self.last_quality_ns = self.last_heartbeat_ns = 0
        self.syncs, self.probes, self.start_requests = {}, {}, {}
        self.seen_events, self.presented_probes, self.presented_questions = set(), set(), set()
        self.ratings, self.answers, self.request_payloads = {}, {}, {}
        self.lock, self._device_lock = asyncio.Lock(), asyncio.Lock()
        self.catalog, self.preflight_errors = [], []
        self.storage_error, self._loop, self._failure_totals = None, None, None
        self.clients, self._pending_failure = set(), False
        self._wave_sequence = 0
        self._wave = deque(maxlen=max(250, int(self.settings['nominal_sample_rate'] * 30) + 250))
        self.baseline_requests = {}

    async def initialize(self):
        self._loop = asyncio.get_running_loop()
        try:
            with tempfile.TemporaryFile(dir=self.data_root) as probe:
                probe.write(b'output-readiness')
                probe.flush()
        except OSError as exc:
            self.storage_error = '输出目录不可写：' + str(exc)
        await self.refresh_catalog()

    async def refresh_catalog(self):
        try:
            await asyncio.to_thread(validate_manifest, self.root)
            self.catalog = await asyncio.to_thread(media_catalog, self.root)
            self.preflight_errors = [] if self.catalog else ['实验材料待配置：请提供视频、9个自然暂停点和4道四选一题']
        except (OSError, ValueError, RuntimeError) as exc:
            self.catalog, self.preflight_errors = [], [str(exc)]

    def utc(self, ns=None):
        return (self.anchor_utc + timedelta(microseconds=((self.clock() if ns is None else ns)-self.anchor_ns)/1000)).isoformat()

    def local_time(self, ns=None):
        return datetime.fromisoformat(self.utc(ns)).astimezone(timezone(timedelta(hours=8))).isoformat()

    @property
    def recording(self):
        return self.session is not None and self.session['status'] == 'recording'

    def on_status(self, status, detail=''):
        previous = self.device_status
        self.device_status, self.device_detail = status, detail
        if status in ('disconnected', 'error'):
            self.parser.reset()
            self.quality.new_epoch('ble_disconnected', self.clock())
            if not self.session or self.session.get('stage') != 'baseline_review':
                self._wave.clear()
            if self.recording:
                self.event('BLE_DISCONNECTED', details={'reason': detail})
                self.schedule_finish('interrupted', '蓝牙连接已断开：' + detail)
        elif status == 'connected' and previous != 'connected':
            self.parser.reset()
            if not self.recording:
                self.quality.reset(self.clock())
            else:
                self.quality.new_epoch('ble_connected', self.clock())

    def writer_error(self, reason):
        if self._loop:
            self._loop.call_soon_threadsafe(self.schedule_finish, 'save_failed', '数据写入失败：' + reason)

    def schedule_finish(self, status, reason):
        if self.recording and not self._pending_failure:
            self._pending_failure = True
            self._failure_totals = self.quality.totals
            self.session['pending_failure'] = reason
            asyncio.create_task(self._finish_guarded(status, reason))

    async def _finish_guarded(self, status, reason):
        async with self.lock:
            if self.recording:
                await self.finish(status, reason)
        self._pending_failure = False

    def on_data(self, data):
        now = self.clock()
        previous = self.quality.last_frame_monotonic_ns
        anchor = previous if previous is not None else (self.session['started_monotonic_ns'] if self.recording else None)
        if self.last_notification_ns is not None and now-self.last_notification_ns > self.settings['data_timeout_seconds']*1e9:
            self.parser.reset()
        self.last_notification_ns = now
        if anchor is not None and now-anchor > self.settings['data_interrupt_seconds']*1e9:
            self.parser.reset()
            self.quality.new_epoch('data_timeout_on_receive', now)
            self._wave.clear()
            if self.recording and not self._pending_failure:
                self.event('DATA_TIMEOUT')
                self.event('DATA_GAP', details={'unknown_missing': True, 'last_received_monotonic_ns': previous})
                self.schedule_finish('interrupted', '脑电数据流中断后收到新数据，本轮不自动续采')
        self.notification_id += 1
        old_errors = self.parser.error_count
        frames = self.parser.feed(bytes(data))
        if (frames and self.recording and not self._pending_failure and previous is None
                and now-anchor > self.settings['data_timeout_seconds']*1e9):
            self.quality.new_epoch('delayed_first_frame', now)
            self.event('DATA_GAP', details={'unknown_missing': True, 'last_received_monotonic_ns': None,
                                            'gap_start_monotonic_ns': anchor})
        for index, frame in enumerate(frames):
            info = self.quality.ingest(frame, now)
            self.signal_quality.ingest(frame, info, now)
            if info.get('anomaly_reason'):
                self.parser.reset()
                if self.recording:
                    self.event('SEQUENCE_ANOMALY', details=info)
                    self.event('DATA_GAP', details={'unknown_missing': True, 'last_received_monotonic_ns': previous, **info})
            elif info.get('missing_frames') and self.recording:
                self.event('DATA_GAP', details={'unknown_missing': False, 'estimated_missing_frames': info['missing_frames'],
                    'device_seq': frame['device_seq'], 'algorithm_version': ALGORITHM_VERSION})
            if not self.recording or self._pending_failure:
                continue
            s = self.session
            # Attribute samples at/after the planned deadline to the review,
            # even if the periodic tick is delayed by the host event loop.
            if s['stage'] == 'baseline' and now >= s['baseline_end_ns']:
                self.complete_baseline()
            if s['stage'] == 'baseline':
                if (info.get('anomaly_reason') or info.get('missing_frames')
                        or (self._baseline_epoch is not None and info.get('stream_epoch_id') != self._baseline_epoch)):
                    # The detector intentionally discards cross-gap continuity.
                    # Archive any brief warning before that reset can erase it.
                    before_gap = self.baseline_quality_snapshot(now)
                    self.event('BASELINE_QUALITY_BEFORE_GAP', details={
                        'baseline_attempt_id': s['current_baseline_attempt']['baseline_attempt_id'],
                        'signal_quality': before_gap})
                self.baseline_signal_quality.ingest(frame, info, now)
                self._baseline_epoch = info.get('stream_epoch_id')
                self._wave_sequence += 1
                scale = self.settings['uv_scale'] if self.settings.get('uv_verified') else 1
                display_time = max(0, (now-s['current_baseline_attempt']['started_monotonic_ns'])/1e9
                    - (len(frames)-index-1)/self.settings['nominal_sample_rate'])
                display_gap = bool(info.get('anomaly_reason') or info.get('missing_frames')
                                   or info.get('frame_status') == 'duplicate')
                if self._wave and display_time <= self._wave[-1]['time_seconds']:
                    display_time = self._wave[-1]['time_seconds']
                    display_gap = True
                self._wave.append(dict(sequence=self._wave_sequence, received_monotonic_ns=now,
                    time_seconds=display_time,
                    channel_0=frame['channel_0_raw']*scale, channel_1=frame['channel_1_raw']*scale,
                    signal_gap=bool(info.get('anomaly_reason') or info.get('missing_frames') or info.get('frame_status') == 'duplicate'), gap=display_gap))
            row = dict(frame, **{k: info[k] for k in ('frame_status', 'stream_epoch_id')})
            row.update(session_id=s['session_id'], subject_id=s['subject_id'], round=s['round'],
                stage=s['stage'], block_id=s['current_block']['block_id'],
                baseline_attempt_id=(s['current_baseline_attempt']['baseline_attempt_id']
                    if s['stage'] in ('baseline', 'baseline_review') else None),
                sample_row_index=self.row_index, notification_id=self.notification_id, frame_in_notification=index,
                received_at_utc=self.utc(now), received_monotonic_ns=now, elapsed_ms=(now-s['started_monotonic_ns'])/1e6)
            for ch in (0, 1):
                row[f'channel_{ch}_uv'] = row[f'channel_{ch}_raw']*self.settings['uv_scale'] if self.settings.get('uv_verified') else None
            try:
                self.recorder.submit('eeg', row)
                self.row_index += 1
            except OSError as exc:
                self.schedule_finish('save_failed', str(exc))
                break
        if self.recording and self.parser.error_count > old_errors:
            self.event('PARSE_ERROR', details={'invalid_bytes_delta': self.parser.error_count-old_errors,
                                              'invalid_bytes_total': self.parser.error_count})

    def waveform(self, after_sequence=0):
        if not self.recording or self._pending_failure or self.session['stage'] not in ('baseline', 'baseline_review'):
            return None
        if type(after_sequence) is not int or after_sequence < 0:
            after_sequence = 0
        now = self.clock()
        attempt = self.session['current_baseline_attempt']
        samples = [dict(p) for p in self._wave if p['sequence'] > after_sequence]
        if samples and after_sequence and samples[0]['sequence'] > after_sequence+1:
            samples[0]['gap'] = True
        return dict(type='waveform', session_id=self.session['session_id'],
            block_id=self.session['current_block']['block_id'], after_sequence=after_sequence, cursor=self._wave_sequence,
            baseline_attempt_id=attempt['baseline_attempt_id'],
            attempt_start_monotonic_ns=attempt['started_monotonic_ns'],
            frozen=self.session['stage'] == 'baseline_review',
            elapsed_seconds=min(30, max(0, (now-attempt['started_monotonic_ns'])/1e9)),
            display_time_basis='host_receipt_backfilled_with_nominal_sample_interval',
            unit='µV' if self.settings.get('uv_verified') else 'ADC counts',
            nominal_sample_rate=self.settings['nominal_sample_rate'], samples=samples)

    def event(self, kind, details=None, client=None, scores=None, ns=None, fields=None):
        s = self.session
        if not s or not self.recorder:
            return
        received, audit = self.clock(), {}
        event_ns = received if ns is None else ns
        if client:
            sync = self.syncs.get(s['controller_id'])
            if sync and finite(client.get('client_performance_ms')):
                event_ns = int(client['client_performance_ms']*1e6+sync['offset_ns'])
                audit = {k: client.get(k) for k in ('client_event_id', 'client_performance_ms', 'media_position_ms')}
                audit['sync_uncertainty_ms'] = sync['rtt_ms']/2
                event_ns = client.get('_validated_event_ns', event_ns)
        details = dict(details or {})
        if client and client.get('_timing_adjustment'):
            details['clock_adjustment'] = client['_timing_adjustment']
        row = dict(session_id=s['session_id'], subject_id=s['subject_id'], round=s['round'],
            sequence_group=s['sequence_group'], event_id=str(uuid.uuid4()), event_type=kind,
            event_time_utc=self.utc(event_ns), event_monotonic_ns=event_ns,
            elapsed_ms=(event_ns-s['started_monotonic_ns'])/1e6, server_received_monotonic_ns=received,
            last_sample_row_index=self.row_index-1 if self.row_index else None,
            stream_epoch_id=self.quality.stream_epoch_id, stage=s['stage'],
            details_json=json.dumps(details, ensure_ascii=False, allow_nan=False),
            request_id=details.get('request_id'), **audit)
        block, trial = s.get('current_block'), s.get('current_trial')
        if block:
            row.update(block_id=block['block_id'], block_order=block['block_order'],
                condition=block['condition'], video_id=block['video']['video_id'])
        if trial:
            row.update(trial_id=trial['trial_id'], segment_index=trial['segment_index'],
                trial_order_in_round=trial['trial_order_in_round'])
        row.update(scores or {})
        row.update(fields or {})
        try:
            self.recorder.submit('event', row)
        except OSError as exc:
            self.schedule_finish('save_failed', str(exc))

    def update_snapshot(self):
        if not self.recorder or not self.session:
            return
        s = self.session
        self.recorder.snapshot.update(current_stage=s['stage'], blocks=copy.deepcopy(s['blocks']),
                                     trials=copy.deepcopy(s['trials']), rest=copy.deepcopy(s.get('rest')))
        try:
            self.recorder.submit('snapshot', copy.deepcopy(self.recorder.snapshot))
        except OSError as exc:
            self.schedule_finish('save_failed', str(exc))

    def end_stage(self, client=None, ns=None):
        if self.session['stage']:
            self.event('STAGE_END', client=client, ns=ns)
            self.session['stage'] = ''

    def stage(self, stage, client=None, ns=None):
        if self.session['stage'] == stage:
            return
        self.end_stage(client, ns)
        self.session['stage'] = stage
        self.session['stage_started_ns'] = (client['_validated_event_ns'] if client else
            (self.clock() if ns is None else ns))
        if stage not in ('baseline', 'baseline_review'):
            self._wave.clear()
        self.event('STAGE_START', client=client, ns=ns)
        self.update_snapshot()
        self.flush()

    def flush(self):
        try:
            self.recorder.submit('flush')
        except OSError as exc:
            self.schedule_finish('save_failed', str(exc))

    async def durable(self):
        try:
            await asyncio.to_thread(self.recorder.barrier)
        except OSError as exc:
            await self.finish('save_failed', str(exc))
            raise ExperimentError('数据写入失败，已停止本轮') from exc

    def readiness_errors(self):
        errors = list(self.preflight_errors)
        if self.storage_error:
            errors.append(self.storage_error)
        if self.device_status != 'connected':
            errors.append('请先连接设备并检查数据')
        if self.quality.snapshot(self.clock()).get('data_status') != 'receiving':
            errors.append('等待近期有效脑电数据')
        return errors

    def state(self):
        now = self.clock()
        visible_baseline_quality = None
        if self.session and self.session.get('stage') == 'baseline':
            # A visible hint can occur between periodic logging ticks. Archive
            # it before copying the state, so the exact response that first
            # exposes a warning also contains that warning in its history.
            visible_baseline_quality = self.baseline_quality_snapshot(now)
        s = copy.deepcopy(self.session)
        if s:
            s['baseline_remaining_seconds'] = max(0, (s.get('baseline_end_ns', now)-now)/1e9) if s['stage'] == 'baseline' else 0
            s['rest_remaining_seconds'] = max(0, (s.get('rest_end_ns', now)-now)/1e9) if s['stage'] == 'inter_video_rest' else 0
            s['current_question'] = None
            attempt = self.session.get('current_baseline_attempt')
            s['signal_quality'] = (copy.deepcopy(attempt.get('quality_summary'))
                if attempt and s['stage'] == 'baseline_review' else visible_baseline_quality
                if s['stage'] == 'baseline' else None)
            if s['stage'] == 'quiz' and s.get('current_block'):
                question = s['current_block']['quiz']['questions'][s['question_index']]
                s['current_question'] = {k: copy.deepcopy(question[k]) for k in ('question_id', 'prompt', 'options')}
            for block in s.get('blocks', []) + ([s['current_block']] if s.get('current_block') else []):
                block.pop('quiz', None)
                block.pop('quiz_answers', None)
                block.pop('quiz_score', None)
            s.pop('quiz_answers', None)
        return dict(state_monotonic_ns=self.clock(), mode=self.mode,
            device={'status': self.device_status, 'detail': self.device_detail},
            quality=self.quality.snapshot(self.clock()), signal_quality=self.signal_quality.snapshot(self.clock()),
            config=copy.deepcopy(self.settings), session=s,
            media_catalog=copy.deepcopy(self.catalog), preflight_errors=list(self.preflight_errors),
            readiness_errors=self.readiness_errors(), recovered_sessions=self.recovered)

    @staticmethod
    def identity(body):
        subject = validate_subject(body.get('subject_id', ''))
        if 'day' in body:
            raise ExperimentError('不再使用day字段，请选择轮次1或2')
        rnd = body.get('round')
        if type(rnd) is not int or rnd not in range(1, TOTAL_ROUNDS+1):
            raise ExperimentError('请选择轮次1或2')
        if body.get('sequence_group') not in (None, group_for(subject)):
            raise ExperimentError('组别必须与被试编号奇偶一致')
        return subject, rnd

    def attempts(self, subject, rnd):
        parent = self.data_root / f'sub_{subject}' / f'round_{rnd:02}'
        if not parent.resolve().is_relative_to(self.data_root.resolve()):
            raise ExperimentError('保存路径不合法')
        result = []
        for path in parent.glob('*/config.json'):
            try:
                value = json.loads(path.read_text(encoding='utf-8'))
                if (not isinstance(value, dict) or value.get('experiment_protocol_id') != EXPERIMENT_PROTOCOL_ID
                    or value.get('schema_version') not in ('3.1', DATA_SCHEMA_VERSION) or value.get('subject_id') != subject
                    or type(value.get('round')) is not int or value['round'] != rnd):
                    continue
                result.append({**{k: value.get(k) for k in ('session_id', 'started_at_utc', 'attempt_number')},
                               'status': value.get('session_status'),
                               'acquisition_mode': value.get('acquisition_mode', 'round')})
            except (OSError, ValueError):
                continue
        return sorted(result, key=lambda x: x.get('started_at_utc') or '')

    def control(self, body):
        if not self.session or body.get('session_id') != self.session['session_id']:
            raise ExperimentError('采集记录编号不匹配')
        if body.get('client_id') != self.session['controller_id']:
            raise ExperimentError('当前页面仅可查看，采集由另一个页面控制')

    def page_contact(self, client_id):
        if self.recording and client_id == self.session['controller_id']:
            self.last_heartbeat_ns = self.clock()

    def require_recording(self):
        if not self.recording or self._pending_failure:
            raise ExperimentError('本轮已停止，不能继续操作')

    def usable_sync(self, cid, now=None):
        now = self.clock() if now is None else now
        sync = self.syncs.get(cid)
        return bool(sync and 0 <= now-sync['updated_ns'] <= CLOCK_SYNC_POLICY['max_age_seconds']*1e9
                    and 0 <= sync['rtt_ms'] <= CLOCK_SYNC_POLICY['max_rtt_ms'])

    def audit_sync_expiry(self, now):
        sync = self.syncs.get(self.session['controller_id'])
        self.event('CLOCK_SYNC_EXPIRED', details=dict(max_age_seconds=CLOCK_SYNC_POLICY['max_age_seconds'],
            last_good_sync=copy.deepcopy(sync),
            last_good_age_seconds=(now-sync['updated_ns'])/1e9 if sync else None), ns=now)

    def validate_event_time(self, body, media=False, minimum_ns=None):
        received = self.clock()
        lower = max(self.session['started_monotonic_ns'],
                    self.session.get('stage_started_ns', self.session['started_monotonic_ns']),
                    minimum_ns or 0)
        sync = self.syncs.get(body['client_id'])
        mapped = corrected = None
        tolerance = min(100_000_000, int(sync['rtt_ms']*500_000)+1_000_000) if sync else None
        def reject(message, reason):
            self.event('CLOCK_EVENT_REJECTED', details=dict(reason=reason,
                client_event_id=body['client_event_id'][:100] if isinstance(body.get('client_event_id'), str) else None,
                source_event_type=body.get('event_type', 'presentation') if isinstance(body.get('event_type', 'presentation'), str) else None,
                client_performance_ms=body.get('client_performance_ms') if finite(body.get('client_performance_ms')) else None,
                mapped_monotonic_ns=mapped, lower_bound_monotonic_ns=lower,
                server_received_monotonic_ns=received, tolerance_ns=tolerance,
                candidate_corrected_monotonic_ns=corrected,
                last_good_sync=copy.deepcopy(sync)), ns=received)
            raise ExperimentError(message)
        if not isinstance(body.get('client_event_id'), str) or not 1 <= len(body['client_event_id']) <= 100:
            reject('事件标识无效', 'invalid_event_id')
        if not finite(body.get('client_performance_ms')) or body['client_performance_ms'] < 0:
            reject('事件时间无效', 'invalid_client_time')
        if not sync:
            reject('事件缺少浏览器校时', 'missing_sync')
        mapped = int(body['client_performance_ms']*1e6+sync['offset_ns'])
        if not self.usable_sync(body['client_id'], received):
            if not self._pending_failure:
                self.audit_sync_expiry(received)
                self.schedule_finish('interrupted', '超过120秒未获得有效时钟同步')
            reject('有效时钟同步已过期，本轮已停止', 'sync_expired')
        if abs(mapped-received) > 5e9:
            reject('事件时钟偏差超过5秒，请重新同步', 'gross_clock_offset')
        if mapped < self.session['started_monotonic_ns']-int(sync['rtt_ms']*1e6)-1_000_000:
            reject('事件时间早于本轮开始', 'before_session_start')
        # Software clock mapping has finite RTT uncertainty. Never let it create
        # overlapping stages: only clamp within a bounded uncertainty window,
        # and retain the unadjusted time and correction in the event audit.
        corrected = min(received, max(lower, mapped))
        if lower > received or abs(corrected-mapped) > tolerance:
            reject('事件时间超出当前阶段，请重新同步时钟', 'outside_stage_bounds')
        body['_validated_event_ns'] = corrected
        body.pop('_timing_adjustment', None)
        if corrected != mapped:
            body['_timing_adjustment'] = dict(mapped_monotonic_ns=mapped,
                corrected_monotonic_ns=corrected, adjustment_ns=corrected-mapped,
                tolerance_ns=tolerance, reason='bounded_clock_uncertainty')
        if media:
            if not finite(body.get('media_position_ms')) or body['media_position_ms'] < 0:
                raise ExperimentError('媒体位置无效')
            if body.get('playback_rate', 1) != 1:
                raise ExperimentError('实验视频必须以原速播放')
        return corrected

    def validate_request(self, body, kind, payload):
        request = body.get('request_id')
        if not isinstance(request, str) or not 8 <= len(request) <= 100:
            raise ExperimentError('提交请求标识无效')
        key = (kind, request)
        if key in self.request_payloads and self.request_payloads[key] != payload:
            raise ExperimentError('同一请求标识不能用于不同答案')
        return key

    async def requested_plan(self, body, subject, rnd):
        return await asyncio.to_thread(plan_for, self.root, rnd, subject_id=subject,
            high_video_id=body.get('high_video_id'), low_video_id=body.get('low_video_id'),
            acquisition_mode=body.get('acquisition_mode', 'round'),
            makeup_video_id=body.get('makeup_video_id'), makeup_condition=body.get('makeup_condition'))

    async def action(self, name, body):
        cid = body.get('client_id', '')
        if not isinstance(cid, str) or not 8 <= len(cid) <= 100:
            raise ExperimentError('页面标识无效，请刷新登记页')
        if name == 'preflight':
            if self.recording:
                raise ExperimentError('采集期间不能更改计划')
            subject, rnd = self.identity(body)
            participant_name = validate_name(body.get('participant_name', ''))
            await self.refresh_catalog()
            if self.preflight_errors:
                raise ExperimentError('；'.join(self.preflight_errors))
            plan = await self.requested_plan(body, subject, rnd)
            return dict(plan=safe_plan(plan), plan_id=plan_fingerprint(subject, rnd, plan,
                participant_name=participant_name, settings=self.settings), sequence_group=group_for(subject),
                group_assignment=assignment_for(subject), previous_attempts=self.attempts(subject, rnd), errors=[])
        if name == 'browser_probe':
            probes, valid = body.get('videos', []), {}
            if not isinstance(probes, list):
                raise ExperimentError('浏览器素材检查格式无效')
            for probe in probes:
                if not isinstance(probe, dict):
                    continue
                known = next((v for v in self.catalog if v['video_id'] == probe.get('video_id')), None)
                duration = probe.get('duration_seconds')
                if known and probe.get('playable') is True and finite(duration) and duration > 0 and abs(duration-known['duration_seconds']) < 0.5:
                    valid[probe['video_id']] = dict(probe, checked_metadata={k: known.get(k) for k in
                        ('size_bytes', 'mtime_ns', 'ctime_ns', 'duration_seconds')})
            self.probes[cid] = valid
            if not valid:
                raise ExperimentError('浏览器素材检查未通过或材料尚未配置')
            return {}
        if name == 'sync':
            if any(not finite(body.get(k)) for k in ('client_midpoint_ms', 'server_monotonic_ns', 'rtt_ms')):
                raise ExperimentError('时钟同步数据无效')
            if body['client_midpoint_ms'] < 0 or body['rtt_ms'] < 0:
                raise ExperimentError('时钟同步数据无效')
            probe_count = body.get('probe_count', 1)
            selection = body.get('selection', 'single-sample')
            if (type(probe_count) is not int or not 1 <= probe_count <= CLOCK_SYNC_POLICY['probe_count']
                    or selection not in ('single-sample', 'minimum-rtt')
                    or (selection == 'single-sample' and probe_count != 1)):
                raise ExperimentError('时钟探测策略信息无效')
            candidate_offset = body['server_monotonic_ns']-body['client_midpoint_ms']*1e6
            if not finite(candidate_offset):
                raise ExperimentError('时钟映射数值无效')
            async with self.lock:
                now = self.clock()
                previous = self.syncs.get(cid)
                owner = self.recording and self.session['controller_id'] == cid
                reason = None
                if owner and not self.usable_sync(cid, now):
                    self.audit_sync_expiry(now)
                    reason = 'last_good_sync_expired'
                elif body['rtt_ms'] > CLOCK_SYNC_POLICY['max_rtt_ms']:
                    reason = 'rtt_above_limit'
                elif abs(body['server_monotonic_ns']-now) > 10e9:
                    reason = 'sample_timestamp_stale'
                if reason:
                    if owner:
                        self.event('CLOCK_SYNC_REJECTED', details=dict(reason=reason,
                            candidate=dict(probe_count=probe_count, selection=selection,
                                **{k: body[k] for k in ('client_midpoint_ms', 'server_monotonic_ns', 'rtt_ms')}),
                            candidate_offset_ns=candidate_offset,
                            retained_offset_ns=previous['offset_ns'] if previous else None,
                            last_good_age_seconds=(now-previous['updated_ns'])/1e9 if previous else None,
                            max_rtt_ms=CLOCK_SYNC_POLICY['max_rtt_ms'], max_age_seconds=CLOCK_SYNC_POLICY['max_age_seconds']), ns=now)
                        if reason == 'last_good_sync_expired':
                            await self.finish('interrupted', '超过120秒未获得有效时钟同步')
                    return dict(accepted=False, reason=reason, has_usable_sync=self.usable_sync(cid, now),
                        max_rtt_ms=CLOCK_SYNC_POLICY['max_rtt_ms'])
                self.syncs[cid] = dict(offset_ns=candidate_offset,
                    rtt_ms=body['rtt_ms'], updated_ns=now, probe_count=probe_count, selection=selection,
                    **{k: body[k] for k in ('client_midpoint_ms', 'server_monotonic_ns')})
                if owner:
                    self.event('CLOCK_SYNC', details=copy.deepcopy(self.syncs[cid]))
                return dict(accepted=True, has_usable_sync=True, max_rtt_ms=CLOCK_SYNC_POLICY['max_rtt_ms'])
        if name in ('connect', 'command'):
            if self.recording or (self.session and self.session['status'] == 'saving'):
                raise ExperimentError('采集期间不能更改设备状态')
            async with self.lock, self._device_lock:
                if self.recording or (self.session and self.session['status'] == 'saving'):
                    raise ExperimentError('采集期间不能更改设备状态')
                if name == 'connect':
                    was_connected = self.device_status == 'connected'
                    await self.device.connect()
                    if not was_connected and self.device_status == 'connected' and (self.simulate or self.settings['validations']['commands_verified']):
                        for command in self.settings['commands']:
                            await self.device.command(command)
                else:
                    command = body.get('command')
                    if command not in ('b', 'S', 'R', 'I'):
                        raise ExperimentError('不支持的设备命令')
                    await self.device.command(command)
            return {}
        async with self.lock:
            if name == 'start':
                return await self.start(body)
            if name == 'unload':
                if self.recording and body.get('client_id') == self.session['controller_id'] and body.get('session_id') == self.session['session_id']:
                    await self.finish('interrupted', '控制页面刷新或关闭')
                return {}
            self.control(body)
            if name == 'heartbeat':
                self.page_contact(cid)
                return {}
            if name == 'abort':
                if self.recording:
                    await self.finish('aborted', '被试主动中止本轮')
                return {}
            handlers = {'media': self.media, 'rating': self.rating, 'probe_onset': self.probe_onset,
                'question_onset': self.question_onset, 'quiz_answer': self.quiz_answer, 'rest_continue': self.rest_continue,
                'baseline_restart': self.baseline_restart, 'baseline_accept': self.baseline_accept}
            if name in handlers:
                return await handlers[name](body)
            raise ExperimentError('未知操作')

    async def start(self, body):
        cid, request_id = body['client_id'], body.get('request_id')
        if not isinstance(request_id, str) or not 8 <= len(request_id) <= 100:
            raise ExperimentError('开始请求标识无效')
        subject, rnd = self.identity(body)
        participant_name = validate_name(body.get('participant_name', ''))
        payload = (subject, participant_name, rnd, body.get('high_video_id'), body.get('low_video_id'), body.get('plan_id'),
                   body.get('acquisition_mode', 'round'), body.get('makeup_video_id'), body.get('makeup_condition'))
        request_key = (cid, request_id)
        if request_key in self.start_requests:
            previous = self.start_requests[request_key]
            if previous['payload'] != payload:
                raise ExperimentError('重复开始请求与原计划不一致')
            return {'session_id': previous['session_id']}
        if self.recording or (self.session and self.session['status'] == 'saving'):
            raise ExperimentError('已有会话正在采集或保存')
        if self.readiness_errors():
            raise ExperimentError('；'.join(self.readiness_errors()))
        if body.get('audio_confirmed') is not True:
            raise ExperimentError('请确认视频声音可听见且音量合适')
        if not self.usable_sync(cid):
            raise ExperimentError('请先完成浏览器时钟同步')
        prior = self.attempts(subject, rnd)
        acquisition_mode = body.get('acquisition_mode', 'round')
        if (acquisition_mode == 'round' and any(p['status'] == 'completed'
                and p['acquisition_mode'] == 'round' for p in prior) and body.get('confirm_retry') is not True):
            raise ExperimentError('本轮已有完成记录，请确认重采；新记录不会覆盖原记录')
        plan = await self.requested_plan(body, subject, rnd)
        plan_id = plan_fingerprint(subject, rnd, plan, participant_name=participant_name, settings=self.settings)
        if body.get('plan_id') != plan_id:
            raise ExperimentError('计划或素材已变化，请重新检查计划')
        for item in plan:
            video = item['video']
            probe = self.probes.get(cid, {}).get(video['video_id'])
            if not probe:
                raise ExperimentError('请先完成本轮两个视频的浏览器播放检查')
            if any(video.get(k) != probe['checked_metadata'].get(k) for k in
                   ('size_bytes', 'mtime_ns', 'ctime_ns', 'duration_seconds')):
                raise ExperimentError('素材在浏览器检查后已变化，请重新检查')
        if self.readiness_errors():
            raise ExperimentError('准备素材期间设备状态变化，请重新检查')
        with tempfile.TemporaryFile(dir=self.data_root) as probe:
            probe.write(b'write-test')
            probe.flush()
        session_id = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S')+'_'+uuid.uuid4().hex[:12]
        blocks, trials = [], []
        for index, item in enumerate(plan):
            block = copy.deepcopy(item)
            block.update(block_id=f'{session_id}_b{index+1}', baseline_completed=False,
                quiz_completed=False, completed=False, quiz_answers={}, trials=[])
            for seg in block['segments']:
                n = seg['segment_index']
                trial = dict(trial_id=f'{session_id}_b{index+1}_t{n:02}', block_id=block['block_id'],
                    block_order=index+1, condition=block['condition'], video_id=block['video']['video_id'],
                    segment_index=n, trial_order_in_round=index*10+n, planned_start_seconds=seg['start_seconds'],
                    planned_end_seconds=seg['end_seconds'], started=False, completed=False,
                    rating_submitted=False, played_seconds=0.0, playing_since_ns=None, stall_since_ns=None,
                    last_progress_ns=None, last_media_event_ns=None, actual_start_position_ms=None, actual_end_position_ms=None)
                block['trials'].append(trial)
                trials.append(trial)
            blocks.append(block)
        directory = self.data_root/f'sub_{subject}'/f'round_{rnd:02}'/session_id
        now, snap = self.clock(), copy.deepcopy(self.settings)
        snap.update(schema_version=DATA_SCHEMA_VERSION, experiment_protocol_id=EXPERIMENT_PROTOCOL_ID,
            questions_per_block=QUESTIONS_PER_BLOCK, questions_per_round=len(blocks)*QUESTIONS_PER_BLOCK,
            acquisition_mode=acquisition_mode, makeup_video_id=body.get('makeup_video_id') if acquisition_mode == 'single_video_makeup' else None,
            makeup_condition=body.get('makeup_condition') if acquisition_mode == 'single_video_makeup' else None,
            session_id=session_id, subject_id=subject, participant_name=participant_name, round=rnd,
            sequence_group=group_for(subject), group_assignment=assignment_for(subject),
            high_video_id=next((b['video']['video_id'] for b in blocks if b['condition'] == 'H'), None),
            low_video_id=next((b['video']['video_id'] for b in blocks if b['condition'] == 'L'), None), plan_id=plan_id,
            plan=copy.deepcopy(plan), plan_settings=copy.deepcopy(self.settings), attempt_number=len(prior)+1,
            retry_of_session_id=prior[-1]['session_id'] if prior and acquisition_mode == 'round' else None, software_version=__version__,
            python_version=platform.python_version(), platform=platform.platform(),
            dependency_versions={n: importlib.metadata.version(n) for n in ('tornado', 'bleak')},
            mode=self.mode, session_status='recording', blocks=copy.deepcopy(blocks), trials=copy.deepcopy(trials),
            audio_confirmed=True, second_round_notice_shown=rnd == 2, clock_sync=copy.deepcopy(self.syncs[cid]),
            started_at_utc=self.utc(now), started_at_local=self.local_time(now), test_date=self.local_time(now)[:10],
            timezone='Asia/Shanghai', utc_offset='+08:00', started_monotonic_ns=now, current_stage='baseline',
            timing={'method': 'browser RTT midpoint mapped to process monotonic clock', 'intervals': '[start,end)',
                    'host_clock': copy.deepcopy(self.clock_metadata),
                    'clock_sync_policy': copy.deepcopy(CLOCK_SYNC_POLICY),
                    'sample_times': 'host receipt, not device sample time',
                    'limitation': 'software markers; physical display timing unverified'},
            files=['eeg_raw.csv', 'labels.csv', 'config.json'])
        self.recorder = Recorder(directory, snap, self.writer_error, self.settings['queue_max_items'], self.settings['queue_max_age_seconds'])
        await asyncio.to_thread(self.recorder.initialize)
        now = self.clock()
        self.parser.reset()
        self.quality.reset(now)
        self._wave.clear()
        self.row_index = self.notification_id = 0
        self.seen_events, self.presented_probes, self.presented_questions = set(), set(), set()
        self.ratings, self.answers, self.request_payloads = {}, {}, {}
        self.baseline_requests = {}
        self.last_quality_ns = self.last_heartbeat_ns = now
        self._pending_failure, self._failure_totals = False, None
        self.session = dict(session_id=session_id, subject_id=subject, participant_name=participant_name,
            round=rnd, sequence_group=group_for(subject), group_assignment=assignment_for(subject), controller_id=cid,
            experiment_protocol_id=EXPERIMENT_PROTOCOL_ID, plan_id=plan_id, status='recording', stage='',
            acquisition_mode=acquisition_mode,
            blocks=blocks, trials=trials, block_index=0, trial_index=0, current_block=None, current_trial=None,
            question_index=0, rest_id=None, rest=None, current_baseline_attempt=None,
            started_monotonic_ns=now, started_at_utc=self.utc(now),
            output_directory=str(directory), files=snap['files'], reason='')
        self.recorder.snapshot.update(started_monotonic_ns=now, started_at_utc=self.utc(now),
            started_at_local=self.local_time(now), test_date=self.local_time(now)[:10])
        self.start_requests[request_key] = {'session_id': session_id, 'payload': payload}
        self.event('SESSION_START', ns=now)
        self.event('SELECTION_CONFIRMED', details={'high_video_id': snap['high_video_id'], 'low_video_id': snap['low_video_id'],
            'acquisition_mode': acquisition_mode, 'makeup_video_id': snap['makeup_video_id'],
            'makeup_condition': snap['makeup_condition'],
            'participant_name': participant_name, 'sequence_group': group_for(subject), 'second_round_notice_shown': rnd == 2}, ns=now)
        self.event('PLAN_CONFIRMED', details={'plan_id': plan_id, 'experiment_protocol_id': EXPERIMENT_PROTOCOL_ID,
            'group_assignment': assignment_for(subject)}, ns=now)
        self.begin_block(0, now)
        await self.durable()
        if self.device_status != 'connected' and self.recording:
            await self.finish('interrupted', '文件初始化期间设备断开')
        return {'session_id': session_id}

    def begin_block(self, index, now=None):
        now, s = self.clock() if now is None else now, self.session
        self.end_stage(ns=now)
        s.update(block_index=index, current_block=s['blocks'][index], current_trial=None, question_index=0)
        self.event('BLOCK_START', ns=now)
        s['current_block'].update(baseline_attempts=[], accepted_baseline_attempt_id=None)
        self.begin_baseline(now)

    def begin_baseline(self, now=None):
        now, s = self.clock() if now is None else now, self.session
        block = s['current_block']
        s['current_trial'] = None
        attempt = dict(baseline_attempt_id=str(uuid.uuid4()), attempt_number=len(block['baseline_attempts'])+1,
            status='collecting', started_monotonic_ns=now, ended_monotonic_ns=None,
            start_sample_row_index=self.row_index, end_sample_row_index_exclusive=None,
            planned_duration_seconds=30, duration_seconds=None, end_reason=None,
            warning_history=[], quality_summary=None)
        block['baseline_attempts'].append(attempt)
        s['current_baseline_attempt'] = attempt
        s['baseline_end_ns'] = now+30_000_000_000
        self._wave.clear()
        self.baseline_signal_quality.reset(now)
        self._baseline_epoch = None
        self.stage('baseline', ns=now)
        self.event('BASELINE_START', details={**copy.deepcopy(attempt), 'eyes_open': True,
            'planned_end_monotonic_ns': s['baseline_end_ns']}, ns=now)
        self.update_snapshot()

    def baseline_quality_snapshot(self, now):
        attempt = self.session.get('current_baseline_attempt')
        if attempt:
            now = min(now, attempt['started_monotonic_ns']+30_000_000_000)
        result = self.baseline_signal_quality.snapshot(now)
        if attempt and attempt['status'] == 'collecting':
            history = attempt['warning_history']
            for channel in result.get('channels', []):
                for warning in channel.get('warnings', []):
                    found = next((item for item in history if item['channel'] == channel['channel']
                                  and item['code'] == warning['code']), None)
                    if found:
                        found.update(last_seen_monotonic_ns=now, observations=found['observations']+1)
                    else:
                        history.append(dict(channel=channel['channel'], code=warning['code'], message=warning['message'],
                            first_seen_monotonic_ns=now, last_seen_monotonic_ns=now,
                            elapsed_seconds=(now-attempt['started_monotonic_ns'])/1e9, observations=1))
        return result

    def end_baseline_attempt(self, status, reason, now=None):
        now, s = self.clock() if now is None else now, self.session
        attempt = s.get('current_baseline_attempt')
        if not attempt or attempt['status'] != 'collecting':
            return
        summary = copy.deepcopy(self.baseline_quality_snapshot(now))
        for previous in attempt['warning_history']:
            channel = next((ch for ch in summary.get('channels', []) if ch['channel'] == previous['channel']), None)
            if channel is not None and not any(w['code'] == previous['code'] for w in channel.get('warnings', [])):
                channel.setdefault('warnings', []).append(dict(code=previous['code'], message=previous['message'], observed_earlier=True))
        if attempt['warning_history'] and summary.get('status') not in ('unavailable', 'warming_up'):
            summary['status'] = 'warning'
        attempt.update(status=status, ended_monotonic_ns=now, end_sample_row_index_exclusive=self.row_index,
            duration_seconds=(now-attempt['started_monotonic_ns'])/1e9, end_reason=reason, quality_summary=summary)
        if status == 'completed':
            attempt['qc'] = review_baseline(self._wave, self.settings, summary)
        self.event('BASELINE_END', details=copy.deepcopy(attempt), ns=now)

    def complete_baseline(self):
        s = self.session
        if s['stage'] != 'baseline':
            return
        deadline = s['baseline_end_ns']
        self.end_baseline_attempt('completed', 'timer_elapsed', deadline)
        self.stage('baseline_review', ns=deadline)
        self.update_snapshot()

    def baseline_request(self, body, kind):
        self.require_recording()
        reason = body.get('reason', '')
        if not isinstance(reason, str) or len(reason) > 500 or (kind == 'baseline_restart' and not reason.strip()):
            raise ExperimentError('请填写不超过500字的静息重做原因')
        payload = (body.get('block_id'), body.get('baseline_attempt_id'), reason.strip())
        key = self.validate_request(body, kind, payload)
        if key in self.baseline_requests:
            return key, payload, copy.deepcopy(self.baseline_requests[key])
        self.validate_current(body)
        attempt = self.session.get('current_baseline_attempt')
        if not attempt or body.get('baseline_attempt_id') != attempt['baseline_attempt_id']:
            raise ExperimentError('静息尝试已变化，请使用当前页面操作')
        return key, payload, None

    async def baseline_restart(self, body):
        key, payload, previous = self.baseline_request(body, 'baseline_restart')
        if previous is not None:
            return previous
        s, now = self.session, self.clock()
        if s['stage'] not in ('baseline', 'baseline_review'):
            raise ExperimentError('只有静息采集或静息确认阶段可以重做')
        old = s['current_baseline_attempt']
        self.end_baseline_attempt('superseded', 'manual_restart', now)
        old.update(status='superseded', superseded_at_monotonic_ns=now, restart_reason=payload[2])
        self.event('BASELINE_RESTART', details=dict(baseline_attempt_id=old['baseline_attempt_id'],
            reason=payload[2], request_id=body['request_id']), ns=now)
        self.end_stage(ns=now)
        self.begin_baseline(now)
        result = {'baseline_attempt_id': s['current_baseline_attempt']['baseline_attempt_id']}
        self.request_payloads[key] = payload
        self.baseline_requests[key] = result
        await self.durable()
        return result

    async def baseline_accept(self, body):
        key, payload, previous = self.baseline_request(body, 'baseline_accept')
        if previous is not None:
            return previous
        s, now = self.session, self.clock()
        attempt = s['current_baseline_attempt']
        if s['stage'] != 'baseline_review' or attempt['status'] != 'completed' or attempt['duration_seconds'] < 30:
            raise ExperimentError('请完成30秒静息后再确认开始视频')
        attempt.update(status='accepted', accepted_at_monotonic_ns=now, acceptance_reason=payload[2])
        s['current_block'].update(baseline_completed=True,
            accepted_baseline_attempt_id=attempt['baseline_attempt_id'],
            baseline_started_ns=attempt['started_monotonic_ns'], baseline_ended_ns=attempt['ended_monotonic_ns'])
        self.event('BASELINE_ACCEPTED', details=dict(baseline_attempt_id=attempt['baseline_attempt_id'],
            request_id=body['request_id'], reason=payload[2], warning_history=copy.deepcopy(attempt['warning_history'])), ns=now)
        result = {'baseline_attempt_id': attempt['baseline_attempt_id'], 'accepted': True}
        self.request_payloads[key] = payload
        self.baseline_requests[key] = result
        self.begin_trial(0)
        await self.durable()
        return result

    def begin_trial(self, index, resume_ms=None):
        s = self.session
        self.end_stage()
        trial = s['current_block']['trials'][index]
        s.update(current_trial=trial, trial_index=s['block_index']*10+index)
        trial['resume_position_ms'] = trial['planned_start_seconds']*1000 if resume_ms is None else resume_ms
        self.stage('video_ready')

    def validate_current(self, body, trial=False):
        block = self.session.get('current_block')
        if not block or body.get('block_id') != block['block_id']:
            raise ExperimentError('操作不属于当前视频')
        current = self.session.get('current_trial')
        if trial and (not current or body.get('trial_id') != current['trial_id']):
            raise ExperimentError('操作不属于当前片段')
        return block, current

    async def media(self, body):
        self.require_recording()
        key = body.get('client_event_id')
        if key in self.seen_events:
            return {}
        block, trial = self.validate_current(body, trial=True)
        mapped = self.validate_event_time(body, media=True, minimum_ns=trial['last_media_event_ns'])
        kind = body.get('event_type')
        if kind not in ('playing', 'waiting', 'pause', 'ended', 'error', 'boundary', 'progress'):
            raise ExperimentError('媒体事件类型无效')
        if trial['completed']:
            raise ExperimentError('该片段已结束')
        if trial['last_media_event_ns'] is not None and mapped < trial['last_media_event_ns']:
            raise ExperimentError('媒体事件时间倒序')
        pos = body['media_position_ms']/1000
        if pos > block['video']['duration_seconds']+0.5:
            raise ExperimentError('媒体位置超过视频长度')
        if kind == 'playing':
            if self.session['stage'] not in ('video_ready', 'video_buffering', 'video_playing'):
                raise ExperimentError('当前阶段不能播放视频')
            expected = trial['resume_position_ms']/1000 if not trial['started'] else trial.get('last_position_seconds', pos)
            if abs(pos-expected) > 0.1:
                raise ExperimentError('视频未从正确暂停位置继续')
            if not trial['started']:
                trial.update(started=True, actual_start_position_ms=body['media_position_ms'])
                self.event('TRIAL_START', client=body, fields={'planned_media_position_ms': trial['planned_start_seconds']*1000})
            if trial['playing_since_ns'] is None:
                trial['playing_since_ns'] = mapped
                self.stage('video_playing', client=body)
                self.event('VIDEO_PLAYING', client=body)
            trial['stall_since_ns'], trial['last_progress_ns'] = None, self.clock()
        elif kind in ('boundary', 'ended'):
            if not trial['started'] or self.session['stage'] not in ('video_playing', 'video_buffering'):
                raise ExperimentError('当前片段尚未实际播放')
            end = trial['planned_end_seconds']
            if (kind == 'ended') != (trial['segment_index'] == 10):
                raise ExperimentError('仅最后一个片段可结束视频')
            if pos < end-0.1:
                raise ExperimentError('尚未播放到片段边界')
            if abs(pos-end) > self.settings.get('max_boundary_error_seconds', 1.0):
                self.event('BOUNDARY_OVERRUN', client=body, details={'target_seconds': end, 'actual_seconds': pos})
                await self.finish('interrupted', '视频超过片段边界，请保留记录并重采')
                return {}
            played = trial['played_seconds']+((mapped-trial['playing_since_ns'])/1e9 if trial['playing_since_ns'] is not None else 0)
            if played < pos-trial['actual_start_position_ms']/1000-0.75:
                raise ExperimentError('片段实际播放时间不足，不能跳过内容')
            trial.update(played_seconds=played, playing_since_ns=None, stall_since_ns=None,
                completed=True, actual_end_position_ms=body['media_position_ms'])
            fields = {'planned_media_position_ms': end*1000, 'boundary_error_ms': body['media_position_ms']-end*1000}
            self.event('VIDEO_ENDED' if kind == 'ended' else 'VIDEO_PAUSED', client=body,
                details={'reason': 'video_end' if kind == 'ended' else 'planned_probe'}, fields=fields)
            self.event('TRIAL_END', client=body, fields=fields)
            self.stage('probe', client=body)
            trial['probe_ready_ns'] = mapped
        elif kind in ('waiting', 'pause', 'error'):
            if self.session['stage'] not in ('video_ready', 'video_playing', 'video_buffering'):
                raise ExperimentError('当前不是可报告播放异常的阶段')
            if trial['playing_since_ns'] is not None:
                trial['played_seconds'] += (mapped-trial['playing_since_ns'])/1e9
                trial['playing_since_ns'] = None
            self.event({'waiting': 'VIDEO_WAITING', 'pause': 'VIDEO_PAUSED', 'error': 'VIDEO_ERROR'}[kind],
                client=body, details={'reason': 'unplanned', 'message': str(body.get('message', ''))[:500]})
            if kind == 'error':
                await self.finish('interrupted', '视频播放失败')
            else:
                if trial['stall_since_ns'] is None:
                    trial['stall_since_ns'] = self.clock()
                self.stage('video_buffering', client=body)
        elif kind == 'progress':
            if self.session['stage'] != 'video_playing' or trial['playing_since_ns'] is None:
                raise ExperimentError('当前没有实际播放')
            previous_pos, previous_ns = trial.get('last_position_seconds', pos), trial.get('last_media_event_ns')
            if pos < previous_pos-0.1 or (previous_ns is not None and pos-previous_pos > (mapped-previous_ns)/1e9+0.75):
                self.event('VIDEO_SEEK_DETECTED', client=body)
                await self.finish('interrupted', '检测到跳转或异常播放速度')
                return {}
            if pos > trial['planned_end_seconds']+self.settings.get('max_boundary_error_seconds', 1.0):
                self.event('BOUNDARY_OVERRUN', client=body)
                await self.finish('interrupted', '视频未在预定片段边界暂停')
                return {}
            if pos > previous_pos+0.005:
                trial['last_progress_ns'] = self.clock()
        trial['last_position_seconds'], trial['last_media_event_ns'] = pos, mapped
        self.seen_events.add(key)
        return {}

    async def probe_onset(self, body):
        self.require_recording()
        _, trial = self.validate_current(body, trial=True)
        if trial['trial_id'] in self.presented_probes:
            return {}
        if self.session['stage'] != 'probe':
            raise ExperimentError('当前未进入自评弹窗')
        self.validate_event_time(body, minimum_ns=trial['probe_ready_ns'])
        self.event('PROBE_ONSET', client=body)
        self.presented_probes.add(trial['trial_id'])
        return {}

    async def rating(self, body):
        trial_id, values = body.get('trial_id'), (body.get('attention_score'), body.get('effort_score'))
        payload = (body.get('block_id'), trial_id, *values)
        request_key = self.validate_request(body, 'rating', payload)
        if trial_id in self.ratings:
            if self.ratings[trial_id] != values:
                raise ExperimentError('该自评已提交，不能更改')
            return {}
        self.require_recording()
        _, trial = self.validate_current(body, trial=True)
        if self.session['stage'] != 'probe' or trial_id not in self.presented_probes:
            raise ExperimentError('自评尚未呈现')
        if any(type(v) is not int or not 1 <= v <= 7 for v in values):
            raise ExperimentError('注意力和心理努力都必须选择1–7整数')
        self.event('RATING_SUBMITTED', scores={'attention_score': values[0], 'effort_score': values[1]},
            details={'request_id': body['request_id']})
        await self.durable()
        self.ratings[trial_id], self.request_payloads[request_key], trial['rating_submitted'] = values, payload, True
        if trial['segment_index'] < 10:
            self.begin_trial(trial['segment_index'], trial['actual_end_position_ms'])
        else:
            self.end_stage()
            self.session.update(current_trial=None, question_index=0)
            self.stage('quiz')
            self.session['question_ready_ns'] = self.clock()
            self.event('QUIZ_START', details={'quiz_version': self.session['current_block']['quiz']['quiz_version']})
        self.update_snapshot()
        await self.durable()
        return {}

    async def question_onset(self, body):
        self.require_recording()
        block, _ = self.validate_current(body)
        if self.session['stage'] != 'quiz':
            raise ExperimentError('当前未进入课后题')
        question = block['quiz']['questions'][self.session['question_index']]
        if body.get('question_id') != question['question_id']:
            raise ExperimentError('题目不属于当前步骤')
        key = (block['block_id'], question['question_id'])
        if key in self.presented_questions:
            return {}
        self.validate_event_time(body, minimum_ns=self.session.get('question_ready_ns'))
        self.event('QUESTION_ONSET', client=body, fields={'question_id': question['question_id']},
            details={'quiz_version': block['quiz']['quiz_version'], 'option_order': [o['id'] for o in question['options']]})
        self.presented_questions.add(key)
        return {}

    async def quiz_answer(self, body):
        answer_key, option = (body.get('block_id'), body.get('question_id')), body.get('response_option_id')
        payload = (*answer_key, option)
        request_key = self.validate_request(body, 'quiz_answer', payload)
        if answer_key in self.answers:
            if self.answers[answer_key] != option:
                raise ExperimentError('该题已提交，不能修改')
            return {}
        self.require_recording()
        block, _ = self.validate_current(body)
        if self.session['stage'] != 'quiz':
            raise ExperimentError('当前不是课后题阶段')
        question = block['quiz']['questions'][self.session['question_index']]
        if body.get('question_id') != question['question_id'] or answer_key not in self.presented_questions:
            raise ExperimentError('当前题目尚未呈现')
        if option not in [o['id'] for o in question['options']]:
            raise ExperimentError('请选择一个有效选项')
        self.event('QUIZ_ANSWER_SUBMITTED', fields={'question_id': question['question_id'],
            'response_option_id': option, 'correct_option_id': question['correct_option_id'],
            'is_correct': option == question['correct_option_id']},
            details={'request_id': body['request_id'], 'quiz_version': block['quiz']['quiz_version']})
        await self.durable()
        self.answers[answer_key], self.request_payloads[request_key] = option, payload
        block['quiz_answers'][question['question_id']] = option
        if self.session['question_index'] < QUESTIONS_PER_BLOCK - 1:
            self.session['question_index'] += 1
            self.session['question_ready_ns'] = self.clock()
        else:
            block['quiz_completed'], block['completed'] = True, True
            self.event('QUIZ_END', details={'answered_count': QUESTIONS_PER_BLOCK})
            self.event('BLOCK_END')
            if self.session['block_index'] < len(self.session['blocks']) - 1:
                self.begin_rest()
            else:
                self.update_snapshot()
                await self.finish('completed', '')
                return {}
        self.update_snapshot()
        await self.durable()
        return {}

    def begin_rest(self):
        now, s = self.clock(), self.session
        rest_id = f"{s['session_id']}_rest"
        s.update(current_trial=None, rest_id=rest_id, rest_end_ns=now+int(self.settings.get('inter_video_rest_seconds', 180)*1e9))
        s['rest'] = dict(rest_id=rest_id, started_monotonic_ns=now,
            planned_seconds=self.settings.get('inter_video_rest_seconds', 180), ended_monotonic_ns=None,
            duration_seconds=None, end_reason=None)
        self.stage('inter_video_rest', ns=now)
        self.event('REST_START', details=copy.deepcopy(s['rest']), ns=now)

    async def rest_continue(self, body):
        self.require_recording()
        s = self.session
        if body.get('rest_id') != s.get('rest_id'):
            raise ExperimentError('休息标识不匹配')
        self.validate_request(body, 'rest_continue', (s['rest_id'],))
        if s.get('rest') and s['rest']['ended_monotonic_ns'] is not None:
            return {}
        if s['stage'] != 'inter_video_rest':
            raise ExperimentError('当前不在视频间休息')
        self.end_rest('participant_continue')
        await self.durable()
        return {}

    def end_rest(self, reason):
        s, now = self.session, self.clock()
        if s['stage'] != 'inter_video_rest' or s['rest']['ended_monotonic_ns'] is not None:
            return
        s['rest'].update(ended_monotonic_ns=now, duration_seconds=(now-s['rest']['started_monotonic_ns'])/1e9, end_reason=reason)
        self.event('REST_END', details=copy.deepcopy(s['rest']), ns=now)
        self.begin_block(1, now)

    async def tick(self):
        if not self.recording:
            return
        async with self.lock:
            if not self.recording or self._pending_failure:
                return
            now, s = self.clock(), self.session
            quality = self.quality.snapshot(now)
            page_timeout = self.settings['page_heartbeat_seconds']
            if now-self.last_heartbeat_ns > page_timeout*1e9:
                reason = f'控制页面失联：超过 {page_timeout} 秒未收到页面心跳或 WebSocket 应答'
                if s['stage'] in ('video_playing', 'video_buffering'):
                    buffering = s['stage'] == 'video_buffering'
                    trial = s['current_trial']
                    since = trial['stall_since_ns' if buffering else 'last_progress_ns']
                    video_timeout = self.settings['video_timeout_seconds']
                    if since is not None and now-since > video_timeout*1e9:
                        detail = '视频暂停或缓冲' if buffering else '视频进度未更新'
                        await self.finish('interrupted', f'{reason}，且{detail}超过 {video_timeout} 秒')
                        return
                else:
                    await self.finish('interrupted', reason)
                    return
            if not self.usable_sync(s['controller_id'], now):
                self.audit_sync_expiry(now)
                await self.finish('interrupted', '超过120秒未获得有效时钟同步')
                return
            previous = self.quality.last_frame_monotonic_ns
            anchor = previous if previous is not None else s['started_monotonic_ns']
            if now-anchor > self.settings['data_interrupt_seconds']*1e9:
                self.event('DATA_TIMEOUT')
                self.event('DATA_GAP', details={'unknown_missing': True, 'last_received_monotonic_ns': previous})
                self.parser.reset()
                self.quality.new_epoch('data_timeout', now)
                await self.finish('interrupted', '脑电数据流中断')
                return
            if s['stage'] == 'baseline' and now >= s['baseline_end_ns']:
                self.complete_baseline()
            if now-self.last_quality_ns >= 1e9:
                quality['signal_quality'] = self.signal_quality.snapshot(now)
                if s['stage'] == 'baseline':
                    quality['baseline_attempt_id'] = s['current_baseline_attempt']['baseline_attempt_id']
                    quality['baseline_signal_quality'] = self.baseline_quality_snapshot(now)
                self.event('QUALITY_SNAPSHOT', details=quality)
                self.last_quality_ns = now
            if s['stage'] == 'inter_video_rest' and now >= s['rest_end_ns']:
                self.end_rest('timer_elapsed')

    async def finish(self, status, reason):
        s = self.session
        if not s or s['status'] != 'recording':
            return
        self.end_baseline_attempt('interrupted', reason)
        if s.get('current_baseline_attempt') and s['current_baseline_attempt']['status'] == 'completed':
            s['current_baseline_attempt'].update(status='unaccepted', termination_reason=reason)
        self.event('QUALITY_SNAPSHOT', details={**self.quality.snapshot(self.clock()),
            'signal_quality': self.signal_quality.snapshot(self.clock())})
        self.event('STAGE_END', details={'reason': reason, 'status': status})
        if status != 'completed':
            self.event({'aborted': 'SESSION_ABORTED', 'interrupted': 'SESSION_INTERRUPTED', 'save_failed': 'SAVE_ERROR'}[status],
                details={'reason': reason})
        self.event('SESSION_END', details={'status': status, 'reason': reason})
        s['status'], s['reason'] = 'saving', reason
        self._wave.clear()
        snapshot = copy.deepcopy(self.recorder.snapshot)
        snapshot.update(session_status=status, ended_at_utc=self.utc(), ended_at_local=self.local_time(),
            ended_monotonic_ns=self.clock(), termination_reason=reason, current_stage=s['stage'],
            blocks=copy.deepcopy(s['blocks']), trials=copy.deepcopy(s['trials']), rest=copy.deepcopy(s.get('rest')),
            summary={**(self._failure_totals or self.quality.totals), 'actual_rows': self.row_index,
                'questionnaires_submitted': len(self.ratings), 'quiz_answers_submitted': len(self.answers),
                'blocks_completed': sum(b['completed'] for b in s['blocks']),
                'baselines_completed': sum(b['baseline_completed'] for b in s['blocks']), 'files': s['files']})
        try:
            result = await asyncio.to_thread(self.recorder.finish, snapshot, status == 'completed')
            s['status'], s['reason'] = result['session_status'], result.get('termination_reason', '')
        except Exception as exc:
            s['status'], s['reason'] = 'save_failed', '保存收尾失败：'+str(exc)
        s['summary'] = snapshot['summary']

    async def close(self):
        async with self.lock:
            if self.recording:
                await self.finish('interrupted', '采集服务关闭')
        await self.device.disconnect()
