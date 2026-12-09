const { contextBridge, ipcRenderer: ipc } = require('electron');
contextBridge.exposeInMainWorld('api', {
  getSettings: () => ipc.invoke('settings:get'), saveSettings: f => ipc.invoke('settings:save', f),
  engine2: (p, b) => ipc.invoke('engine2', p, b), connect: f => ipc.invoke('connect', f), engine: (p, b) => ipc.invoke('engine', p, b),
  run: on => ipc.invoke('run', on), logs: () => ipc.invoke('logs'),
  onLog: cb => ipc.on('log', (_, l) => cb(l)),
  getAutostart: () => ipc.invoke('autostart:get'), setAutostart: v => ipc.invoke('autostart:set', v)
});
