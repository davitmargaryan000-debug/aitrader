"""Прячет окно терминала MT5, запускает его свёрнутым и глушит его звуки.
Терминал продолжает работать в фоне, API-торговля не страдает. Всё безопасно: при любой ошибке просто ничего не делает."""
import os, sys, ctypes, subprocess, threading, time
from ctypes import wintypes

LAST = ""          # папка установленного MT5 (или путь к terminal64.exe), пока пустая — ищем любой terminal64.exe
ACTIVE = False     # станет True после первого подключения
_watch_lock = threading.Lock()

def _dir(path):
    path = (path or "").strip().strip('"')
    if path.lower().endswith(".exe"): path = os.path.dirname(path)
    return path.lower().rstrip("\\/")

def _windows(path=""):
    if sys.platform != "win32": return []
    u, k = ctypes.windll.user32, ctypes.windll.kernel32
    k.OpenProcess.restype = wintypes.HANDLE
    want, cache, found = _dir(path), {}, []
    def exe_of(pid):
        if pid not in cache:
            h, p = k.OpenProcess(0x1000, False, pid), ""
            if h:
                buf, n = ctypes.create_unicode_buffer(1024), wintypes.DWORD(1024)
                if k.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(n)): p = buf.value.lower()
                k.CloseHandle(h)
            cache[pid] = p
        return cache[pid]
    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def cb(hwnd, _):
        pid = wintypes.DWORD(); u.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        p = exe_of(pid.value)
        if p.endswith(("terminal64.exe", "terminal.exe")) and (not want or p.startswith(want)) and u.GetWindowTextLengthW(hwnd) > 0:
            found.append((hwnd, bool(u.IsWindowVisible(hwnd))))
        return True
    u.EnumWindows(cb, 0)
    return found

def hide(path=""):
    if sys.platform != "win32": return 0
    n = 0
    for hwnd, visible in _windows(path):
        if visible: ctypes.windll.user32.ShowWindow(hwnd, 0); n += 1
    return n

def show(path=""):
    if sys.platform != "win32": return 0
    ws = _windows(path)
    for hwnd, _ in ws: ctypes.windll.user32.ShowWindow(hwnd, 9); ctypes.windll.user32.ShowWindow(hwnd, 5)
    return len(ws)

def mute():
    """Выключает звук всех процессов terminal64.exe в микшере Windows (Windows обычно запоминает это для приложения)."""
    if sys.platform != "win32": return 0
    try:
        import comtypes
        from pycaw.pycaw import AudioUtilities
    except Exception:
        return 0
    n = 0
    try: comtypes.CoInitialize()
    except Exception: pass
    try:
        for s in AudioUtilities.GetAllSessions():
            try:
                p = s.Process
                if p and p.name().lower() in ("terminal64.exe", "terminal.exe"):
                    v = s.SimpleAudioVolume
                    if not v.GetMute(): v.SetMute(1, None); n += 1
            except Exception: pass
    except Exception: pass
    try: comtypes.CoUninitialize()
    except Exception: pass
    return n

def _running(exe):
    try:
        import psutil
        want = os.path.normcase(os.path.abspath(exe))
        for p in psutil.process_iter(["exe"]):
            e = p.info.get("exe")
            if e and os.path.normcase(os.path.abspath(e)) == want: return True
        return False
    except Exception:
        return bool(_windows(exe))

def launch_hidden(exe):
    """Запускает MT5 свёрнутым и без захвата фокуса (чтобы не выбрасывало из игры). Если уже запущен — ничего не делает."""
    exe = (exe or "").strip().strip('"')
    if sys.platform != "win32" or not exe.lower().endswith(".exe") or not os.path.isfile(exe): return False
    if _running(exe): return False
    si = subprocess.STARTUPINFO(); si.dwFlags |= subprocess.STARTF_USESHOWWINDOW; si.wShowWindow = 7   # SW_SHOWMINNOACTIVE
    subprocess.Popen([exe], startupinfo=si, creationflags=0x00000008 | 0x00000200, close_fds=True)   # DETACHED_PROCESS | NEW_PROCESS_GROUP
    return True

def _watch(path, seconds, do_hide):
    end = time.time() + seconds
    while time.time() < end:
        try:
            if do_hide: hide(path)
            mute()
        except Exception: pass
        time.sleep(0.15)
    _watch_lock.release()

def begin(path, hide_window=True):
    """Вызывать ПЕРЕД подключением: запускает MT5 тихо и 2 минуты подряд прячет его окно и глушит звук."""
    global LAST, ACTIVE
    LAST = path or LAST; ACTIVE = True
    if hide_window:
        try: launch_hidden(path)
        except Exception: pass
    if _watch_lock.acquire(blocking=False):
        threading.Thread(target=_watch, args=(LAST, 120 if hide_window else 20, hide_window), daemon=True).start()

def close_terminal(path=""):
    """Закрывает MT5 как обычное окно (WM_CLOSE), а если за ~8 секунд не закрылся, завершает процесс.
    Открытые позиции остаются на сервере брокера со своими стоп-лоссами."""
    global ACTIVE
    ACTIVE = False
    if sys.platform != "win32": return 0
    path = path or LAST
    if not path: return 0
    try:
        for hwnd, _ in _windows(path): ctypes.windll.user32.PostMessageW(hwnd, 0x0010, 0, 0)
    except Exception: pass
    try:
        import psutil
        want, procs = _dir(path), []
        for p in psutil.process_iter(["exe"]):
            e = (p.info.get("exe") or "").lower()
            if e.endswith(("terminal64.exe", "terminal.exe")) and e.startswith(want): procs.append(p)
        _, alive = psutil.wait_procs(procs, timeout=8)
        for p in alive:
            try: p.terminate()
            except Exception: pass
        psutil.wait_procs(alive, timeout=3)
        return len(procs)
    except Exception:
        return 0
