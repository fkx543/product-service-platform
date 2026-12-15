/* WebRTC 预览客户端：信令走产品服务 REST，媒体走 SRTP。
 *
 * 约束：
 * - offer/answer 通过产品服务 REST 完成，浏览器不直连 MediaMTX；
 * - 只接收视频（recvonly），音频不参与；
 * - 失败时由 videoStage 显示错误遮罩并等待用户重试，不再轮询单帧 JPEG。
 */

import { api } from './api.js';

const ICE_WAIT_MS = 3000; // ICE 候选最长等待毫秒数

/**
 * 等待 ICE 候选收集完成或超时。
 *
 * 本客户端采用“非 Trickle”模式：必须等本地 SDP 里带齐候选再一次性 POST 给
 * 服务端，因此需要有界等待；超时也继续协商（部分候选仍可用），由后续
 * connectionState 失败进入错误遮罩，而不是在这里抛错卡死 UI。
 *
 * @param {RTCPeerConnection} pc 连接对象。
 * @param {number} [timeout=3000] 最长等待毫秒数。
 * @returns {Promise<void>} 收集完成或超时后 resolve。
 */
function waitForIce(pc, timeout = ICE_WAIT_MS) {
  if (pc.iceGatheringState === 'complete') return Promise.resolve();
  return new Promise((resolve) => {
    let done = false; // 是否已完成等待
    const finish = () => { // 结束等待
      if (done) return;
      done = true;
      pc.removeEventListener('icegatheringstatechange', onChange);
      clearTimeout(timer);
      resolve();
    };
    const onChange = () => { // 候选收集状态变化
      if (pc.iceGatheringState === 'complete') finish();
    };
    const timer = setTimeout(finish, timeout); // 超时兜底定时器
    pc.addEventListener('icegatheringstatechange', onChange);
  });
}

/**
 * 单路 WebRTC 预览会话。
 *
 * 生命周期：connect() -> ontrack(onStream) -> getStats 轮询 -> close()。
 * 同一实例同一时刻只维护一条连接；切换数据源时先 close 再重建，
 * 避免旧连接的 track 继续占用解码器。
 */
export class WebRtcPreview {
  constructor() {
    this.pc = null;            // 当前 RTCPeerConnection
    this.sessionId = null;     // 服务端会话 ID，用于 close 时回收
    this.sourceId = null;      // 正在预览的源
    this._statsTimer = null;   // getStats 轮询定时器
    this._lastFrames = null;   // 上次采样累计解码帧数
    this._lastStatsAt = 0;     // 上次采样时间（performance.now）
  }

  /** 浏览器是否具备 WebRTC 能力（不支持时 videoStage 显示错误提示）。 */
  static get supported() {
    return typeof window.RTCPeerConnection === 'function';
  }

  /** 是否已建立连接对象（不代表已收到首帧）。 */
  get active() {
    return Boolean(this.pc);
  }

  /**
   * 与指定数据源建立 recvonly 预览。
   *
   * 流程：offer -> 等 ICE -> POST 给产品服务换取 answer -> setRemoteDescription。
   * 信令走同源 REST，浏览器不直连媒体服务器，也不暴露内部 SRTP 地址。
   *
   * @param {string} sourceId 数据源 ID。
   * @param {object} [handlers]
   * @param {(stream:MediaStream)=>void} [handlers.onStream] 收到远端视频流。
   * @param {(state:RTCPeerConnectionState)=>void} [handlers.onState] 连接状态变化。
   * @param {(stats:object)=>void} [handlers.onStats] 周期性质量统计。
   * @returns {Promise<object>} 服务端 answer（含 session_id/codec）。
   * @throws {Error} 协商失败（网络/浏览器/服务端拒绝）；调用方负责展示错误。
   */
  async connect(sourceId, { onStream, onState, onStats } = {}) {
    // 单实例单连接：先确保旧会话完全释放，再建新连接。
    this.close();
    // iceServers 为空：预览走同网段/本机，由服务端聚合候选，无需 STUN/TURN。
    const pc = new RTCPeerConnection({ iceServers: [] }); // 新建对等连接
    this.pc = pc;
    this.sourceId = sourceId;

    // 只接收视频；音频不参与预览，减少带宽与解码开销。
    pc.addTransceiver('video', { direction: 'recvonly' });
    pc.ontrack = (event) => {
      if (this.pc !== pc) return;
      const stream =
        event.streams && event.streams[0]
          ? event.streams[0]
          : new MediaStream([event.track]); // 远端视频流
      if (onStream) onStream(stream);
    };
    pc.onconnectionstatechange = () => {
      // 旧连接关闭是异步的；只有当前 pc 的状态才允许影响 UI，避免误杀新连接。
      if (this.pc !== pc) return;
      if (onState) onState(pc.connectionState);
    };

    try {
      const offer = await pc.createOffer(); // 本地 offer
      await pc.setLocalDescription(offer);
      await waitForIce(pc);
      const answer = await api.post( // 服务端 answer
        `/api/sources/${encodeURIComponent(sourceId)}/webrtc/offer`,
        { sdp: pc.localDescription.sdp, type: 'offer' }
      );
      this.sessionId = answer.session_id;
      await pc.setRemoteDescription({ type: answer.type, sdp: answer.sdp });
      if (onStats) this.startStats(onStats);
      return answer;
    } catch (error) {
      // 协商失败必须主动回收服务端会话，否则会占用并发预览配额。
      this.close();
      throw error;
    }
  }

  /**
   * 启动质量统计轮询（默认 2 秒一次）。
   *
   * 只取 UI 需要的五项：RTT、抖动、丢包率、已解码帧数、累计字节。
   * 统计失败（连接已关/浏览器限制）静默忽略，不影响画面。
   *
   * @param {(stats:object)=>void} onStats 统计回调。
   * @param {number} [interval=2000] 轮询间隔（毫秒）。
   */
  startStats(onStats, interval = 2000) {
    this.stopStats();
    this._lastFrames = null;
    this._lastStatsAt = 0;
    // 单次采样：只在上报期间读取当前 pc，连接切换后旧结果直接丢弃。
    const collect = async () => { // 单次采样函数
      const pc = this.pc; // 当前连接快照
      if (!pc || pc.connectionState === 'closed') return;
      try {
        const report = await pc.getStats(); // 连接统计报告
        if (this.pc !== pc) return;
        let inbound = null; // 视频入站统计
        let pair = null; // 选中的候选对
        report.forEach((item) => { // 遍历统计项
          if (
            item.type === 'inbound-rtp' &&
            (item.kind === 'video' || item.mediaType === 'video')
          ) {
            inbound = item;
          }
          if (
            item.type === 'candidate-pair' &&
            item.state === 'succeeded' &&
            (item.selected || item.nominated)
          ) {
            pair = item;
          }
        });
        const received = Number(inbound?.packetsReceived) || 0; // 已收包数
        const lost = Number(inbound?.packetsLost) || 0; // 丢包数
        const total = received + lost; // 总包数
        // 用两次采样的解码帧数差计算浏览器实际预览帧率，无需服务端周期遥测。
        const frames = inbound?.framesDecoded != null ? Number(inbound.framesDecoded) : null;
        const now = performance.now();
        let fps = null;
        if (frames != null && this._lastFrames != null && this._lastStatsAt > 0) {
          const elapsed = (now - this._lastStatsAt) / 1000;
          if (elapsed > 0) fps = Math.max(0, (frames - this._lastFrames) / elapsed);
        }
        if (frames != null) {
          this._lastFrames = frames;
          this._lastStatsAt = now;
        }
        onStats({
          rttMs:
            pair && pair.currentRoundTripTime != null
              ? pair.currentRoundTripTime * 1000
              : null,
          jitterMs:
            inbound && inbound.jitter != null ? inbound.jitter * 1000 : null,
          lossPercent: total > 0 ? (lost / total) * 100 : null,
          fps,
          framesDecoded: frames,
          bytesReceived: inbound && inbound.bytesReceived != null ? inbound.bytesReceived : null,
        });
      } catch (_error) {
        /* 统计失败不影响预览 */
      }
    };
    collect();
    this._statsTimer = setInterval(collect, interval);
  }

  /** 停止统计轮询（幂等）。 */
  stopStats() {
    if (this._statsTimer) {
      clearInterval(this._statsTimer);
      this._statsTimer = null;
    }
    this._lastFrames = null;
    this._lastStatsAt = 0;
  }

  /**
   * 关闭连接并尽力回收服务端会话。
   *
   * 顺序：先停统计，再清空本地引用（让异步回调据此判断“已过期”），
   * 最后 close() 并在有 session_id 时发 DELETE。DELETE 使用 keepalive，
   * 即使页面正在卸载也能发出；失败也无妨——服务端有 idle 超时兜底。
   *
   * @sideeffect 释放 RTCPeerConnection，修改 this.pc/sessionId。
   */
  close() {
    this.stopStats();
    const pc = this.pc; // 原连接对象
    const sessionId = this.sessionId; // 待回收的服务端会话
    this.pc = null;
    this.sessionId = null;
    if (pc) {
      try {
        pc.close();
      } catch (_error) {
        /* ignore */
      }
    }
    if (sessionId) {
      // 尽力通知服务端回收；服务端还有 idle 超时兜底
      try {
        fetch(`/api/webrtc/${encodeURIComponent(sessionId)}`, {
          method: 'DELETE',
          credentials: 'same-origin',
          keepalive: true,
        }).catch(() => {});
      } catch (_error) {
        /* ignore */
      }
    }
  }
}
