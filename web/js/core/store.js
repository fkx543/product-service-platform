/* 全局状态 + 轻量事件订阅。页面只保留画面、截屏、录屏所需字段。 */

/* 事件名 -> 处理函数集合。视图在 destroy() 时精确退订，避免残留闭包。 */
const listeners = new Map();

/**
 * 全局单例状态。
 *
 * 约定：
 * - 只有本模块的 setXxx 函数可以修改字段；
 * - 每次修改后 emit 对应事件，视图据此增量重绘；
 * - 不再保存用户、角色、能力集、任务、文件、日志等已移除模块的数据。
 */
export const state = {
  ready: false,
  app: {},                 // 应用元信息（版本、名称）
  sources: [],             // 数据源静态定义（kind/url/transport）
  defaults: {},            // 服务端默认值（默认源/目录/分段）
  sourceStates: new Map(), // source_id -> 运行时状态（state/connected/stats）
  activeSourceId: null,    // 当前选中的数据源
  activeRecording: null,   // 当前进行中的录制（终态时保留最后结果）
  wsStatus: 'connecting',  // WebSocket 状态，驱动顶部徽标与轮询开关
};

/**
 * 订阅状态事件。
 * @param {string} event 事件名。
 * @param {(payload:any)=>void} handler 回调；异常会被捕获，不影响其他订阅者。
 * @returns {() => void} 退订函数，视图 destroy() 时必须调用。
 */
export function subscribe(event, handler) {
  if (!listeners.has(event)) listeners.set(event, new Set());
  listeners.get(event).add(handler);
  return () => {
    const set = listeners.get(event); // 该事件的订阅集合
    if (set) set.delete(handler);
  };
}

/**
 * 广播事件。
 * 复制一份订阅者数组再遍历，允许回调内部退订/新增而不破坏本次迭代。
 */
function emit(event, payload = null) {
  const set = listeners.get(event); // 该事件的订阅集合
  if (!set) return;
  for (const handler of Array.from(set)) {
    try {
      handler(payload);
    } catch (error) {
      console.error(`[store] listener error for ${event}`, error);
    }
  }
}

/**
 * 用 /api/bootstrap 的快照覆盖全局状态。
 *
 * @param {object} data bootstrap 响应体。
 * @sideeffect 覆盖基础字段并 emit('bootstrap')。
 */
export function applyBootstrap(data) {
  state.ready = true;
  state.app = data.app || {};
  state.sources = data.sources || [];
  state.defaults = data.defaults || {};
  state.activeSourceId =
    state.defaults.default_source ||
    (state.sources[0] && state.sources[0].source_id) ||
    null;
  state.sourceStates = new Map();
  for (const source of state.sources) {
    // 分辨率以 bootstrap 的 "1280x720" 初始化，避免等待首条摘要事件时状态条为空。
    const [width, height] = String(source.resolution || '')
      .split('x')
      .map(Number);
    state.sourceStates.set(source.source_id, {
      source_id: source.source_id,
      label: source.label,
      kind: source.kind,
      state: source.state || 'IDLE',
      connected: Boolean(source.connected),
      last_error: null,
      width: width || 0,
      height: height || 0,
      fps: Number(source.fps) || 0,
    });
  }
  emit('bootstrap');
}

/**
 * 合并单个数据源运行时状态。
 * 事件可能只带 state 或只带 stats，因此必须在旧值上合并而不是替换。
 */
export function setSourceState(payload) {
  if (!payload || !payload.source_id) return;
  const previous = state.sourceStates.get(payload.source_id) || {}; // 旧状态快照
  state.sourceStates.set(payload.source_id, { ...previous, ...payload });
  emit('source', payload.source_id);
}

/** 切换当前数据源（会触发画面组件重建传输通道）。 */
export function setActiveSource(sourceId) {
  state.activeSourceId = sourceId;
  emit('active-source', sourceId);
}

/**
 * 合并录制会话状态，并在进入终态时同步 activeRecording。
 * @param {object} recording 录制对象（含 recording_id/state）。
 */
export function setRecording(recording) {
  if (!recording) return;
  if (
    state.activeRecording &&
    state.activeRecording.recording_id === recording.recording_id &&
    ['COMPLETED', 'FAILED', 'INCOMPLETE', 'CANCELLED'].includes(recording.state)
  ) {
    state.activeRecording = { ...state.activeRecording, ...recording };
  }
  emit('recording', recording);
}

/** 显式设置当前录制（启动/恢复时使用），并广播以刷新面板。 */
export function setActiveRecording(recording) {
  state.activeRecording = recording;
  emit('recording', recording);
}

/** 更新 WebSocket 连接状态。 */
export function setWsStatus(status) {
  state.wsStatus = status;
  emit('ws', status);
}
