/* 文件用途：操作面板：截屏（JPG）与连续录屏（单个 MP4 自动下载）。 */

import { saveSnapshot, startRecording, stopRecording } from '../core/api.js';
import { downloadViaAnchor, el, fmtDuration, toast } from '../core/ui.js';
import {
  setActiveRecording,
  setRecording,
  state,
  subscribe,
} from '../core/store.js';

/* 录制终态：进入这些状态后不再视为“进行中”。 */
const TERMINAL = new Set(['COMPLETED', 'FAILED', 'INCOMPLETE', 'CANCELLED']);

// 按钮图标集
const ICONS = {
  camera:
    '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"><path d="M4 7h3l1.7-2h6.6L17 7h3v12H4z"/><circle cx="12" cy="13" r="3.2"/></svg>',
  record:
    '<svg viewBox="0 0 24 24" fill="none"><circle cx="12" cy="12" r="6" fill="currentColor"/></svg>',
  stop:
    '<svg viewBox="0 0 24 24" fill="none"><rect x="7" y="7" width="10" height="10" rx="1.4" fill="currentColor"/></svg>',
  capture:
    '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"><path d="M4 7h3l1.7-2h6.6L17 7h3v12H4z"/><circle cx="12" cy="13" r="3.2"/></svg>',
};

/** 渲染内置 SVG 图标；名称不存在时输出空图标占位，避免布局塌陷。 */
function icon(name) {
  return el('span', { class: 'ui-icon', html: ICONS[name] || '' });
}

/**
 * 创建“截屏 / 录屏”面板。
 *
 * 只保留两个主操作：
 * 1. 截屏：服务端从当前最新帧编码 JPEG，保存后立即下载；
 * 2. 录屏：服务端连续录制，停止后输出单个 MP4 并立即下载。
 *
 * 状态迁移以接口返回与 WebSocket `recording.updated` 为准，
 * 面板每秒本地重绘只用于推进计时。
 *
 * @returns {{el:HTMLElement, destroy:()=>void}} 组件实例。
 */
export function createRecordPanel() {
  let timer = null; // 1s 计时刷新

  // 截屏按钮文字
  const snapshotLabel = el('span', { class: 'btn-label', text: '截屏' });
  // 截屏按钮
  const snapshotBtn = el(
    'button',
    {
      class: 'btn btn-primary capture-btn',
      id: 'btn-snapshot',
      type: 'button',
      attrs: { title: '保存当前画面为 JPG 并自动下载' },
      on: { click: () => takeSnapshot() },
    },
    icon('camera'),
    snapshotLabel
  );

  // 录制按钮文字
  const recordLabel = el('span', { class: 'btn-label', text: '开始录屏' });
  // 录制按钮
  const recordBtn = el(
    'button',
    {
      class: 'btn capture-btn record-toggle',
      id: 'btn-record',
      type: 'button',
      attrs: { title: '开始/停止服务端连续录制' },
      on: { click: () => toggleRecording() },
    },
    icon('record'),
    recordLabel
  );

  // 空闲状态块
  const idleStatus = el(
    'div',
    { class: 'capture-status-idle' },
    el(
      'div',
      { class: 'capture-status-head' },
      el('span', { class: 'status-dot' }),
      el('span', { class: 'capture-status-title', text: '就绪' })
    ),
    el('div', {
      class: 'capture-status-desc',
      text: '截屏保存为 JPG；录屏保存为单个 MP4，完成后自动下载。',
    })
  );

  // 录制状态标题
  const activeTitle = el('span', { class: 'capture-status-title', text: '录制中' });
  // 录制计时
  const recTimer = el('div', { class: 'rec-timer', text: '00:00' });
  // 录制文件说明
  const recMeta = el('div', { class: 'rec-meta' }, el('span', { text: '单文件 MP4 · 自动下载' }));
  // 录制 ID 文本
  const recId = el('div', { class: 'rec-id', text: '' });
  // 录制中状态块
  const activeStatus = el(
    'div',
    { class: 'capture-status-active hidden' },
    el('div', { class: 'capture-status-head' }, el('span', { class: 'rec-dot' }), activeTitle),
    recTimer,
    recMeta,
    recId
  );
  // 状态区容器
  const statusBox = el('div', { class: 'capture-status' }, idleStatus, activeStatus);

  // 面板状态徽标
  const captureBadge = el('span', { class: 'badge', text: '就绪' });

  // 面板内容区
  const body = el(
    'div',
    { class: 'panel-body capture-body' },
    el(
      'section',
      { class: 'capture-section' },
      el(
        'div',
        { class: 'capture-section-head' },
        el('span', { class: 'capture-section-title', text: '截屏 / 录屏' }),
        el('span', { class: 'capture-section-meta', text: 'CAPTURE' })
      ),
      el('div', { class: 'capture-actions' }, snapshotBtn, recordBtn),
      statusBox
    )
  );

  // 面板根节点
  const root = el(
    'section',
    { class: 'panel capture-panel' },
    el(
      'div',
      { class: 'panel-head capture-head' },
      el(
        'div',
        { class: 'panel-title capture-title' },
        icon('capture'),
        el('span', { text: '截屏与录屏' })
      ),
      captureBadge
    ),
    body
  );

  /** 当前仍在进行的录制（终态或已删除返回 null）。 */
  function activeRecording() {
    const rec = state.activeRecording; // 全局录制对象
    if (!rec || rec.deleted) return null;
    if (TERMINAL.has(rec.state)) return null;
    return rec;
  }

  /** 一次性更新按钮的图标、文案与（可选）类名。 */
  function setButtonState(button, iconElement, iconName, labelElement, label, className) {
    iconElement.innerHTML = ICONS[iconName] || '';
    labelElement.textContent = label;
    if (className) button.className = className;
  }

  /**
   * 重绘按钮与录制状态。
   *
   * 该函数每秒被定时器调用，也被 recording/active-source/sources 事件调用，
   * 因此必须保持幂等：只根据当前 state 推导，不累加任何计数。
   */
  function renderStatus() {
    const rec = activeRecording(); // 当前进行中的录制
    const sourceReady = Boolean(state.activeSourceId); // 是否已选数据源
    const finalizing = Boolean(rec && rec.state === 'FINALIZING'); // 是否收尾中
    snapshotBtn.disabled = !sourceReady;
    recordBtn.disabled = !sourceReady || finalizing;

    if (!rec) {
      recordBtn.className = 'btn capture-btn record-toggle';
      setButtonState(recordBtn, recordBtn.querySelector('.ui-icon'), 'record', recordLabel, '开始录屏');
      captureBadge.className = 'badge';
      captureBadge.textContent = '就绪';
      statusBox.className = 'capture-status';
      idleStatus.classList.remove('hidden');
      activeStatus.classList.add('hidden');
      return;
    }

    recordBtn.className = 'btn capture-btn record-toggle is-recording';
    if (finalizing) {
      setButtonState(recordBtn, recordBtn.querySelector('.ui-icon'), 'stop', recordLabel, '正在收尾…');
      captureBadge.className = 'badge badge-warn';
      captureBadge.textContent = '收尾中';
      statusBox.className = 'capture-status is-recording is-finalizing';
      activeTitle.textContent = '正在收尾';
    } else {
      setButtonState(recordBtn, recordBtn.querySelector('.ui-icon'), 'stop', recordLabel, '停止录屏');
      captureBadge.className = 'badge badge-err';
      captureBadge.textContent = '录制中';
      statusBox.className = 'capture-status is-recording';
      activeTitle.textContent = '录制中';
    }
    idleStatus.classList.add('hidden');
    activeStatus.classList.remove('hidden');

    // 服务端录制时长
    const serverDuration = Number(rec.duration_s) || 0;
    // 录制开始时间戳
    const startedMs = rec.started_at ? Date.parse(rec.started_at) : NaN;
    // 本地推算时长
    const wallDuration = Number.isFinite(startedMs)
      ? Math.max(0, (Date.now() - startedMs) / 1000)
      : 0;
    recTimer.textContent = fmtDuration(Math.max(serverDuration, wallDuration));
    recId.textContent = rec.recording_id || '';
  }

  /** 抓拍当前画面为 JPG，并立即触发浏览器下载。 */
  async function takeSnapshot() {
    if (!state.activeSourceId) {
      toast('请先连接 RTSP 数据源', 'warn');
      return;
    }
    snapshotBtn.disabled = true;
    snapshotLabel.textContent = '保存中…';
    try {
      const result = await saveSnapshot({
        sourceId: state.activeSourceId,
        format: 'JPEG',
        alias: state.defaults.default_alias || 'default_media',
      });
      const sizeKb = Math.max(1, Math.round((Number(result.size_bytes) || 0) / 1024)); // 文件大小
      const sizeText = result.media ? `${result.media.width}×${result.media.height} · ${sizeKb} KB` : `${sizeKb} KB`;
      toast(`${result.filename} · ${sizeText}`, 'ok', '截屏已保存，正在下载');
      if (result.file_id) {
        downloadViaAnchor(`/api/media/${result.file_id}/content?download=1`);
      }
    } catch (error) {
      toast(error.message, 'err', '截屏失败');
    } finally {
      snapshotLabel.textContent = '截屏';
      snapshotBtn.disabled = !state.activeSourceId;
    }
  }

  /** 录屏按钮总开关：有进行中的录制就停止，否则新建。 */
  async function toggleRecording() {
    const rec = activeRecording();
    if (rec) {
      if (rec.state === 'FINALIZING') return;
      await stopCurrent(rec);
    } else {
      await startNew();
    }
  }

  /** 启动新的连续录屏。 */
  async function startNew() {
    if (!state.activeSourceId) {
      toast('请先连接 RTSP 数据源', 'warn');
      return;
    }
    recordBtn.disabled = true;
    recordLabel.textContent = '启动录屏…';
    try {
      const result = await startRecording({
        sourceId: state.activeSourceId,
        alias: state.defaults.default_alias || 'default_media',
      });
      setActiveRecording(result);
      setRecording(result);
      toast('正在连续录制，停止后自动下载 MP4', 'ok', '录屏已开始');
    } catch (error) {
      toast(error.message, 'err', '录屏启动失败');
    } finally {
      renderStatus();
    }
  }

  /** 停止录制，并把服务端生成的单个 MP4 自动下载到本机。 */
  async function stopCurrent(rec) {
    recordBtn.disabled = true;
    recordLabel.textContent = '正在收尾…';
    try {
      const result = await stopRecording(rec.recording_id);
      setRecording(result);
      setActiveRecording(result);
      const file = Array.isArray(result.files) ? result.files[0] : null; // 连续录制只有 1 个文件
      const stateText = result.state === 'COMPLETED' ? '录屏完成' : `录屏结束 (${result.state})`;
      toast(`1 个文件 · ${fmtDuration(result.duration_s)}`, result.state === 'COMPLETED' ? 'ok' : 'warn', stateText);
      if (file) {
        downloadViaAnchor(file.download_url || `/api/media/${file.file_id}/content?download=1`);
      }
    } catch (error) {
      toast(error.message, 'err', '停止录屏失败');
    } finally {
      renderStatus();
    }
  }

  // 退订函数集合
  const unsubs = [
    subscribe('recording', (rec) => {
      if (!rec) return;
      renderStatus();
    }),
    subscribe('active-source', renderStatus),
  ];

  // 初始进行中的录制
  const initialActive = state.sources.find((item) => item.active_recording);
  if (initialActive) setActiveRecording(initialActive.active_recording);
  renderStatus();
  timer = setInterval(renderStatus, 1000);

  return {
    el: root,
    destroy() {
      if (timer) clearInterval(timer);
      unsubs.forEach((fn) => fn());
    },
  };
}
