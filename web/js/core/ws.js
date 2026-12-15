/* WebSocket 实时通道：自动重连、主题分发、状态上报。 */

import { setWsStatus } from './store.js';

/**
 * 实时通道客户端。
 *
 * 消息协议（服务端 -> 浏览器）：
 * - `{type:'hello', ...}`：握手完成，可在此之后发送订阅；
 * - `{type:'event', topic, payload}`：按主题分发给订阅者；
 * - `{type:'error', ...}`：服务端拒绝/异常，仅记录不打断连接。
 *
 * 连接策略：指数退避自动重连（0.8s 起，上限 15s），手动退出时不再重连。
 * 该通道是“加速器”而非唯一数据源——断线期间 main.js 会用 HTTP 轮询兜底。
 */
export class RealtimeClient {
  constructor() {
    this.ws = null;                    // 当前 WebSocket 实例
    this.timer = null;                 // 待执行的重连定时器
    this.attempt = 0;                  // 连续失败次数，用于指数退避
    this.manualClose = false;          // 主动断开标志：为 true 时不再重连
    this.connected = false;            // 是否已 open（区别于 readyState）
    this.topicHandlers = new Map();    // topic -> Set<handler>
    this.anyHandlers = new Set();      // 所有事件的旁路订阅（调试页）
    this.helloHandlers = new Set();    // hello 消息订阅
  }

  /**
   * 订阅单个主题。
   * @param {string} topic 主题名，如 `source.state`、`recording.updated`。
   * @param {(payload:any, message:object)=>void} handler 事件回调。
   * @returns {() => void} 退订函数。
   */
  on(topic, handler) {
    if (!this.topicHandlers.has(topic)) this.topicHandlers.set(topic, new Set());
    this.topicHandlers.get(topic).add(handler);
    return () => {
      const set = this.topicHandlers.get(topic); // 该主题订阅集合
      if (set) set.delete(handler);
    };
  }

  /**
   * 订阅所有事件（调试页事件流使用）。
   * @param {(message:object)=>void} handler 收到完整 message。
   * @returns {() => void} 退订函数。
   */
  onAny(handler) {
    this.anyHandlers.add(handler);
    return () => this.anyHandlers.delete(handler);
  }

  /** 订阅握手消息（目前主要用于调试/未来扩展订阅列表）。 */
  onHello(handler) {
    this.helloHandlers.add(handler);
    return () => this.helloHandlers.delete(handler);
  }

  /**
   * 建立连接（幂等：已连接/正在连接时直接返回）。
   *
   * URL 与页面同源，浏览器无需知道内部媒体服务地址。
   * 显式重置 manualClose：允许连接关闭后再次调用 connect()。
   *
   * @sideeffect 更新 state.wsStatus，并在 close 后安排重连。
   */
  connect() {
    if (this.ws && (this.ws.readyState === WebSocket.OPEN || this.ws.readyState === WebSocket.CONNECTING)) {
      return;
    }
    this.manualClose = false;
    const protocol = window.location.protocol === 'https:' ? 'wss:' : 'ws:'; // 按页面协议选 WS 协议
    const url = `${protocol}//${window.location.host}/api/ws`; // 同源实时通道地址
    // attempt>0 说明是重连，UI 上区分“首次连接”和“重连中”。
    this._setStatus(this.attempt > 0 ? 'reconnecting' : 'connecting');
    let socket; // 待建立的连接实例
    try {
      socket = new WebSocket(url);
    } catch (_error) {
      // 构造失败（如地址非法）也走统一退避，避免死循环快速重试。
      this._scheduleReconnect();
      return;
    }
    this.ws = socket;

    socket.addEventListener('open', () => {
      this.connected = true;
      this.attempt = 0; // 连接成功即清零退避计数
      this._setStatus('online');
    });

    socket.addEventListener('message', (event) => {
      // 非 JSON 帧（心跳/代理注入）直接忽略，不能让解析异常中断通道。
      let message; // 解析后的消息
      try {
        message = JSON.parse(event.data);
      } catch (_error) {
        return;
      }
      this._dispatch(message);
    });

    socket.addEventListener('close', () => {
      this.connected = false;
      this._setStatus('offline');
      // 只有非主动关闭才重连，避免页面主动断开后仍反复建连。
      if (!this.manualClose) this._scheduleReconnect();
    });

    socket.addEventListener('error', () => {
      // 浏览器不会给出错误详情；统一转成 close 流程，由 close 决定是否重连。
      try {
        socket.close();
      } catch (_error) {
        /* ignore */
      }
    });
  }

  /** 主动断开并停止重连（页面销毁时调用）。 */
  disconnect() {
    this.manualClose = true;
    this.connected = false;
    if (this.timer) {
      clearTimeout(this.timer);
      this.timer = null;
    }
    this._setStatus('offline');
    if (this.ws) {
      try {
        this.ws.close();
      } catch (_error) {
        /* ignore */
      }
      this.ws = null;
    }
  }

  /**
   * 发送一条 JSON 消息。
   * @param {object} payload 消息体。
   * @returns {boolean} 是否已真正写出（离线时返回 false，调用方可选择重试）。
   */
  send(payload) {
    if (this.ws && this.ws.readyState === WebSocket.OPEN) {
      this.ws.send(JSON.stringify(payload));
      return true;
    }
    return false;
  }

  /** 订阅主题数组；断线时返回 false，重连后由调用方重新订阅。 */
  subscribe(topics) {
    return this.send({ action: 'subscribe', topics });
  }

  /**
   * 按消息类型分发。
   *
   * 顺序很重要：先执行 any 处理器（调试页要看到原始消息），
   * 再按 topic 分发给业务订阅者；每个回调单独 try/catch，
   * 单个视图报错不能影响其它视图的实时更新。
   * @param {object} message 已解析的消息。
   */
  _dispatch(message) {
    if (!message || typeof message !== 'object') return;
    if (message.type === 'hello') {
      for (const handler of this.helloHandlers) { // 逐个通知握手订阅者
        try {
          handler(message);
        } catch (error) {
          console.error('[ws] hello handler', error);
        }
      }
      return;
    }
    if (message.type === 'event') {
      const { topic, payload } = message; // 事件主题与负载
      for (const handler of this.anyHandlers) { // 逐个通知旁路订阅者
        try {
          handler(message);
        } catch (error) {
          console.error('[ws] any handler', error);
        }
      }
      const handlers = this.topicHandlers.get(topic); // 该主题的订阅者
      if (handlers) {
        for (const handler of handlers) { // 逐个通知主题订阅者
          try {
            handler(payload, message);
          } catch (error) {
            console.error(`[ws] topic handler ${topic}`, error);
          }
        }
      }
      return;
    }
    if (message.type === 'error') {
      console.warn('[ws] server error', message);
    }
  }

  /**
   * 安排下一次重连。
   *
   * 退避公式：0.8s * 2^(n-1)，指数最多取 4 次（0.8/1.6/3.2/6.4/12.8s），
   * 再以 15s 封顶，避免服务端长时间不可用时打满连接数。
   * 重复调用会清掉旧定时器，保证同一时刻只有一次待执行重连。
   */
  _scheduleReconnect() {
    if (this.manualClose) return;
    this.attempt += 1;
    const delay = Math.min(15000, 800 * 2 ** Math.min(this.attempt - 1, 4)); // 退避延迟
    if (this.timer) clearTimeout(this.timer);
    this.timer = setTimeout(() => {
      this.timer = null;
      this.connect();
    }, delay);
  }

  /** 把连接状态同步到全局 store（顶部徽标/轮询开关依赖它）。 */
  _setStatus(status) {
    setWsStatus(status);
  }
}

export const realtime = new RealtimeClient(); // 全局实时客户端单例
