/* 轻量 DOM、状态文案、提示与下载工具。 */

/**
 * 轻量元素工厂。
 *
 * 支持 `class` / `text` / `html` / `dataset` / `style` / `attrs` / `on`
 * 以及其他直接写入 DOM 属性的字段。用户数据统一用 text 写入，避免 XSS。
 *
 * @param {string} tag 标签名。
 * @param {object} [attrs] 属性/事件绑定。
 * @param {...(Node|string|number|null|Array)} children 子节点。
 * @returns {HTMLElement} 新建元素。
 */
export function el(tag, attrs = {}, ...children) {
  const node = document.createElement(tag); // 新建元素
  for (const [key, value] of Object.entries(attrs || {})) {
    if (value === undefined || value === null || value === false) continue;
    if (key === 'class') node.className = value;
    else if (key === 'text') node.textContent = value;
    else if (key === 'html') node.innerHTML = value; // 仅用于写死的静态 SVG
    else if (key === 'dataset') Object.assign(node.dataset, value);
    else if (key === 'style' && typeof value === 'object') Object.assign(node.style, value);
    else if (key === 'on' && typeof value === 'object') {
      for (const [event, handler] of Object.entries(value)) node.addEventListener(event, handler);
    } else if (key === 'attrs' && typeof value === 'object') {
      for (const [attr, attrValue] of Object.entries(value)) {
        if (attrValue !== null && attrValue !== undefined && attrValue !== false) {
          node.setAttribute(attr, String(attrValue));
        }
      }
    } else if (key in node) {
      node[key] = value;
    } else {
      node.setAttribute(key, String(value));
    }
  }
  for (const child of children.flat(Infinity)) {
    if (child === null || child === undefined || child === false) continue;
    node.appendChild(child instanceof Node ? child : document.createTextNode(String(child)));
  }
  return node;
}

/** 秒数转时长文本：超过 1 小时才显示小时位。 */
export function fmtDuration(seconds) {
  const total = Math.max(0, Math.floor(Number(seconds) || 0)); // 总秒数
  const h = Math.floor(total / 3600); // 小时
  const m = Math.floor((total % 3600) / 60); // 分钟
  const s = total % 60; // 秒
  if (h > 0) return `${h}:${String(m).padStart(2, '0')}:${String(s).padStart(2, '0')}`;
  return `${String(m).padStart(2, '0')}:${String(s).padStart(2, '0')}`;
}

/** 只取本地时间（时:分:秒）。 */
export function fmtClock(iso) {
  if (!iso) return '--';
  const date = iso instanceof Date ? iso : new Date(iso); // 时间对象
  if (Number.isNaN(date.getTime())) return '--';
  return date.toLocaleTimeString('zh-CN', { hour12: false });
}

/* 状态码中文名：数据源与录制共用。 */
const STATE_TEXT = {
  IDLE: '空闲',
  CONNECTING: '连接中',
  ONLINE: '在线',
  RECONNECTING: '重连中',
  STOPPED: '已停止',
  STARTING: '启动中',
  RECORDING: '录制中',
  FINALIZING: '收尾中',
  COMPLETED: '已完成',
  INCOMPLETE: '不完整',
  FAILED: '失败',
  CANCELLED: '已取消',
};

/** 状态码转中文标签；未知状态原样显示。 */
export function stateText(state) {
  return STATE_TEXT[state] || state || '--';
}

/* ------------------------------------------------------------------ */
/* Toast                                                              */
/* ------------------------------------------------------------------ */

let toastCount = 0; // 当前可见提示数

/**
 * 弹出轻量提示。最多同时存在 4 条，错误提示停留时间更长。
 *
 * @param {string} message 正文。
 * @param {'info'|'ok'|'warn'|'err'} [type='info'] 样式类型。
 * @param {string} [title=''] 可选标题。
 */
export function toast(message, type = 'info', title = '') {
  const wrap = document.getElementById('toast-wrap'); // 提示容器
  if (!wrap) return;
  if (toastCount >= 4) {
    const first = wrap.querySelector('.toast'); // 最早的提示
    if (first) first.remove();
  }
  const node = el(
    'div',
    { class: `toast ${type}` },
    title ? el('div', { class: 'toast-title', text: title }) : null,
    el('div', { class: 'toast-msg', text: message })
  );
  wrap.appendChild(node);
  toastCount += 1;
  setTimeout(() => {
    node.remove();
    toastCount = Math.max(0, toastCount - 1);
  }, type === 'err' ? 6500 : 4200);
}

/**
 * 通过临时 <a download> 触发浏览器下载。
 * 不读取响应体，因此大文件不会占内存。
 *
 * @param {string} url 下载地址。
 */
export function downloadViaAnchor(url) {
  const link = el('a', { href: url, download: '', style: { display: 'none' } }); // 临时下载链接
  document.body.appendChild(link);
  link.click();
  link.remove();
}
