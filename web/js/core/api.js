/* REST 客户端：统一错误模型、请求追踪与画面/截屏/录屏所需接口。 */

/**
 * 统一的接口错误对象。
 *
 * 后端返回 `{ ok:false, error:{ code, message, details, request_id } }` 时，
 * 这里把业务错误码、HTTP 状态与请求追踪 ID 一并带出，供视图层决定提示文案。
 */
export class ApiError extends Error {
  constructor(message, { code = 'REQUEST_FAILED', status = 0, details = null, requestId = null } = {}) {
    super(message);
    this.name = 'ApiError'; // 错误类型名
    this.code = code; // 业务错误码
    this.status = status; // HTTP 状态码
    this.details = details; // 附加错误详情
    this.requestId = requestId; // 请求追踪 ID
  }
}

/**
 * 生成请求追踪 ID，写入 `X-Request-Id` 便于服务端日志与前端报错对齐。
 * @returns {string} 形如 `web_xxxxxxxxxxxx` 的短 ID。
 */
function newRequestId() {
  if (window.crypto && typeof window.crypto.randomUUID === 'function') {
    return `web_${window.crypto.randomUUID().replace(/-/g, '').slice(0, 12)}`;
  }
  return `web_${Date.now().toString(36)}${Math.random().toString(36).slice(2, 8)}`;
}

/**
 * 统一 REST 请求入口。
 *
 * 本机控制台不携带令牌、不处理 401；请求失败统一转成 {@link ApiError}。
 *
 * @param {string} path 接口路径（同源，如 `/api/health`）。
 * @param {object} [options]
 * @param {string} [options.method='GET'] HTTP 方法。
 * @param {any} [options.body] JSON 请求体；`undefined` 表示不带 body。
 * @param {Object<string,string>} [options.headers] 额外请求头。
 * @param {AbortSignal} [options.signal] 用于取消请求。
 * @returns {Promise<any>} 后端 `data` 字段；空响应体返回 null。
 * @throws {ApiError} 网络错误、HTTP 非 2xx、或 `ok:false` 的业务错误。
 */
export async function request(path, options = {}) {
  const {
    method = 'GET', // HTTP 方法
    body = undefined, // 请求体数据
    headers = {}, // 额外请求头
    signal = undefined, // 取消信号
  } = options;

  const finalHeaders = { Accept: 'application/json', ...headers }; // 最终请求头
  finalHeaders['X-Request-Id'] = newRequestId();

  let payload; // 序列化后的请求体
  if (body !== undefined) {
    finalHeaders['Content-Type'] = 'application/json';
    payload = JSON.stringify(body);
  }

  let response; // fetch 响应对象
  try {
    response = await fetch(path, {
      method,
      body: payload,
      headers: finalHeaders,
      credentials: 'same-origin',
      signal,
    });
  } catch (error) {
    if (error.name === 'AbortError') throw error;
    throw new ApiError('无法连接后端服务，请确认服务已启动', { code: 'NETWORK_ERROR' });
  }

  // 先读文本再尝试 JSON：兼容 204 空响应与网关返回的非 JSON 错误页。
  const text = await response.text(); // 原始响应文本
  let data = null; // 解析后的响应体
  if (text) {
    try {
      data = JSON.parse(text);
    } catch (_error) {
      data = null;
    }
  }

  if (!response.ok || !data || data.ok === false) {
    const error = (data && data.error) || {}; // 服务端错误对象
    throw new ApiError(error.message || `请求失败 (HTTP ${response.status})`, {
      code: error.code || 'HTTP_ERROR',
      status: response.status,
      details: error.details || null,
      requestId: error.request_id || (data && data.request_id) || response.headers.get('X-Request-Id'),
    });
  }

  if (!text) return null;
  return data.data;
}

/* 语法糖封装：保留调用点可读性，实际全部走 request()。 */
export const api = {
  get: (path, options = {}) => request(path, { ...options, method: 'GET' }),
  post: (path, body, options = {}) => request(path, { ...options, method: 'POST', body }),
};

/**
 * 抓拍单帧。
 * @returns {Promise<object>} 含 filename/size_bytes/media 等元数据。
 */
export async function saveSnapshot({ sourceId, format = 'JPEG', alias = 'default_media' }) {
  return api.post('/api/snapshots', { source_id: sourceId, format, alias, timeout_s: 3 });
}

/**
 * 启动服务端连续录制（单个 MP4，不分段）。
 * @param {object} params
 * @param {string} params.sourceId 数据源 ID。
 * @param {string} params.alias 存储别名。
 * @returns {Promise<object>} 录制会话对象（state/recording_id/mode 等）。
 */
export async function startRecording({ sourceId, alias = 'default_media' }) {
  return api.post('/api/recordings', { source_id: sourceId, alias, segment_seconds: 0 });
}

/** 停止录制并等待收尾（可能返回 FINALIZING，随后由事件推进到 COMPLETED）。 */
export async function stopRecording(recordingId) {
  return api.post('/api/recordings/stop', { recording_id: recordingId });
}

/**
 * 打开服务端配置的默认数据源。
 * @param {string} sourceId 数据源 ID。
 * @returns {Promise<object>} 最新源状态（state/connected/last_error）。
 */
export async function openSource(sourceId) {
  return api.post('/api/sources/open', { source_id: sourceId });
}
