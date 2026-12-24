#!/usr/bin/env node
/*
 * Keep the DSH bridge + reverse SSH tunnel alive exactly while DSH is running.
 *
 *   - DSH process appears  -> start bridge (node) and tunnel (ssh -R) hidden
 *   - DSH process exits    -> stop both (process tree)
 *   - while DSH is running -> restart bridge/tunnel within ~2s if either dies
 *   - nothing visible: this script is launched at logon via wscript (hidden)
 *     and spawns its children with windowsHide
 *
 * Usage:
 *   node dsh_agent_keeper.js            # watch forever (normal mode)
 *   node dsh_agent_keeper.js --once     # run one detect/apply cycle and exit
 * Env:
 *   DSH_KEEPER_PROCESS   process image name to watch (default "DeepSeek Harness.exe")
 */
const { spawn, execFileSync } = require('child_process');
const fs = require('fs');
const path = require('path');

const ROOT = path.resolve(__dirname, '..');
const RUNTIME = path.join(ROOT, '.runtime');
const LOG = path.join(RUNTIME, 'keeper.log');
const BRIDGE_JS = path.join(__dirname, 'dsh_bridge.js');
const TUNNEL_BAT = path.join(__dirname, 'tunnel_124.bat');
const ONCE = process.argv.includes('--once');
const PROCESS_IMAGE = process.env.DSH_KEEPER_PROCESS || 'DeepSeek Harness.exe';
const POLL_MS = 2000;
const SSH = 'C:\\Windows\\System32\\OpenSSH\\ssh.exe';

fs.mkdirSync(RUNTIME, { recursive: true });

function log(msg) {
  try {
    fs.appendFileSync(LOG, `[${new Date().toISOString()}] ${msg}\n`);
  } catch { /* ignore */ }
}

function dshRunning() {
  try {
    const out = execFileSync(
      'tasklist',
      ['/FI', `IMAGENAME eq ${PROCESS_IMAGE}`, '/NH', '/FO', 'CSV'],
      { encoding: 'utf8', windowsHide: true, timeout: 8000 },
    );
    return out.toLowerCase().includes(path.basename(PROCESS_IMAGE).toLowerCase());
  } catch {
    return false;
  }
}

function openLog(name) {
  try {
    return fs.openSync(path.join(RUNTIME, name), 'a');
  } catch {
    return 'ignore';
  }
}

let bridge = null;
let tunnel = null;

function startBridge() {
  if (bridge && bridge.exitCode === null) return;
  try {
    const fd = openLog('bridge.out.log');
    bridge = spawn(process.execPath, [BRIDGE_JS], {
      cwd: ROOT,
      windowsHide: true,
      stdio: ['ignore', fd, fd],
    });
    bridge.on('exit', (code) => {
      log(`bridge exited code=${code}`);
      bridge = null;
    });
    log(`bridge started pid=${bridge.pid}`);
  } catch (err) {
    log(`bridge start failed: ${err.message}`);
  }
}

function startTunnel() {
  if (tunnel && tunnel.exitCode === null) return;
  try {
    const fd = openLog('tunnel.log');
    tunnel = spawn(
      SSH,
      [
        '-N',
        '-R', '127.0.0.1:8787:127.0.0.1:8787',
        '-o', 'ServerAliveInterval=30',
        '-o', 'ServerAliveCountMax=3',
        '-o', 'ExitOnForwardFailure=yes',
        '-o', 'StrictHostKeyChecking=accept-new',
        'astrbot',
      ],
      { cwd: ROOT, windowsHide: true, stdio: ['ignore', fd, fd] },
    );
    tunnel.on('exit', (code) => {
      log(`tunnel exited code=${code}`);
      tunnel = null;
    });
    log(`tunnel started pid=${tunnel.pid}`);
  } catch (err) {
    log(`tunnel start failed: ${err.message}`);
  }
}

function killTree(proc, name) {
  if (!proc || !proc.pid) return;
  try {
    execFileSync('taskkill', ['/PID', String(proc.pid), '/T', '/F'], {
      windowsHide: true,
      stdio: 'ignore',
      timeout: 8000,
    });
    log(`${name} stopped pid=${proc.pid}`);
  } catch (err) {
    log(`${name} stop pid=${proc.pid} failed: ${err.message}`);
  }
}

function tick() {
  const online = dshRunning();
  if (online) {
    startBridge();
    startTunnel();
  } else {
    if (bridge) { killTree(bridge, 'bridge'); bridge = null; }
    if (tunnel) { killTree(tunnel, 'tunnel'); tunnel = null; }
  }
  return online;
}

function shutdown() {
  killTree(bridge, 'bridge');
  killTree(tunnel, 'tunnel');
  process.exit(0);
}

if (ONCE) {
  const online = tick();
  log(`--once: dsh=${online}`);
  const wait = online ? 3500 : 2000;
  setTimeout(() => {
    console.log(JSON.stringify({ dsh: online, bridge: !!(bridge && bridge.exitCode === null), tunnel: !!(tunnel && tunnel.exitCode === null) }));
    process.exit(0);
  }, wait);
} else {
  process.on('SIGINT', shutdown);
  process.on('SIGTERM', shutdown);
  process.on('SIGBREAK', shutdown);
  log('keeper started');
  tick();
  setInterval(tick, POLL_MS);
}
