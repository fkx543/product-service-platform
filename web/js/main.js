/* 文件用途：前端入口：加载本机服务、实时事件与画面视图。 */

import { api } from './core/api.js';
import {
  applyBootstrap,
  setRecording,
  setSourceState,
  state,
  subscribe,
} from './core/store.js';
import { toast } from './core/ui.js';
import { realtime } from './core/ws.js';
import { screenView } from './views/screen.js';

const viewRoot = document.getElementById('view-root'); // 视图挂载区
const wsBadge = document.getElementById('ws-badge'); // 实时连接徽标
const wsText = document.getElementById('ws-text'); // 实时状态文字
const appVersion = document.getElementById('app-version'); // 应用版本号

let screen = null; // 当前画面视图实例
let realtimeBound = false; // 实时主题是否已绑定

// 构建时写入的资源版本，用于检测“磁盘资源已更新但页面还是旧的”。
const assetVersion =
  document.querySelector('meta[name="psp-asset-version"]')?.getAttribute('content') || '';
let assetCheckTimer = null; // 版本检查定时器
let updatePending = false; // 是否存在待应用的更新
let updateReloadScheduled = false; // 是否已安排自动刷新

/* ------------------------------------------------------------------ */
/* 前端版本热更新                                                      */
/* ------------------------------------------------------------------ */

/** 判断当前是否有录制正在进行；有录制时不能刷新页面。 */
function recordingInProgress() {
  const rec = state.activeRecording; // 当前录制会话
  if (rec && !['COMPLETED', 'INCOMPLETE', 'FAILED', 'CANCELLED'].includes(rec.state)) {
    return true;
  }
  const button = document.getElementById('btn-record'); // 录制按钮
  return Boolean(button && button.textContent.includes('停止'));
}

/** 执行前端热更新刷新（只触发一次）。 */
function reloadForUpdate() {
  if (updateReloadScheduled) return;
  updateReloadScheduled = true;
  toast('系统已更新，正在自动刷新…', 'warn', '更新');
  setTimeout(() => window.location.reload(), 700);
}

/** 对比页面资源版本与服务端版本，决定是否刷新。 */
async function checkAssetVersion() {
  if (!assetVersion || assetVersion === 'dev' || updateReloadScheduled) return;
  try {
    const info = await api.get('/api/health'); // 健康检查结果
    const nextVersion = info && info.asset_version; // 服务端资源版本
    if (!nextVersion || nextVersion === assetVersion) return;
    if (recordingInProgress()) {
      if (!updatePending) {
        updatePending = true;
        toast('系统已更新，录制结束后自动刷新', 'warn', '更新');
      }
      return;
    }
    reloadForUpdate();
  } catch (_error) {
    /* 健康检查失败不影响业务 */
  }
}

/** 启动版本热更新监听。 */
function startAssetUpdateWatch() {
  if (assetCheckTimer || !assetVersion) return;
  assetCheckTimer = setInterval(checkAssetVersion, 20000);
  setTimeout(checkAssetVersion, 3000);
  document.addEventListener('visibilitychange', () => {
    if (!document.hidden) checkAssetVersion();
  });
  window.addEventListener('focus', checkAssetVersion);
  subscribe('recording', () => {
    if (updatePending && !recordingInProgress()) reloadForUpdate();
  });
}

/* ------------------------------------------------------------------ */
/* 状态与实时事件                                                      */
/* ------------------------------------------------------------------ */

/** 更新 WebSocket 状态徽标。 */
function updateWsBadge(status) {
  wsBadge.className = 'badge';
  if (status === 'online') {
    wsBadge.classList.add('badge-ok');
    wsText.textContent = '实时';
    const dot = wsBadge.querySelector('.dot'); // 状态圆点
    if (dot) dot.className = 'dot ok';
  } else if (status === 'connecting' || status === 'reconnecting') {
    wsBadge.classList.add('badge-warn');
    wsText.textContent = status === 'reconnecting' ? '重连中' : '连接中';
    const dot = wsBadge.querySelector('.dot'); // 状态圆点
    if (dot) dot.className = 'dot warn';
  } else {
    wsBadge.classList.add('badge-err');
    wsText.textContent = '离线';
    const dot = wsBadge.querySelector('.dot'); // 状态圆点
    if (dot) dot.className = 'dot err';
  }
}

/**
 * 把 WebSocket 主题映射到全局 store。
 * 只保留数据源状态与录制状态；其他模块已从界面移除。
 */
function bindRealtime() {
  if (realtimeBound) return;
  realtimeBound = true;
  realtime.on('source.summary', (payload) => setSourceState(payload));
  realtime.on('recording.updated', (payload) => setRecording(payload));
  realtime.on('network.changed', (payload) => {
    const host = window.location.hostname; // 当前页面主机名
    const isIpAddress = /^\d{1,3}(\.\d{1,3}){3}$/.test(host); // 是否为 IP 访问
    if (isIpAddress) {
      toast(
        `设备网络地址已变化，请使用 ${payload.fqdn || '设备主机名'} 或新地址重新打开`,
        'warn',
        '网络变化'
      );
      return;
    }
    toast('设备网络地址已变化，正在重新连接…', 'warn', '网络变化');
    setTimeout(() => window.location.reload(), 1500);
  });
}

/* ------------------------------------------------------------------ */
/* 启动与错误页面                                                      */
/* ------------------------------------------------------------------ */

/** 后端不可达时在页面中显示可重试的错误提示。 */
function showFatal(error) {
  viewRoot.replaceChildren();
  const box = document.createElement('div');
  box.className = 'panel';
  box.style.maxWidth = '560px';
  box.style.margin = '64px auto';
  box.style.padding = '28px';
  const title = document.createElement('h2');
  title.textContent = '无法连接本机服务';
  title.style.margin = '0 0 10px';
  const detail = document.createElement('p');
  detail.textContent = error?.message || '请确认 product-service 已启动';
  detail.style.margin = '0 0 16px';
  const button = document.createElement('button');
  button.className = 'btn btn-primary';
  button.type = 'button';
  button.textContent = '重新加载';
  button.addEventListener('click', () => window.location.reload());
  box.append(title, detail, button);
  viewRoot.appendChild(box);
}

/** 页面启动：拉取启动快照、建立实时通道并挂载画面。 */
async function boot() {
  subscribe('ws', updateWsBadge);
  updateWsBadge('connecting');
  startAssetUpdateWatch();

  try {
    const bootData = await api.get('/api/bootstrap'); // 启动快照
    applyBootstrap(bootData);
  } catch (error) {
    showFatal(error);
    return;
  }

  appVersion.textContent = `v${state.app.version || '1.0.0'}`;
  bindRealtime();
  realtime.connect();

  screen = screenView();
  viewRoot.replaceChildren(screen.el);
}

window.addEventListener('beforeunload', () => {
  if (screen) screen.destroy();
});

boot();
