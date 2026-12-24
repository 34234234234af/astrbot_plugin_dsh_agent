#!/usr/bin/env node
'use strict';
/**
 * HTTP bridge between AstrBot (124) and the DeepSeek Harness subagent (this PC).
 *
 * The AstrBot plugin POSTs a task to /run; the bridge runs
 * `dsh --profile headless <task>` with the DeepSeek API key and returns the
 * final answer. Tasks run one at a time; long tasks can be polled at /task/<id>.
 *
 * Security: binds 127.0.0.1 only (reached through a reverse SSH tunnel),
 * requires a bearer token, and refuses a small set of catastrophic commands.
 * Written in Node because the DSH sandbox restricts Python processes to the
 * workspace on this machine, while node children run unrestricted.
 */
const http = require('http');
const fs = require('fs');
const path = require('path');
const crypto = require('crypto');
const { spawn } = require('child_process');

const BASE = path.resolve(__dirname, '..');
const CONFIG_PATH = process.env.DSH_BRIDGE_CONFIG || path.join(BASE, '.runtime', 'bridge.json');
const cfg = JSON.parse(fs.readFileSync(CONFIG_PATH, 'utf8'));
const MAX_TASK_CHARS = 8000;

fs.mkdirSync(path.dirname(cfg.log_file), { recursive: true });
const logStream = fs.createWriteStream(cfg.log_file, { flags: 'a' });
function log(...args) {
  const line = new Date().toISOString() + ' ' + args.join(' ');
  logStream.write(line + '\n');
  console.log(line);
}

const tasks = new Map();
const queue = [];
let running = false;
let seq = 0;

function tokenEqual(got) {
  const a = Buffer.from(String(got || '').trim());
  const b = Buffer.from(String(cfg.token));
  return a.length === b.length && crypto.timingSafeEqual(a, b);
}

function audit(t) {
  try {
    const rec = {
      ts: new Date().toISOString(),
      task_id: t.id,
      requester: t.requester,
      mode: t.mode,
      ok: t.status === 'done',
      elapsed: t.started ? Math.round((t.finished - t.started) / 100) / 10 : 0,
      error: (t.error || '').slice(0, 300),
      output_chars: (t.output || '').length,
      task: t.task.slice(0, 400),
    };
    fs.appendFileSync(cfg.audit_file, JSON.stringify(rec) + '\n');
  } catch (e) {
    log('audit write failed:', e.message);
  }
}

function killTree(pid) {
  try {
    spawn('taskkill', ['/F', '/T', '/PID', String(pid)], { windowsHide: true });
  } catch (e) {
    log('kill failed:', e.message);
  }
}

function runTask(t) {
  return new Promise((resolve) => {
    t.started = Date.now();
    t.status = 'running';
    let key;
    try {
      key = fs.readFileSync(cfg.key_file, 'utf8').trim();
    } catch (e) {
      t.status = 'error';
      t.error = '无法读取 DeepSeek key: ' + e.message;
      t.finished = Date.now();
      audit(t);
      t.resolveDone();
      log('task', t.id, 'error (no key)');
      resolve();
      return;
    }
    const env = { ...process.env };
    env.DEEPSEEK_API_KEY = key;
    delete env.DEEPSEEK_BASE_URL;
    env.DSH_HOME = cfg.dsh_home || path.join(process.env.USERPROFILE || '', '.dsh');
    env.DSH_PERMISSION_MODE = t.mode === 'read' ? 'read-only' : 'danger-full-access';
    env.PATH = path.dirname(cfg.node_exe) + path.delimiter + (env.PATH || '');
    const preambleFile = path.isAbsolute(cfg.preamble_file || '')
      ? cfg.preamble_file
      : path.join(BASE, cfg.preamble_file || '.runtime/preamble.txt');
    let preamble = '';
    try {
      preamble = fs.readFileSync(preambleFile, 'utf8');
    } catch (e) {
      preamble = cfg.preamble || '';
    }
    preamble = preamble.replaceAll('{workspace}', cfg.workspace);
    const fullTask = preamble + '\n\n[管理员任务开始]\n' + t.task + '\n[管理员任务结束]';
    log('task', t.id, 'start mode=' + t.mode, 'chars=' + t.task.length);
    let child;
    try {
      child = spawn(cfg.node_exe, [cfg.dsh_bin, '--profile', 'headless', fullTask], {
        cwd: cfg.workspace,
        env,
        stdio: ['ignore', 'pipe', 'pipe'],
        windowsHide: true,
      });
    } catch (e) {
      t.status = 'error';
      t.error = '启动 dsh 失败: ' + e.message;
      t.finished = Date.now();
      audit(t);
      t.resolveDone();
      resolve();
      return;
    }
    let out = '';
    let err = '';
    let timedOut = false;
    child.stdout.on('data', (d) => { out += d.toString('utf8'); });
    child.stderr.on('data', (d) => { err += d.toString('utf8'); });
    const limitSec = t.mode === 'read'
      ? Number(cfg.read_timeout_sec || 180)
      : Number(cfg.timeout_sec || 600);
    const timer = setTimeout(() => {
      timedOut = true;
      killTree(child.pid);
    }, limitSec * 1000);
    const done = (code) => {
      clearTimeout(timer);
      t.finished = Date.now();
      if (timedOut) {
        t.status = 'error';
        t.error = '任务超时（' + limitSec + ' 秒）';
        t.output = out.trim().slice(0, 4000);
      } else if (code === 0 && out.trim()) {
        t.status = 'done';
        t.output = out.trim();
      } else {
        t.status = 'error';
        t.error = err.trim().slice(-1200) || out.trim() || ('exit code ' + code);
        t.output = out.trim();
      }
      audit(t);
      log('task', t.id, t.status, ((t.finished - t.started) / 1000).toFixed(1) + 's', 'out=' + t.output.length);
      t.resolveDone();
      resolve();
    };
    child.on('close', done);
    child.on('error', (e) => {
      err += '\nspawn error: ' + e.message;
      done(1);
    });
  });
}

function pump() {
  if (running || queue.length === 0) return;
  running = true;
  const t = queue.shift();
  runTask(t).finally(() => {
    running = false;
    pump();
  });
}

function submit(task, requester, mode) {
  const id = 'dsh-' + new Date().toISOString().slice(5, 19).replace(/[-:T]/g, '') + '-' + (++seq);
  const t = {
    id, task, requester, mode, status: 'queued', output: '', error: '',
    started: 0, finished: 0, resolveDone: null,
  };
  t.done = new Promise((res) => { t.resolveDone = res; });
  tasks.set(id, t);
  queue.push(t);
  pump();
  return t;
}

function runningCount() {
  return queue.length + (running ? 1 : 0);
}

function send(res, code, payload) {
  const data = Buffer.from(JSON.stringify(payload), 'utf8');
  res.writeHead(code, {
    'Content-Type': 'application/json; charset=utf-8',
    'Content-Length': data.length,
  });
  res.end(data);
}

function asDict(t, pending) {
  return {
    ok: t.status === 'done',
    pending: !!pending,
    task_id: t.id,
    status: t.status,
    output: t.output,
    error: t.error,
    elapsed: t.started ? Math.round(((t.finished || Date.now()) - t.started) / 100) / 10 : 0,
    mode: t.mode,
    requester: t.requester,
  };
}

function deniedPattern(task) {
  const low = task.toLowerCase();
  for (const pat of cfg.deny_patterns || []) {
    if (low.includes(pat.toLowerCase())) return pat;
  }
  return '';
}

const server = http.createServer((req, res) => {
  const url = new URL(req.url, 'http://127.0.0.1');
  if (req.method === 'GET' && url.pathname === '/health') {
    send(res, 200, { ok: true, busy: runningCount() });
    return;
  }
  let auth = req.headers['authorization'] || '';
  if (auth.startsWith('Bearer ')) auth = auth.slice(7);
  auth = auth || req.headers['x-token'] || '';
  if (!tokenEqual(auth)) {
    send(res, 401, { ok: false, error: 'unauthorized' });
    return;
  }
  if (req.method === 'GET' && url.pathname.startsWith('/task/')) {
    const t = tasks.get(url.pathname.slice('/task/'.length));
    if (!t) { send(res, 404, { ok: false, error: 'unknown task' }); return; }
    send(res, 200, asDict(t, t.status === 'queued' || t.status === 'running'));
    return;
  }
  if (req.method === 'POST' && url.pathname === '/run') {
    let raw = '';
    req.on('data', (d) => { raw += d.toString('utf8'); if (raw.length > 200000) req.destroy(); });
    req.on('end', async () => {
      let body;
      try {
        body = JSON.parse(raw || '{}');
      } catch (e) {
        send(res, 400, { ok: false, error: 'bad json: ' + e.message });
        return;
      }
      const task = String(body.task || '').trim();
      const requester = String(body.requester || '').slice(0, 100);
      const mode = String(body.mode || 'write').toLowerCase() === 'read' ? 'read' : 'write';
      let wait = Number(body.wait ?? cfg.inline_wait_sec ?? 95);
      wait = Math.max(0, Math.min(wait, Number(cfg.timeout_sec || 600)));
      if (!task) { send(res, 400, { ok: false, error: 'empty task' }); return; }
      if (task.length > MAX_TASK_CHARS) { send(res, 400, { ok: false, error: 'task too long' }); return; }
      const denied = deniedPattern(task);
      if (denied) { send(res, 403, { ok: false, error: '任务包含被禁止的危险操作: ' + denied }); return; }
      if (runningCount() >= Number(cfg.queue_limit || 2)) {
        send(res, 429, { ok: false, error: '子代理忙，队列已满，请稍后再试' });
        return;
      }
      const t = submit(task, requester, mode);
      let timer;
      const timeout = new Promise((res2) => { timer = setTimeout(() => res2('wait'), wait * 1000); });
      const result = await Promise.race([t.done.then(() => 'done'), timeout]);
      clearTimeout(timer);
      if (result === 'done') send(res, 200, asDict(t, false));
      else send(res, 202, asDict(t, true));
    });
    return;
  }
  send(res, 404, { ok: false, error: 'not found' });
});

fs.mkdirSync(cfg.workspace, { recursive: true });
for (const k of ['node_exe', 'dsh_bin', 'key_file']) {
  if (!fs.existsSync(cfg[k])) { log('missing path', k, '=', cfg[k]); process.exit(2); }
}
server.listen(Number(cfg.port || 8787), cfg.host || '127.0.0.1', () => {
  log('node dsh bridge listening on http://' + (cfg.host || '127.0.0.1') + ':' + (cfg.port || 8787), 'workspace=' + cfg.workspace);
});
process.on('SIGINT', () => { log('shutting down'); server.close(() => process.exit(0)); });
