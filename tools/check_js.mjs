// 前端 ES Module 语法检查：不依赖 ESLint/构建步骤，直接调用 node --check。
import { readdirSync, statSync } from 'node:fs';
import { join, relative } from 'node:path';
import { spawnSync } from 'node:child_process';

const root = join(process.cwd(), 'web', 'js');
const files = [];

/**
 * 递归收集目录下的所有 .js 文件。
 *
 * @param {string} directory 要遍历的绝对目录路径。
 * @returns {void} 结果追加到模块级 files 数组。
 * @sideeffect 同步读取文件系统；目录不存在时会抛出异常。
 */
function walk(directory) {
  for (const name of readdirSync(directory)) {
    const path = join(directory, name);
    const info = statSync(path);
    if (info.isDirectory()) walk(path);
    else if (name.endsWith('.js')) files.push(path);
  }
}

walk(root);
let failed = 0;
// 用 node --check 做纯语法校验：不执行模块、不需要浏览器 API，适合 CI 快速回归。
for (const file of files) {
  const result = spawnSync(process.execPath, ['--check', file], { encoding: 'utf8' });
  if (result.status !== 0) {
    failed += 1;
    console.error(`[FAIL] ${relative(process.cwd(), file)}`);
    console.error((result.stderr || '').trim());
  }
}
if (failed) {
  console.error(`\n前端语法检查失败: ${failed}/${files.length}`);
  process.exit(1);
}
console.log(`前端语法检查通过: ${files.length} 个文件`);
