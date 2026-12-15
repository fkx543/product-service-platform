/* 文件用途：主画面：WebRTC 预览、缩放/适配/1:1/全屏、OSD、重连与传输状态。 */

import { el, fmtClock, stateText } from '../core/ui.js';
import { state, subscribe } from '../core/store.js';
import { WebRtcPreview } from '../core/webrtc.js';

/**
 * 实时画面组件。
 *
 * 传输策略：
 * - 只使用 WebRTC（aiortc，H.264/SRTP）；
 * - WebRTC 不可用或失败时在遮罩中明确提示，由用户点击“重试连接”恢复；
 * - 不提供 JPEG 单帧轮询或 MJPEG 通道。
 */
/**
 * @param {object} [options]
 * @param {(sourceId:string|null)=>void} [options.onRetry] 点击“重试连接”时的回调，
 *   由画面视图负责重新打开数据源会话。
 * @returns {{el:HTMLElement, setSource:Function, retry:Function, destroy:Function}}
 */
export function createVideoStage({ onRetry = () => {} } = {}) {
  // 当前数据源
  let source = null;
  // 当前运行时状态
  let runtime = {};
  // 是否已出首帧
  let loaded = false;
  // 当前缩放比例
  let zoom = 1;
  let zoomMode = 'fit'; // fit | actual | manual
  // 后端连接状态
  let backendState = 'IDLE';
  // 上一次后端状态
  let previousBackendState = 'IDLE';
  // 本地重连计数
  let reconnectCount = 0;

  // 浏览器不支持 WebRTC 时不再有降级通道，遮罩会给出明确提示。
  const rtcAllowed = WebRtcPreview.supported;

  /* WebRTC 运行态：attempt 是“连接代号”，异步回调据此丢弃过期结果。 */
  let rtc = null;              // WebRtcPreview 实例（懒创建）
  let rtcActive = false;       // 已收到远端流
  let rtcPending = false;      // 协商进行中（含等待首帧）
  let rtcTimer = null;         // 首帧超时定时器
  let rtcAttempt = 0;          // 每次连接/停止自增，用于识别过期回调
  let rtcStats = null;         // 最近一次质量统计
  let rtcCodec = '';           // 服务端选定的编码
  let rtcError = '';           // WebRTC 失败原因（遮罩展示，空表示无错误）

  // 画面标题
  const title = el('span', { class: 'name', text: '未选择数据源' });
  // 状态圆点
  const liveDot = el('span', { class: 'dot' });
  // 状态文字
  const liveText = el('span', { class: 'muted', style: { fontSize: '11px' }, text: '空闲' });

  // 视频元素
  const video = el('video', {
    class: 'video-frame hidden',
    id: 'video-live',
    attrs: {
      autoplay: '',
      playsinline: '',
      muted: '',
      'aria-label': 'WebRTC 实时画面',
    },
  });

  // 遮罩标题
  const overlayTitle = el('div', { class: 'title', text: '未选择数据源' });
  // 遮罩说明
  const overlayDetail = el('div', { class: 'detail', text: '' });
  // 加载指示器
  const overlaySpinner = el('span', { class: 'spinner hidden' });
  // 画面遮罩
  const overlay = el(
    'div',
    { class: 'video-overlay' },
    el(
      'div',
      { class: 'box' },
      overlayTitle,
      overlayDetail,
      el(
        'div',
        { class: 'btn-row', style: { marginTop: '10px' } },
        overlaySpinner,
        el('button', {
          class: 'btn btn-sm',
          type: 'button',
          text: '重试连接',
          on: { click: () => onRetry(source ? source.source_id : null) },
        })
      )
    )
  );

  // 底栏左侧文本
  const footerLeft = el('span', { text: '--' });
  // 底栏右侧文本
  const footerRight = el('span', { text: '--' });

  // 传输方式显示
  const vsTransport = el('span', { class: 'vs-value', text: '--' });
  // 状态显示
  const vsState = el('span', { class: 'vs-value', text: '--' });
  // 帧率显示
  const vsFps = el('span', { class: 'vs-value', text: '--' });
  // 分辨率显示
  const vsSize = el('span', { class: 'vs-value', text: '--' });
  // RTT 显示
  const vsRtt = el('span', { class: 'vs-value', text: '--' });
  // 重连次数显示
  const vsReconnects = el('span', { class: 'vs-value', text: '0' });

  /** 生成画面底部状态条的一项（标签固定，值由外部节点更新）。 */
  function statusItem(label, valueEl) {
    return el(
      'div',
      { class: 'vs-item' },
      el('span', { class: 'vs-key', text: label }),
      valueEl
    );
  }

  // 状态条
  const statusBar = el(
    'div',
    { class: 'video-status' },
    statusItem('传输', vsTransport),
    statusItem('状态', vsState),
    statusItem('帧率', vsFps),
    statusItem('分辨率', vsSize),
    statusItem('网络 RTT', vsRtt),
    statusItem('重连', vsReconnects)
  );

  // 画面视口
  const viewport = el(
    'div',
    { class: 'video-viewport' },
    video,
    overlay
  );

  // 缩放比例文字
  const zoomText = el('span', { class: 'zoom-value', text: '适应' });

  // 工具栏
  const toolbar = el(
    'div',
    { class: 'video-toolbar' },
    el('div', { class: 'video-title' }, liveDot, title, liveText),
    el(
      'div',
      { class: 'video-tools' },
      el('span', { class: 'muted', style: { fontSize: '11px' }, text: '缩放' }),
      el('button', { class: 'btn btn-sm', id: 'btn-zoom-out', type: 'button', text: '−', attrs: { title: '缩小' }, on: { click: () => zoomBy(-0.2) } }),
      zoomText,
      el('button', { class: 'btn btn-sm', id: 'btn-zoom-in', type: 'button', text: '+', attrs: { title: '放大' }, on: { click: () => zoomBy(0.2) } }),
      el('button', { class: 'btn btn-sm', id: 'btn-zoom-fit', type: 'button', text: '适配窗口', attrs: { title: '完整显示画面' }, on: { click: () => setFit() } }),
      el('button', { class: 'btn btn-sm', id: 'btn-zoom-actual', type: 'button', text: '1:1', attrs: { title: '按原始像素显示' }, on: { click: () => setActualSize() } }),
      el('button', {
        class: 'btn btn-sm',
        type: 'button',
        text: '全屏',
        on: {
          click: () => {
            if (!document.fullscreenElement) viewport.requestFullscreen().catch(() => {});
            else document.exitFullscreen().catch(() => {});
          },
        },
      })
    )
  );

  // 画面根节点
  const root = el(
    'section',
    { class: 'video-stage' },
    toolbar,
    statusBar,
    viewport,
    el('div', { class: 'video-footer' }, footerLeft, footerRight)
  );

  /* ---------------- 缩放 ---------------- */

  /**
   * 获取当前画面的原始像素尺寸。
   *
   * 优先级：视频元素自身尺寸 > 运行时元数据 > 源定义里的 resolution。
   * 首帧到达前 videoWidth 是 0，必须逐级回退，否则 1:1 缩放会算出 Infinity。
   *
   * @returns {{width:number,height:number}} 未知时为 0。
   */
  function naturalSize() {
    // 原始宽度
    let width = video.videoWidth || 0;
    // 原始高度
    let height = video.videoHeight || 0;
    width = width || runtime.width || 0;
    height = height || runtime.height || 0;
    if ((!width || !height) && source && source.resolution) {
      // 从分辨率解析宽高
      const [w, h] = String(source.resolution).split('x').map(Number);
      width = width || w || 0;
      height = height || h || 0;
    }
    return { width, height };
  }

  /**
   * 计算“适应窗口”所需的缩放比（取宽高比例的较小值，保证完整显示）。
   * 任一侧尺寸未知时返回 1，避免除零。
   */
  function fitScale() {
    // 画面原始宽高
    const { width, height } = naturalSize();
    // 视口尺寸
    const rect = viewport.getBoundingClientRect();
    if (!width || !height || !rect.width || !rect.height) return 1;
    return Math.min(rect.width / width, rect.height / height);
  }

  /** 把 zoom 应用到视频元素并刷新百分比文案。 */
  function applyZoom() {
    video.style.transform = `scale(${zoom})`;
    zoomText.textContent =
      zoomMode === 'fit' ? '适应' : zoomMode === 'actual' ? '1:1' : `${Math.round(zoom * 100)}%`;
  }

  /** 切到“适应窗口”：zoom 归 1（由 CSS object-fit/尺寸控制实际比例）。 */
  function setFit() {
    zoomMode = 'fit';
    zoom = 1;
    applyZoom();
  }

  /**
   * 切到 1:1：按原始像素显示。
   *
   * 画面本身已被 CSS 缩放到容器大小，因此要抵消 fitScale 才是真实 1:1；
   * 结果钳制在 0.1~8 倍，避免超大分辨率把元素撑到不可操作。
   */
  function setActualSize() {
    // 适应窗口比例
    const scale = fitScale();
    if (!scale) return;
    zoomMode = 'actual';
    zoom = Math.max(0.1, Math.min(8, 1 / scale));
    applyZoom();
  }

  /**
   * 手动缩放。
   * @param {number} delta 相对变化量（±0.15 滚轮 / ±0.2 按钮）。
   * 进入 manual 模式后窗口 resize 不再自动重算缩放。
   */
  function zoomBy(delta) {
    zoomMode = 'manual';
    zoom = Math.max(0.25, Math.min(8, zoom + delta));
    applyZoom();
  }

  /** 窗口/全屏尺寸变化：fit 与 actual 需要重算，manual 保持用户选择。 */
  function handleResize() {
    if (zoomMode === 'actual') setActualSize();
    else if (zoomMode === 'fit') setFit();
  }

  /* ---------------- 状态条 / 遮罩 ---------------- */

  /** 当前实际传输方式文案（WebRTC 带编码 / 连接中 / 无）。 */
  function transportText() {
    if (rtcActive) return rtcCodec ? `WebRTC · ${rtcCodec}` : 'WebRTC';
    if (rtcPending) return 'WebRTC 连接中';
    return '--';
  }

  /** 后端状态 -> 状态条数值颜色类。 */
  function stateToneName(stateName) {
    if (stateName === 'ONLINE') return 'ok';
    if (stateName === 'RECONNECTING') return 'warn';
    if (stateName === 'FAILED') return 'err';
    if (['CONNECTING', 'IDLE', 'STOPPED'].includes(stateName)) return 'info';
    return '';
  }

  /**
   * 刷新画面底部状态条。
   *
   * RTT 仅 WebRTC 可用；失败原因放在传输项的 title 中。
   * 重连次数取“本地计数”和“服务端统计”的较大值，二者更新时机不同，
   * 取大值更接近真实体验。
   */
  function renderStatusBar() {
    // 当前状态名
    const stateName = backendState || 'IDLE';
    vsTransport.textContent = transportText();
    vsTransport.title = rtcError || '';
    vsState.textContent = stateText(stateName);
    vsState.className = `vs-value tone-${stateToneName(stateName)}`;
    // 优先使用浏览器实际解码统计，避免依赖服务端周期遥测。
    const fps = rtcStats?.fps ?? runtime.fps;
    const width = video.videoWidth || runtime.width;
    const height = video.videoHeight || runtime.height;
    vsFps.textContent = fps != null ? `${Number(fps).toFixed(1)} FPS` : '--';
    vsSize.textContent = width && height ? `${width}×${height}` : '--';
    if (rtcStats && rtcStats.rttMs != null) {
      vsRtt.textContent = `${Math.round(rtcStats.rttMs)} ms`;
      vsRtt.title = [
        rtcStats.jitterMs != null ? `抖动 ${rtcStats.jitterMs.toFixed(1)} ms` : '',
        rtcStats.lossPercent != null ? `丢包 ${rtcStats.lossPercent.toFixed(2)}%` : '',
        rtcStats.framesDecoded != null ? `已解码 ${rtcStats.framesDecoded} 帧` : '',
      ]
        .filter(Boolean)
        .join(' · ');
    } else {
      vsRtt.textContent = rtcActive ? '检测中' : '--';
      vsRtt.title = 'RTT 仅对 WebRTC 通道可用';
    }
    // 服务端重连次数
    const serverReconnects = Number(runtime.stats?.reconnects);
    // 最终重连次数
    const totalReconnects = Math.max(
      reconnectCount,
      Number.isFinite(serverReconnects) ? serverReconnects : 0
    );
    vsReconnects.textContent = String(totalReconnects);
    vsReconnects.className = `vs-value ${totalReconnects > 0 ? 'tone-warn' : ''}`.trim();
  }

  /**
   * 把底层错误文本翻译成现场可执行的提示。
   *
   * 设备端常见失败：MediaMTX 未启动、RTSP 路径无推流、网络超时、
   * 摄像头被占用、解码/OpenCV 异常。匹配不到时回退展示原始错误，
   * 同时保留原文（排查需要）。
   *
   * @param {string} text 原始 last_error。
   * @returns {{title:string, detail:string}}
   */
  function friendlyFailure(text) {
    // 原始错误文本
    const raw = String(text || '');
    if (/未启动|端口未监听|Connection refused|actively refused|WinError/i.test(raw)) {
      return {
        title: '未检测到 RTSP 服务',
        detail: '请先启动 MediaMTX（默认 8554），或检查 RTSP 地址是否可达',
      };
    }
    if (/404|Not Found|路径不存在|no stream/i.test(raw)) {
      return {
        title: 'RTSP 路径不存在或暂无推流',
        detail: '请启动摄像头推流到 /cam，或确认 RTSP 地址中的路径正确',
      };
    }
    if (/超时|timeout|timed out|stimeout/i.test(raw)) {
      return { title: '连接超时', detail: '检查网络、RTSP 地址与防火墙端口' };
    }
    if (/占用|busy|in use|无法打开摄像头/i.test(raw)) {
      return { title: '摄像头被占用', detail: '关闭其他使用摄像头的程序后重试' };
    }
    if (/解码|codec|OpenCV|opencv/i.test(raw)) {
      return {
        title: '视频解码失败',
        detail: '确认推流为 H.264，并检查 OpenCV/FFmpeg 是否可用',
      };
    }
    return {
      title: '数据源不可用',
      detail: raw || '请检查摄像头或 RTSP 推流是否已启动',
    };
  }

  /**
   * 控制画面遮罩（未选源/连接中/断线/失败/已停止/首帧等待）。
   *
   * 遮罩只在“画面不可信”时出现：已 loaded 且 ONLINE 时完全不挡画面。
   * WebRTC 协商中、失败后分别给出不同文案，便于判断当前传输阶段。
   * 开发人员可 hover 查看原始错误（title）；普通用户不暴露底层细节。
   */
  function renderOverlay() {
    // 运行时状态名
    const stateName = runtime.state || 'IDLE';
    // 是否显示遮罩
    let visible = false;
    // 遮罩标题
    let titleText = '';
    // 遮罩说明
    let detail = '';
    // 是否显示加载动画
    let spinner = false;

    if (!source) {
      visible = true;
      titleText = '未选择数据源';
      detail = '请在左侧选择一个图像数据源';
    } else if (stateName === 'IDLE') {
      visible = true;
      titleText = '画面未启动';
      detail = '点击“打开 / 重连”建立数据源会话';
    } else if (stateName === 'CONNECTING') {
      visible = true;
      titleText = '正在连接数据源';
      detail = `${source.source_id} · 等待握手与首帧`;
      spinner = true;
    } else if (stateName === 'RECONNECTING') {
      visible = true;
      // 翻译后的失败信息
      const failure = friendlyFailure(runtime.last_error);
      titleText = '视频流中断，正在自动重连';
      detail = `${failure.detail}（已重连 ${Math.max(reconnectCount, Number(runtime.stats?.reconnects) || 0)} 次）`;
      spinner = true;
    } else if (stateName === 'FAILED') {
      visible = true;
      // 翻译后的失败信息
      const failure = friendlyFailure(runtime.last_error);
      titleText = failure.title;
      detail = failure.detail;
    } else if (stateName === 'STOPPED') {
      visible = true;
      titleText = '画面已停止';
      detail = '可重新打开数据源以恢复画面';
    } else if (!loaded) {
      visible = true;
      if (rtcPending) {
        titleText = '正在建立 WebRTC 连接';
        detail = `${source.source_id} · 使用 WebRTC 低延迟传输`;
        spinner = true;
      } else if (rtcError) {
        titleText = 'WebRTC 画面不可用';
        detail = `${rtcError}，请点击“重试连接”`;
      } else {
        titleText = '正在接收视频帧';
        detail = `${source.source_id} · 使用 WebRTC 低延迟传输`;
        spinner = true;
      }
    }

    overlayDetail.title = runtime.last_error || '';
    overlay.classList.toggle('hidden', !visible);
    overlayTitle.textContent = titleText;
    overlayDetail.textContent = detail;
    overlaySpinner.classList.toggle('hidden', !spinner);
  }

  /** 刷新画面底部信息：源 ID、分辨率、帧率、帧时间与当前传输方式。 */
  function renderFooter() {
    if (!source) {
      footerLeft.textContent = '--';
      footerRight.textContent = '--';
      return;
    }
    // 分辨率/帧率优先使用浏览器实际解码结果
    const width = video.videoWidth || runtime.width;
    const height = video.videoHeight || runtime.height;
    const resolution = width && height ? `${width}×${height}` : '--';
    const fpsValue = rtcStats?.fps ?? runtime.fps;
    const fps = fpsValue != null ? `${Number(fpsValue).toFixed(1)}fps` : '--';
    // 帧时间文本：服务端摘要不可用时显示当前时间
    const ts = runtime.timestamp
      ? fmtClock(new Date(runtime.timestamp * 1000))
      : rtcActive
        ? fmtClock(new Date())
        : '--';
    footerLeft.textContent = `${source.source_id}  ·  ${resolution}  ·  ${fps}  ·  ${ts}`;
    footerRight.textContent = rtcActive ? 'WebRTC' : '--';
  }

  /* ---------------- WebRTC ---------------- */

  /**
   * 记录 WebRTC 失败并回到“等待用户重试”状态。
   *
   * 不再自动轮询 JPEG 或频繁重建连接：遮罩明确说明失败原因，
   * 用户点击“重试连接”后才会重新协商，避免长期故障时刷屏日志。
   *
   * @param {string} reason 面向用户的失败原因。
   */
  function failRtc(reason) {
    stopRtc();
    loaded = false;
    rtcError = reason || 'WebRTC 连接失败';
    footerRight.textContent = '--';
    renderStatusBar();
    renderOverlay();
  }

  /**
   * 停止 WebRTC 并作废所有在途异步回调。
   *
   * rtcAttempt 自增是核心：connect 的 onStream/onStats/onState 与首帧超时
   * 都会先比较 attempt，旧连接迟到的回调因此不会把新连接的状态覆盖掉
   * （典型场景：快速切源后旧 PC 才触发 closed）。
   *
   * @sideeffect 清定时器、停统计、关闭 PC、清空 video.srcObject。
   */
  function stopRtc() {
    rtcAttempt += 1;
    if (rtcTimer) {
      clearTimeout(rtcTimer);
      rtcTimer = null;
    }
    rtcPending = false;
    // 停止前是否出流
    const wasActive = rtcActive;
    rtcActive = false;
    rtcCodec = '';
    if (rtc) rtc.stopStats();
    rtcStats = null;
    if (rtc) rtc.close();
    try {
      video.pause();
    } catch (_error) {
      /* ignore */
    }
    video.srcObject = null;
    video.classList.add('hidden');
    if (wasActive) {
      applyZoom();
      renderStatusBar();
    }
  }

  /**
   * 建立 WebRTC 预览。
   *
   * 前置条件：有源、服务端 ONLINE、没有在途/已建立的连接。
   * 浏览器不支持 WebRTC 时直接显示错误遮罩。
   *
   * 失败处理：
   * - connect 抛错（协商失败）-> 显示失败原因，等待手动重试；
   * - 协商成功、收到 track 但 5s 内没有 loadeddata（首帧超时）-> 同上；
   * - 已收到流后连接 failed/closed 或视频轨 ended -> 同上。
   *
   * attempt 代号贯穿所有异步回调，确保快速切源时旧结果被丢弃。
   */
  function startWebRtc() {
    if (!source || backendState !== 'ONLINE') return;
    if (rtcPending || rtcActive) return;
    if (!rtcAllowed) {
      rtcError = '当前浏览器不支持 WebRTC';
      loaded = false;
      renderStatusBar();
      renderOverlay();
      return;
    }

    rtcPending = true;
    rtcError = '';
    const attempt = ++rtcAttempt;
    if (!rtc) rtc = new WebRtcPreview();
    // 目标源 ID
    const targetId = source.source_id;
    loaded = false;
    footerRight.textContent = 'WebRTC 连接中';
    renderStatusBar();
    renderOverlay();

    rtc
      .connect(targetId, {
        onStream: (stream) => {
          // 双重校验：连接代号 + 源 ID，防止切源后旧 track 抢占画面。
          if (attempt !== rtcAttempt) return;
          if (!source || source.source_id !== targetId) return;
          rtcPending = false;
          rtcActive = true;
          rtcError = '';
          // 收到 track 不等于收到画面；等 loadeddata 再隐藏遮罩。
          loaded = false;
          video.srcObject = stream;
          video.classList.remove('hidden');
          video.play().catch(() => {});
          const videoTrack = stream.getVideoTracks()[0];
          if (videoTrack) {
            videoTrack.addEventListener('ended', () => {
              if (attempt !== rtcAttempt) return;
              failRtc('WebRTC 视频轨已结束');
            });
          }
          applyZoom();
          footerRight.textContent = 'WebRTC 等待画面';
          renderStatusBar();
          renderOverlay();
        },
        onStats: (stats) => {
          if (attempt !== rtcAttempt || !rtcActive) return;
          rtcStats = stats;
          renderStatusBar();
          renderFooter();
        },
        onState: (stateName) => {
          if (attempt !== rtcAttempt) return;
          // 只有“已经出流后”的 failed/closed 才需要报错；协商阶段的失败
          // 会由 connect 的 catch 处理，避免重复提示。
          if (!rtcActive || (stateName !== 'failed' && stateName !== 'closed')) return;
          failRtc('WebRTC 连接中断');
        },
      })
      .then((answer) => {
        if (attempt !== rtcAttempt) return;
        if (answer && answer.codec && answer.codec !== 'auto') {
          rtcCodec = answer.codec;
          renderStatusBar();
        }
        if (loaded) return;
        // 协商成功、收到 track 都 ≠ 出帧：给 5 秒等 loadeddata。
        rtcTimer = setTimeout(() => {
          rtcTimer = null;
          if (attempt !== rtcAttempt) return;
          if (loaded || !source || backendState !== 'ONLINE') return;
          failRtc('WebRTC 首帧超时');
        }, 5000);
      })
      .catch(() => {
        if (attempt !== rtcAttempt) return;
        failRtc('WebRTC 协商失败');
      });
  }

  /* ---------------- 数据源 / 状态机 ---------------- */

  /**
   * 切换/更新当前数据源。
   *
   * 只有源 ID 变化（或 force）时才重建传输通道并重置缩放；
   * 同一个源的元数据刷新（label/分辨率）不应打断正在播放的画面。
   *
   * @param {object|null} nextSource 源定义。
   * @param {object} [options]
   * @param {boolean} [options.force=false] 强制重建（“重试连接”使用）。
   */
  function setSource(nextSource, { force = false } = {}) {
    // 是否换了数据源
    const changed = !source || source.source_id !== nextSource.source_id;
    source = nextSource || null;
    if (!source) {
      stopRtc();
      rtcError = '';
      title.textContent = '未选择数据源';
      renderRuntime({ state: 'IDLE' });
      return;
    }
    // RTSP 源的配置标签可能包含旧地址，标题使用稳定名称；当前地址以左侧输入框为准。
    title.textContent = source.kind === 'rtsp' ? 'RTSP 实时画面' : source.label || source.source_id;
    if (changed || force) {
      setFit();
      stopRtc();
      rtcError = '';
      previousBackendState = 'IDLE';
      loaded = false;
      renderStatusBar();
    }
    runtime = state.sourceStates.get(source.source_id) || runtime;
    renderRuntime(runtime);
  }

  /**
   * 应用一份数据源运行时状态，并驱动传输层状态机。
   *
   * 迁移规则：
   * - 首次进入 ONLINE：清掉旧通道，重新建立 WebRTC（可从失败状态恢复）；
   * - 持续 ONLINE 且没有任何通道、且无失败记录：补建 WebRTC；
   * - 任何非 ONLINE：拆掉 WebRTC，画面回到遮罩态。
   *
   * 重连计数只统计 RECONNECTING -> ONLINE 的成功恢复，不统计首次连接。
   *
   * @param {object} next 运行时状态（state/stats/last_error/width/height/fps…）。
   */
  function renderRuntime(next) {
    runtime = next || {};
    // 当前状态名
    const stateName = runtime.state || 'IDLE';
    backendState = stateName;
    // 是否刚进入在线
    const enteredOnline = stateName === 'ONLINE' && previousBackendState !== 'ONLINE';
    // 之前是否重连中
    const wasReconnecting = previousBackendState === 'RECONNECTING';
    previousBackendState = stateName;
    if (enteredOnline && wasReconnecting) reconnectCount += 1;

    liveDot.className = `dot ${stateName === 'ONLINE' ? 'live' : stateName === 'RECONNECTING' ? 'warn' : stateName === 'FAILED' ? 'err' : ''}`.trim();
    liveText.textContent = stateText(stateName);

    if (stateName === 'ONLINE') {
      if (enteredOnline) {
        // 刚从断线/失败恢复：旧会话可能已失效，全部重建。
        stopRtc();
        rtcError = '';
        startWebRtc();
      } else if (!rtcActive && !rtcPending && !rtcError) {
        // 在线但没有任何通道（例如建链被取消）：补一次。
        startWebRtc();
      }
    } else {
      stopRtc();
      rtcError = '';
      loaded = false;
      renderStatusBar();
    }

    renderOverlay();
    renderFooter();
    renderStatusBar();
  }

  /* ---------------- 事件 ---------------- */

  video.addEventListener('loadeddata', () => {
    // 只有 WebRTC 生效时才把它当作“首帧到达”。
    if (!rtcActive) return;
    loaded = true;
    rtcError = '';
    if (rtcTimer) {
      clearTimeout(rtcTimer);
      rtcTimer = null;
    }
    footerRight.textContent = 'WebRTC';
    if (zoomMode === 'actual') setActualSize();
    renderStatusBar();
    renderOverlay();
  });
  video.addEventListener('error', () => {
    if (!rtcActive) return;
    failRtc('WebRTC 播放失败');
  });

  // 滚轮缩放需要 preventDefault，因此显式 passive:false（否则浏览器会忽略）。
  const onWheel = (event) => {
    if (!source) return;
    event.preventDefault();
    zoomBy(event.deltaY < 0 ? 0.15 : -0.15);
  };
  // 双击在“适应/1:1”之间切换，符合看图工具的习惯。
  const onDoubleClick = () => {
    if (zoomMode === 'actual') setFit();
    else setActualSize();
  };
  viewport.addEventListener('wheel', onWheel, { passive: false });
  viewport.addEventListener('dblclick', onDoubleClick);
  window.addEventListener('resize', handleResize);
  document.addEventListener('fullscreenchange', handleResize);

  // 只订阅当前数据源的运行时状态；页面不再提供源切换。
  const unsubs = [
    subscribe('source', (sourceId) => {
      if (!source || sourceId !== source.source_id) return;
      const next = state.sourceStates.get(sourceId); // 最新运行时状态
      if (next) renderRuntime(next);
    }),
  ];

  // 初始数据源
  const initial = state.sources.find((item) => item.source_id === state.activeSourceId) || state.sources[0];
  if (initial) setSource(initial);
  else renderRuntime({ state: 'IDLE' });

  return {
    el: root,
    setSource,
    /**
     * 强制重连当前源：拆掉现有连接并把状态看作“重新进入 ONLINE”，
     * 从而触发一次全新的 WebRTC 建链。
     *
     * @param {boolean} [force=false] 为 true 时即使当前已出帧也重建，
     *   用于 RTSP 地址变更后强制切换新流。
     */
    retry(force = false) {
      if (!source) return;
      // 非强制时，协商中或已正常出帧不重复拆链；只有失败/黑屏才重建。
      if (!force && (rtcPending || (rtcActive && loaded))) return;
      stopRtc();
      rtcError = '';
      previousBackendState = 'IDLE';
      renderRuntime(state.sourceStates.get(source.source_id) || { state: 'IDLE' });
    },
    /** 卸载：退订、清定时器、关闭连接、移除全局监听与媒体引用。 */
    destroy() {
      unsubs.forEach((fn) => fn());
      stopRtc();
      viewport.removeEventListener('wheel', onWheel);
      viewport.removeEventListener('dblclick', onDoubleClick);
      window.removeEventListener('resize', handleResize);
      document.removeEventListener('fullscreenchange', handleResize);
      video.srcObject = null;
    },
  };
}
