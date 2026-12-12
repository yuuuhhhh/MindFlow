/* MindFlow: server-owned stages, persistent video and local-only collection UI. */
"use strict";
(() => {
  const $ = s => document.querySelector(s), clientId = crypto.randomUUID();
  const terminalStatuses = new Set(["completed","aborted","interrupted","save_failed"]);
  const videoStages = new Set(["video_ready","video_playing","video_buffering","probe"]);
  const statusLabels = {recording:"正式采集中",saving:"保存中",completed:"已完成",aborted:"已主动中止",interrupted:"已中断",save_failed:"保存失败"};
  const deviceLabels = {disconnected:"已断开",connecting:"连接中",connected:"已连接",scanning:"搜索中",searching:"搜索中",reconnecting:"重连中",error:"连接异常"};
  const stageLabels = {baseline:"睁眼静息",baseline_review:"静息确认",video_ready:"准备播放",video_playing:"视频播放中",video_buffering:"视频缓冲中",probe:"片段自评",quiz:"课后测验",inter_video_rest:"视频间休息"};
  let state=null, latestStateTime=-Infinity, renderedKey="", dismissedSession=null, connected=false, socket=null, reconnectTimer=null, unloading=false;
  let heartbeatBusy=false, syncBusy=false, syncTask=null, starting=false, fetchingPreflight=false, draft=blankDraft(), preflight=null, startRequestId=crypto.randomUUID();
  let probing=false, probeComplete=false, probeDone=0, probeTotal=0, probeErrors=[], catalogKey="", probedCatalogKey="";
  let currentVideo=null, videoBlockId=null, currentVideoTrial=null, mediaQueue=Promise.resolve(), suppressMedia=false, boundaryPending=null;
  let playAttemptKey="", playBusy=false, mediaFault=false, lastProgressAt=0, boundaryRaf=0;
  let probeTrialId=null, probeRequestId=null, probeSubmitting=false, probeOnsetReady=false, questionOnsetReady=false, quizRequestId=null, quizSubmitting=false, restRequestId=null, restBusy=false;
  let waveSamples=[], waveCursor=-1, waveBlockId=null, waveAttemptId=null, lastWaveAt=0, waveformUnit="ADC counts";
  let waveHalfRange=200, waveCenters=[0,0], waveElapsed=0, baselineBusy=false, baselineRequest=null;
  const displayedProbes=new Set(), displayedQuestions=new Set(), reportedErrors=new WeakSet();
  function blankDraft(){return {subject_id:"",participant_name:"",round:"",acquisition_mode:"round",makeup_video_id:"",makeup_condition:"",high_video_id:"",low_video_id:"",audio_confirmed:false,confirm_retry:false};}
  function esc(v){return String(v??"").replace(/[&<>"']/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));}
  function array(v){return Array.isArray(v)?v:[];}
  function setText(s,v){const n=$(s);if(n)n.textContent=v??"";}
  function activeSession(){return !!state?.session&&!terminalStatuses.has(state.session.status);}
  function controller(){return activeSession()&&state.session.controller_id===clientId;}
  function sessionPayload(){return {session_id:state?.session?.session_id};}
  function currentBlock(){return state?.session?.current_block;}
  function currentTrial(){return state?.session?.current_trial;}
  function currentBaseline(){return state?.session?.current_baseline_attempt;}
  function baselineView(){return ["baseline","baseline_review"].includes(state?.session?.stage);}
  function isPendingFailure(){return !!state?.session?.pending_failure;}
  function subjectGroup(v){v=String(v).trim();return /^[0-9]+$/.test(v)?Number(v.at(-1))%2?"A":"B":"";}
  function quizCount(block){return Number(block?.quiz_count)||Number(state?.config?.questions_per_block)||4;}
  function conditionName(v){return v==="H"?"高兴趣":v==="L"?"低兴趣":"";}
  function errorText(e){return typeof e==="string"?e:e?.message||e?.error||JSON.stringify(e);}
  function notice(message,kind="error"){const n=$("#message");n.textContent=message;n.className="notice "+kind;n.hidden=!message;}
  function clearNotice(){notice("");}
  function pct(v){return typeof v==="number"&&Number.isFinite(v)?v.toFixed(2)+"<small>%</small>":"—";}
  function prettyDate(v){const d=new Date(v);return !v?"时间未记录":Number.isNaN(d.valueOf())?String(v):d.toLocaleString("zh-CN",{hour12:false});}
  function formatDuration(v){const n=Math.round(Number(v)||0);return Math.floor(n/60)+" 分 "+String(n%60).padStart(2,"0")+" 秒";}
  function draftFingerprint(){return JSON.stringify([draft.subject_id,draft.participant_name,draft.round,draft.high_video_id,draft.low_video_id,draft.acquisition_mode,draft.makeup_video_id,draft.makeup_condition]);}
  function identityPayload(){return {subject_id:draft.subject_id.trim(),participant_name:draft.participant_name.trim(),round:Number(draft.round),high_video_id:draft.acquisition_mode==="round"?draft.high_video_id:null,low_video_id:draft.acquisition_mode==="round"?draft.low_video_id:null,acquisition_mode:draft.acquisition_mode,makeup_video_id:draft.makeup_video_id,makeup_condition:draft.makeup_condition};}
  async function api(action,payload={},options={}){
    const response=await fetch("/api/"+action,{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({client_id:clientId,...payload}),...options});
    let result;try{result=await response.json();}catch{throw new Error("本地服务返回异常（HTTP "+response.status+"）");}
    if(result.state)acceptState(result.state);
    if(!response.ok||result.ok===false)throw new Error(errorText(result.error||result.message||"操作失败"));
    return result;
  }
  // Older cached home pages may predate the countdown element.
  let restingCountdown=$("#resting-countdown");
  if(!restingCountdown){
    restingCountdown=document.createElement("div");
    restingCountdown.id="resting-countdown";
    restingCountdown.hidden=true;
    restingCountdown.setAttribute("role","timer");
    restingCountdown.setAttribute("aria-label","睁眼静息剩余时间");
    restingCountdown.innerHTML='<span><strong id="resting-seconds">30</strong> 秒</span>';
    document.body.prepend(restingCountdown);
  }
  let restingDeadline=0, restingTimer=null;
  function updateRestingCountdown(){
    const seconds=Math.max(0,Math.ceil((restingDeadline-performance.now())/1000));
    const number=$("#resting-seconds");
    if(number.textContent!==String(seconds))number.textContent=String(seconds);
  }
  function acceptState(next){
    if(!next||typeof next!=="object")return;
    if(typeof next.state_monotonic_ns==="number"){if(next.state_monotonic_ns<latestStateTime)return;latestStateTime=next.state_monotonic_ns;}
    state=next;
    if(next.session?.stage==="baseline")restingDeadline=performance.now()+1000*next.session.baseline_remaining_seconds;
    const key=JSON.stringify(array(state.media_catalog).map(v=>[v.video_id,v.size_bytes,v.mtime_ns,v.ctime_ns,v.sha256,v.duration_seconds,v.url]));
    if(key!==catalogKey){catalogKey=key;probeComplete=false;probeErrors=[];preflight=null;if(!activeSession()&&renderedKey==="registration")renderedKey="";}
    if(isPendingFailure()&&currentVideo&&!currentVideo.paused)currentVideo.pause();
    render();
    if(!probing&&!probeComplete&&array(state.media_catalog).length&&!activeSession())void probeCatalog();
  }
  function render(){
    if(!state)return;
    const s=state.session,active=activeSession(),terminal=s&&terminalStatuses.has(s.status)&&dismissedSession!==s.session_id,readonly=active&&!controller(),stage=s?.stage;
    const counting=active&&s.status==="recording"&&stage==="baseline"&&!isPendingFailure();
    restingCountdown.hidden=!counting;
    document.body.classList.toggle("resting-only",counting);
    if(counting){
      if(restingTimer===null){
        closeProbe();detachVideo();resetWaves();renderedKey="";
        $("#main-content").replaceChildren();
        window.scrollTo(0,0);
        restingTimer=setInterval(updateRestingCountdown,150);
      }
      updateRestingCountdown();
      return;
    }
    if(restingTimer!==null){clearInterval(restingTimer);restingTimer=null;}
    const view=readonly?"readonly":terminal?"terminal":!active?"registration":s.status==="saving"?"saving":baselineView()?"baseline":videoStages.has(stage)?"video":stage==="quiz"?"quiz":stage==="inter_video_rest"?"rest":"waiting";
    document.body.classList.toggle("experiment-active",active);
    document.body.classList.toggle("baseline-active",active&&baselineView());
    const sim=state.mode==="simulation";$("#mode-badge").className="badge"+(sim?" simulation":"");setText("#mode-badge",sim?"模拟模式 · 非真实 EEG":"真实设备模式");$("#simulation-notice").hidden=!sim;
    $("#identity").hidden=!(active||terminal);if(active||terminal)$("#identity").innerHTML="<strong>被试 "+esc(s.subject_id)+"</strong> 第 "+esc(s.round)+" 轮 · "+esc(s.sequence_group)+" 组"+(s.acquisition_mode==="single_video_makeup"?" · 单视频补做":"");
    const headings={
      registration:["开始一次新的采集","选择整轮采集或单视频补做，登记信息并检查设备与素材。"],
      baseline:[stage==="baseline_review"?"确认本次静息信号":"睁眼静息采集",stage==="baseline_review"?"本次 30 秒波形已冻结。查看提示后确认继续，或调整佩戴并重新采集。":"请保持睁眼、身体放松。满 30 秒后查看信号，再确认开始视频。"],
      video:["观看本轮学习视频","视频会在预设位置暂停，请根据刚才的片段填写自评。"],
      quiz:["完成本视频的课后题","请选择你认为正确的答案，提交后进入下一题。"],
      rest:["两个视频之间休息","可以休息片刻，也可以直接继续；之后仍需进行 30 秒睁眼静息。"],
      terminal:[s?.status==="completed"?"本轮采集已结束":"本轮采集未完成","采集记录与保存状态如下。"],
      readonly:["采集正在另一页面进行","此页面仅显示状态，不能接管或推进当前实验。"],
      saving:["正在保存与校验数据","请保持页面打开，等待本轮保存结果。"],waiting:["准备下一个实验步骤","正在等待服务端确认。"]};
    setText("#page-title",headings[view][0]);setText("#page-description",headings[view][1]);
    const step=view==="registration"?"registration":view==="baseline"?"baseline":["terminal","saving"].includes(view)?"complete":"trial",steps=["registration","baseline","trial","complete"];
    document.querySelectorAll("[data-step]").forEach(n=>{n.className=n.dataset.step===step?"active":steps.indexOf(n.dataset.step)<steps.indexOf(step)?"done":"";});
    const key=view==="registration"?"registration":[view,s?.session_id,view==="baseline"?[s?.current_block?.block_id,currentBaseline()?.baseline_attempt_id].join(":"):view==="video"?s?.current_block?.block_id:view==="quiz"?s?.current_question?.question_id:view==="rest"?s?.rest_id:""].join(":");
    if(key!==renderedKey){
      closeProbe();detachVideo();resetWaves();renderedKey=key;
      if(view==="registration")renderRegistration();else if(view==="baseline")renderBaseline();else if(view==="video")renderVideo();else if(view==="quiz")renderQuiz();else if(view==="rest")renderRest();else if(view==="terminal")renderTerminal();else renderWaiting(view);
      if(view!=="registration")window.scrollTo({top:0,left:0,behavior:"instant"});
    }
    if(view==="registration")updateRegistration();
    if(view==="baseline")updateBaseline();
    if(view==="video"){updateVideo();if(stage==="probe"&&!isPendingFailure())openProbe();else closeProbe();}else closeProbe();
    if(view==="rest")updateRest();
    if(view==="readonly")setText("#readonly-stage",stageLabels[stage]||stage||"等待中");
    renderQuality();$("#abort-button").hidden=!controller()||s?.status==="saving"||isPendingFailure();$("#readonly-note").hidden=!readonly;
    if(isPendingFailure()){setText("#probe-error","采集已停止："+s.pending_failure);if($("#probe-error"))$("#probe-error").hidden=false;for(const id of ["#rating-submit","#quiz-submit","#rest-continue","#baseline-restart","#baseline-accept"])if($(id))$(id).disabled=true;}
  }
  function renderQuality(){
    const q=state.quality||{},d=state.device||{},map=state.config?.channel_mapping||{},stale=["waiting","interrupted","stale","no_data"].includes(q.data_status)||!connected||d.status!=="connected",good=!stale;
    setText("#device-status",deviceLabels[d.status]||d.status||"等待连接");setText("#data-status",({waiting:"等待脑电数据",receiving:"正常接收",interrupted:"数据已中断"})[q.data_status]||"暂无数据");setText("#device-detail",d.detail||"");
    $("#device-icon").className="status-icon"+(good?" good":"");setText("#device-icon",good?"●":"○");$("#live-dot").className=good?"live":"";
    setText("#recording-status",isPendingFailure()?"已停止 · 正在收尾":activeSession()?statusLabels[state.session.status]||"正式采集中":state.session&&dismissedSession!==state.session.session_id?statusLabels[state.session.status]||state.session.status:good?"信号检查 · 未落盘":"尚未开始");
    for(const ch of [0,1]){const label=map.verified?({left:"左通道",right:"右通道"})[map["channel_"+ch]]:null;setText("#channel-"+ch+"-label",label||"通道 "+ch);$("#saturation-"+ch).innerHTML=stale?"—":pct(q["saturation_"+ch+"_pct"]);}
    setText("#mapping-note","通道饱和率按配置阈值估计 · "+(map.verified?"左右映射已确认":"左右待确认"));$("#loss-rate").innerHTML=stale||q.unknown_gap?"—":pct(q.loss_pct);
    const win=q.actual_window_seconds,age=q.last_received_age_seconds;setText("#window-label",typeof win==="number"&&win>0?"实际窗口 "+win.toFixed(1)+" 秒"+(q.data_insufficient?" · 数据不足":""):"最近 5 秒滑动窗口 · 暂无数据");
    setText("#last-received",typeof age==="number"&&Number.isFinite(age)?"最近接收："+(age<1?"不足 1":age.toFixed(1))+" 秒前":"暂无有效数据");$("#gap-notice").hidden=!q.unknown_gap;
    renderBaselineNoiseSummary();
  }
  function renderBaselineNoiseSummary(){
    const panel=$("#baseline-noise-summary");if(!panel)return;
    panel.hidden=!activeSession()||!baselineView();if(panel.hidden)return;
    const quality=state.session?.signal_quality||state.signal_quality||{},history=array(currentBaseline()?.warning_history),review=state.session?.stage==="baseline_review";
    const unavailable=!review&&(!connected||state.device?.status!=="connected"||state.quality?.data_status!=="receiving"),pending=unavailable||["unavailable","warming_up"].includes(quality.status)||!quality.status;
    const shortNames={jump:"突跳",drift:"缓慢漂移",clipping:"疑似削顶",flat:"长时间平直",high_rms:"波动偏大"};
    setText("#baseline-noise-summary-state",review?"本次 30 秒汇总":unavailable?"数据不足":quality.status==="warming_up"?"正在积累":"每秒更新");
    for(const ch of [0,1]){
      const item=array(quality.channels).find(value=>value.channel===ch)||{},warnings=array(item.warnings),current=warnings.filter(warning=>!warning.observed_earlier),past=history.filter(warning=>warning.channel===ch),row=$("#baseline-noise-summary-"+ch);
      const title=unavailable?"数据不足或已中断":current.length?current.map(warning=>shortNames[warning.code]||warning.message||warning.code).join("、"):pending?"正在积累数据":past.length?"当前未见新异常":"未见明显异常";
      row.className="baseline-noise-row"+(current.length||past.length?" has-warning":"");
      row.innerHTML='<div><strong>通道 '+ch+'</strong><span title="'+esc(title)+'">'+esc(title)+'</span></div><small>'+esc(past.length?"本次 "+past.length+" 类异常线索 · 需复查":current.length?"需复查波形与佩戴":"本次暂无已记录异常线索")+'</small>';
    }
  }
  function renderRegistration(){
    const catalog=array(state.media_catalog),options=selected=>'<option value="">请选择主题</option>'+catalog.map(v=>'<option value="'+esc(v.video_id)+'" '+(v.video_id===selected?"selected":"")+">"+esc(v.video_id+" · "+v.title)+"</option>").join("");
    $("#main-content").innerHTML='<section class="card"><div class="card-body"><div class="section-title"><span class="section-number">01 /</span><h2>被试登记与选题</h2></div><p class="subtitle">支持整轮采集和单视频补做，每个视频包含 10 个片段。</p>'+
      '<form id="registration-form"><label class="field"><span>采集类型</span><select id="acquisition-mode"><option value="round" '+(draft.acquisition_mode==="round"?"selected":"")+'>整轮采集 · 两个视频</option><option value="single_video_makeup" '+(draft.acquisition_mode==="single_video_makeup"?"selected":"")+'>单视频补做</option></select></label><div class="form-grid registration-grid"><label class="field"><span>姓名<span class="required">*</span></span><input id="participant-name" type="text" required maxlength="80" autocomplete="off" value="'+esc(draft.participant_name)+'" placeholder="填写被试姓名"></label>'+
      '<label class="field"><span>被试编号<span class="required">*</span></span><input id="subject-id" type="text" inputmode="numeric" pattern="[0-9]+" required maxlength="64" autocomplete="off" value="'+esc(draft.subject_id)+'" placeholder="例如：001（保留前导零）"></label>'+
      '<label class="field"><span>轮次 · Round<span class="required">*</span></span><select id="round" required><option value="">请选择</option>'+[1,2].map(n=>'<option value="'+n+'" '+(String(draft.round)===String(n)?"selected":"")+">第 "+n+" 轮</option>").join("")+"</select></label>"+
      '<label class="field"><span>组别 · 按编号自动确定</span><input id="sequence-group" type="text" readonly value="'+esc(subjectGroup(draft.subject_id)?subjectGroup(draft.subject_id)+" 组":"")+'" placeholder="填写数字编号后显示"></label></div>'+
      '<div id="round-repeat-note" class="notice caution round-repeat-note" hidden>第 2 轮请勿选择第一轮已经观看的任何主题，包括把上一轮的高兴趣主题改选为低兴趣主题。请使用完全相同的被试编号。</div>'+
      '<div class="topic-selection"><h3>选择本轮主题</h3><p class="subtitle">整轮采集选择高、低兴趣各一个视频。补做时选择一个视频及其原定兴趣度。</p>'+
      (catalog.length?'<div class="topic-grid">'+catalog.map(v=>'<article class="topic-card"><h4>'+esc(v.video_id+" · "+v.title)+"</h4><p>"+esc(v.description||"暂无简介")+'</p><p class="topic-meta">'+esc(v.discipline||"")+" · "+esc(formatDuration(v.duration_seconds))+"</p></article>").join("")+"</div>":'<div class="notice caution material-pending"><strong>视频材料待配置</strong>主题、完整视频、9 个中途暂停点和每视频 4 道课后题配置完成后，将在这里显示。当前不能开始正式实验。</div>')+
      '<div id="round-video-fields" class="interest-selects"><label class="field"><span>最感兴趣 · H<span class="required">*</span></span><select id="high-video" required '+(!catalog.length?"disabled":"")+">"+options(draft.high_video_id)+'</select></label><label class="field"><span>最不感兴趣 · L<span class="required">*</span></span><select id="low-video" required '+(!catalog.length?"disabled":"")+">"+options(draft.low_video_id)+"</select></label></div></div>"+
      '<div id="makeup-video-fields" class="interest-selects"><label class="field"><span>补做视频</span><select id="makeup-video">'+options(draft.makeup_video_id)+'</select></label><label class="field"><span>该视频的兴趣度</span><select id="makeup-condition"><option value="">请选择</option><option value="H" '+(draft.makeup_condition==="H"?"selected":"")+'>高兴趣 · H</option><option value="L" '+(draft.makeup_condition==="L"?"selected":"")+'>低兴趣 · L</option></select></label></div>'+
      '<div class="form-actions" style="margin-top:22px"><p class="form-hint">登记不会创建正式数据文件。<br>数据从第一个视频前的静息开始保存。</p><button id="preflight-button" type="submit" class="button secondary">检查本轮计划 →</button></div></form>'+
      '<div class="registration-divider"></div><div class="section-title"><span class="section-number">02 /</span><h2>本轮计划与准备</h2></div><p id="plan-flow-description" class="subtitle"></p><div id="trial-plan" class="empty-plan">完成上方登记与选题后，查看本轮视频顺序。</div>'+
      '<div id="previous-attempts"></div><div class="checklist"><div id="media-check" class="check-item pending"></div><div id="device-check" class="check-item pending"></div></div><div style="margin-top:15px"><button class="button secondary" id="connect-button">连接设备并检查信号</button></div><div id="readiness-errors"></div>'+
      '<label class="checkbox-row"><input type="checkbox" id="audio-confirmed" '+(draft.audio_confirmed?"checked":"")+'><span>已确认电脑的声音输出、音量及视频原有音轨可听见。</span></label></div>'+
      '<div class="start-footer"><p>开始后连续保存两路原始 EEG。<br>请保持页面打开，直至采集结束。</p><button id="start-button" class="button" disabled>开始 30 秒睁眼静息 →</button></div></section>'+
      '<details class="commissioning"><summary>设备联调与参数核对</summary><div class="commissioning-body"><p>连接后如未收到数据，可点击“发送小写 b”。正常接收后再开始本轮。参数确认状态会随数据记录，检查阶段不显示波形。</p><div class="command-row">'+["b","S","R","I"].map(cmd=>'<button class="button quiet" data-command="'+cmd+'">发送 '+(cmd==="b"?"小写 b":cmd)+"</button>").join("")+'</div><p style="margin:12px 0 0">命令沿用原设备协议；发送命令不自动修改参数确认状态。不要同时运行原始蓝牙脚本。</p></div></details>';
    $("#registration-form").addEventListener("submit",e=>{e.preventDefault();void runPreflight();});
    for(const id of ["participant-name","subject-id","round","high-video","low-video","acquisition-mode","makeup-video","makeup-condition"])$("#"+id).addEventListener("input",()=>{readDraft();preflight=null;draft.confirm_retry=false;startRequestId=crypto.randomUUID();clearNotice();updateRegistration();});
    $("#audio-confirmed").addEventListener("change",e=>{draft.audio_confirmed=e.target.checked;updateRegistration();});$("#start-button").addEventListener("click",()=>void startSession());
    $("#connect-button").addEventListener("click",async e=>{const b=e.currentTarget;b.disabled=true;clearNotice();try{await api("connect");}catch(error){notice(error.message);}finally{if(b.isConnected)b.disabled=false;}});
    document.querySelectorAll("[data-command]").forEach(b=>b.addEventListener("click",async()=>{b.disabled=true;clearNotice();try{await api("command",{command:b.dataset.command});notice("已发送命令 "+b.dataset.command+"，请检查是否正常接收信号。","");}catch(error){notice(error.message);}finally{if(b.isConnected)b.disabled=false;}}));
  }
  function readDraft(){if(!$("#registration-form"))return;draft.participant_name=$("#participant-name").value;draft.subject_id=$("#subject-id").value;draft.round=$("#round").value;draft.high_video_id=$("#high-video").value;draft.low_video_id=$("#low-video").value;draft.acquisition_mode=$("#acquisition-mode").value;draft.makeup_video_id=$("#makeup-video").value;draft.makeup_condition=$("#makeup-condition").value;}
  function checkMarkup(ok,message){return '<span class="check-icon">'+(ok?"✓":"○")+"</span><span>"+esc(message)+"</span>";}
  function updateRegistration(){
    if(!$("#start-button"))return;
    const single=draft.acquisition_mode==="single_video_makeup";
    setText("#plan-flow-description",single?"补做流程：30 秒睁眼静息 → 10 个片段与自评 → 4 道课后题。":"每视频：30 秒睁眼静息 → 10 个片段与自评 → 4 道课后题。两个视频之间可休息约 3 分钟。");
    $("#round-video-fields").hidden=single;
    $("#makeup-video-fields").hidden=!single;
    for(const id of ["high-video","low-video"])$("#"+id).required=!single;
    for(const id of ["makeup-video","makeup-condition"])$("#"+id).required=single;
    const group=subjectGroup(draft.subject_id);$("#sequence-group").value=group?group+" 组":"";$("#round-repeat-note").hidden=single||String(draft.round)!=="2";
    $("#low-video").setCustomValidity(!single&&draft.high_video_id&&draft.high_video_id===draft.low_video_id?"高兴趣和低兴趣不能选择同一主题":"");
    const plan=array(preflight?.plan),node=$("#trial-plan");
    if(plan.length){node.className="plan";node.innerHTML=plan.map((b,i)=>'<div class="plan-item condition-'+esc(b.condition)+'"><span class="plan-index">'+(i+1)+"</span><div><h3>"+esc(b.video?.title||b.video?.video_id)+"</h3><p>"+esc(conditionName(b.condition))+" · "+esc(b.video?.video_id)+"</p><small>"+esc(formatDuration(b.video?.duration_seconds))+" · 10 个片段 · "+quizCount(b)+" 道课后题</small></div></div>").join("");}
    else{node.className="empty-plan";node.textContent="完成上方登记与选题后，查看本轮视频顺序。";}
    const attempts=array(preflight?.previous_attempts),completed=!single&&attempts.some(a=>a.status==="completed"&&(a.acquisition_mode||"round")==="round"),an=$("#previous-attempts"),ak=draft.acquisition_mode+attempts.map(a=>a.session_id+":"+a.status).join("|");
    if(an.dataset.key!==ak){an.dataset.key=ak;an.innerHTML=attempts.length?'<div class="attempts">此被试本轮已有 '+attempts.length+" 次记录：<ul>"+attempts.map(a=>"<li>"+esc(prettyDate(a.started_at_utc))+" · "+esc((a.acquisition_mode==="single_video_makeup"?"单视频补做 · ":"")+ (statusLabels[a.status]||a.status))+"</li>").join("")+"</ul></div>"+(completed?'<label class="checkbox-row"><input type="checkbox" id="confirm-retry" '+(draft.confirm_retry?"checked":"")+'><span>确认重采本轮，并保留之前的全部记录。</span></label>':""):"";$("#confirm-retry")?.addEventListener("change",e=>{draft.confirm_retry=e.target.checked;updateRegistration();});}
    const mediaOk=probeComplete&&probedCatalogKey===catalogKey&&!probeErrors.length&&array(state.media_catalog).length>0;
    $("#media-check").className="check-item "+(mediaOk?"ok":"pending");$("#media-check").innerHTML=checkMarkup(mediaOk,mediaOk?"视频时长与首帧检查通过 · "+probeTotal+" 个视频":probing?"正在检查视频 "+probeDone+" / "+probeTotal+"…":!array(state.media_catalog).length?"视频材料待配置":probeErrors.length?"视频检查未通过":"等待视频兼容性检查");
    const errors=[...new Set([...array(state.readiness_errors),...array(state.preflight_errors),...array(preflight?.errors),...probeErrors].map(errorText))],deviceOk=state.device?.status==="connected"&&state.quality?.data_status==="receiving";
    $("#device-check").className="check-item "+(deviceOk?"ok":"pending");$("#device-check").innerHTML=checkMarkup(deviceOk,deviceOk?"设备正在接收有效 EEG，检查数据尚未正式保存":"等待设备连接与近期有效 EEG");
    $("#readiness-errors").innerHTML=errors.length?'<div class="notice caution compact"><strong>开始前需完成</strong><ul>'+errors.map(e=>"<li>"+esc(e)+"</li>").join("")+"</ul></div>":"";
    $("#start-button").disabled=starting||fetchingPreflight||!connected||!preflight?.plan_id||plan.length!==(single?1:2)||errors.length>0||!mediaOk||!draft.audio_confirmed||completed&&!draft.confirm_retry;
    $("#start-button").textContent=starting?"正在建立采集记录…":"开始 30 秒睁眼静息 →";$("#preflight-button").disabled=starting||fetchingPreflight||!array(state.media_catalog).length;
    for(const id of ["participant-name","subject-id","round","high-video","low-video","acquisition-mode","makeup-video","makeup-condition"])$("#"+id).disabled=starting||(["high-video","low-video"].includes(id)&&single)||(["makeup-video","makeup-condition"].includes(id)&&!single)||(["high-video","low-video","makeup-video"].includes(id)&&!array(state.media_catalog).length);
  }
  async function runPreflight(){
    if(fetchingPreflight||!$("#registration-form")?.reportValidity())return;
    readDraft();fetchingPreflight=true;clearNotice();updateRegistration();const fp=draftFingerprint();
    try{const result=await api("preflight",identityPayload());if(fp!==draftFingerprint())return;preflight=result;startRequestId=crypto.randomUUID();preloadRound(array(result.plan));}catch(e){preflight=null;notice(e.message);}finally{fetchingPreflight=false;updateRegistration();}
  }
  async function synchronizeClock(){
    if(syncBusy)return syncTask;
    syncBusy=true;
    syncTask=(async()=>{
      const samples=[];
      for(let attempt=0;attempt<5;attempt++){
        try{
          const before=performance.now(),response=await fetch("/api/clock",{cache:"no-store"});
          if(!response.ok)continue;
          const sample=await response.json(),after=performance.now();
          if(Number.isFinite(sample.server_monotonic_ns))samples.push({client_midpoint_ms:(before+after)/2,server_monotonic_ns:sample.server_monotonic_ns,rtt_ms:after-before});
        }catch{ /* A failed probe does not replace the last accepted clock sample. */ }
      }
      if(!samples.length)throw new Error("本地时钟探测失败，请检查服务连接");
      const best=samples.reduce((chosen,sample)=>sample.rtt_ms<chosen.rtt_ms?sample:chosen);
      const result=await api("sync",{...best,probe_count:samples.length,selection:"minimum-rtt"});
      if(result.accepted===false&&!activeSession()&&!result.has_usable_sync)throw new Error("未获得低延迟时钟同步，请稍后重新开始");
      return result;
    })().finally(()=>{syncBusy=false;syncTask=null;});
    return syncTask;
  }
  async function startSession(){
    if(starting||$("#start-button")?.disabled)return;const payload={...identityPayload(),plan_id:preflight.plan_id,request_id:startRequestId,audio_confirmed:draft.audio_confirmed,confirm_retry:draft.confirm_retry};
    starting=true;clearNotice();updateRegistration();try{await synchronizeClock();await api("start",payload);dismissedSession=null;}catch(e){notice(e.message);}finally{starting=false;if(!activeSession())updateRegistration();}
  }
  let waveMode="filtered", waveWindow=30, waveStart=0, autoFit=true;
  function waveValue(sample,ch){return sample[(waveMode==="filtered"?"filtered_":"channel_")+ch];}
  function renderBaseline(){
    waveMode="filtered";waveWindow=30;waveStart=0;autoFit=true;
    const b=currentBlock(),attempt=currentBaseline();
    waveBlockId=b?.block_id||null;waveAttemptId=attempt?.baseline_attempt_id||null;waveformUnit=state.config?.uv_verified?"µV":"ADC counts";
    waveHalfRange=5000;waveCenters=[0,0];baselineRequest=null;
    $("#main-content").innerHTML='<section class="card phase-card baseline-card"><div class="phase-header"><div><h2>睁眼静息 · 信号检查</h2><p class="subtitle">视频 '+esc(b?.block_order)+' / '+array(state.session.blocks).length+' · '+esc(b?.video?.title||b?.video?.video_id)+' · 第 '+esc(attempt?.attempt_number||1)+' 次静息</p></div><span id="baseline-phase-badge" class="phase-badge">正在连续记录</span></div>'+
      '<div class="baseline-compact"><div><p class="baseline-instruction">'+esc(state.config?.baseline_instruction||"请保持睁眼，安静静息30秒。")+'</p><p id="baseline-status-note" class="subtitle">满 30 秒后保留波形，确认后再进入视频。</p></div><div class="countdown"><span id="baseline-seconds">30</span><small>秒</small></div></div>'+
      '<div class="baseline-waves"><div class="wave-controls"><select id="wave-mode" aria-label="波形类型"><option value="filtered">滤波后波形</option><option value="raw">原始波形</option></select><select id="wave-window" aria-label="查看时长"><option value="30">完整 30 秒</option><option value="10">局部 10 秒</option><option value="2">局部 2 秒</option></select><label>起点 <input type="range" id="wave-start" min="0" max="0" step="0.1" value="0" disabled></label><label><input id="wave-auto" type="checkbox" checked>统一自适应</label><label>振幅范围 <input type="range" id="wave-range" min="1000" max="15000" step="1" value="5000"></label><label>± <input id="wave-amplitude" type="number" min="1000" max="15000" step="1" value="5000" aria-label="纵轴半幅数值"> '+waveformUnit+'</label><button id="wave-center" class="button secondary">手动居中</button><button id="wave-zero" class="button secondary">回到零点</button><span>只改变显示，不改变保存数据</span></div>'+
      [0,1].map(ch=>'<div class="wave-channel"><div class="wave-caption"><strong>通道 '+ch+' · 时域波形</strong><span id="wave-scale-'+ch+'"></span></div><canvas id="wave-'+ch+'" class="wave-canvas detail-wave" aria-label="通道 '+ch+' 静息脑电波形"></canvas><p id="wave-overflow-'+ch+'" class="wave-overflow" hidden></p></div>').join('')+
      '<div class="wave-channel overview-channel"><div class="wave-caption"><strong>本次 30 秒概览</strong><span>通道 0 / 通道 1 · 共用振幅尺度</span></div><canvas id="wave-overview" class="wave-canvas overview-wave" aria-label="本次30秒双通道脑电概览"></canvas></div><p id="wave-note" class="wave-note">等待新的波形数据。横轴为本次静息经过时间，原始数据完整保存。</p>'+
      '<div class="signal-quality-heading"><h3>噪声提示</h3><span id="signal-quality-status" class="signal-state">等待数据</span></div><p class="wave-note">实验前按原始信号和采样连续性判定。RMS 为最近 5 秒原始信号的去均值结果。</p><div id="baseline-signal-quality" class="signal-quality-grid" aria-live="polite"></div><p id="baseline-warning-history" class="wave-note"></p>'+
      '<div class="baseline-actions"><div class="baseline-restart-fields"><label for="baseline-reason">重做原因</label><select id="baseline-reason"><option value="">请选择原因</option>'+["调整佩戴后重采","突跳或尖峰","缓慢漂移","疑似削顶","长时间平直","其他原因"].map(reason=>'<option>'+reason+'</option>').join('')+'</select><input id="baseline-reason-detail" type="text" maxlength="300" placeholder="补充说明（选填）" aria-label="重做原因补充说明"></div><p class="wave-note">调整耳机佩戴和电极接触后，可直接重新采集。此前脑电、原因与次数都会保留。</p><div class="baseline-action-buttons"><button id="baseline-restart" class="button secondary">重新采集 30 秒</button><button id="baseline-accept" class="button" hidden>确认静息，开始视频</button></div><p id="baseline-action-error" class="notice error compact" role="alert" hidden></p></div></div><div class="baseline-progress"><span id="baseline-progress"></span></div></section>';
    $("#wave-mode").onchange=e=>{waveMode=e.target.value;waveCenters=[0,0];drawWaves();};
    $("#wave-window").onchange=e=>{waveWindow=Number(e.target.value);waveStart=0;const slider=$("#wave-start");slider.value=0;slider.max=30-waveWindow;slider.disabled=waveWindow===30;drawWaves();};
    $("#wave-start").oninput=e=>{waveStart=Number(e.target.value);drawWaves();};
    const slider=$("#wave-range"), number=$("#wave-amplitude"), automatic=$("#wave-auto");
    function setManual(value){
      automatic.checked=autoFit=false;
      waveHalfRange=Math.min(15000,Math.max(1000,Math.round(value)));
      number.value=slider.value=String(waveHalfRange);
      drawWaves();
    }
    slider.oninput=()=>setManual(slider.valueAsNumber);
    number.oninput=()=>{if(number.value!==""&&number.validity.valid)setManual(number.valueAsNumber);};
    number.onchange=()=>setManual(Number.isFinite(number.valueAsNumber)?number.valueAsNumber:waveHalfRange);
    automatic.onchange=()=>{autoFit=automatic.checked;drawWaves();};
    $("#wave-center").addEventListener("click",()=>{const recent=waveSamples.filter(s=>s.time_seconds>=waveStart&&s.time_seconds<=waveStart+waveWindow&&Number.isFinite(waveValue(s,0)));if(!recent.length)return;automatic.checked=autoFit=false;const center=recent.reduce((sum,s)=>sum+waveValue(s,0)+waveValue(s,1),0)/(2*recent.length);waveCenters=[center,center];drawWaves();});
    $("#wave-zero").addEventListener("click",()=>{automatic.checked=autoFit=false;waveCenters=[0,0];drawWaves();});
    $("#baseline-reason").addEventListener("change",updateBaseline);
    $("#baseline-restart").addEventListener("click",()=>void submitBaseline("baseline_restart"));
    $("#baseline-accept").addEventListener("click",()=>void submitBaseline("baseline_accept"));
    drawWaves();updateBaseline();
  }
  function updateBaseline(){
    if(!$("#baseline-seconds"))return;
    const review=state.session?.stage==="baseline_review",duration=Number(state.config?.baseline_seconds)||30,remaining=Math.max(0,Number(state.session?.baseline_remaining_seconds)||0);
    waveElapsed=Math.max(waveElapsed,Math.min(30,review?30:duration-remaining));
    setText("#baseline-seconds",review?0:Math.ceil(remaining));
    setText("#baseline-phase-badge",review?"30 秒已完成 · 等待确认":"正在连续记录");
    setText("#baseline-status-note",review?"本次静息波形已冻结；确认后开始视频，也可调整佩戴后重做。":"请保持睁眼、安静不动。满 30 秒后查看波形并确认。");
    $("#baseline-progress").style.width=Math.min(100,Math.max(0,(duration-remaining)/duration*100))+"%";
    const blocked=baselineBusy||!connected||isPendingFailure()||!currentBaseline()?.baseline_attempt_id;
    $("#baseline-restart").disabled=blocked;
    const qc=currentBaseline()?.qc,firstBlock=currentBlock()?.block_order===1;
    if(review&&qc)setText("#baseline-status-note",(qc.passed?"未发现质量异常。":"质量提示："+qc.reasons.join("；")+"。")+"可自行选择继续或重新采集。");
    $("#baseline-accept").hidden=!review;$("#baseline-accept").disabled=blocked||!review;
    $("#baseline-reason").disabled=baselineBusy;$("#baseline-reason-detail").disabled=baselineBusy;
    setText("#baseline-restart",baselineBusy&&baselineRequest?.kind==="baseline_restart"?"正在保存并重做…":"重新采集 30 秒");
    setText("#baseline-accept",baselineBusy&&baselineRequest?.kind==="baseline_accept"?"正在确认…":firstBlock?"开始实验":"开始视频");
    if(review)setText("#wave-note","本次 30 秒波形已冻结 · "+waveformUnit+" · 固定尺度；确认期间仍连续保存 EEG，不计入本次静息。");
    else if(performance.now()-lastWaveAt>1200)setText("#wave-note",waveSamples.length?"暂未收到新波形，已保留最近画面；采集状态见右侧。":"等待新的波形数据。");
    else setText("#wave-note","10 秒细节 / 30 秒概览 · "+waveformUnit+" · 横轴以主机接收时间为锚点，同批按名义采样间隔展开，仅供观察；未滤波。");
    renderSignalQuality();drawWaves();
  }
  function renderSignalQuality(){
    const quality=state.session?.signal_quality||state.signal_quality||{},review=state.session?.stage==="baseline_review",unavailable=!review&&(!connected||state.device?.status!=="connected"||state.quality?.data_status!=="receiving");
    const status=unavailable?"unavailable":quality.status||"warming_up",labels={warming_up:"正在积累数据",ok:"未见明显异常",warning:"发现异常线索，请复查",unavailable:"当前数据不足或已中断"};
    setText("#signal-quality-status",labels[status]||"等待数据");$("#signal-quality-status").className="signal-state "+(status==="warning"?"warning":status==="ok"?"normal":"pending");
    const number=(value,digits=1)=>typeof value==="number"&&Number.isFinite(value)?value.toFixed(digits):"—";
    $("#baseline-signal-quality").innerHTML=[0,1].map(ch=>{
      const item=array(quality.channels).find(value=>value.channel===ch)||{},warnings=array(item.warnings),showValues=status!=="unavailable";
      const metrics=[["去均值 RMS",item.rms_ac_uv,"µV"],["峰峰值",item.peak_to_peak_uv,"µV"],["最大相邻变化",item.max_step_uv,"µV"],["缓慢基线变化",item.drift_uv,"µV"],["平直持续",item.flat_seconds,"秒"],["候选削顶比例",item.clipping_pct,"%"]];
      return '<section class="signal-channel"><h4>通道 '+ch+'</h4><div class="signal-metrics">'+metrics.map(([label,value,unit])=>'<div><span>'+label+'</span><strong>'+(showValues?number(value):"—")+' <small>'+unit+'</small></strong></div>').join('')+'</div><div class="signal-warning-text '+(warnings.length?'has-warning':'')+'">'+(unavailable?'当前数据不足，请查看设备状态。':warnings.length?warnings.map(w=>esc(w.message||w.code)+(w.observed_earlier?'（本次较早出现）':'')).join('；'):status==='warming_up'?'正在积累数据，暂不作正常判断。':'未见当前规则提示的异常，仍需查看波形。')+'</div></section>';
    }).join('');
    const history=array(currentBaseline()?.warning_history);
    setText("#baseline-warning-history",history.length?"本次已记录 "+history.length+" 类通道异常线索："+history.map(item=>"通道 "+item.channel+" · "+(item.message||item.code)+"（首次 "+number(item.elapsed_seconds)+" 秒）").join("；"):"本次异常记录随静息尝试保存；重做后仍可追溯。");
  }
  async function submitBaseline(kind){
    if(baselineBusy||!controller()||!baselineView()||isPendingFailure())return;
    const attempt=currentBaseline(),reason=kind==="baseline_restart"?[$("#baseline-reason")?.value,$("#baseline-reason-detail")?.value.trim()].filter(Boolean).join("：")||"调整佩戴后重采":"已查看本次静息波形及提示，人工确认继续";
    if(!attempt?.baseline_attempt_id||!reason||kind==="baseline_accept"&&state.session.stage!=="baseline_review")return;
    const body={...sessionPayload(),block_id:currentBlock().block_id,baseline_attempt_id:attempt.baseline_attempt_id,reason},signature=JSON.stringify([kind,body]);
    if(!baselineRequest||baselineRequest.signature!==signature)baselineRequest={kind,signature,body:{...body,request_id:crypto.randomUUID()}};
    const request=baselineRequest;baselineBusy=true;$("#baseline-action-error").hidden=true;updateBaseline();
    try{await api(kind,request.body);}catch(error){if(baselineView()&&currentBaseline()?.baseline_attempt_id===request.body.baseline_attempt_id){setText("#baseline-action-error",error.message+"；可重试本次操作。");$("#baseline-action-error").hidden=false;}}
    finally{baselineBusy=false;if(baselineView())updateBaseline();}
  }
  function resetWaves(){waveSamples=[];waveCursor=-1;waveBlockId=null;waveAttemptId=null;lastWaveAt=0;waveElapsed=0;waveCenters=[0,0];}
  function acceptWaveform(data){
    if(!controller()||state.session.stage!=="baseline_review"||data.session_id!==state.session.session_id||data.block_id!==currentBlock()?.block_id||data.baseline_attempt_id!==currentBaseline()?.baseline_attempt_id)return;
    if(waveBlockId!==data.block_id||waveAttemptId!==data.baseline_attempt_id){resetWaves();waveBlockId=data.block_id;waveAttemptId=data.baseline_attempt_id;}
    const samples=array(data.samples).filter(s=>Number.isFinite(s.sequence)&&s.sequence>waveCursor&&Number.isFinite(s.time_seconds)&&s.time_seconds>=0&&Number.isFinite(s.channel_0)&&Number.isFinite(s.channel_1));
    if(samples.length){
      if(waveCursor>=0&&samples[0].sequence!==waveCursor+1)samples[0]={...samples[0],gap:true};
      for(const sample of samples)waveSamples.push(sample);waveCursor=samples.at(-1).sequence;lastWaveAt=performance.now();
      const capacity=Math.max(7500,Math.min(300000,Math.round((Number(data.nominal_sample_rate)||250)*31)));if(waveSamples.length>capacity)waveSamples.splice(0,waveSamples.length-capacity);
    }
    waveformUnit=data.unit||"ADC counts";if(Number.isFinite(data.elapsed_seconds))waveElapsed=Math.max(waveElapsed,Math.min(30,data.elapsed_seconds));
    drawWaves();
  }
  function drawWaves(){
    const frozen=state?.session?.stage==="baseline_review",stale=!frozen&&performance.now()-lastWaveAt>1200,from=waveStart;
    if(autoFit&&waveSamples.length){
      let lo=Infinity,hi=-Infinity;
      for(const sample of waveSamples){
        if(sample.time_seconds<from||sample.time_seconds>from+waveWindow)continue;
        for(const ch of [0,1]){
          const value=waveValue(sample,ch);
          if(Number.isFinite(value)){lo=Math.min(lo,value);hi=Math.max(hi,value);}
        }
      }
      if(hi>=lo){waveCenters=[(hi+lo)/2,(hi+lo)/2];waveHalfRange=Math.min(15000,Math.max(1000,Math.ceil((hi-lo)*0.55)));
        $("#wave-range").value=String(waveHalfRange);
        if(document.activeElement!==$("#wave-amplitude"))$("#wave-amplitude").value=String(waveHalfRange);}
    }
    for(const ch of [0,1]){
      setText("#wave-scale-"+ch,"中心 "+formatWaveValue(waveCenters[ch])+" · ±"+formatWaveValue(waveHalfRange)+" "+waveformUnit);
      drawWaveCanvas($("#wave-"+ch),[ch],from,from+waveWindow,stale);
      const overflow=waveSamples.filter(s=>s.time_seconds>=from&&s.time_seconds<=from+waveWindow).some(s=>Number.isFinite(waveValue(s,ch))&&Math.abs(waveValue(s,ch)-waveCenters[ch])>waveHalfRange);
      const note=$("#wave-overflow-"+ch);if(note){note.hidden=!overflow;note.textContent="部分波形超出当前画框，请调大纵轴范围或手动居中；超出画框不等于 ADC 削顶。";}
    }
    drawWaveCanvas($("#wave-overview"),[0,1],0,30,stale);
  }
  function formatWaveValue(value){return Math.abs(value)>=1000?String(Math.round(value)):value.toFixed(1);}
  function drawWaveCanvas(canvas,channels,from,to,stale){
    if(!canvas)return;
    const rect=canvas.getBoundingClientRect(),ratio=window.devicePixelRatio||1,w=Math.max(220,rect.width),h=Math.max(110,rect.height),left=68,right=14,top=9,bottom=24,pw=w-left-right,laneHeight=(h-top-bottom)/channels.length;
    canvas.width=Math.round(w*ratio);canvas.height=Math.round(h*ratio);const ctx=canvas.getContext("2d");if(!ctx)return;
    ctx.scale(ratio,ratio);ctx.clearRect(0,0,w,h);ctx.font="10px Segoe UI,Microsoft YaHei,sans-serif";
    ctx.fillStyle="#7c9189";ctx.strokeStyle="#e3ece7";ctx.lineWidth=1;
    const tick=to-from<=2?.5:channels.length===1?2:5;
    for(let second=Math.ceil(from/tick)*tick;second<=to+.001;second+=tick){const x=left+(second-from)/(to-from)*pw;ctx.beginPath();ctx.moveTo(x,top);ctx.lineTo(x,h-bottom);ctx.stroke();ctx.textAlign="center";ctx.fillText(Number(second.toFixed(1))+"s",x,h-7);}
    for(let lane=0;lane<channels.length;lane++){
      const ch=channels[lane],center=waveCenters[ch],yTop=top+lane*laneHeight,yBottom=yTop+laneHeight,mid=(yTop+yBottom)/2,halfHeight=laneHeight/2-10;
      ctx.fillStyle="#7c9189";ctx.textAlign="right";
      for(const value of [-1,0,1]){const y=mid-value*halfHeight;ctx.strokeStyle=value===0?"#c4d6ce":"#e3ece7";ctx.beginPath();ctx.moveTo(left,y);ctx.lineTo(w-right,y);ctx.stroke();ctx.fillText(formatWaveValue(center+value*waveHalfRange),left-7,y+3);}
      if(channels.length>1){ctx.textAlign="left";ctx.fillStyle=ch===0?"#14786b":"#697fa6";ctx.fillText("通道 "+ch,left+5,yTop+10);}
      const values=waveSamples.filter(s=>s.time_seconds>=from&&s.time_seconds<=to);
      ctx.save();ctx.beginPath();ctx.rect(left,yTop,pw,laneHeight);ctx.clip();ctx.strokeStyle=ch===0?"#14786b":"#778baf";ctx.lineWidth=1.2;ctx.globalAlpha=stale ? .45 : 1;ctx.beginPath();let drawing=false,lastTime=null;
      for(const sample of values){const value=waveValue(sample,ch);if(!Number.isFinite(value)){drawing=false;continue;}const x=left+(sample.time_seconds-from)/(to-from)*pw,y=mid-(value-center)/waveHalfRange*halfHeight;if(!drawing||sample.gap||lastTime!==null&&sample.time_seconds<lastTime)ctx.moveTo(x,y);else ctx.lineTo(x,y);drawing=true;lastTime=sample.time_seconds;}
      ctx.stroke();ctx.restore();
      if(!values.length||stale){ctx.fillStyle="#8b9c94";ctx.textAlign="center";ctx.fillText(!values.length?"等待波形数据":"等待新数据 · 已保留最近画面",left+pw/2,mid);}
    }
  }

  function detachVideo(){cancelAnimationFrame(boundaryRaf);boundaryRaf=0;if(currentVideo){suppressMedia=true;currentVideo.pause();currentVideo.removeAttribute("src");currentVideo.load();currentVideo=null;suppressMedia=false;}videoBlockId=null;currentVideoTrial=null;boundaryPending=null;playAttemptKey="";mediaFault=false;playBusy=false;}
  function mediaPayload(kind,extra={}){return {...sessionPayload(),block_id:videoBlockId,trial_id:currentTrial()?.trial_id,event_type:kind,client_event_id:crypto.randomUUID(),client_performance_ms:performance.now(),media_position_ms:Number.isFinite(currentVideo?.currentTime)?currentVideo.currentTime*1000:0,playback_rate:currentVideo?.playbackRate||1,...extra};}
  function sendMedia(payload){mediaQueue=mediaQueue.then(()=>api("media",payload)).catch(e=>{if(!controller())return;mediaFault=true;notice("播放事件未能保存："+e.message);if(currentVideo&&!currentVideo.paused)currentVideo.pause();});return mediaQueue;}
  function validMedia(video){return currentVideo===video&&controller()&&!isPendingFailure()&&currentBlock()?.block_id===videoBlockId;}
  function renderVideo(){
    const b=currentBlock();if(!b?.video?.url){renderWaiting("waiting");notice("当前视频没有有效地址，无法开始播放。");return;}
    $("#main-content").innerHTML='<section class="card video-card"><div class="phase-header"><div><h2>'+esc(b.video.title||b.video.video_id)+'</h2><p class="subtitle">视频 '+esc(b.block_order)+" / "+array(state.session.blocks).length+" · "+esc(conditionName(b.condition))+" · "+esc(formatDuration(b.video.duration_seconds))+'</p></div><span id="segment-progress" class="phase-badge"></span></div><div class="video-stage"><video id="experiment-video" preload="auto" playsinline disablepictureinpicture disableremoteplayback tabindex="-1" aria-label="当前学习视频"></video><div id="video-overlay" class="video-overlay"><p id="video-overlay-text">正在准备视频…</p><button id="play-button" class="button" hidden>点击开始播放</button></div></div><div class="video-footer"><span id="play-status" class="playing-label">等待实际播放</span><span id="round-trial-progress"></span></div></section>';
    const video=$("#experiment-video");currentVideo=video;videoBlockId=b.block_id;currentVideoTrial=currentTrial()?.trial_id||null;video.controls=false;video.loop=false;video.muted=false;video.playbackRate=1;
    video.addEventListener("contextmenu",e=>e.preventDefault());video.addEventListener("ratechange",()=>{if(video.playbackRate!==1)video.playbackRate=1;});
    video.addEventListener("playing",()=>{if(!validMedia(video)||mediaFault||state.session.stage==="probe"){video.pause();return;}$("#video-overlay").hidden=true;sendMedia(mediaPayload("playing"));});
    video.addEventListener("waiting",()=>{if(!validMedia(video)||state.session.stage==="probe"||boundaryPending)return;$("#video-overlay").hidden=false;setText("#video-overlay-text","视频缓冲中，请稍候…");$("#play-button").hidden=true;sendMedia(mediaPayload("waiting"));});
    video.addEventListener("pause",()=>{
      if(suppressMedia||!validMedia(video)||video.ended)return;
      if(boundaryPending){const p=boundaryPending;if(p.sent)return;p.sent=true;sendMedia(mediaPayload("boundary",{trial_id:p.trial_id,planned_media_position_ms:p.target*1000}));}
      else if(state.session.stage!=="probe"&&!mediaFault)sendMedia(mediaPayload("pause"));
    });
    video.addEventListener("ended",()=>{if(validMedia(video))sendMedia(mediaPayload("ended"));});
    video.addEventListener("error",()=>{if(validMedia(video))reportPlaybackFailure(video,"媒体错误 "+(video.error?.code||"")+"："+(video.error?.message||"无法读取或解码"));});
    video.addEventListener("timeupdate",checkBoundary);$("#play-button").addEventListener("click",()=>void tryPlay(video));video.src=b.video.url;video.load();boundaryLoop();
  }
  function updateVideo(){
    const v=currentVideo,t=currentTrial(),s=state.session;if(!v||!t)return;
    if(currentVideoTrial!==t.trial_id){currentVideoTrial=t.trial_id;boundaryPending=null;playAttemptKey="";lastProgressAt=0;}
    setText("#segment-progress","片段 "+t.segment_index+" / 10");setText("#round-trial-progress","本轮 Trial "+t.trial_order_in_round+" / "+array(s.trials).length);
    setText("#play-status",isPendingFailure()?"采集已停止 · 正在收尾":s.stage==="probe"?"视频已暂停 · 请填写片段自评":s.stage==="video_buffering"?"视频缓冲中 · 此区间单独记录":s.stage==="video_playing"?"视频播放中 · 原速与原音轨":"准备继续播放");
    if(isPendingFailure()){$("#video-overlay").hidden=false;setText("#video-overlay-text","采集已停止："+s.pending_failure);$("#play-button").hidden=true;return;}
    if(s.stage==="probe"){$("#video-overlay").hidden=true;if(!v.paused)v.pause();return;}
    if(s.stage==="video_ready"&&!boundaryPending&&!mediaFault&&playAttemptKey!==t.trial_id){playAttemptKey=t.trial_id;void tryPlay(v);}
  }
  async function tryPlay(v){
    if(!validMedia(v)||mediaFault||playBusy||boundaryPending||!["video_ready","video_buffering","video_playing"].includes(state.session.stage))return;
    playBusy=true;$("#play-button").hidden=true;try{await v.play();}
    catch(e){if(currentVideo!==v)return;$("#video-overlay").hidden=false;if(e.name==="NotAllowedError"){setText("#video-overlay-text","浏览器需要一次点击来播放视频声音。");$("#play-button").hidden=false;}else if(e.name!=="AbortError"){setText("#video-overlay-text","视频未能播放，正在保存中断信息。");reportPlaybackFailure(v,e.name+"："+e.message);}}
    finally{playBusy=false;}
  }
  function reportPlaybackFailure(v,message){if(!validMedia(v)||reportedErrors.has(v))return;reportedErrors.add(v);sendMedia(mediaPayload("error",{message}));}
  function checkBoundary(){
    const v=currentVideo,t=currentTrial();if(!v||!t||!validMedia(v)||v.paused||v.ended||boundaryPending||mediaFault||!["video_playing","video_ready"].includes(state.session.stage))return;
    if(Number(t.segment_index)<10&&v.currentTime>=Number(t.planned_end_seconds)){boundaryPending={trial_id:t.trial_id,target:Number(t.planned_end_seconds),sent:false};v.pause();}
  }
  function boundaryLoop(){
    if(!currentVideo)return;checkBoundary();const now=performance.now();
    if(currentVideo&&!currentVideo.paused&&!boundaryPending&&!mediaFault&&controller()&&state.session?.stage==="video_playing"&&now-lastProgressAt>=1000){lastProgressAt=now;sendMedia(mediaPayload("progress"));}
    boundaryRaf=requestAnimationFrame(boundaryLoop);
  }
  function positionProbe(){const layer=$("#probe-layer");if(layer.hidden)return;const r=$(".experiment-column").getBoundingClientRect();layer.style.left=Math.max(0,r.left)+"px";layer.style.width=Math.max(0,Math.min(r.width,innerWidth-Math.max(0,r.left)))+"px";}
  function scaleMarkup(name,cfg,number){
    return '<fieldset><legend><span class="section-number">Q'+number+' · </span>'+esc(cfg.question)+"</legend>"+(cfg.description?'<p class="probe-help">'+esc(cfg.description)+"</p>":"")+
      '<div class="probe-options">'+array(cfg.levels).map(l=>'<label class="probe-option"><input type="radio" name="'+name+'" value="'+l.value+'" required><span><b>'+l.value+"</b><small>"+esc(l.label)+"</small></span></label>").join("")+
      '</div><p id="'+name+'-description" class="selected-description">请选择符合刚才片段实际体验的分值。</p><details class="scale-details"><summary>查看全部分值说明</summary><ol>'+array(cfg.levels).map(l=>"<li><strong>"+esc(l.label)+"</strong>："+esc(l.description)+"</li>").join("")+"</ol></details></fieldset>";
  }
  function openProbe(){
    const t=currentTrial(),b=currentBlock();if(!t||!b||!controller())return;if(probeTrialId===t.trial_id){positionProbe();return;}
    const scales=state.config?.questionnaires;if(array(scales?.attention?.levels).length!==7||array(scales?.effort?.levels).length!==7){notice("量表配置不完整，无法显示正式自评。请中止并检查配置。");return;}
    probeTrialId=t.trial_id;probeRequestId=crypto.randomUUID();probeSubmitting=false;probeOnsetReady=false;
    $("#probe-dialog").innerHTML='<div class="probe-heading"><div><h2 id="probe-title">刚才片段的体验</h2><p>'+esc(b.video.title||b.video.video_id)+" · 片段 "+t.segment_index+' / 10</p></div><span class="phase-badge">视频已暂停</span></div><form id="rating-form" style="display:contents"><div class="probe-content">'+scaleMarkup("attention",scales.attention,1)+scaleMarkup("effort",scales.effort,2)+'</div><div id="probe-error" class="notice error probe-error" role="alert" hidden></div><div class="probe-footer"><button type="button" id="probe-abort" class="button danger-outline">中止本轮</button><button id="rating-submit" type="submit" class="button" disabled>'+(Number(t.segment_index)===10?"提交并进入课后题":"提交并继续播放")+" →</button></div></form>";
    $("#probe-layer").hidden=false;$("#main-content").inert=true;$(".quality-panel").inert=true;positionProbe();
    const form=$("#rating-form"),update=()=>{$("#rating-submit").disabled=!probeOnsetReady||probeSubmitting||isPendingFailure()||!(form.querySelector('[name="attention"]:checked')&&form.querySelector('[name="effort"]:checked'));};
    for(const name of ["attention","effort"])form.querySelectorAll('[name="'+name+'"]').forEach(input=>{
      const show=value=>{const l=scales[name].levels.find(l=>Number(l.value)===Number(value));setText("#"+name+"-description",l?l.value+" · "+l.label+"："+l.description:"请选择符合刚才片段实际体验的分值。");};
      input.addEventListener("change",()=>{show(input.value);update();});input.addEventListener("focus",()=>show(input.value));input.closest("label").addEventListener("mouseenter",()=>show(input.value));input.closest("label").addEventListener("mouseleave",()=>show(form.querySelector('[name="'+name+'"]:checked')?.value));
    });
    $("#probe-abort").addEventListener("click",openAbort);
    form.addEventListener("submit",async e=>{
      e.preventDefault();if(probeSubmitting||!probeOnsetReady||!controller()||isPendingFailure()||!form.reportValidity())return;
      probeSubmitting=true;update();$("#probe-error").hidden=true;const values=new FormData(form);
      try{await api("rating",{...sessionPayload(),block_id:b.block_id,trial_id:t.trial_id,attention_score:Number(values.get("attention")),effort_score:Number(values.get("effort")),request_id:probeRequestId});}
      catch(error){if(probeTrialId===t.trial_id){probeSubmitting=false;$("#probe-error").textContent=error.message;$("#probe-error").hidden=false;update();}}
    });
    requestAnimationFrame(()=>{
      if(probeTrialId!==t.trial_id)return;$("#probe-dialog").focus();if(displayedProbes.has(t.trial_id)){probeOnsetReady=true;update();return;}
      void api("probe_onset",{...sessionPayload(),block_id:b.block_id,trial_id:t.trial_id,client_event_id:crypto.randomUUID(),client_performance_ms:performance.now(),media_position_ms:currentVideo?.currentTime*1000||0}).then(()=>{displayedProbes.add(t.trial_id);if(probeTrialId===t.trial_id){probeOnsetReady=true;update();}}).catch(error=>{if(probeTrialId===t.trial_id){$("#probe-error").textContent="量表呈现事件未能保存："+error.message+"。请中止后检查。";$("#probe-error").hidden=false;}});
    });
  }
  function closeProbe(){if($("#probe-layer").hidden&&!probeTrialId)return;$("#probe-layer").hidden=true;$("#probe-dialog").innerHTML="";$("#main-content").inert=false;$(".quality-panel").inert=false;probeTrialId=null;probeSubmitting=false;probeOnsetReady=false;}
  $("#probe-layer").addEventListener("keydown",e=>{
    if($("#abort-dialog").open)return;if(e.key==="Escape"){e.preventDefault();e.stopPropagation();return;}if(e.key!=="Tab")return;
    const nodes=Array.from($("#probe-dialog").querySelectorAll('button:not([disabled]),input:not([disabled]),summary,[tabindex="0"]')).filter(n=>n.getClientRects().length);
    if(!nodes.length){e.preventDefault();return;}const first=nodes[0],last=nodes.at(-1);
    if(e.shiftKey&&(document.activeElement===first||document.activeElement===$("#probe-dialog"))){e.preventDefault();last.focus();}else if(!e.shiftKey&&document.activeElement===last){e.preventDefault();first.focus();}
  });
  function renderQuiz(){
    const s=state.session,b=currentBlock(),q=s.current_question;if(!q){renderWaiting("waiting");return;}
    quizRequestId=crypto.randomUUID();quizSubmitting=false;questionOnsetReady=false;
    $("#main-content").innerHTML='<section class="card phase-card"><div class="phase-header"><div><h2>课后理解测验</h2><p class="subtitle">'+esc(b?.video?.title||b?.video?.video_id)+'</p></div><span class="phase-badge">题目 '+((Number(s.question_index)||0)+1)+' / '+quizCount(b)+'</span></div><form id="quiz-form" class="quiz-body"><p class="quiz-prompt">'+esc(q.prompt)+'</p><div class="quiz-options">'+array(q.options).map(o=>'<label class="quiz-option"><input type="radio" name="answer" value="'+esc(o.id)+'" required><span><strong>'+esc(o.id)+"</strong>"+esc(o.text)+"</span></label>").join("")+'</div><div id="quiz-error" class="notice error" style="margin-top:18px" role="alert" hidden></div><div class="quiz-actions"><p>请选择一个答案。<br>本阶段仍在连续采集 EEG。</p><button class="button" id="quiz-submit" type="submit" disabled>'+(Number(s.question_index)===quizCount(b)-1?"提交并完成本视频测验":"提交并进入下一题")+" →</button></div></form></section>";
    const form=$("#quiz-form"),update=()=>{$("#quiz-submit").disabled=quizSubmitting||!questionOnsetReady||isPendingFailure()||!form.querySelector('[name="answer"]:checked');};
    form.addEventListener("change",update);form.addEventListener("submit",async e=>{
      e.preventDefault();if(quizSubmitting||!questionOnsetReady||!controller()||isPendingFailure()||!form.reportValidity())return;quizSubmitting=true;update();$("#quiz-error").hidden=true;
      try{await api("quiz_answer",{...sessionPayload(),block_id:b.block_id,question_id:q.question_id,response_option_id:new FormData(form).get("answer"),request_id:quizRequestId});}
      catch(error){if(state.session?.current_question?.question_id===q.question_id&&$("#quiz-error")){quizSubmitting=false;$("#quiz-error").textContent=error.message;$("#quiz-error").hidden=false;update();}}
    });
    requestAnimationFrame(()=>{
      if(state.session?.stage!=="quiz"||state.session.current_question?.question_id!==q.question_id)return;const key=s.session_id+":"+b.block_id+":"+q.question_id;
      if(displayedQuestions.has(key)){questionOnsetReady=true;update();return;}
      void api("question_onset",{...sessionPayload(),block_id:b.block_id,question_id:q.question_id,client_event_id:crypto.randomUUID(),client_performance_ms:performance.now()}).then(()=>{displayedQuestions.add(key);if(state.session?.current_question?.question_id===q.question_id&&$("#quiz-submit")){questionOnsetReady=true;update();}}).catch(error=>{if($("#quiz-error")){$("#quiz-error").textContent="题目呈现事件未能保存："+error.message+"。请中止后检查。";$("#quiz-error").hidden=false;}});
    });
  }
  function renderRest(){
    restRequestId=crypto.randomUUID();restBusy=false;
    $("#main-content").innerHTML='<section class="card phase-card"><div class="phase-header"><div><h2>视频间休息</h2><p class="subtitle">第一个视频及课后题已完成</p></div><span class="phase-badge">EEG 持续记录</span></div><div class="rest-body"><p>可以安静休息片刻，也可以随时提前继续。</p><div class="countdown"><span id="rest-seconds">180</span><small>秒</small></div><button class="button" id="rest-continue">结束休息并继续 →</button><p class="rest-note">接下来先进行第二个视频前的 30 秒睁眼静息，再开始视频。</p><div id="rest-error" class="notice error" hidden></div></div></section>';
    const restId=state.session.rest_id;$("#rest-continue").addEventListener("click",async()=>{if(restBusy||!controller())return;restBusy=true;$("#rest-continue").disabled=true;try{await api("rest_continue",{...sessionPayload(),rest_id:restId,request_id:restRequestId});}catch(e){if($("#rest-continue")){restBusy=false;$("#rest-continue").disabled=false;$("#rest-error").textContent=e.message;$("#rest-error").hidden=false;}}});
  }
  function updateRest(){setText("#rest-seconds",Math.ceil(Math.max(0,Number(state.session?.rest_remaining_seconds)||0)));}
  function renderTerminal(){
    const s=state.session,done=s.status==="completed",summary=s.summary||{},files=array(s.files).length?s.files:["eeg_raw.csv","labels.csv","config.json"],descriptions={"eeg_raw.csv":"本轮连续双通道原始 EEG","labels.csv":"阶段、片段、自评、课后题与质量日志","config.json":"身份、素材、参数和结束摘要"};
    const title=done?(s.acquisition_mode==="single_video_makeup"?"单视频补做完成，数据已保存":"本轮采集完成，数据已保存"):s.status==="save_failed"?"保存失败，请检查已有文件":s.status==="aborted"?"本轮已主动中止":"本轮采集已中断";
    $("#main-content").innerHTML='<section class="card"><div class="terminal-body"><div class="terminal-symbol '+(done?"":"error")+'">'+(done?"✓":"!")+"</div><h2>"+esc(title)+'</h2><p class="terminal-description">'+(done?(s.acquisition_mode==="single_video_makeup"?"1 个视频、1 次静息、10 组双项自评和 4 道课后题已完成，文件保存校验通过。":"2 个视频、2 次静息、20 组双项自评和 8 道课后题已完成，文件保存校验通过。"):esc(s.reason||"已有数据保留；再次尝试将创建新记录。"))+'</p><div class="result-meta"><span>被试 <strong>'+esc(s.subject_id)+"</strong></span><span>第 "+esc(s.round)+" 轮 · "+esc(s.sequence_group)+" 组</span><span>"+esc(statusLabels[s.status])+"</span>"+(summary.actual_rows!==undefined?"<span>EEG 记录 "+esc(summary.actual_rows)+" 行</span>":"")+'</div><p class="subtitle" style="margin-bottom:8px">本轮保存目录</p><div class="output-path">'+esc(s.output_directory||"目录信息尚不可用")+'</div><ul class="file-list">'+files.map(f=>"<li><strong>"+esc(f)+"</strong><span>"+esc(descriptions[f]||"")+"</span></li>").join("")+"</ul>"+(done&&summary.unknown_gap?'<div class="notice caution">本轮存在无法精确估计的 EEG 缺口。请根据 labels.csv 中的 DATA_GAP 记录复核相应片段。</div>':"")+(!done?'<div class="notice caution">'+(s.status==="save_failed"?"请保留现有文件，检查磁盘或服务日志。写盘异常时文件可能不完整。":(s.acquisition_mode==="single_video_makeup"?"本次补做已中断。再次补做将从该视频前的 30 秒静息开始。":"这次记录不是完整实验。重采将从本轮第一个视频前静息重新开始，旧文件不覆盖。"))+"</div>":"")+'<div class="terminal-actions"><button id="new-registration" class="button">返回登记 →</button><button id="retry-registration" class="button secondary">重新采集本轮</button></div></div></section>';
    const back=retry=>{dismissedSession=s.session_id;preflight=null;draft={...blankDraft(),subject_id:s.subject_id,participant_name:s.participant_name||"",round:retry?String(s.round):""};if(retry&&s.acquisition_mode==="single_video_makeup"){draft.acquisition_mode=s.acquisition_mode;draft.makeup_video_id=s.blocks[0].video.video_id;draft.makeup_condition=s.blocks[0].condition;}if(retry)for(const b of array(s.blocks)){if(b.condition==="H")draft.high_video_id=b.video.video_id;if(b.condition==="L")draft.low_video_id=b.video.video_id;}startRequestId=crypto.randomUUID();clearNotice();render();};
    $("#retry-registration").textContent=s.acquisition_mode==="single_video_makeup"?"重新补做该视频":"重新采集本轮";
    $("#new-registration").addEventListener("click",()=>back(false));$("#retry-registration").addEventListener("click",()=>back(true));
  }
  function renderWaiting(view){$("#main-content").innerHTML='<section class="card phase-card"><div class="empty-state"><h2>'+(view==="readonly"?"当前页面为只读状态":view==="saving"?"正在保存与校验":"正在准备实验步骤")+"</h2><p>"+(view==="readonly"?"请在启动本轮实验的原页面继续操作。":"请保持页面打开，等待服务端确认。")+"</p>"+(view==="readonly"?'<p id="readonly-stage" style="margin-top:20px"></p>':"")+"</div></section>";}
  async function probeOne(info){
    return new Promise(resolve=>{
      const v=document.createElement("video");v.preload="auto";v.muted=true;v.playsInline=true;let finished=false;
      const finish=playable=>{if(finished)return;finished=true;clearTimeout(timeout);const d=v.duration;v.removeAttribute("src");v.load();v.remove();resolve({video_id:info.video_id,duration_seconds:Number.isFinite(d)?d:null,playable:playable&&Number.isFinite(d)&&d>0});};
      const timeout=setTimeout(()=>finish(false),20000);v.addEventListener("loadeddata",()=>finish(true),{once:true});v.addEventListener("error",()=>finish(false),{once:true});$("#preload-bin").append(v);v.src=info.url;v.load();
    });
  }
  async function probeCatalog(){
    const catalog=array(state?.media_catalog),key=catalogKey;if(!catalog.length||probing||activeSession())return;
    probing=true;probeDone=0;probeTotal=catalog.length;probeErrors=[];const results=[];
    for(const info of catalog){const r=await probeOne(info);results.push(r);probeDone++;if(!r.playable)probeErrors.push("浏览器无法解码视频："+(info.title||info.video_id));updateRegistration();}
    try{await api("browser_probe",{videos:results});}catch(e){probeErrors.push(e.message);}probing=false;probeComplete=key===catalogKey;probedCatalogKey=key;updateRegistration();
  }
  function preloadRound(plan){document.querySelectorAll("[data-round-preload]").forEach(n=>{n.removeAttribute("src");n.load();n.remove();});for(const b of plan){if(!b.video?.url)continue;const v=document.createElement("video");v.dataset.roundPreload="true";v.preload="auto";v.src=b.video.url;$("#preload-bin").append(v);v.load();}}
  window.addEventListener("keydown",e=>{
    if(e.key==="Escape"&&restingTimer!==null&&!$("#abort-dialog").open){
      e.preventDefault();
      openAbort();
    }
  });
  function openAbort(){if(controller()&&!$("#abort-dialog").open)$("#abort-dialog").showModal();}
  $("#abort-button").addEventListener("click",openAbort);$("#cancel-abort").addEventListener("click",()=>{$("#abort-dialog").close();if(!$("#probe-layer").hidden)$("#probe-abort")?.focus();});
  $("#confirm-abort").addEventListener("click",async()=>{const b=$("#confirm-abort");b.disabled=true;try{if(controller())await api("abort",sessionPayload());$("#abort-dialog").close();}catch(e){notice(e.message);$("#abort-dialog").close();}finally{b.disabled=false;}});
  function setConnection(ok){connected=ok;$("#connection-warning").hidden=ok;if(!ok&&currentVideo&&!currentVideo.paused)currentVideo.pause();render();}
  function connectSocket(){
    if(unloading)return;socket=new WebSocket((location.protocol==="https:"?"wss:":"ws:")+"//"+location.host+"/ws?client_id="+encodeURIComponent(clientId));
    socket.addEventListener("open",()=>{setConnection(true);clearTimeout(reconnectTimer);});
    socket.addEventListener("message",e=>{
      let message;
      try{message=JSON.parse(e.data);}catch{notice("本地服务返回了无效的 JSON 数据。");return;}
      try{
        if(message.type==="state")acceptState(message.state);
        else if(message.type==="waveform")acceptWaveform(message);
      }catch(error){console.error("MindFlow 页面更新失败",error);notice("页面更新失败："+error.message);}
    });
    socket.addEventListener("close",()=>{setConnection(false);if(!unloading)reconnectTimer=setTimeout(connectSocket,1500);});socket.addEventListener("error",()=>setConnection(false));
  }
  window.addEventListener("resize",()=>{positionProbe();if(state?.session?.stage==="baseline_review")drawWaves();});window.addEventListener("scroll",positionProbe,{passive:true});
  window.addEventListener("pagehide",()=>{unloading=true;if(controller()){const payload=JSON.stringify({client_id:clientId,...sessionPayload()});if(!navigator.sendBeacon("/api/unload",new Blob([payload],{type:"application/json"})))void fetch("/api/unload",{method:"POST",headers:{"Content-Type":"application/json"},body:payload,keepalive:true});}socket?.close();});
  window.addEventListener("pageshow",e=>{if(e.persisted)location.reload();});
  setInterval(async()=>{if(!controller()||heartbeatBusy||unloading)return;heartbeatBusy=true;try{await api("heartbeat",{...sessionPayload(),ack_only:true});}catch(e){notice("采集页面心跳失败："+e.message);}finally{heartbeatBusy=false;}},3000);
  setInterval(()=>{if(controller())void synchronizeClock().catch(e=>notice(e.message));},30000);
  void(async()=>{try{const r=await fetch("/api/state",{cache:"no-store"});if(!r.ok)throw new Error("无法读取本地服务状态");acceptState(await r.json());}catch(e){notice(e.message);}connectSocket();})();
})();
