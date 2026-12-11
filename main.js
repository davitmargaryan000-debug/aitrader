const { app, BrowserWindow, Tray, Menu, ipcMain, safeStorage, powerSaveBlocker, nativeImage } = require('electron');
const { spawn } = require('child_process');
const crypto = require('crypto'), fs = require('fs'), path = require('path'), os = require('os');

if (!app.requestSingleInstanceLock()) { app.quit(); process.exit(0); }
const PORT = 8765, TOKEN = crypto.randomBytes(24).toString('hex');
const SECRET_KEYS = ['mt5Password', 'llmKey', 'tgToken'];
const DEFAULTS = { mt5Path: '', mt5Login: '', mt5Server: '', symbol: 'XAUUSD', risk: 1, timeframe: 'M1', autoTrade: false,
  llmUrl: 'http://localhost:3001/v1', tgChat: '',
  hideMt5: true, llmModel: '', reportTime: '21:50', nightHour: 3,
  strategies: 'breakout,meanrev,momentum,emarsi', days: 30, onlyProfitable: false, commission: 0, dailyLoss: 0, minMargin: 0, maxPos: 0, trendFilter: 'auto', autoPause: true, theme: 'gold', cooldown: 12, lossStreak: 3, useMeta: true };
let win, tray, engine, blocker = null, logs = [], quitting = false;
const file = () => path.join(app.getPath('userData'), 'settings.json');

function load() {
  let raw = {}; try { raw = JSON.parse(fs.readFileSync(file(), 'utf8')); } catch {}
  const s = { ...DEFAULTS, ...(raw.plain || {}) }, sec = {};
  for (const k of SECRET_KEYS) if (raw.secret?.[k]) {
    try { sec[k] = safeStorage.decryptString(Buffer.from(raw.secret[k], 'base64')); } catch {}
  }
  return { s, sec };
}
function save(form) {
  const { s, sec } = load(); const plain = { ...s }, secret = {};
  for (const [k, v] of Object.entries(form)) {
    if (SECRET_KEYS.includes(k)) { if (v) sec[k] = v; } else if (k in DEFAULTS) plain[k] = v;
  }
  for (const k of SECRET_KEYS) if (sec[k]) secret[k] = safeStorage.encryptString(sec[k]).toString('base64');
  fs.writeFileSync(file(), JSON.stringify({ plain, secret }));
}
function log(line) {
  let t = String(line);
  for (const v of Object.values(load().sec)) if (v) t = t.split(v).join('***');
  const row = `${new Date().toLocaleTimeString('ru-RU')}  ${t.trim()}`;
  logs.push(row); if (logs.length > 500) logs.shift();
  win?.webContents.send('log', row);
}
function startEngine() {
  if (engine) return;
  const exe = app.isPackaged && fs.existsSync(path.join(process.resourcesPath, 'engine', 'engine.exe')) ? path.join(process.resourcesPath, 'engine', 'engine.exe') : null;
  const script = app.isPackaged ? path.join(process.resourcesPath, 'engine', 'server.py') : path.join(__dirname, 'engine', 'server.py');
  const win32 = process.platform === 'win32';
  engine = spawn(exe || (win32 ? 'py' : 'python3'), exe ? [] : (win32 ? ['-3.12', script] : [script]),
    { windowsHide: true, env: { ...process.env, ENGINE_TOKEN: TOKEN, ENGINE_PORT: String(PORT), ENGINE_DATA: app.getPath('userData'), PYTHONIOENCODING: 'utf-8' } });
  try { os.setPriority(engine.pid, os.constants.priority.PRIORITY_BELOW_NORMAL); } catch {}
  engine.stdout.on('data', d => log(d)); engine.stderr.on('data', d => log(d));
  engine.on('error', () => { log('Python 3.12 не найден. Установите Python 3.12 с python.org и выполните: py -3.12 -m pip install -r engine\\requirements.txt'); engine = null; });
  engine.on('exit', c => { log(`Движок остановлен (код ${c})`); engine = null; });
}
async function call(p, body) {
  startEngine();
  for (let i = 0; i < 20; i++) {
    try {
      const r = await fetch(`http://127.0.0.1:${PORT}${p}`, { method: body ? 'POST' : 'GET',
        headers: { 'X-Token': TOKEN, 'Content-Type': 'application/json' },
        body: body ? JSON.stringify(body) : undefined, signal: AbortSignal.timeout(40000) });
      return await r.json();
    } catch { await new Promise(r => setTimeout(r, 500)); if (!engine) break; }
  }
  return { ok: false, error: 'Движок не отвечает', hint: 'Откройте вкладку «Логи». Скорее всего не установлен Python или пакет MetaTrader5.' };
}

ipcMain.handle('settings:get', () => { const { s, sec } = load(); return { ...s, secretsSet: Object.fromEntries(SECRET_KEYS.map(k => [k, !!sec[k]])) }; });
function pushConfig() {   // секреты уходят в память движка по локальному токену, на диск движок их не пишет
  const { s, sec } = load();
  return call('/config', { llmUrl: s.llmUrl, llmModel: s.llmModel, llmKey: sec.llmKey || '', tgToken: sec.tgToken || '', tgChat: s.tgChat,
    hideMt5: s.hideMt5 !== false, reportTime: s.reportTime, nightHour: s.nightHour, symbol: s.symbol, timeframe: s.timeframe, days: s.days, risk: s.risk, commission: s.commission });
}
ipcMain.handle('settings:save', async (_, f) => { save(f); await pushConfig(); return true; });
ipcMain.handle('engine2', (_, p, b = {}) => { const { s, sec } = load();
  return call(p, { llmUrl: s.llmUrl, llmModel: s.llmModel, ...b, llmKey: b.llmKey || sec.llmKey || '', tgToken: b.tgToken || sec.tgToken || '' }); });
ipcMain.handle('connect', async (_, f) => {
  const { s, sec } = load(); await pushConfig();
  const r = await call('/connect', { path: f.mt5Path ?? s.mt5Path, login: f.mt5Login ?? s.mt5Login,
    server: f.mt5Server ?? s.mt5Server, password: f.mt5Password || sec.mt5Password || '' });
  log(r.ok ? `MT5: подключено, счёт ${r.account.login}` : `MT5: ошибка ${r.code}: ${r.error}`);
  return r;
});
ipcMain.handle('engine', (_, p, b) => call(p, b));
ipcMain.handle('run', (_, on) => {
  if (on && !blocker) blocker = powerSaveBlocker.start('prevent-app-suspension');
  if (!on && blocker !== null) { powerSaveBlocker.stop(blocker); blocker = null; }
  if (!on) call('/disconnect', {});
  return true;
});
ipcMain.handle('logs', () => logs);
ipcMain.handle('autostart:get', () => app.getLoginItemSettings().openAtLogin);
ipcMain.handle('autostart:set', (_, v) => { app.setLoginItemSettings({ openAtLogin: !!v, args: ['--hidden'] }); return true; });

function createWindow() {
  win = new BrowserWindow({ width: 1180, height: 760, minWidth: 980, minHeight: 620, backgroundColor: '#0d1220',
    title: 'AI Trader Launcher', autoHideMenuBar: true, show: !process.argv.includes('--hidden'),
    webPreferences: { preload: path.join(__dirname, 'preload.js'), contextIsolation: true, nodeIntegration: false } });
  win.loadFile(path.join(__dirname, 'renderer', 'index.html'));
  win.on('close', e => { if (!quitting) { e.preventDefault(); win.hide(); } });
}
app.on('second-instance', () => { win?.show(); win?.focus(); });
app.whenReady().then(() => {
  createWindow(); startEngine(); pushConfig();
  const icon = nativeImage.createFromPath(path.join(__dirname, 'build', 'icon.png')).resize({ width: 16 });
  tray = new Tray(icon); tray.setToolTip('AI Trader Launcher');
  tray.setContextMenu(Menu.buildFromTemplate([{ label: 'Открыть', click: () => win.show() },
    { label: 'Выход', click: () => { quitting = true; app.quit(); } }]));
  tray.on('click', () => win.show());
});
app.on('before-quit', () => { quitting = true; engine?.kill(); });
