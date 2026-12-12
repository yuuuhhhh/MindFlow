"""Bounded, dedicated disk writer. Session directories contain exactly three files."""
from __future__ import annotations

import csv
import json
import logging
import math
import os
import queue
import threading
import time
from pathlib import Path
from typing import Callable

from app.configuration import (EXPERIMENT_PROTOCOL_ID, DATA_SCHEMA_VERSION, TRIALS_PER_ROUND, QUESTIONS_PER_BLOCK, QUESTIONS_PER_ROUND,
                               plan_fingerprint, assignment_for, group_assignment,
                               validate_subject, validate_name)

EEG_FIELDS = ['session_id', 'subject_id', 'round', 'sample_row_index', 'stream_epoch_id', 'notification_id',
              'frame_in_notification', 'device_seq', 'received_at_utc',
              'received_monotonic_ns', 'elapsed_ms', 'channel_0_raw', 'channel_1_raw',
              'channel_0_uv', 'channel_1_uv', 'frame_status', 'original_frame_hex',
              'stage', 'block_id', 'baseline_attempt_id']
LABEL_FIELDS = ['session_id', 'subject_id', 'round', 'sequence_group',
                'event_id', 'event_type', 'event_time_utc', 'event_monotonic_ns',
                'elapsed_ms', 'server_received_monotonic_ns', 'client_event_id', 'request_id',
                'client_performance_ms', 'sync_uncertainty_ms', 'last_sample_row_index',
                'stream_epoch_id', 'stage', 'block_id', 'block_order', 'condition',
                'video_id', 'trial_id', 'segment_index', 'trial_order_in_round',
                'planned_media_position_ms', 'media_position_ms', 'boundary_error_ms',
                'attention_score', 'effort_score', 'question_id', 'response_option_id',
                'correct_option_id', 'is_correct', 'details_json']


def atomic_json(path: Path, value: dict):
    """Keep the previous file intact until replace, tolerating brief file locks."""
    temp = path.with_suffix('.json.tmp')
    with temp.open('w', encoding='utf-8', newline='\n') as f:
        json.dump(value, f, ensure_ascii=False, indent=2, allow_nan=False)
        f.write('\n')
        f.flush()
        os.fsync(f.fileno())
    retry_delays = (0.05, 0.1, 0.2, 0.4)
    for attempt in range(len(retry_delays) + 1):
        try:
            os.replace(temp, path)
            return
        except PermissionError:
            # Windows scanners/readers can briefly deny replacement. Retain the
            # complete tmp file and surface a persistent error after four retries.
            if attempt == len(retry_delays):
                raise
            time.sleep(retry_delays[attempt])


class Recorder:
    def __init__(self, directory: Path, snapshot: dict, on_error: Callable,
                 max_items: int = 20000, max_age_seconds: float = 10):
        self.directory = directory
        self.snapshot = snapshot
        self.on_error = on_error
        self.queue = queue.Queue(maxsize=max_items)
        self.max_age_seconds = max_age_seconds
        self.error = None
        self.closed = False
        self.row_count = 0
        self.event_count = 0
        self.events = []
        self.pending_since = None
        self._thread = None
        self._handles = []

    def initialize(self):
        self.directory.mkdir(parents=True, exist_ok=False)
        try:
            atomic_json(self.directory / 'config.json', self.snapshot)
            self._eeg = (self.directory / 'eeg_raw.csv').open('x', encoding='utf-8', newline='')
            self._handles.append(self._eeg)
            self._labels = (self.directory / 'labels.csv').open('x', encoding='utf-8', newline='')
            self._handles.append(self._labels)
            self._ew = csv.DictWriter(self._eeg, fieldnames=EEG_FIELDS, extrasaction='ignore')
            self._lw = csv.DictWriter(self._labels, fieldnames=LABEL_FIELDS, extrasaction='ignore')
            self._ew.writeheader()
            self._lw.writeheader()
            self._flush()
            self._thread = threading.Thread(target=self._run, name='eeg-disk-writer', daemon=True)
            self._thread.start()
        except Exception as exc:
            for f in self._handles:
                f.close()
            self.snapshot.update(session_status='save_failed', termination_reason=str(exc))
            try:
                atomic_json(self.directory / 'config.json', self.snapshot)
            except OSError:
                pass
            raise

    def _fail(self, exc):
        if self.error is None:
            self.error = str(exc)
            self.on_error(self.error)

    def submit(self, kind: str, row: dict | None = None):
        if self.closed or self.error:
            raise OSError(self.error or '记录器已经关闭')
        try:
            self.queue.put_nowait((time.monotonic(), kind, row))
        except queue.Full as exc:
            self._fail('写入队列已满，已停止本轮采集')
            raise OSError(self.error) from exc

    def _flush(self, *, sync=True):
        for f in self._handles:
            f.flush()
        if sync:
            started = time.monotonic()
            for f in self._handles:
                os.fsync(f.fileno())
            elapsed = time.monotonic() - started
            if elapsed >= 1:
                logging.warning('EEG 磁盘同步耗时 %.2f 秒；待写队列 %d 条', elapsed, self.queue.qsize())

    def _run(self):
        last_flush = time.monotonic()
        last_sync = last_flush
        sync_interval_seconds = 5
        try:
            while True:
                try:
                    queued_at, kind, row = self.queue.get(timeout=0.2)
                except queue.Empty:
                    now = time.monotonic()
                    if now - last_sync >= sync_interval_seconds:
                        self._flush()
                        last_flush = last_sync = time.monotonic()
                    elif now - last_flush >= 1:
                        self._flush(sync=False)
                        last_flush = time.monotonic()
                    continue
                queue_age = time.monotonic() - queued_at
                if queue_age > self.max_age_seconds:
                    self._fail(f'写入队列持续积压，数据保存未能跟上采集（等待 {queue_age:.1f} 秒，待写 {self.queue.qsize()} 条）')
                if kind == 'close':
                    break
                if kind == 'eeg':
                    self._ew.writerow(row)
                    self.row_count += 1
                elif kind == 'event':
                    self._lw.writerow(row)
                    self.events.append((row['event_type'], row.get('trial_id')))
                    self.event_count += 1
                elif kind == 'barrier':
                    self._flush()
                    row['signal'].set()
                elif kind == 'snapshot':
                    atomic_json(self.directory / 'config.json', row)
                now = time.monotonic()
                if kind == 'flush' or now - last_sync >= sync_interval_seconds:
                    self._flush()
                    last_flush = last_sync = time.monotonic()
                elif now - last_flush >= 1:
                    self._flush(sync=False)
                    last_flush = time.monotonic()
            self._flush()
        except Exception as exc:
            self._fail(exc)
        finally:
            for f in self._handles:
                try:
                    f.close()
                except Exception as exc:
                    self._fail(exc)

    def barrier(self):
        signal = threading.Event()
        self.submit('barrier', {'signal': signal})
        while not signal.wait(0.1):
            if self.error or not self._thread.is_alive():
                raise OSError(self.error or '写入线程意外退出')

    def finish(self, snapshot: dict, expect_completed: bool):
        self.closed = True
        if self._thread and self._thread.is_alive():
            while self._thread.is_alive():
                try:
                    self.queue.put((time.monotonic(), 'close', None), timeout=0.2)
                    break
                except queue.Full:
                    continue
            self._thread.join()
        if self.error:
            snapshot['session_status'] = 'save_failed'
            snapshot['termination_reason'] = self.error
        try:
            self.verify(snapshot, expect_completed and not self.error)
        except Exception as exc:
            snapshot['session_status'] = 'save_failed'
            snapshot['termination_reason'] = str(exc)
            self.error = str(exc)
        snapshot['summary']['actual_rows'] = self.row_count
        snapshot['summary']['event_rows'] = self.event_count
        atomic_json(self.directory / 'config.json', snapshot)
        return snapshot

    def verify(self, snapshot: dict, complete: bool):
        """Re-read persisted rows; completion requires more than a UI state."""
        expected = {'eeg_raw.csv', 'labels.csv', 'config.json'}
        if {p.name for p in self.directory.iterdir()} != expected:
            raise OSError('会话文件数量校验失败')
        if (snapshot.get('schema_version') != DATA_SCHEMA_VERSION
                or snapshot.get('experiment_protocol_id') != EXPERIMENT_PROTOCOL_ID or 'day' in snapshot):
            raise OSError('数据schema或实验协议校验失败')
        rnd = snapshot.get('round')
        if type(rnd) is not int or rnd not in (1, 2):
            raise OSError('round编号校验失败：必须为1或2')
        subject = validate_subject(snapshot.get('subject_id'))
        name = validate_name(snapshot.get('participant_name'))
        assignment = assignment_for(subject)
        group = assignment['sequence_group']
        if snapshot.get('sequence_group') != group or snapshot.get('group_assignment') != assignment:
            raise OSError('被试编号与奇偶分组不一致')
        identity = {key: str(snapshot[key]) for key in ('session_id', 'subject_id', 'round')}
        attempts_by_id = {attempt['baseline_attempt_id']: (block['block_id'], attempt)
                          for block in snapshot.get('blocks', [])
                          for attempt in block.get('baseline_attempts', [])}
        rows = 0
        with (self.directory / 'eeg_raw.csv').open(encoding='utf-8', newline='') as f:
            reader = csv.DictReader(f)
            if reader.fieldnames != EEG_FIELDS:
                raise OSError('原始数据表头校验失败')
            for row in reader:
                if any(row[key] != value for key, value in identity.items()) or int(row['sample_row_index']) != rows:
                    raise OSError('原始数据身份或行号校验失败')
                for key in ('channel_0_raw', 'channel_1_raw'):
                    if not -(1 << 23) <= int(row[key]) < (1 << 23):
                        raise OSError('原始ADC值超出24位范围')
                if row['stage'] in ('baseline', 'baseline_review'):
                    entry = attempts_by_id.get(row['baseline_attempt_id'])
                    if entry is None or row['block_id'] != entry[0]:
                        raise OSError('静息样本缺少对应视频或尝试编号')
                    attempt = entry[1]
                    if row['stage'] == 'baseline':
                        upper = attempt.get('end_sample_row_index_exclusive')
                        if (rows < attempt['start_sample_row_index'] or (upper is not None and rows >= upper)
                                or int(row['received_monotonic_ns']) < attempt['started_monotonic_ns']
                                or (attempt.get('ended_monotonic_ns') is not None
                                    and (int(row['received_monotonic_ns']) > attempt['ended_monotonic_ns']
                                         or (attempt.get('end_reason') == 'timer_elapsed'
                                             and int(row['received_monotonic_ns']) == attempt['ended_monotonic_ns'])))):
                            raise OSError('静息样本超出本次尝试的时间或行范围')
                    elif (attempt.get('ended_monotonic_ns') is None
                            or int(row['received_monotonic_ns']) < attempt['ended_monotonic_ns']):
                        raise OSError('审核样本不能混入正式静息区间')
                elif row['baseline_attempt_id']:
                    raise OSError('非静息阶段样本不应标注静息尝试编号')
                rows += 1
        if rows != self.row_count:
            raise OSError('原始数据行数校验失败')
        labels = []
        with (self.directory / 'labels.csv').open(encoding='utf-8', newline='') as f:
            reader = csv.DictReader(f)
            if reader.fieldnames != LABEL_FIELDS:
                raise OSError('标签表头校验失败')
            for row in reader:
                if any(row[key] != value for key, value in identity.items()) or row['sequence_group'] != group:
                    raise OSError('标签身份或组别校验失败')
                if row['details_json']:
                    json.loads(row['details_json'])
                if not row['event_id']:
                    raise OSError('事件缺少唯一编号')
                labels.append(row)
        if len(labels) != self.event_count or len({row['event_id'] for row in labels}) != len(labels):
            raise OSError('标签行数或唯一事件编号校验失败')
        if not complete:
            return
        plan = snapshot.get('plan')
        blocks = snapshot.get('blocks')
        mode = snapshot.get('acquisition_mode', 'round')
        if mode not in ('round', 'single_video_makeup'):
            raise OSError('采集类型无效')
        single = mode == 'single_video_makeup'
        block_count = 1 if single else 2
        trial_count = block_count * 10
        question_count = block_count * QUESTIONS_PER_BLOCK
        if not isinstance(plan, list) or len(plan) != block_count or not isinstance(blocks, list) or len(blocks) != block_count:
            raise OSError('视频数量与采集计划不一致')
        if single and (snapshot.get('makeup_condition') not in ('H', 'L')
                or snapshot.get('makeup_video_id') != plan[0].get('video', {}).get('video_id')
                or snapshot.get('makeup_condition') != plan[0].get('condition')):
            raise OSError('补做视频或兴趣条件与计划不一致')
        if snapshot.get('plan_id') != plan_fingerprint(subject, rnd, plan, participant_name=name,
                                                       settings=snapshot.get('plan_settings')):
            raise OSError('身份、素材、分段或题库计划指纹校验失败')
        expected_counts = {'questionnaires_submitted': trial_count, 'quiz_answers_submitted': question_count,
                           'blocks_completed': block_count, 'baselines_completed': block_count}
        if any(type(snapshot.get('summary', {}).get(key)) is not int
               or snapshot['summary'][key] != count for key, count in expected_counts.items()):
            raise OSError('完成摘要与采集计划要求不一致')
        required = {'SESSION_START': 1, 'SESSION_END': 1, 'PLAN_CONFIRMED': 1,
                    'SELECTION_CONFIRMED': 1, 'BLOCK_START': block_count, 'BLOCK_END': block_count,
                    'BASELINE_ACCEPTED': block_count, 'TRIAL_START': trial_count,
                    'TRIAL_END': trial_count, 'PROBE_ONSET': trial_count, 'RATING_SUBMITTED': trial_count,
                    'QUIZ_START': block_count, 'QUIZ_END': block_count, 'QUESTION_ONSET': question_count,
                    'QUIZ_ANSWER_SUBMITTED': question_count, 'REST_START': block_count-1, 'REST_END': block_count-1}
        types = [row['event_type'] for row in labels]
        if not rows or any(types.count(kind) != count for kind, count in required.items()):
            raise OSError('完整性校验失败：静息、片段、自评、课后题或休息事件不齐')
        block_ids = [block.get('block_id') for block in blocks]
        if any(not isinstance(value, str) or not value for value in block_ids) or len(set(block_ids)) != block_count:
            raise OSError('视频块编号必须唯一')
        attempt_count = sum(len(block.get('baseline_attempts', [])) for block in blocks)
        if types.count('BASELINE_RESTART') != attempt_count-block_count:
            raise OSError('静息重做事件数量不匹配')
        flat = [trial for block in blocks for trial in block.get('trials', [])]
        if snapshot.get('trials') != flat or len(flat) != trial_count:
            raise OSError('片段层级与平铺trial记录不一致')
        trial_ids = [trial.get('trial_id') for trial in flat]
        if any(not isinstance(value, str) or not value for value in trial_ids) or len(set(trial_ids)) != trial_count:
            raise OSError('片段必须具有不同trial_id')
        expected_conditions = [snapshot['makeup_condition']] if single else group_assignment(subject, rnd)['conditions']
        videos = [block.get('video', {}).get('video_id') for block in blocks]
        if any(not value for value in videos) or len(set(videos)) != block_count:
            raise OSError('本轮H/L必须选择两个不同视频')

        def matching(kind, **fields):
            return [row for row in labels if row['event_type'] == kind
                    and all(row[key] == str(value) for key, value in fields.items())]

        def one(kind, **fields):
            found = matching(kind, **fields)
            if len(found) != 1:
                raise OSError(f'{kind}事件数量或归属校验失败')
            return found[0]

        def position(row):
            return labels.index(row)

        def number(value):
            try:
                result = float(value)
            except (TypeError, ValueError) as exc:
                raise OSError('视频边界缺少有效数值') from exc
            if not math.isfinite(result):
                raise OSError('视频边界数值必须有限')
            return result

        expected_core = ['SESSION_START']
        for index, block in enumerate(blocks, 1):
            planned = plan[index - 1]
            if (block.get('block_order') != index or block.get('condition') != expected_conditions[index - 1]
                    or any(block.get(key) != planned.get(key) for key in
                           ('block_order', 'condition', 'video', 'segments', 'quiz'))):
                raise OSError('视频顺序、条件或冻结素材不一致')
            if not all(block.get(key) is True for key in ('baseline_completed', 'quiz_completed', 'completed')):
                raise OSError('视频基线或测验状态未完成')
            scope = dict(block_id=block['block_id'], block_order=index, video_id=block['video']['video_id'],
                         condition=block['condition'])
            for kind in ('BLOCK_START', 'BLOCK_END', 'QUIZ_START', 'QUIZ_END'):
                one(kind, **scope)
            attempts = block.get('baseline_attempts')
            accepted_id = block.get('accepted_baseline_attempt_id')
            if (not isinstance(attempts, list) or not attempts
                    or len({a.get('baseline_attempt_id') for a in attempts}) != len(attempts)
                    or attempts[-1].get('baseline_attempt_id') != accepted_id):
                raise OSError('静息尝试记录或最终确认编号无效')
            starts, ends = matching('BASELINE_START', **scope), matching('BASELINE_END', **scope)
            if len(starts) != len(attempts) or len(ends) != len(attempts):
                raise OSError('静息尝试起止事件数量不一致')
            expected_core += ['BLOCK_START']
            previous_end_ns = previous_end_row = -1
            for attempt_index, (attempt, baseline_start, baseline_end) in enumerate(zip(attempts, starts, ends), 1):
                aid = attempt.get('baseline_attempt_id')
                start_details, end_details = (json.loads(row['details_json']) for row in (baseline_start, baseline_end))
                start_ns, end_ns = int(baseline_start['event_monotonic_ns']), int(baseline_end['event_monotonic_ns'])
                start_row, end_row = attempt.get('start_sample_row_index'), attempt.get('end_sample_row_index_exclusive')
                duration = (end_ns-start_ns)/1e9
                if (not isinstance(aid, str) or not aid or attempt.get('attempt_number') != attempt_index
                        or start_details.get('baseline_attempt_id') != aid or end_details.get('baseline_attempt_id') != aid
                        or attempt.get('started_monotonic_ns') != start_ns or attempt.get('ended_monotonic_ns') != end_ns
                        or attempt.get('duration_seconds') != duration or duration < 0 or start_ns < previous_end_ns
                        or type(start_row) is not int or type(end_row) is not int
                        or not 0 <= start_row <= end_row <= rows or start_row < previous_end_row
                        or position(baseline_start) >= position(baseline_end)
                        or baseline_start['trial_id'] or baseline_end['trial_id']):
                    raise OSError('静息尝试时间、样本范围或事件归属无效')
                expected_core += ['BASELINE_START', 'BASELINE_END']
                if aid == accepted_id:
                    if attempt.get('status') != 'accepted' or duration != 30:
                        raise OSError('最终采用的静息必须完成30秒并确认')
                    accepted = one('BASELINE_ACCEPTED', **scope)
                    if (json.loads(accepted['details_json']).get('baseline_attempt_id') != aid
                            or position(accepted) <= position(baseline_end)
                            or int(accepted['event_monotonic_ns']) < end_ns
                            or block.get('baseline_started_ns') != start_ns or block.get('baseline_ended_ns') != end_ns):
                        raise OSError('静息确认事件或采用范围不一致')
                    expected_core += ['BASELINE_ACCEPTED']
                else:
                    restarts = [row for row in matching('BASELINE_RESTART', **scope)
                                if json.loads(row['details_json']).get('baseline_attempt_id') == aid]
                    if (attempt.get('status') != 'superseded' or len(restarts) != 1
                            or position(restarts[0]) <= position(baseline_end)
                            or not json.loads(restarts[0]['details_json']).get('reason')):
                        raise OSError('静息重做原因或被替代记录不完整')
                    expected_core += ['BASELINE_RESTART']
                previous_end_ns, previous_end_row = end_ns, end_row
            trial_list = block.get('trials', [])
            if len(trial_list) != 10 or len(block.get('segments', [])) != 10:
                raise OSError('每视频必须有10个片段')
            previous_end_ms = 0.0
            duration_ms = number(block['video']['duration_seconds']) * 1000
            tolerance_ms = number(snapshot['plan_settings'].get('max_boundary_error_seconds', 1.0)) * 1000
            for segment_index, trial in enumerate(trial_list, 1):
                segment = block['segments'][segment_index - 1]
                trial_order = (index - 1) * 10 + segment_index
                if (trial.get('segment_index') != segment_index or trial.get('trial_order_in_round') != trial_order
                        or trial.get('planned_start_seconds') != segment['start_seconds']
                        or trial.get('planned_end_seconds') != segment['end_seconds']
                        or not all(trial.get(key) is True for key in ('started', 'completed', 'rating_submitted'))):
                    raise OSError('片段顺序、边界或完成状态不一致')
                trial_scope = dict(scope, trial_id=trial['trial_id'], segment_index=segment_index,
                                   trial_order_in_round=trial_order)
                points = [one(kind, **trial_scope) for kind in
                          ('TRIAL_START', 'TRIAL_END', 'PROBE_ONSET', 'RATING_SUBMITTED')]
                if [position(row) for row in points] != sorted(position(row) for row in points):
                    raise OSError('片段结束、弹窗或评分顺序无效')
                if int(points[1]['event_monotonic_ns']) < int(points[0]['event_monotonic_ns']):
                    raise OSError('片段时间边界逆序')
                planned_start = number(points[0]['planned_media_position_ms'])
                planned_end = number(points[1]['planned_media_position_ms'])
                actual_start = number(points[0]['media_position_ms'])
                actual_end = number(points[1]['media_position_ms'])
                error_ms = number(points[1]['boundary_error_ms'])
                if (abs(planned_start - segment['start_seconds'] * 1000) > .001
                        or abs(planned_end - segment['end_seconds'] * 1000) > .001
                        or not 0 <= actual_start < actual_end <= duration_ms + 500
                        or abs(actual_start - previous_end_ms) > 100.001
                        or abs(error_ms - (actual_end - planned_end)) > .001
                        or not -100.001 <= error_ms <= tolerance_ms + .001):
                    raise OSError('片段计划、实际暂停/续播位置或边界误差不一致')
                if (abs(number(trial.get('actual_start_position_ms')) - actual_start) > .001
                        or abs(number(trial.get('actual_end_position_ms')) - actual_end) > .001):
                    raise OSError('片段快照与实际媒体边界标签不一致')
                previous_end_ms = actual_end
                rating = points[-1]
                if rating['attention_score'] not in '1234567' or rating['effort_score'] not in '1234567':
                    raise OSError('双项自评分数必须为1–7')
                if len(rating['attention_score']) != 1 or len(rating['effort_score']) != 1:
                    raise OSError('双项自评分数必须为整数')
                expected_core += ['TRIAL_START', 'TRIAL_END', 'PROBE_ONSET', 'RATING_SUBMITTED']
            expected_core += ['QUIZ_START']
            questions = block['quiz'].get('questions', [])
            if len(questions) != QUESTIONS_PER_BLOCK:
                raise OSError(f'题库必须有{QUESTIONS_PER_BLOCK}题')
            for question in questions:
                onset = one('QUESTION_ONSET', **scope, question_id=question['question_id'])
                answer = one('QUIZ_ANSWER_SUBMITTED', **scope, question_id=question['question_id'])
                if position(onset) >= position(answer) or answer['trial_id'] or onset['trial_id']:
                    raise OSError('题目呈现/提交顺序或作用域无效')
                option_ids = [item['id'] for item in question['options']]
                expected_correct = str(answer['response_option_id'] == question['correct_option_id'])
                if (answer['response_option_id'] not in option_ids
                        or answer['correct_option_id'] != question['correct_option_id']
                        or answer['is_correct'].lower() != expected_correct.lower()):
                    raise OSError('课后题答案或后台判分校验失败')
                expected_core += ['QUESTION_ONSET', 'QUIZ_ANSWER_SUBMITTED']
            expected_core += ['QUIZ_END', 'BLOCK_END']
            if index < block_count:
                expected_core += ['REST_START', 'REST_END']
        expected_core.append('SESSION_END')
        core_kinds = set(expected_core)
        if [kind for kind in types if kind in core_kinds] != expected_core:
            raise OSError('实验阶段、片段、测验或休息执行顺序不正确')
        if block_count > 1:
            rest_start = one('REST_START')
            rest_end = one('REST_END')
            if (int(rest_end['event_monotonic_ns']) < int(rest_start['event_monotonic_ns'])
                    or rest_start['trial_id'] or rest_end['trial_id']):
                raise OSError('视频间休息时间或作用域无效')
        for kind in ('TRIAL_START', 'TRIAL_END', 'RATING_SUBMITTED'):
            if [row['trial_id'] for row in matching(kind)] != trial_ids:
                raise OSError('片段跨视频执行顺序校验失败')


def recover_sessions(data_root: Path):
    """Never relabel terminal sessions; recover only process-orphaned recordings."""
    recovered = []
    if not data_root.exists():
        return recovered
    from datetime import datetime, timezone
    paths = list(data_root.glob('sub_*/round_*/*/config.json'))
    for path in sorted(paths):
        try:
            snapshot = json.loads(path.read_text(encoding='utf-8'))
            if (snapshot.get('session_status') != 'recording'
                    or snapshot.get('experiment_protocol_id') != EXPERIMENT_PROTOCOL_ID
                    or snapshot.get('schema_version') not in ('3.1', DATA_SCHEMA_VERSION)):
                continue
            reason = '上次进程在记录期间退出；原始尾部可能未持久化'
            snapshot.update(session_status='interrupted', termination_reason=reason,
                            ended_at_utc=datetime.now(timezone.utc).isoformat())
            for block in snapshot.get('blocks', []):
                for attempt in block.get('baseline_attempts', []):
                    if attempt.get('status') in ('collecting', 'completed'):
                        attempt.update(status='interrupted', termination_reason=reason, recovered_on_startup=True)
            # Recovery cannot fabricate a previous-process monotonic timestamp.
            label = path.parent / 'labels.csv'
            if label.exists():
                # Only this protocol is recovered. Never mutate earlier protocol files.
                with label.open(encoding='utf-8', newline='') as f:
                    fields = next(csv.reader(f), None)
                if not fields or 'session_id' not in fields or 'event_type' not in fields:
                    raise OSError('标签表头缺失，无法安全追加中断事件')
                with label.open('a', encoding='utf-8', newline='') as f:
                    writer = csv.DictWriter(f, fields, extrasaction='ignore')
                    import uuid
                    identity = {key: snapshot.get(key, '') for key in ('session_id', 'subject_id', 'round', 'sequence_group')}
                    writer.writerow({**identity, 'event_id': str(uuid.uuid4()),
                                     'event_type': 'SESSION_INTERRUPTED', 'event_time_utc': snapshot['ended_at_utc'],
                                     'details_json': json.dumps({'reason': reason, 'recovered_on_startup': True}, ensure_ascii=False)})
                    f.flush()
                    os.fsync(f.fileno())
            atomic_json(path, snapshot)
            recovered.append(str(path.parent))
        except (OSError, ValueError) as exc:
            recovered.append(f'恢复失败 {path}: {exc}')
    return recovered
