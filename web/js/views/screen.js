/* 文件用途：画面主视图：实时画面、截屏与录屏。 */

import { openSource } from '../core/api.js';
import { el, toast } from '../core/ui.js';
import {
  setActiveSource,
  setSourceState,
  state,
} from '../core/store.js';
import { createVideoStage } from '../components/videoStage.js';
import { createRecordPanel } from '../components/recordPanel.js';

/**
 * 画面主视图。
 *
 * 只装配实时画面和截屏/录屏两个组件。RTSP 地址来自服务端配置，
 * 页面打开后自动连接默认 RTSP 源，不再显示地址编辑区。
 *
 * @returns {{el:HTMLElement, destroy:()=>void}} 视图实例。
 */
export function screenView() {
  let disposed = false; // 卸载后阻止迟到的异步回调继续写 DOM

  // 优先选择 RTSP 拉流源；没有 RTSP 时才回退到服务端默认源。
  const initialSource =
    state.sources.find((item) => item.kind === 'rtsp') ||
    state.sources.find((item) => item.source_id === state.activeSourceId) ||
    state.sources[0] ||
    null;
  if (initialSource) setActiveSource(initialSource.source_id);

  // 实时画面
  const video = createVideoStage({ onRetry: (sourceId) => retrySource(sourceId) });
  // 截屏 / 录屏面板
  const record = createRecordPanel();

  // 视图根节点：左侧画面 + 右侧操作
  const root = el(
    'div',
    { class: 'screen-view' },
    el('div', { class: 'screen-grid' }, video.el, record.el)
  );

  /** 打开服务端配置的 RTSP 源；页面加载时自动执行一次。 */
  async function ensureSource(sourceId) {
    if (!sourceId) return;
    try {
      const result = await openSource(sourceId);
      if (result && result.source_id) setSourceState(result);
    } catch (error) {
      if (!disposed) toast(error.message, 'warn', 'RTSP');
    }
  }

  /** 画面失败遮罩中的“重试连接”：重建 WebRTC 并重新打开服务端会话。 */
  async function retrySource(sourceId) {
    if (!sourceId) return;
    video.retry();
    await ensureSource(sourceId);
  }

  if (initialSource) {
    video.setSource(initialSource);
    ensureSource(initialSource.source_id);
  }

  return {
    el: root,
    /** 卸载子组件（含 WebRTC、WS 订阅与定时器）。 */
    destroy() {
      disposed = true;
      [video, record].filter(Boolean).forEach((component) => component.destroy());
    },
  };
}
