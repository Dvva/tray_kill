#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
tray_kill —— 托盘右键列出前台软件，点击强制结束进程

用途：
  任务栏自带的右键菜单没有「强制结束进程」入口，开任务管理器又太重。
  本脚本常驻系统托盘：右键托盘图标就列出当前有可见窗口的软件，
  左键点某个软件，直接强制结束它的进程（等价于任务管理器「结束任务」）。

为什么不用现成工具：
  Windows 没有给第三方往任务栏右键菜单加项目的公开接口，所以入口放在
  自己的托盘图标上；脚本用纯 ctypes 调 Shell_NotifyIcon，不需要装
  pystray / pywin32，仅依赖已装的 psutil 取启动时间与内存。

谁在调用：
  用户手动启动：pythonw.exe main.py（无控制台窗口）。
  以后可放快捷方式到「启动」文件夹实现开机自启。

配置：
  %APPDATA%\\tray_kill\\config.json，首次运行自动生成；字段见 DEFAULT_CONFIG。
  改完保存后重启脚本生效。--dump-config 可导出默认配置。
"""

import argparse
import ctypes
import json
import logging
import os
import subprocess
import sys
import time
from ctypes import wintypes

import psutil

# ---- 常量 ----------------------------------------------------------------
WM_APP = 0x8000
WM_TRAY = WM_APP + 1
WM_CLOSE = 0x0010
WM_DESTROY = 0x0002
WM_NULL = 0x0000
WM_RBUTTONUP = 0x0205
WM_LBUTTONUP = 0x0202
WM_CONTEXTMENU = 0x007B
HWND_MESSAGE = -3

NIM_ADD, NIM_DELETE = 0, 2
NIF_MESSAGE, NIF_ICON, NIF_TIP = 0x01, 0x02, 0x04

MF_STRING = 0x0000
MF_SEPARATOR = 0x0800
MF_GRAYED = 0x0001
MF_DISABLED = 0x0002
TPM_RETURNCMD = 0x0100
TPM_RIGHTBUTTON = 0x0002

IMAGE_ICON = 1
LR_LOADFROMFILE = 0x0010

ERROR_ALREADY_EXISTS = 183
GWL_EXSTYLE = -20
WS_EX_TOOLWINDOW = 0x00000080
DWMWA_CLOAKED = 14

# 这些进程强杀会直接蓝屏/注销，永远不列出来
PROTECTED_NAMES = {
    "system", "system idle process", "registry", "memory compression",
    "memcompression", "smss.exe", "csrss.exe", "wininit.exe", "services.exe",
    "lsass.exe", "winlogon.exe", "svchost.exe", "dwm.exe", "fontdrvhost.exe",
}

# 排序方式：name（名字 A-Z，默认）/ start_time（启动早→晚）/
#           start_time_desc（启动晚→早）/ memory（内存小→大）/
#           memory_desc（内存大→小）
SORT_MODES = ("name", "start_time", "start_time_desc", "memory", "memory_desc")
DEFAULT_CONFIG = {
    # 是否同时列出没有可见窗口的后台进程；默认 false（只列前台有窗口的软件）
    "show_background": False,
    # 列表排序方式，取值见 SORT_MODES
    "sort": "name",
    # 菜单项标签最多显示多少个字符，超出截断并加 …；默认 30（原来 90 的 1/3）
    "label_max_chars": 30,
}

_MUTEX_HANDLE = None   # 单实例互斥量，进程存活期间保持引用


def _appdata(kind):
    base = os.environ.get(kind) or os.path.expanduser("~")
    return os.path.join(base, "tray_kill")


CONFIG_PATH = os.path.join(_appdata("APPDATA"), "config.json")
LOG_PATH = os.path.join(_appdata("LOCALAPPDATA"), "tray_kill.log")
ICON_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "icon.ico")

# ---- Win32 结构与函数原型 ------------------------------------------------
user32 = ctypes.WinDLL("user32", use_last_error=True)
shell32 = ctypes.WinDLL("shell32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
dwmapi = ctypes.WinDLL("dwmapi")


class GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", wintypes.DWORD), ("Data2", wintypes.WORD),
        ("Data3", wintypes.WORD), ("Data4", ctypes.c_ubyte * 8),
    ]


class NOTIFYICONDATAW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("hWnd", wintypes.HWND),
        ("uID", wintypes.UINT),
        ("uFlags", wintypes.UINT),
        ("uCallbackMessage", wintypes.UINT),
        ("hIcon", wintypes.HICON),
        ("szTip", wintypes.WCHAR * 128),
        ("dwState", wintypes.DWORD),
        ("dwStateMask", wintypes.DWORD),
        ("szInfo", wintypes.WCHAR * 256),
        ("uVersion", wintypes.UINT),
        ("szInfoTitle", wintypes.WCHAR * 64),
        ("dwInfoFlags", wintypes.DWORD),
        ("guidItem", GUID),
        ("hBalloonIcon", wintypes.HICON),
    ]


WNDPROC = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, wintypes.HWND, wintypes.UINT,
                             wintypes.WPARAM, wintypes.LPARAM)
ENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)


class WNDCLASSEXW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.UINT), ("style", wintypes.UINT),
        ("lpfnWndProc", WNDPROC), ("cbClsExtra", ctypes.c_int),
        ("cbWndExtra", ctypes.c_int), ("hInstance", wintypes.HINSTANCE),
        ("hIcon", wintypes.HICON), ("hCursor", wintypes.HANDLE),
        ("hbrBackground", wintypes.HBRUSH), ("lpszMenuName", wintypes.LPCWSTR),
        ("lpszClassName", wintypes.LPCWSTR), ("hIconSm", wintypes.HICON),
    ]


# user32
user32.RegisterClassExW.restype = wintypes.ATOM
user32.RegisterClassExW.argtypes = [ctypes.POINTER(WNDCLASSEXW)]
user32.CreateWindowExW.restype = wintypes.HWND
user32.CreateWindowExW.argtypes = [
    wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
    ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
    wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID,
]
user32.DefWindowProcW.restype = ctypes.c_ssize_t
user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT,
                                  wintypes.WPARAM, wintypes.LPARAM]
user32.DestroyWindow.argtypes = [wintypes.HWND]
user32.PostQuitMessage.argtypes = [ctypes.c_int]
user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT,
                                wintypes.WPARAM, wintypes.LPARAM]
user32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND,
                               wintypes.UINT, wintypes.UINT]
user32.TranslateMessage.argtypes = [ctypes.POINTER(wintypes.MSG)]
user32.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
user32.CreatePopupMenu.restype = wintypes.HMENU
user32.AppendMenuW.restype = wintypes.BOOL
user32.AppendMenuW.argtypes = [wintypes.HMENU, wintypes.UINT,
                               ctypes.c_size_t, wintypes.LPCWSTR]
user32.DestroyMenu.argtypes = [wintypes.HMENU]
user32.TrackPopupMenuEx.restype = ctypes.c_int
user32.TrackPopupMenuEx.argtypes = [wintypes.HMENU, wintypes.UINT,
                                    ctypes.c_int, ctypes.c_int,
                                    wintypes.HWND, ctypes.c_void_p]
user32.GetCursorPos.argtypes = [ctypes.POINTER(wintypes.POINT)]
user32.SetForegroundWindow.argtypes = [wintypes.HWND]
user32.EnumWindows.restype = wintypes.BOOL
user32.EnumWindows.argtypes = [ENUMPROC, wintypes.LPARAM]
user32.IsWindowVisible.restype = wintypes.BOOL
user32.IsWindowVisible.argtypes = [wintypes.HWND]
user32.GetWindowTextLengthW.restype = ctypes.c_int
user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
user32.GetWindowTextW.restype = ctypes.c_int
user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
user32.GetClassNameW.restype = ctypes.c_int
user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
user32.GetWindowThreadProcessId.restype = wintypes.DWORD
user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND,
                                            ctypes.POINTER(wintypes.DWORD)]
user32.GetWindowLongW.restype = ctypes.c_long
user32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
user32.LoadImageW.restype = wintypes.HANDLE
user32.LoadImageW.argtypes = [wintypes.HINSTANCE, wintypes.LPCWSTR,
                              wintypes.UINT, ctypes.c_int, ctypes.c_int,
                              wintypes.UINT]
user32.LoadIconW.restype = wintypes.HICON
user32.LoadIconW.argtypes = [wintypes.HINSTANCE, wintypes.LPCWSTR]
user32.DestroyIcon.argtypes = [wintypes.HICON]
user32.MessageBoxW.restype = ctypes.c_int
user32.MessageBoxW.argtypes = [wintypes.HWND, wintypes.LPCWSTR,
                               wintypes.LPCWSTR, wintypes.UINT]
user32.SetProcessDPIAware.restype = wintypes.BOOL

# shell32
shell32.Shell_NotifyIconW.restype = wintypes.BOOL
shell32.Shell_NotifyIconW.argtypes = [wintypes.DWORD,
                                      ctypes.POINTER(NOTIFYICONDATAW)]

# kernel32
kernel32.GetModuleHandleW.restype = wintypes.HMODULE
kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
kernel32.CreateMutexW.restype = wintypes.HANDLE
kernel32.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL,
                                  wintypes.LPCWSTR]
kernel32.CloseHandle.restype = wintypes.BOOL
kernel32.CloseHandle.argtypes = [wintypes.HANDLE]

MUTEX_NAME = "Local\\tray_kill_singleton"

# dwmapi
dwmapi.DwmGetWindowAttribute.restype = ctypes.c_long
dwmapi.DwmGetWindowAttribute.argtypes = [wintypes.HWND, wintypes.DWORD,
                                         wintypes.LPVOID, wintypes.DWORD]


# ---- 配置与日志 ----------------------------------------------------------
def _setup_logging():
    try:
        os.makedirs(os.path.dirname(LOG_PATH), exist_ok=True)
        logging.basicConfig(filename=LOG_PATH, level=logging.INFO,
                            format="%(asctime)s %(levelname)s %(message)s",
                            encoding="utf-8")
    except Exception:
        logging.basicConfig(level=logging.INFO)


def load_config(path=None):
    """读取配置；文件不存在时生成默认配置。未知字段忽略，非法值回退默认。"""
    path = path or CONFIG_PATH
    cfg = dict(DEFAULT_CONFIG)
    if not os.path.exists(path):
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="utf-8") as f:
                json.dump(cfg, f, ensure_ascii=False, indent=2)
        except OSError as exc:
            logging.warning("无法生成配置文件 %s：%s", path, exc)
        return cfg
    try:
        with open(path, encoding="utf-8") as f:
            user_cfg = json.load(f)
        if isinstance(user_cfg, dict):
            for key in DEFAULT_CONFIG:
                if key in user_cfg:
                    cfg[key] = user_cfg[key]
    except Exception as exc:
        logging.warning("配置文件读取失败，使用默认值：%s", exc)
    if cfg.get("sort") not in SORT_MODES:
        logging.warning("未知排序方式 %r，回退为 name", cfg.get("sort"))
        cfg["sort"] = "name"
    cfg["show_background"] = bool(cfg.get("show_background"))
    try:
        max_chars = int(cfg.get("label_max_chars", 30))
    except (TypeError, ValueError):
        max_chars = 30
    if max_chars < 5:
        logging.warning("label_max_chars=%r 过小，回退为 30", cfg.get("label_max_chars"))
        max_chars = 30
    cfg["label_max_chars"] = max_chars
    return cfg


# ---- 枚举软件 ------------------------------------------------------------
def _proc_info(pid):
    """返回 (进程名, 启动时间戳, 常驻内存字节)；进程已退出或无权访问时返回 None。"""
    try:
        p = psutil.Process(pid)
        name = p.name() or str(pid)
        try:
            ctime = p.create_time()
        except (psutil.Error, OSError):
            ctime = 0.0
        try:
            rss = p.memory_info().rss
        except (psutil.Error, OSError):
            rss = 0
        return name, ctime, rss
    except (psutil.Error, OSError):
        return None


def _window_title(hwnd, length):
    buf = ctypes.create_unicode_buffer(length + 1)
    user32.GetWindowTextW(hwnd, buf, len(buf))
    return " ".join(buf.value.split())


def _class_name(hwnd):
    buf = ctypes.create_unicode_buffer(256)
    user32.GetClassNameW(hwnd, buf, len(buf))
    return buf.value


def _visible_windows():
    """枚举有可见标题栏的顶层窗口，返回 [(pid, 标题)]。"""
    result = []

    def _callback(hwnd, lparam):
        try:
            if not user32.IsWindowVisible(hwnd):
                return True
            if _class_name(hwnd) in ("Progman", "WorkerW", "Shell_TrayWnd",
                                     "Shell_SecondaryTrayWnd"):
                return True
            length = user32.GetWindowTextLengthW(hwnd)
            if length <= 0:
                return True
            # UWP 隐藏窗口 / 其他虚拟桌面上的窗口
            cloaked = wintypes.DWORD(0)
            if dwmapi.DwmGetWindowAttribute(
                    hwnd, DWMWA_CLOAKED, ctypes.byref(cloaked),
                    ctypes.sizeof(cloaked)) == 0 and cloaked.value:
                return True
            if user32.GetWindowLongW(hwnd, GWL_EXSTYLE) & WS_EX_TOOLWINDOW:
                return True
            pid = wintypes.DWORD(0)
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            if pid.value:
                result.append((pid.value, _window_title(hwnd, length)))
        except Exception:
            logging.exception("枚举窗口回调异常")
        return True

    callback_ref = ENUMPROC(_callback)
    user32.EnumWindows(callback_ref, 0)
    return result


def _sort_items(items, mode):
    if mode == "start_time":
        key = lambda it: (it["create_time"], it["name"].lower(), it["pid"])
    elif mode == "start_time_desc":
        key = lambda it: (-it["create_time"], it["name"].lower(), it["pid"])
    elif mode == "memory":
        key = lambda it: (it["rss"], it["name"].lower(), it["pid"])
    elif mode == "memory_desc":
        key = lambda it: (-it["rss"], it["name"].lower(), it["pid"])
    else:
        key = lambda it: (it["name"].lower(), it["pid"])
    return sorted(items, key=key)


def list_software(cfg):
    """按配置返回待显示的软件列表（已过滤、已排序）。"""
    self_pid = os.getpid()
    items = []
    seen_pids = set()
    for pid, title in _visible_windows():
        if pid == self_pid or pid in seen_pids:
            continue
        info = _proc_info(pid)
        if not info:
            continue
        name, ctime, rss = info
        if name.lower() in PROTECTED_NAMES:
            continue
        seen_pids.add(pid)
        items.append({"pid": pid, "name": name, "title": title,
                      "create_time": ctime, "rss": rss, "has_window": True})
    if cfg.get("show_background"):
        for pid in psutil.pids():
            if pid == self_pid or pid in seen_pids:
                continue
            info = _proc_info(pid)
            if not info:
                continue
            name, ctime, rss = info
            if name.lower() in PROTECTED_NAMES:
                continue
            items.append({"pid": pid, "name": name, "title": "",
                          "create_time": ctime, "rss": rss, "has_window": False})
    return _sort_items(items, cfg.get("sort", "name"))


# ---- 托盘 ----------------------------------------------------------------
def _show_error(text):
    try:
        user32.MessageBoxW(None, text, "托盘强杀", 0x00000030)  # 警告图标
    except Exception:
        pass


def _enable_dpi_awareness():
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        try:
            user32.SetProcessDPIAware()
        except Exception:
            pass


def _load_icon():
    if os.path.exists(ICON_PATH):
        hicon = user32.LoadImageW(None, ICON_PATH, IMAGE_ICON, 32, 32,
                                  LR_LOADFROMFILE)
        if hicon:
            return hicon
    return user32.LoadIconW(None, ctypes.c_wchar_p(32512))  # IDI_APPLICATION


def _menu_label(item, dup_counts, max_chars):
    name = item["name"]
    disp = name[:-4] if name.lower().endswith(".exe") else name
    if item["has_window"] and item["title"]:
        label = f"{disp} — {item['title']}"
    else:
        label = disp
    # 同名进程 / 后台进程带 PID，方便区分
    if dup_counts.get(name.lower(), 0) > 1 or not item["has_window"]:
        label += f" (PID {item['pid']})"
    label = label.replace("&", "&&")   # 菜单里 & 是助记符
    if len(label) > max_chars:
        label = label[:max(0, max_chars - 1)] + "…"
    return label


def print_list(cfg):
    items = list_software(cfg)
    bg = "显示" if cfg.get("show_background") else "不显示"
    print(f"共 {len(items)} 个（排序：{cfg.get('sort')}，后台软件：{bg}）")
    for it in items:
        ctime = (time.strftime("%m-%d %H:%M", time.localtime(it["create_time"]))
                 if it["create_time"] else "-")
        rss_mb = it["rss"] / (1024 * 1024)
        print(f"{it['pid']:>6}  {it['name']:<24} {rss_mb:>8.1f} MB  "
              f"{ctime:>11}  {it['title']}")


class TrayApp:
    def __init__(self, cfg, config_path=None):
        self.cfg = cfg
        self._config_path = config_path
        self._hwnd = None
        self._hicon = None
        self._wndproc_ref = None

    def _nid(self, flags):
        nid = NOTIFYICONDATAW()
        nid.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
        nid.hWnd = self._hwnd
        nid.uID = 1
        nid.uFlags = flags
        nid.uCallbackMessage = WM_TRAY
        nid.hIcon = self._hicon or 0
        nid.szTip = "托盘强杀：右键选择要强制结束的软件"
        return nid

    def _kill(self, pid):
        try:
            p = psutil.Process(pid)
            name = p.name()
            p.kill()
            logging.info("已强制结束 pid=%s name=%s", pid, name)
        except psutil.NoSuchProcess:
            logging.info("进程已不存在 pid=%s", pid)
        except (psutil.AccessDenied, OSError) as exc:
            logging.warning("结束 pid=%s 失败：%s", pid, exc)
            _show_error(f"无法结束该进程（PID {pid}）：权限不足或已退出。")

    def _restart(self):
        """拉起一个带 --restart 的新实例；它会等本进程退出释放互斥量后接管。"""
        exe = sys.executable
        # 调试时用 python.exe 启动的，重启后改用 pythonw.exe，避免弹控制台窗口
        if os.path.basename(exe).lower() == "python.exe":
            pythonw = os.path.join(os.path.dirname(exe), "pythonw.exe")
            if os.path.exists(pythonw):
                exe = pythonw
        args = [exe, os.path.abspath(__file__), "--restart"]
        if self._config_path:
            args += ["--config", self._config_path]
        subprocess.Popen(
            args,
            creationflags=subprocess.DETACHED_PROCESS
            | subprocess.CREATE_NEW_PROCESS_GROUP,
            close_fds=True)
        logging.info("已拉起新实例，旧实例即将退出")

    def _show_menu(self, hwnd):
        try:
            items = list_software(self.cfg)
        except Exception:
            logging.exception("枚举软件失败")
            items = []
        hmenu = user32.CreatePopupMenu()
        if not hmenu:
            return
        try:
            dup_counts = {}
            for it in items:
                key = it["name"].lower()
                dup_counts[key] = dup_counts.get(key, 0) + 1
            mapping = {}
            cmd = 1
            if not items:
                user32.AppendMenuW(hmenu, MF_STRING | MF_DISABLED | MF_GRAYED,
                                   cmd, "（没有可列出的软件）")
                cmd += 1
            for it in items:
                user32.AppendMenuW(hmenu, MF_STRING, cmd,
                                   _menu_label(it, dup_counts,
                                               self.cfg["label_max_chars"]))
                mapping[cmd] = it["pid"]
                cmd += 1
            exit_id = cmd
            restart_id = cmd + 1
            user32.AppendMenuW(hmenu, MF_SEPARATOR, 0, None)
            user32.AppendMenuW(hmenu, MF_STRING, restart_id, "重启脚本")
            user32.AppendMenuW(hmenu, MF_STRING, exit_id, "退出托盘强杀")
            pt = wintypes.POINT()
            user32.GetCursorPos(ctypes.byref(pt))
            user32.SetForegroundWindow(hwnd)
            chosen = user32.TrackPopupMenuEx(
                hmenu, TPM_RETURNCMD | TPM_RIGHTBUTTON,
                pt.x, pt.y, hwnd, None)
            user32.PostMessageW(hwnd, WM_NULL, 0, 0)
            if chosen == exit_id:
                user32.PostQuitMessage(0)
            elif chosen == restart_id:
                try:
                    self._restart()
                except Exception as exc:
                    logging.exception("重启失败")
                    _show_error(f"重启脚本失败：{exc}")
                else:
                    user32.PostQuitMessage(0)
            elif chosen in mapping:
                self._kill(mapping[chosen])
        finally:
            user32.DestroyMenu(hmenu)

    def _wndproc(self, hwnd, msg, wparam, lparam):
        try:
            if msg == WM_TRAY:
                event = int(lparam) & 0xFFFF
                if event in (WM_RBUTTONUP, WM_CONTEXTMENU, WM_LBUTTONUP):
                    self._show_menu(hwnd)
                return 0
            if msg == WM_CLOSE:
                user32.DestroyWindow(hwnd)
                return 0
            if msg == WM_DESTROY:
                user32.PostQuitMessage(0)
                return 0
        except Exception:
            logging.exception("窗口过程异常")
        return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

    def run(self):
        _enable_dpi_awareness()
        cls_name = f"TrayKillWnd_{os.getpid()}"
        self._wndproc_ref = WNDPROC(self._wndproc)
        wc = WNDCLASSEXW()
        wc.cbSize = ctypes.sizeof(WNDCLASSEXW)
        wc.lpfnWndProc = self._wndproc_ref
        wc.hInstance = kernel32.GetModuleHandleW(None)
        wc.lpszClassName = cls_name
        if not user32.RegisterClassExW(ctypes.byref(wc)):
            raise ctypes.WinError(ctypes.get_last_error())
        hwnd = user32.CreateWindowExW(
            0, cls_name, "tray_kill", 0, 0, 0, 0, 0,
            wintypes.HWND(HWND_MESSAGE), None, wc.hInstance, None)
        if not hwnd:
            raise ctypes.WinError(ctypes.get_last_error())
        self._hwnd = hwnd
        self._hicon = _load_icon()
        added = False
        try:
            nid = self._nid(NIF_MESSAGE | NIF_ICON | NIF_TIP)
            if not shell32.Shell_NotifyIconW(NIM_ADD, ctypes.byref(nid)):
                raise OSError(
                    "Shell_NotifyIconW 添加托盘图标失败（explorer 可能未运行）")
            added = True
            logging.info("托盘图标已添加 pid=%s", os.getpid())
            msg = wintypes.MSG()
            while True:
                ret = user32.GetMessageW(ctypes.byref(msg), None, 0, 0)
                if ret <= 0:
                    break
                user32.TranslateMessage(ctypes.byref(msg))
                user32.DispatchMessageW(ctypes.byref(msg))
        finally:
            if added:
                nid = self._nid(0)
                shell32.Shell_NotifyIconW(NIM_DELETE, ctypes.byref(nid))
            if self._hicon:
                user32.DestroyIcon(self._hicon)
                self._hicon = None
            user32.DestroyWindow(hwnd)
            self._hwnd = None
        logging.info("托盘强杀退出")
        return 0


def _acquire_single_instance(wait_seconds=0.0):
    """获取单实例互斥量；已存在且 wait_seconds>0 时等旧实例释放。成功返回句柄，否则 None。"""
    deadline = time.time() + wait_seconds
    while True:
        handle = kernel32.CreateMutexW(None, False, MUTEX_NAME)
        if not handle:
            return None
        if ctypes.get_last_error() != ERROR_ALREADY_EXISTS:
            return handle
        kernel32.CloseHandle(handle)
        if time.time() >= deadline:
            return None
        time.sleep(0.1)


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="tray_kill",
        description="托盘右键列出前台软件，点击对应软件即可强制结束它的进程。",
    )
    parser.add_argument("--list", action="store_true",
                        help="按当前配置打印软件列表后退出（不启动托盘）")
    parser.add_argument("--dump-config", action="store_true",
                        help="打印默认配置（JSON）后退出")
    parser.add_argument("--config", metavar="路径", default=None,
                        help="使用指定的配置文件（默认 %%APPDATA%%\\tray_kill\\config.json）")
    parser.add_argument("--restart", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)

    if args.dump_config:
        print(json.dumps(DEFAULT_CONFIG, ensure_ascii=False, indent=2))
        return 0

    _setup_logging()
    cfg = load_config(args.config)
    if args.list:
        try:
            sys.stdout.reconfigure(errors="replace")
        except Exception:
            pass
        print_list(cfg)
        return 0

    global _MUTEX_HANDLE
    _MUTEX_HANDLE = _acquire_single_instance(8.0 if args.restart else 0.0)
    if not _MUTEX_HANDLE:
        if args.restart:
            logging.warning("重启超时：旧实例未退出，放弃接管")
            return 1
        _show_error("托盘强杀已经在运行，请在托盘区查看图标。")
        return 0
    if args.restart:
        logging.info("新实例已接管")

    app = TrayApp(cfg, args.config)
    try:
        return app.run()
    except Exception as exc:
        logging.exception("托盘启动失败")
        _show_error(f"托盘强杀启动失败：{exc}\n详见日志：{LOG_PATH}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
