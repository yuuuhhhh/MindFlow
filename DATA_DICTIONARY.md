# MindFlow 数据字典

新协议：mindflow-interest-2round-2video-10segment-4quiz-v1  
输出 schema：3.2（软件2.2.0）

沿用软件2.1.1引入的校时策略：每次最多5个浏览器探测样本，选择最低RTT，仅接收RTT≤100ms的样本。CLOCK_SYNC保留实际probe_count/selection与映射参数；CLOCK_SYNC_REJECTED保留被拒候选和仍沿用的良好映射；CLOCK_SYNC_EXPIRED表示连续120秒无有效校时而停止；CLOCK_EVENT_REJECTED记录被拒事件的原始映射、阶段下界、接收时间和允许夹取范围。拒收样本不会更新有效期。以上策略与主机时钟信息保存在config.json的timing中，不能据此声称设备采样或屏幕物理呈现精度。

每个 session_id 表示一轮的一次独立采集尝试。每轮包含2个block、每block 10个trial及4道课后题；两轮不是同一个连续文件。H/L为被试的兴趣条件，不是视频永久类别或注意力真值。

## eeg_raw.csv

| 字段 | 含义 |
|---|---|
| session_id、subject_id、round | 本次采集、保留前导零的数字被试编号、轮次1/2 |
| sample_row_index | 从0起的保存行号，不代表无缺失设备采样序号 |
| stream_epoch_id | 当前可追溯流区段 |
| notification_id、frame_in_notification | BLE通知及通知内帧顺序 |
| device_seq | 设备原始8位共享序号 |
| received_at_utc | 主机接收UTC时刻 |
| received_monotonic_ns | 同一进程单调接收时刻 |
| elapsed_ms | 相对正式记录起点的接收时间 |
| stage、block_id、baseline_attempt_id | 接收时所处阶段、视频块和静息尝试；审核阶段另标baseline_review，仅baseline与baseline_review填写attempt，其余阶段为空 |
| channel_0_raw、channel_1_raw | 两路24位有符号ADC counts |
| channel_0_uv、channel_1_uv | μV；uv_verified=true时为对应raw字段 × uv_scale，否则为空 |
| frame_status | 原始帧的正常、重复或歧义等状态 |
| original_frame_hex | 原始33字节帧，66个十六进制字符 |

2026-11-18 起按用户确认启用旧系统系数 uv_scale=0.288486/12=0.0240405 μV/count，uv_verified=true。例如 raw=1000 对应24.0405 μV，raw=-1000对应-24.0405 μV。该标记表示确认使用旧系统换算，不表示本次进行了新的硬件标定。每次记录应以自身 config.json 中的 plan_settings.uv_verified、plan_settings.uv_scale 和 plan_settings.verification_notes.uv_scale 为准，旧记录不改写。

所有可解析原始帧按已有接收保存逻辑记录，绘图抽样不改变原始值。两路使用同一帧序号，不能从此推导两个独立通道丢包率。同一BLE通知中多个帧可能具有相同接收时间，这不是设备的物理采样时间。

主机统一使用time.perf_counter_ns高分辨率单调时钟，避免部分Windows/Python环境下time.monotonic_ns的粗粒度影响播放边界校时。config.json的timing.host_clock保存时钟名称、系统实现、声明分辨率和单调属性。声明分辨率不是事件精度或设备采样精度；EEG字段名received_monotonic_ns仍表示主机接收时间。

## labels.csv

事件表按写入顺序追加。带浏览器事件时间的记录经过校时映射，映射时间不一定严格等于文件追加顺序。无关字段为空，不用0代替缺失。

| 字段组 | 内容 |
|---|---|
| 身份 | session_id、subject_id、round、sequence_group |
| 事件 | event_id、event_type、client_event_id、request_id、stage |
| 时间 | event_time_utc、event_monotonic_ns、elapsed_ms、server_received_monotonic_ns |
| 浏览器时标 | client_performance_ms、sync_uncertainty_ms |
| EEG定位 | last_sample_row_index、stream_epoch_id |
| 视频 | block_id、block_order、condition、video_id |
| 片段 | trial_id、segment_index、trial_order_in_round |
| 播放边界 | planned_media_position_ms、media_position_ms、boundary_error_ms |
| 双项自评 | attention_score、effort_score，均整数1–7 |
| 课后题 | question_id、response_option_id、correct_option_id、is_correct |
| 扩展信息 | details_json中的原因、request_id、计数、版本和其他上下文 |

完整表头由app/recorder.py中的LABEL_FIELDS定义。旧字段relax_score和confidence_score不用于新实验。不存在专门的probe_rt_ms或response_time_ms。

浏览器映射时刻不得早于当前阶段或题目准备时刻。仅允许在往返时延估计的不确定度范围内（上限100ms）校正至边界；原始映射时刻、校正量和理由保存在details_json.clock_adjustment，避免静息、播放和弹窗区间重叠。超出范围会拒绝该事件，不能用校正掩盖明显错误的时标。

## 阶段和事件

| 范围 | 主要事件及作用 |
|---|---|
| 会话 | SESSION_START/END及异常终态，界定一轮尝试 |
| 计划 | SELECTION_CONFIRMED、PLAN_CONFIRMED，冻结身份、选择与版本 |
| 阶段 | STAGE_START/END，按半开区间[start,end)解释 |
| 视频块 | BLOCK_START/END，分别对应两个完整视频 |
| 静息 | BASELINE_START/END，每次尝试一对；BASELINE_RESTART保留重做原因，BASELINE_ACCEPTED记录采用的尝试；id见details_json |
| trial | TRIAL_START/END，每段观看一对，暂停位置记录计划与实际值 |
| 媒体 | VIDEO_PLAYING/WAITING/PAUSED/ENDED/ERROR，识别播放、卡顿和结束 |
| 自评 | PROBE_ONSET、RATING_SUBMITTED，真实弹窗呈现与有效保存 |
| 课后题 | QUIZ_START/END、QUESTION_ONSET、QUIZ_ANSWER_SUBMITTED |
| 视频间休息 | REST_START/END，默认180秒，实际时长和结束原因在details_json |
| 设备质量 | QUALITY_SNAPSHOT、DATA_GAP、DATA_TIMEOUT、SEQUENCE_ANOMALY、PARSE_ERROR等 |
| 校时 | CLOCK_SYNC及误差依据 |

正常阶段包含baseline、baseline_review、video_ready、video_playing、video_buffering、probe、quiz、inter_video_rest。弹窗覆盖原视频画面时仍为probe；不能因为画面在背景就当作观看。

观看 EEG 应按实际video_playing区间提取，并关联trial_id和评分。一个trial若卡顿会有多个播放区间。不得直接用理论第60秒切分，也不得把trial起止间的全部数据默认视为观看。行号是辅助定位，统一软件时标和原始接收时间必须保留。

## config.json

| 分组 | 内容 |
|---|---|
| 身份 | 姓名、subject_id、round、session_id、sequence_group及奇偶规则 |
| 日期时间 | 本轮UTC、本地日期时间与时区、进程单调起止时间 |
| 版本 | 软件、输出schema、实验协议、依赖、材料库版本 |
| plan和plan_id | 完整不可变计划及指纹，绑定身份、分组、选择、视频、分段和题库 |
| blocks和trials | 两视频、20片段的标识、计划边界及运行进度 |
| 材料 | 实际时长、编码、路径、hash、9个自然暂停点和10段说明 |
| 题库 | 每视频4题：题目、选项、正确答案、解析、依据时间、版本和hash |
| 设备参数 | BLE、协议、通道映射、250Hz名义采样率、ADC、单位及验证标记 |
| 质量参数 | 5秒窗口、饱和阈值、序号可信条件、超时、算法版本 |
| 状态 | recording/completed/aborted/interrupted/save_failed及原因 |
| 结束摘要 | 原始行数、事件数、评分数、答题数、质量计数等 |

正式目录的config.json包含答案供事后审计，但本地HTTP页面不提供该文件或将答案随状态发送给作答页面。每份有效自评或答案以labels.csv中的提交事件为权威来源，配置汇总应与事件一致。

姓名不写进目录名；两轮用同一个编号关联。系统不保存专门的轮间休息指标；每轮自身起止时间仍是正常日志。

questions_per_block=4、questions_per_round=8记录本次题数；每个block的quiz_count供页面显示。与旧5题协议使用不同experiment_protocol_id，启动恢复不会修改旧协议记录。

原材料未提供的segment_summaries、答案解析、依据时间或关联片段使用null，并记录metadata_missing；题目还含metadata_status=partial/complete。null不是0秒，也不表示已核实无内容。segment_summary_missing_indices标明缺概述的片段编号。

## 质量指标

饱和率分别按两路原始ADC计算，默认阈值为24位上下限的98%，未验证时只是工程估计。分母为窗口内去重接收帧数。

共享丢包率为推定丢失帧数除以去重接收帧数加推定丢失帧数。序号乱序、复位、长间隔或其他歧义显示未知；8位序号不能排除整圈丢失。重复帧不增加质量分母，但原始重复帧仍可追溯。QUALITY_SNAPSHOT保存计数、阈值、窗口和未知原因，不只保存百分比。

## 完整性和旧协议

正常完成须验证2个视频、每视频恰好1次被确认且完成30秒的静息（可另有重做尝试）、20个唯一trial及双项1–7评分、8道答案、一次视频间休息和正确的顺序、身份与计划。completed只表示软件流程与保存校验完成，不代表EEG无伪迹或硬件已校准。

中断保留部分数据，不能补齐标签假装完成。重采新目录。启动恢复仅处理本协议遗留recording记录，旧协议文件保持原内容。


## 静息尝试与信号质量（schema 3.2新增）

每个block的baseline_attempts按attempt_number追加，baseline_attempt_id为唯一标识。started_monotonic_ns/ended_monotonic_ns、duration_seconds、start_sample_row_index/end_sample_row_index_exclusive给出该次采集边界，行号采用左闭右开区间。status依次可能为collecting、completed、superseded、accepted、unaccepted或interrupted。重做记录restart_reason与superseded_at_monotonic_ns；确认记录accepted_at_monotonic_ns。block.accepted_baseline_attempt_id指向最终采用的尝试。用户确认是流程操作，不代表算法认定EEG无伪迹。

baseline阶段计时30秒，达到截止时间后的数据进入baseline_review；审核期间仍保存完整EEG但不追加到该次波形概览。重做重新建立attempt并清空显示缓存，绝不覆盖已有行。BASELINE_RESTART与BASELINE_ACCEPTED保留request_id以审计重试；过期的新请求不能改变新的尝试。

signal_quality算法版本为signal-quality-heuristic-v1，参数随plan_settings.signal_quality冻结。每秒质量快照与静息quality_summary保留通道均值、去均值未滤波RMS、峰峰值、相邻最大跳变、最近连续段首尾各名义1秒样本中位数之差（最多30秒观察）、最近5秒内观察到的最长近乎平直时长（最多5秒）、ADC阈值附近比例，以及可用性/观察长度/算法阈值。warning_history累计本次曾出现的异常类型、通道与首次/最近检测时间；它是界面状态返回、周期、缺口前和结束时检测的观察记录，不是逐样本精确伪迹边界。短暂异常即使已离开最近5秒窗口，也会保留在本次历史和结束摘要中。

平直/时窗依据名义采样数并结合主机接收跨度，不能将单次大量到达当成持续多秒观察；丢包或歧义会断开连续段。后台指标可供复核，但不能替代硬件接触或阻抗测量。显示缩放、居中、波形概览不修改raw/uv字段。

3.1历史记录没有上述新增EEG字段与重做结构，读取时按自身schema解释；已有完成记录不改写。每份记录的配置、系数和阶段标签始终优先于当前全局设置。

完成30秒但未确认就结束会话的尝试标为unaccepted。手动结束/重做可能与上一帧具有相同主机接收时间，这时以左闭右开的行号范围区分归属；固定30秒到期后的新帧均归baseline_review。

充分观察要求当前连续段累计有效观察至少5秒，并且最近5秒覆盖率至少90%（minimum_window_coverage_ratio）；累计观察同时受有效样本数和主机接收跨度约束。continuous_observation_seconds、window_coverage_ratio可供复核。正常BLE批量抖动不会仅因滑动窗口略少于5秒而反复回到积累状态。

## 单视频补做记录

config.json 的 acquisition_mode 为 round（整轮）或 single_video_makeup（单视频补做）。旧记录缺少该字段时按 round 解释。补做包含一个 block、10个 trial、一次正式采用的30秒基线、10组双项自评、4道课后题。makeup_video_id 保存视频编号，makeup_condition 保存 H/L 兴趣条件，subject_id、participant_name 和 round 指明归属。分组依然按编号确定，补做视频的兴趣条件使用登记值。

补做采用独立 session_id 和真实采集时间，block_order 从1开始，trial_order_in_round 在该次补做中为1至10。questions_per_round 表示该会话的题目总数，补做为4。session_status=completed 代表本次补做完整。补做没有视频间休息事件，保存校验仍检查每个片段、评分、静息、题目及媒体边界。retry_of_session_id 仅用于整轮重采，补做通过被试、轮次、视频和采集类型归档。
