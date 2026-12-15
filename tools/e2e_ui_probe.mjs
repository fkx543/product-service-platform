#!/usr/bin/env node
/**
 * 简化版界面验收：验证“视频播放 + 截屏 + 录屏保存”。
 *
 * 依赖：Node 18+、本机 Chrome/Edge、MediaMTX 与 RTSP 推流。
 * 用法：node tools/e2e_ui_probe.mjs [--base http://127.0.0.1:18080] [--out docs/screenshots]
 */

import { spawn } from 'node:child_process';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import process from 'node:process';

const args = process.argv.slice(2);
const argValue = (name, fallback) => {
  const index = args.indexOf(name);
  return index >= 0 && args[index + 1] ? args[index + 1] : fallback;
};

const BASE = argValue('--base', 'http://127.0.0.1:18080').replace(/\/$/, '');
const OUT_DIR = path.resolve(argValue('--out', 'docs/screenshots'));
const DEBUG_PORT = Number(argValue('--port', '9333'));
const BROWSER =
  process.env.EDGE_PATH ||
  'C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe';
const DOWNLOAD_DIR = fs.mkdtempSync(path.join(os.tmpdir(), 'psp-e2e-download-'));
const PROFILE = fs.mkdtempSync(path.join(os.tmpdir(), 'psp-e2e-profile-'));
fs.mkdirSync(OUT_DIR, { recursive: true });

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
const passed = [];
const failed = [];

function check(name, condition, detail = '') {
  if (condition) {
    passed.push(name);
    console.log(`  [PASS] ${name}`);
  } else {
    failed.push(`${name}${detail ? `: ${detail}` : ''}`);
    console.log(`  [FAIL] ${name} ${detail}`);
  }
}

class CDP {
  constructor(socket) {
    this.socket = socket;
    this.nextId = 1;
    this.pending = new Map();
    socket.addEventListener('message', (event) => {
      const message = JSON.parse(event.data);
      if (!message.id) return;
      const pending = this.pending.get(message.id);
      if (!pending) return;
      this.pending.delete(message.id);
      if (message.error) pending.reject(new Error(message.error.message));
      else pending.resolve(message.result);
    });
  }

  send(method, params = {}) {
    const id = this.nextId++;
    this.socket.send(JSON.stringify({ id, method, params }));
    return new Promise((resolve, reject) => {
      const timer = setTimeout(() => {
        this.pending.delete(id);
        reject(new Error(`CDP timeout: ${method}`));
      }, 30000);
      this.pending.set(id, {
        resolve: (value) => {
          clearTimeout(timer);
          resolve(value);
        },
        reject: (error) => {
          clearTimeout(timer);
          reject(error);
        },
      });
    });
  }

  async evaluate(expression) {
    const result = await this.send('Runtime.evaluate', {
      expression,
      returnByValue: true,
      awaitPromise: true,
    });
    if (result.exceptionDetails) {
      throw new Error(result.exceptionDetails.text || 'evaluate failed');
    }
    return result.result ? result.result.value : undefined;
  }

  async waitFor(expression, timeout = 15000, label = expression) {
    const deadline = Date.now() + timeout;
    while (Date.now() < deadline) {
      try {
        if (await this.evaluate(expression)) return true;
      } catch (_error) {
        /* page navigating */
      }
      await sleep(200);
    }
    throw new Error(`waitFor timeout: ${label}`);
  }

  async screenshot(filename) {
    const { data } = await this.send('Page.captureScreenshot', {
      format: 'png',
      fromSurface: true,
    });
    const target = path.join(OUT_DIR, filename);
    fs.writeFileSync(target, Buffer.from(data, 'base64'));
    console.log(`  [SHOT] ${target}`);
  }
}

/**
 * 截图前把当前视频帧画到 canvas，避免 Chromium 合成层把视频截成黑色。
 * 只用于文档截图，完成后立即恢复页面。
 */
async function screenshotWithVideo(cdp, filename) {
  const result = await cdp.evaluate(`(() => {
    const v = document.getElementById('video-live');
    if (!v || !v.videoWidth || v.classList.contains('hidden')) return false;
    const r = v.getBoundingClientRect();
    const scale = Math.min(r.width / v.videoWidth, r.height / v.videoHeight);
    const width = v.videoWidth * scale;
    const height = v.videoHeight * scale;
    const c = document.createElement('canvas');
    c.id = 'psp-e2e-frame';
    c.width = v.videoWidth;
    c.height = v.videoHeight;
    c.getContext('2d').drawImage(v, 0, 0, c.width, c.height);
    Object.assign(c.style, {
      position: 'fixed',
      left: r.left + (r.width - width) / 2 + 'px',
      top: r.top + (r.height - height) / 2 + 'px',
      width: width + 'px',
      height: height + 'px',
      zIndex: 2147483647,
      pointerEvents: 'none',
      background: '#000',
    });
    document.documentElement.appendChild(c);
    v.style.visibility = 'hidden';
    return true;
  })()`);
  await cdp.screenshot(filename);
  if (result) {
    await cdp.evaluate(`(() => {
      document.getElementById('psp-e2e-frame')?.remove();
      const v = document.getElementById('video-live');
      if (v) v.style.visibility = '';
    })()`);
  }
}

async function getTarget() {
  const deadline = Date.now() + 20000;
  while (Date.now() < deadline) {
    try {
      const response = await fetch(`http://127.0.0.1:${DEBUG_PORT}/json/list`);
      const targets = await response.json();
      const page = targets.find((item) => item.type === 'page');
      if (page?.webSocketDebuggerUrl) return page;
    } catch (_error) {
      /* browser starting */
    }
    await sleep(250);
  }
  throw new Error('无法连接浏览器调试端口');
}

async function connect(wsUrl) {
  const socket = new WebSocket(wsUrl);
  await new Promise((resolve, reject) => {
    socket.addEventListener('open', resolve, { once: true });
    socket.addEventListener('error', reject, { once: true });
    setTimeout(() => reject(new Error('WebSocket open timeout')), 15000);
  });
  return new CDP(socket);
}

/** 等待下载目录中出现指定扩展名的文件。 */
async function waitForDownload(extension, timeout = 20000) {
  const deadline = Date.now() + timeout;
  while (Date.now() < deadline) {
    const downloads = fs.readdirSync(DOWNLOAD_DIR);
    const hit = downloads.find(
      (name) => name.endsWith(extension) && !name.endsWith('.crdownload')
    );
    if (hit) return hit;
    await sleep(300);
  }
  return '';
}

async function main() {
  console.log(`启动浏览器: ${BROWSER}`);
  const browser = spawn(
    BROWSER,
    [
      '--headless=new',
      '--disable-gpu',
      '--no-first-run',
      '--no-default-browser-check',
      '--disable-extensions',
      '--hide-scrollbars',
      '--force-device-scale-factor=1',
      '--autoplay-policy=no-user-gesture-required',
      '--window-size=1440,900',
      `--remote-debugging-port=${DEBUG_PORT}`,
      `--user-data-dir=${PROFILE}`,
      'about:blank',
    ],
    { stdio: 'ignore' }
  );

  try {
    const target = await getTarget();
    const cdp = await connect(target.webSocketDebuggerUrl);
    await cdp.send('Page.enable');
    await cdp.send('Runtime.enable');
    await cdp.send('Browser.setDownloadBehavior', {
      behavior: 'allow',
      downloadPath: DOWNLOAD_DIR,
      eventsEnabled: true,
    });
    await cdp.send('Emulation.setDeviceMetricsOverride', {
      width: 1440,
      height: 900,
      deviceScaleFactor: 1,
      mobile: false,
    });
    await cdp.send('Page.navigate', { url: BASE });

    console.log('\n== 主界面 ==');
    await cdp.waitFor(
      `(() => {
        const v = document.getElementById('video-live');
        return !!v && v.videoWidth > 0;
      })()`,
      30000,
      '视频首帧'
    );
    await sleep(2300); // 等首轮 WebRTC getStats，让帧率/RTT 显示实际值

    const navLabels = await cdp.evaluate(
      `[...document.querySelectorAll('.nav-btn')].map((b) => b.textContent.trim())`
    );
    check('顶部只保留“画面”模块', navLabels.length === 1 && navLabels[0].includes('画面'), JSON.stringify(navLabels));

    const layout = await cdp.evaluate(`(() => {
      const v = document.getElementById('video-live');
      return {
        video: !!v && v.videoWidth > 0,
        width: v?.videoWidth || 0,
        height: v?.videoHeight || 0,
        recordButton: !!document.getElementById('btn-record'),
        snapshotButton: !!document.getElementById('btn-snapshot'),
        rtspPanel: !!document.getElementById('rtsp-url'),
        loginScreen: !!document.getElementById('login-screen'),
        settingsNav: !!document.getElementById('settings-nav-prefs'),
        tasksTab: !!document.getElementById('dock-tab-tasks'),
        filesTab: !!document.getElementById('dock-tab-files'),
      };
    })()`);
    check('视频正常播放', layout.video && layout.width > 0 && layout.height > 0, JSON.stringify(layout));
    check('无登录页直接进入画面', !layout.loginScreen);
    check('截屏按钮存在', layout.snapshotButton);
    check('录屏按钮存在', layout.recordButton);
    check('RTSP 地址面板已移除', !layout.rtspPanel, JSON.stringify(layout));
    check(
      '设置/任务/文件功能已移除',
      !layout.settingsNav && !layout.tasksTab && !layout.filesTab,
      JSON.stringify(layout)
    );

    await screenshotWithVideo(cdp, '02-dev-screen.png');

    console.log('\n== 截屏 ==');
    await cdp.evaluate(`document.getElementById('btn-snapshot').click()`);
    const jpg = await waitForDownload('.jpg');
    check('截屏 JPG 自动下载', !!jpg, JSON.stringify(fs.readdirSync(DOWNLOAD_DIR)));
    await screenshotWithVideo(cdp, '03-snapshot.png');

    console.log('\n== 录屏 ==');
    await cdp.evaluate(`document.getElementById('btn-record').click()`);
    await cdp.waitFor(
      `document.getElementById('btn-record').textContent.includes('停止')`,
      20000,
      '录屏启动'
    );
    check('录屏启动', true);
    await sleep(1600);
    await screenshotWithVideo(cdp, '02b-dev-recording.png');

    await sleep(3000);
    await cdp.evaluate(`document.getElementById('btn-record').click()`);
    await cdp.waitFor(
      `document.getElementById('btn-record').textContent.includes('开始')`,
      40000,
      '录屏停止'
    );
    check('录屏停止', true);
    const mp4 = await waitForDownload('.mp4');
    check('录屏 MP4 自动下载', !!mp4, JSON.stringify(fs.readdirSync(DOWNLOAD_DIR)));

    console.log(`\n结果: ${passed.length} 通过 / ${failed.length} 失败`);
    if (failed.length) process.exitCode = 1;
  } finally {
    browser.kill();
  }
}

main().catch((error) => {
  console.error(error);
  process.exitCode = 1;
});
