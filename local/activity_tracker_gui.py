#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
活动追踪器 · GUI 版

深色主题的本地活动监控面板。零额外依赖（tkinter 是标准库）。

用法:
    python activity_tracker_gui.py
    python activity_tracker_gui.py --screenshot shot.png --shot-delay 6   # 截图后退出
"""

import argparse
import ctypes
import json
import os
import queue
import sys
import threading
import time
import tkinter as tk
import urllib.error
import urllib.request
from collections import defaultdict, deque, namedtuple
from ctypes import wintypes
from datetime import datetime
from pathlib import Path

from tracker_store import Store, day_start

# ══════════════════════════════ 主题 ══════════════════════════════

class C:
    BG       = "#1a1a24"
    SURFACE  = "#242433"
    SURFACE2 = "#2e2e42"
    BORDER   = "#3a3a52"
    TEXT     = "#e2e4f0"
    SUBTEXT  = "#a8adc4"
    MUTED    = "#6b7089"
    ACCENT   = "#7aa2f7"
    GREEN    = "#9ece6a"
    YELLOW   = "#e0af68"
    RED      = "#f7768e"
    MAUVE    = "#bb9af7"
    TEAL     = "#7dcfff"
    PEACH    = "#ff9e64"

CATEGORY_COLOR = {
    "coding": C.ACCENT, "browsing": C.TEAL, "gaming": C.MAUVE,
    "music": C.PEACH, "chatting": C.GREEN, "writing": C.YELLOW,
    "media": C.RED, "system": C.MUTED, "ai": C.MAUVE,
    "other": C.MUTED, "blocked": C.RED,
}

CATEGORY_LABEL = {
    "coding": "写代码", "browsing": "浏览网页", "gaming": "游戏",
    "music": "听音乐", "chatting": "聊天", "writing": "文档",
    "media": "影音", "system": "系统", "ai": "AI 助手",
    "other": "其他", "blocked": "已屏蔽",
}

F_UI    = ("Microsoft YaHei UI", 10)
F_SMALL = ("Microsoft YaHei UI", 9)
F_TINY  = ("Microsoft YaHei UI", 8)
F_HERO  = ("Microsoft YaHei UI", 24, "bold")
F_H2    = ("Microsoft YaHei UI", 11, "bold")
F_MONO  = ("Consolas", 9)

# ══════════════════════════ Win32 检测核心 ══════════════════════════

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

user32.GetForegroundWindow.restype = wintypes.HWND
user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
user32.GetWindowTextLengthW.restype = ctypes.c_int
user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
user32.GetWindowTextW.restype = ctypes.c_int
user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
user32.GetWindowThreadProcessId.restype = wintypes.DWORD

kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
kernel32.OpenProcess.restype = wintypes.HANDLE
kernel32.QueryFullProcessImageNameW.argtypes = [
    wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)
]
kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
kernel32.CloseHandle.restype = wintypes.BOOL

PROCESS_QUERY_LIMITED_INFORMATION = 0x1000


class LASTINPUTINFO(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.UINT), ("dwTime", wintypes.DWORD)]


user32.GetLastInputInfo.argtypes = [ctypes.POINTER(LASTINPUTINFO)]
user32.GetLastInputInfo.restype = wintypes.BOOL
kernel32.GetTickCount.argtypes = []
kernel32.GetTickCount.restype = wintypes.DWORD


def idle_seconds():
    """距最后一次键盘/鼠标输入的秒数（用于判断人是否在电脑前）"""
    lii = LASTINPUTINFO()
    lii.cbSize = ctypes.sizeof(LASTINPUTINFO)
    if not user32.GetLastInputInfo(ctypes.byref(lii)):
        return 0.0
    # GetTickCount 是 32 位毫秒计数，& 0xFFFFFFFF 处理 49.7 天回绕
    delta = (kernel32.GetTickCount() - lii.dwTime) & 0xFFFFFFFF
    return delta / 1000.0


# ── 判据二：系统是否正在输出声音（看视频/听歌时人其实在） ──

class _GUID(ctypes.Structure):
    _fields_ = [("Data1", ctypes.c_ulong), ("Data2", ctypes.c_ushort),
                ("Data3", ctypes.c_ushort), ("Data4", ctypes.c_ubyte * 8)]


ole32 = ctypes.WinDLL("ole32")
ole32.CoCreateInstance.argtypes = [ctypes.POINTER(_GUID), ctypes.c_void_p,
                                   ctypes.c_ulong, ctypes.POINTER(_GUID),
                                   ctypes.POINTER(ctypes.c_void_p)]
ole32.CoCreateInstance.restype = ctypes.c_long


def _guid(s):
    g = _GUID()
    ole32.CLSIDFromString(ctypes.c_wchar_p(s), ctypes.byref(g))
    return g


_CLSID_MMDE = _guid("{BCDE0395-E52F-467C-8E3D-C4579291692E}")
_IID_IMMDE = _guid("{A95664D2-9614-4F35-A746-DE8DB63617E6}")
_IID_IAudioMeter = _guid("{C02216F6-8C67-4B5B-9D00-D008E73E0064}")

CLSCTX_ALL = 0x17


def _com_method(ptr, index, restype, *argtypes):
    table = ctypes.cast(ptr, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
    return ctypes.WINFUNCTYPE(restype, ctypes.c_void_p, *argtypes)(table[index])


class AudioMeter:
    """读默认播放设备的峰值电平。静音时是 0.000061（16 位量化底值），
    有声音时明显更大。COM 对象必须在创建它的线程里使用。"""

    def __init__(self):
        self._objs = []
        self._peak = None
        try:
            ole32.CoInitialize(None)
            p_enum = ctypes.c_void_p()
            if ole32.CoCreateInstance(
                    ctypes.byref(_CLSID_MMDE), None, CLSCTX_ALL,
                    ctypes.byref(_IID_IMMDE), ctypes.byref(p_enum)) != 0:
                return
            self._objs.append(p_enum)

            p_dev = ctypes.c_void_p()
            get_default = _com_method(p_enum, 4, ctypes.c_long, ctypes.c_int,
                                      ctypes.c_int, ctypes.POINTER(ctypes.c_void_p))
            if get_default(p_enum, 0, 0, ctypes.byref(p_dev)) != 0:
                return
            self._objs.append(p_dev)

            p_meter = ctypes.c_void_p()
            activate = _com_method(p_dev, 3, ctypes.c_long, ctypes.POINTER(_GUID),
                                   ctypes.c_ulong, ctypes.c_void_p,
                                   ctypes.POINTER(ctypes.c_void_p))
            if activate(p_dev, ctypes.byref(_IID_IAudioMeter), CLSCTX_ALL, None,
                        ctypes.byref(p_meter)) != 0:
                return
            self._objs.append(p_meter)

            self._peak = _com_method(p_meter, 3, ctypes.c_long,
                                     ctypes.POINTER(ctypes.c_float))
        except Exception:
            self._peak = None

    @property
    def available(self):
        return self._peak is not None

    def peak(self):
        if self._peak is None:
            return 0.0
        v = ctypes.c_float()
        try:
            if self._peak(self._objs[-1], ctypes.byref(v)) != 0:
                return 0.0
        except Exception:
            return 0.0
        return float(v.value)


# ── 判据三：前台是不是全屏窗口（静音看视频/玩游戏） ──

user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
user32.GetSystemMetrics.argtypes = [ctypes.c_int]
user32.GetSystemMetrics.restype = ctypes.c_int

_DESKTOP_CLASSES = {"Progman", "WorkerW", "Shell_TrayWnd",
                    "Windows.UI.Core.CoreWindow", "ApplicationFrameWindow"}


def is_fullscreen_foreground():
    hwnd = user32.GetForegroundWindow()
    if not hwnd:
        return False
    buf = ctypes.create_unicode_buffer(256)
    user32.GetClassNameW(hwnd, buf, 256)
    if buf.value in _DESKTOP_CLASSES:
        return False
    rect = wintypes.RECT()
    if not user32.GetWindowRect(hwnd, ctypes.byref(rect)):
        return False
    return ((rect.right - rect.left) >= user32.GetSystemMetrics(0)
            and (rect.bottom - rect.top) >= user32.GetSystemMetrics(1))

# 截图相关签名（64 位下必须声明 restype，否则句柄会被截断成 int32）
user32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
user32.GetAncestor.restype = wintypes.HWND
user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
user32.GetWindowRect.restype = wintypes.BOOL
user32.GetWindowDC.argtypes = [wintypes.HWND]
user32.GetWindowDC.restype = wintypes.HDC
user32.PrintWindow.argtypes = [wintypes.HWND, wintypes.HDC, wintypes.UINT]
user32.PrintWindow.restype = wintypes.BOOL
user32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
user32.ReleaseDC.restype = ctypes.c_int
user32.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND, ctypes.c_int,
                                ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                wintypes.UINT]
user32.SetWindowPos.restype = wintypes.BOOL


def topmost_noactivate(root):
    """把窗口置顶但不抢焦点，保证追踪线程仍能采到用户真实的前台窗口"""
    try:
        HWND_TOPMOST = wintypes.HWND(-1)
        SWP_NOSIZE, SWP_NOMOVE, SWP_NOACTIVATE = 0x0001, 0x0002, 0x0010
        hwnd = user32.GetAncestor(root.winfo_id(), 2)  # GA_ROOT
        user32.SetWindowPos(hwnd, HWND_TOPMOST, 0, 0, 0, 0,
                            SWP_NOSIZE | SWP_NOMOVE | SWP_NOACTIVATE)
    except Exception:
        pass


def enable_dark_titlebar(root):
    """让 Windows 标题栏跟随深色主题"""
    try:
        hwnd = user32.GetAncestor(root.winfo_id(), 2)
        dwmapi = ctypes.WinDLL("dwmapi")
        value = ctypes.c_int(1)
        for attr in (20, 19):  # Win10 2004+ / Win10 1809+
            if dwmapi.DwmSetWindowAttribute(hwnd, attr, ctypes.byref(value),
                                            ctypes.sizeof(value)) == 0:
                break
    except Exception:
        pass


def active_window():
    hwnd = user32.GetForegroundWindow()
    if not hwnd:
        return None, None
    n = user32.GetWindowTextLengthW(hwnd)
    buf = ctypes.create_unicode_buffer(n + 1)
    user32.GetWindowTextW(hwnd, buf, n + 1)
    title = buf.value
    pid = wintypes.DWORD()
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    if not pid.value:
        return None, title
    exe = None
    h = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid.value)
    if h:
        path = ctypes.create_unicode_buffer(1024)
        size = wintypes.DWORD(1024)
        if kernel32.QueryFullProcessImageNameW(h, 0, path, ctypes.byref(size)):
            exe = os.path.basename(path.value)
        kernel32.CloseHandle(h)
    return exe, title


# ── 多窗口枚举：记录「同时开着什么」，而不只是「正在用什么」 ──

WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
user32.EnumWindows.argtypes = [WNDENUMPROC, wintypes.LPARAM]
user32.EnumWindows.restype = wintypes.BOOL
user32.IsWindowVisible.argtypes = [wintypes.HWND]
user32.IsIconic.argtypes = [wintypes.HWND]
user32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
user32.GetWindowLongW.restype = ctypes.c_long

dwmapi = ctypes.WinDLL("dwmapi", use_last_error=True)

GWL_EXSTYLE = -20
WS_EX_TOOLWINDOW = 0x00000080
DWMWA_CLOAKED = 14

_pid_cache = {}


def proc_name(pid):
    """pid → exe 名（带缓存，避免每轮对每个窗口都 OpenProcess）"""
    if not pid:
        return None
    if pid in _pid_cache:
        return _pid_cache[pid]
    name = None
    h = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if h:
        buf = ctypes.create_unicode_buffer(1024)
        size = wintypes.DWORD(1024)
        if kernel32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
            name = os.path.basename(buf.value)
        kernel32.CloseHandle(h)
    if len(_pid_cache) > 8192:
        _pid_cache.clear()
    _pid_cache[pid] = name
    return name


class POINT(ctypes.Structure):
    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]


user32.WindowFromPoint.argtypes = [POINT]
user32.WindowFromPoint.restype = wintypes.HWND
user32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
user32.GetAncestor.restype = wintypes.HWND
user32.GetSystemMetrics.argtypes = [ctypes.c_int]
user32.GetSystemMetrics.restype = ctypes.c_int

GA_ROOT = 2

Win = namedtuple("Win", "exe title minimized hwnd area visible mon")

# 占屏超过这个比例才值得做可见性采样
SAMPLE_MIN_AREA = 0.15
# 采样密度：grid×grid 个点
VIS_GRID = 4


# ── 多显示器 ──

class MONITORINFO(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.DWORD), ("rcMonitor", wintypes.RECT),
                ("rcWork", wintypes.RECT), ("dwFlags", wintypes.DWORD)]


MONITORENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HMONITOR, wintypes.HDC,
                                     ctypes.POINTER(wintypes.RECT), wintypes.LPARAM)
user32.EnumDisplayMonitors.argtypes = [wintypes.HDC, ctypes.c_void_p,
                                       MONITORENUMPROC, wintypes.LPARAM]
user32.MonitorFromWindow.argtypes = [wintypes.HWND, wintypes.DWORD]
user32.MonitorFromWindow.restype = wintypes.HMONITOR
user32.GetMonitorInfoW.argtypes = [wintypes.HMONITOR, ctypes.POINTER(MONITORINFO)]
user32.GetMonitorInfoW.restype = wintypes.BOOL

MONITOR_DEFAULTTONEAREST = 2


def list_monitors():
    """所有显示器 → [(left, top, width, height), ...]"""
    out = []

    def cb(hmon, hdc, lprc, data):
        r = lprc.contents
        out.append((r.left, r.top, r.right - r.left, r.bottom - r.top))
        return True

    user32.EnumDisplayMonitors(None, None, MONITORENUMPROC(cb), 0)
    return out


def monitor_rect(hwnd):
    """窗口所在显示器的矩形 → (left, top, width, height)"""
    hmon = user32.MonitorFromWindow(hwnd, MONITOR_DEFAULTTONEAREST)
    mi = MONITORINFO()
    mi.cbSize = ctypes.sizeof(MONITORINFO)
    if hmon and user32.GetMonitorInfoW(hmon, ctypes.byref(mi)):
        r = mi.rcMonitor
        return (r.left, r.top, r.right - r.left, r.bottom - r.top)
    return (0, 0, user32.GetSystemMetrics(0), user32.GetSystemMetrics(1))


def window_visible_ratio(hwnd, rect, grid=VIS_GRID):
    """采样估算窗口的「真实可见比例」。

    IsWindowVisible 对被遮挡、以及在其它虚拟桌面上的窗口同样返回 True，
    所以要在窗口内部打点，看最上层命中的是不是它自己。
    """
    w = rect.right - rect.left
    h = rect.bottom - rect.top
    if w <= 0 or h <= 0:
        return 0.0
    hits = total = 0
    for i in range(1, grid + 1):
        for j in range(1, grid + 1):
            x = rect.left + w * i // (grid + 1)
            y = rect.top + h * j // (grid + 1)
            total += 1
            top = user32.WindowFromPoint(POINT(x, y))
            if top and user32.GetAncestor(top, GA_ROOT) == hwnd:
                hits += 1
    return hits / float(total)


def enum_visible_windows(sample_min_area=SAMPLE_MIN_AREA):
    """所有有意义的顶层窗口 → [Win(exe, title, minimized, hwnd, area, visible, mon), ...]

    过滤掉：无标题、工具窗口（桌面歌词/输入法/NVIDIA Overlay）、
    DWM cloaked（UWP 隐藏窗口）、取不到进程名的。

    area    = 占「所在显示器」的比例（多屏时每块屏各自算，占满一屏就是 1.0）
    visible = 采样得到的真实可见比例（0~1）
    mon     = 所在显示器的序号
    """
    mons = list_monitors()
    out = []

    def cb(hwnd, _):
        if not user32.IsWindowVisible(hwnd):
            return True
        n = user32.GetWindowTextLengthW(hwnd)
        if n == 0:
            return True
        if user32.GetWindowLongW(hwnd, GWL_EXSTYLE) & WS_EX_TOOLWINDOW:
            return True
        cloaked = ctypes.c_int(0)
        if dwmapi.DwmGetWindowAttribute(hwnd, DWMWA_CLOAKED,
                                        ctypes.byref(cloaked),
                                        ctypes.sizeof(cloaked)) == 0 and cloaked.value:
            return True
        buf = ctypes.create_unicode_buffer(n + 1)
        user32.GetWindowTextW(hwnd, buf, n + 1)
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        exe = proc_name(pid.value)
        if not exe:
            return True

        rect = wintypes.RECT()
        user32.GetWindowRect(hwnd, ctypes.byref(rect))
        w = rect.right - rect.left
        h = rect.bottom - rect.top

        ml, mt, mw, mh = monitor_rect(hwnd)
        area = (w * h) / float(mw * mh) if (mw and mh and w > 0 and h > 0) else 0.0
        mon = 0
        for i, m in enumerate(mons):
            if (m[0], m[1]) == (ml, mt):
                mon = i
                break

        minimized = bool(user32.IsIconic(hwnd))
        vis = 0.0
        if not minimized and area >= sample_min_area:
            vis = window_visible_ratio(hwnd, rect)

        out.append(Win(exe, buf.value, minimized, hwnd, area, vis, mon))
        return True

    user32.EnumWindows(WNDENUMPROC(cb), 0)
    return out


# ── 媒体检测：播放器最小化时窗口标题仍是「歌名 - 歌手」 ──

MEDIA_APPS = {
    "cloudmusic.exe": "网易云音乐",
    "qqmusic.exe": "QQ音乐",
    "spotify.exe": "Spotify",
    "foobar2000.exe": "foobar2000",
    "musicbee.exe": "MusicBee",
    "aimp.exe": "AIMP",
    "potplayer.exe": "PotPlayer",
    "potplayermini64.exe": "PotPlayer",
    "vlc.exe": "VLC",
    "mpv.exe": "mpv",
    "bilibili.exe": "哔哩哔哩",
}

# 这些标题说明「开着但没在播」
_MEDIA_IDLE_TITLES = {"桌面歌词", "网易云音乐", "QQ音乐", "Spotify",
                      "foobar2000", "PotPlayer", "VLC media player"}


def detect_media(windows):
    """从窗口标题推断正在播放的媒体 → (app, song, artist) 或 None"""
    for w in windows:
        exe, title = w.exe, w.title
        if not exe:
            continue
        app = MEDIA_APPS.get(exe.lower())
        if not app:
            continue
        t = (title or "").strip()
        if not t or t in _MEDIA_IDLE_TITLES:
            continue
        if " - " in t:
            song, _, artist = t.partition(" - ")
            return app, song.strip(), artist.strip()
        return app, t, ""
    return None


# ══════════════════════════ 默认规则与配置 ══════════════════════════

DEFAULT_RULES = {
    "code.exe": ("coding", "写代码"), "code - insiders.exe": ("coding", "写代码"),
    "devenv.exe": ("coding", "写代码"), "pycharm64.exe": ("coding", "写代码"),
    "idea64.exe": ("coding", "写代码"), "webstorm64.exe": ("coding", "写代码"),
    "goland64.exe": ("coding", "写代码"), "sublime_text.exe": ("coding", "写代码"),
    "notepad++.exe": ("coding", "写代码"), "cursor.exe": ("coding", "写代码"),
    "windowsterminal.exe": ("coding", "终端"), "powershell.exe": ("coding", "终端"),
    "pwsh.exe": ("coding", "终端"), "cmd.exe": ("coding", "终端"),
    "wt.exe": ("coding", "终端"), "git-bash.exe": ("coding", "终端"),
    "db browser for sqlite.exe": ("coding", "数据处理"),
    "dbeaver.exe": ("coding", "数据处理"), "navicat.exe": ("coding", "数据处理"),
    "chrome.exe": ("browsing", "浏览网页"), "msedge.exe": ("browsing", "浏览网页"),
    "firefox.exe": ("browsing", "浏览网页"), "brave.exe": ("browsing", "浏览网页"),
    "opera.exe": ("browsing", "浏览网页"),
    "steam.exe": ("gaming", "Steam"), "steamwebhelper.exe": ("gaming", "Steam"),
    "epicgameslauncher.exe": ("gaming", "游戏平台"), "battle.net.exe": ("gaming", "游戏平台"),
    "cloudmusic.exe": ("music", "听音乐"), "qqmusic.exe": ("music", "听音乐"),
    "spotify.exe": ("music", "听音乐"), "foobar2000.exe": ("music", "听音乐"),
    "wechat.exe": ("chatting", "聊天"), "weixin.exe": ("chatting", "聊天"),
    "qq.exe": ("chatting", "聊天"), "tim.exe": ("chatting", "聊天"),
    "telegram.exe": ("chatting", "聊天"), "discord.exe": ("chatting", "聊天"),
    "dingtalk.exe": ("chatting", "聊天"),
    "winword.exe": ("writing", "写文档"), "excel.exe": ("writing", "表格"),
    "powerpnt.exe": ("writing", "做演示"), "notion.exe": ("writing", "写笔记"),
    "obsidian.exe": ("writing", "写笔记"), "typora.exe": ("writing", "写文档"),
    "xiaomi mimo.exe": ("ai", "AI 助手"), "chatgpt.exe": ("ai", "AI 助手"),
    "explorer.exe": ("system", "文件管理"), "taskmgr.exe": ("system", "任务管理器"),
    "potplayer.exe": ("media", "看视频"), "potplayermini64.exe": ("media", "看视频"),
    "vlc.exe": ("media", "看视频"), "bilibili.exe": ("media", "看视频"),
    "wechatappex.exe": ("chatting", "聊天"),   # 微信小程序容器
    "shellhost.exe": ("system", "系统设置"),
}

# ── 标题级细分规则 ──
# 光看 exe 会严重失真：同样是 msedge，看 B 站 / 跟 AI 对话 / 查文档
# 是三件完全不同的事。实测「浏览网页」里 44% 的时间其实在干别的。
# 命中即覆盖 exe 级分类。顺序敏感：越具体的放越前面。
TITLE_RULES = [
    (("哔哩哔哩", "bilibili", "youtube", "youtu.be", "腾讯视频", "爱奇艺",
      "优酷", "netflix", "twitch", "抖音", "斗鱼", "虎牙", "芒果tv"),
     ("media", "看视频")),
    (("deepseek", "chatgpt", "claude", "gemini", "kimi", "豆包", "文心一言",
      "通义", "copilot", "perplexity", "grok"), ("ai", "用 AI")),
    (("github", "gitlab", "stack overflow", "csdn", "掘金", "leetcode",
      "segmentfault", "npmjs", "pypi", "developer.mozilla"), ("coding", "查资料")),
    (("知乎", "微博", "贴吧", "小红书", "nga", "v2ex", "豆瓣"), ("browsing", "逛社区")),
    (("网易云音乐", "qq音乐", "spotify", "foobar2000"), ("music", "听音乐")),
    (("google docs", "notion", "飞书文档", "腾讯文档", "语雀", "obsidian",
      "石墨文档", "wps云文档"), ("writing", "写文档")),
    (("outlook", "gmail", "foxmail", "网易邮箱"), ("chatting", "处理邮件")),
    (("腾讯会议", "zoom", "飞书会议", "在线课堂", "钉钉会议"), ("meeting", "开会")),
]

# 只对这些「内容容器」做标题细分：它们本身不说明在干什么。
# 对 code.exe 这类应用做标题匹配反而会误伤（比如文件名里带 github）。
TITLE_RULE_EXES = {
    "chrome.exe", "msedge.exe", "firefox.exe", "brave.exe", "opera.exe",
    "360se.exe", "360chrome.exe", "qqbrowser.exe", "sogouexplorer.exe",
    "iexplore.exe", "wechatappex.exe", "qq.exe", "weixin.exe", "tim.exe",
    "telegram.exe", "discord.exe",
}

DEFAULT_CONFIG = {
    "interval": 2.0,          # 窗口枚举间隔（含可见性采样，较重）
    "focus_interval": 0.5,    # 焦点轮询间隔（只查前台窗口，很轻）
    "debounce": 2.0,          # 去抖阈值：持续多久才写库并计入时间线
    "hide_title": False,
    "server": "",
    "token": "",
    "afk_threshold": 300,          # 超过这个秒数没有键鼠输入就算「离开」
    "track_offline": True,         # 是否记录离开时段（关掉则离开时也照常累计）
    "afk_ignore_audio": True,      # 有声音输出时不判离开（看视频/听歌）
    "afk_ignore_fullscreen": True, # 前台全屏时不判离开（静音看视频/玩游戏）
    "audio_threshold": 0.0005,     # 音频峰值电平判定阈值
    "side_enabled": True,          # 是否检测「并列可见」（分屏/多屏的另一半）
    "side_min_area": 0.15,         # 占所在显示器比例达到多少才算显著
    "side_min_visible": 0.5,       # 真实可见比例达到多少才算「看得见」
    "pomodoro_minutes": 25,        # 番茄钟默认时长（分钟）
    "block_apps": ["keepass.exe", "keepassxc.exe", "1password.exe",
                   "bitwarden.exe", "lastpass.exe", "dashlane.exe"],
    "block_keywords": ["密码", "password", "passwd", "银行", "网银", "支付",
                       "私钥", "助记词", "seed phrase", "recovery code", "身份证"],
    "rules": {},
}

def app_dir():
    """打包后 __file__ 指向临时解包目录；配置写到用户目录，避免污染桌面"""
    if getattr(sys, "frozen", False):
        base = Path(os.environ.get("APPDATA") or Path.home()) / "ActivityTracker"
        try:
            base.mkdir(parents=True, exist_ok=True)
            return base
        except Exception:
            return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


CONFIG_PATH = app_dir() / "tracker_config.json"


def db_file():
    return app_dir() / "activity.db"


def load_config():
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))  # deep copy
    if CONFIG_PATH.exists():
        try:
            saved = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
            # 迁移：旧版本没有 focus_interval，且默认去抖 5 秒太慢
            if "focus_interval" not in saved and saved.get("debounce") == 5.0:
                saved["debounce"] = 2.0
            cfg.update(saved)
        except Exception:
            pass
    return cfg


def save_config(cfg):
    try:
        CONFIG_PATH.write_text(json.dumps(cfg, ensure_ascii=False, indent=2),
                               encoding="utf-8")
    except Exception:
        pass


def classify(exe, rules, title=None):
    """exe 级分类 + 标题级细分。

    浏览器、聊天软件这类「内容容器」只看 exe 说明不了在干什么，
    优先用窗口标题里的站点/内容特征判定；其它应用照旧查 exe 表。
    """
    if not exe:
        return "other", "其他"
    base = rules.get(exe.lower(), ("other", "其他"))
    if title and exe.lower() in TITLE_RULE_EXES:
        t = title.lower()
        for keys, cat in TITLE_RULES:
            for k in keys:
                if k in t:
                    return cat
    return base


def is_blocked(exe, title, cfg):
    if exe and exe.lower() in {a.lower() for a in cfg["block_apps"]}:
        return True
    t = (title or "").lower()
    return any(k.lower() in t for k in cfg["block_keywords"])


# ══════════════════════════ 番茄钟 ══════════════════════════

class Pomodoro:
    """番茄钟。计时由采样线程推进，界面通过 snapshot 读取。"""

    def __init__(self):
        self.lock = threading.Lock()
        self.minutes = 25
        self.state = "idle"          # idle / running / paused / done
        self.remaining = 0.0
        self.last_tick = None
        self.started_at = None
        self.completed = 0           # 今日完成段数
        self.focus_seconds = 0.0     # 今日专注累计秒数

    def start(self, minutes=None):
        with self.lock:
            if minutes:
                self.minutes = max(1, min(180, int(minutes)))
            self.state = "running"
            self.remaining = self.minutes * 60.0
            self.last_tick = time.time()
            self.started_at = self.last_tick
            return True

    def pause(self):
        with self.lock:
            if self.state != "running":
                return False
            self.state = "paused"
            self.last_tick = None
            return True

    def resume(self):
        with self.lock:
            if self.state != "paused":
                return False
            self.state = "running"
            self.last_tick = time.time()
            return True

    def stop(self):
        """返回停止前的状态，便于判断要不要上报「中断」"""
        with self.lock:
            prev = self.state
            self.state = "idle"
            self.remaining = 0.0
            self.last_tick = None
            self.started_at = None
            return prev

    def tick(self, now):
        """推进计时。返回 'done' 表示刚刚完成一段。"""
        with self.lock:
            if self.state != "running":
                return None
            if self.last_tick is None:
                self.last_tick = now
                return None
            delta = now - self.last_tick
            self.last_tick = now
            if delta <= 0 or delta > 120:     # 睡眠/挂起后的跳变不计入
                return None
            self.remaining -= delta
            self.focus_seconds += delta
            if self.remaining <= 0:
                self.remaining = 0.0
                self.state = "done"
                self.completed += 1
                return "done"
            return None

    def reset_day(self):
        with self.lock:
            self.completed = 0
            self.focus_seconds = 0.0

    def snapshot(self):
        with self.lock:
            total = self.minutes * 60.0
            return {
                "state": self.state,
                "minutes": self.minutes,
                "remaining": self.remaining,
                "total": total,
                "progress": (1.0 - self.remaining / total) if total else 0.0,
                "completed": self.completed,
                "focus_seconds": self.focus_seconds,
            }


# ══════════════════════════ 追踪线程 ══════════════════════════

SELF_EXE = os.path.basename(sys.executable).lower()


class Tracker(threading.Thread):
    """后台采样线程，只负责检测 + 把快照丢进队列"""

    def __init__(self, cfg, out_queue):
        super().__init__(daemon=True)
        self.cfg = cfg
        self.q = out_queue
        self.stop_flag = threading.Event()
        self.paused = threading.Event()

        self.rules = dict(DEFAULT_RULES)
        self.rules.update(cfg.get("rules") or {})

        # ── 持久化：启动时把今天已有的统计读回来 ──
        self.store = Store(db_file())
        today = self.store.today_totals()
        self.totals = defaultdict(float, today["focus"])
        self.app_totals = defaultdict(float, self.store.today_app_totals())
        self.concurrent = defaultdict(float, today["online"])
        self.media_totals = defaultdict(float, today["media"])
        self.side_totals = defaultdict(float, today["side"])
        self.afk_total = today["afk"]
        self.current_day = day_start()

        self.online = set()                    # 当前在线的应用
        self.side = set()                      # 并列可见（分屏的另一半 / 另一块屏）
        self.media = None                      # 正在播放的媒体
        self.last_concurrent = None
        self.timeline = deque(maxlen=200)
        self.stable = None
        self.stable_since = None
        self.pending = None
        self.pending_since = None
        self.last_tick = None
        self.last_key = None
        self.live_key = None       # 本轮实时观测到的，用于界面即时显示
        self.started = time.time()
        self.sampled = 0.0
        self.report_fail = 0

        # ── 离开检测 ──
        self.idle = 0.0
        self.afk_now = False
        self.afk_since = None
        self.audio = None          # AudioMeter，在 run() 里创建（COM 需同线程）
        self.last_audio = 0.0      # 最后一次检测到声音输出的时刻
        self.audio_active = False
        self.fullscreen = False

        # ── 番茄钟 + 待上报事件队列 ──
        self.pomodoro = Pomodoro()
        self.events = queue.Queue(maxsize=500)   # 待上报队列（线程安全）
        self.last_heartbeat = 0.0

    def stop(self):
        self.stop_flag.set()

    def _emit(self, msg):
        """投递一条待上报消息（队列满则丢弃最旧的）"""
        try:
            self.events.put_nowait(msg)
        except queue.Full:
            try:
                self.events.get_nowait()
                self.events.put_nowait(msg)
            except Exception:
                pass

    def current_status(self):
        """给上报客户端用的精简状态"""
        cur = self.stable or self.live_key
        exe = cur[0] if cur else None
        return {
            "ts": time.time(),
            "activity": cur[2] if cur else None,
            "label": cur[3] if cur else None,
            "detail": exe,
            "title": (cur[1] if cur and not self.cfg.get("hide_title") else None),
            "duration": (time.time() - self.stable_since) if self.stable_since else 0.0,
            "afk": self.afk_now,
            "media": list(self.media) if self.media else None,
            "side": sorted(self.side),
            "online_count": len(self.online),
            "pomodoro": self.pomodoro.snapshot(),
        }

    def _sample(self, heavy=True):
        cfg = self.cfg
        now = time.time()

        # ── 自然日边界：跨过 0 点就重置「今日」 ──
        d0 = day_start(now)
        if d0 != self.current_day:
            self.current_day = d0
            self.totals.clear()
            self.app_totals.clear()
            self.concurrent.clear()
            self.media_totals.clear()
            self.side_totals.clear()
            self.timeline.clear()
            self.afk_total = 0.0
            self.sampled = 0.0
            self.pomodoro.reset_day()

        # ── 离开检测：三个判据综合 ──
        self.idle = idle_seconds()

        # 判据二：系统正在输出声音 → 人在看/听
        if self.audio is not None and self.audio.available:
            if self.audio.peak() > float(cfg.get("audio_threshold", 0.0005)):
                self.last_audio = now
        self.audio_active = bool(self.last_audio) and (now - self.last_audio) < 30

        # 判据三：前台全屏 → 在看视频或玩游戏
        self.fullscreen = is_fullscreen_foreground()

        idle_limit = float(cfg.get("afk_threshold", 300))
        exempt = ((cfg.get("afk_ignore_audio", True) and self.audio_active)
                  or (cfg.get("afk_ignore_fullscreen", True) and self.fullscreen))
        is_afk = (bool(cfg.get("track_offline", True))
                  and self.idle >= idle_limit
                  and not exempt)
        if is_afk != self.afk_now:
            self.store.afk_set(now, is_afk)
            if is_afk:
                self.afk_since = now
                self.store.focus_switch(now, None, "afk", "离开")
                self.stable = None
                self.pending = None
            else:
                if self.afk_since:
                    self.afk_total += now - self.afk_since
                self.afk_since = None
            self.afk_now = is_afk
            self.last_tick = None          # 断开累计链，离开时间不计入任何应用
            self.last_concurrent = None
            if cfg.get("server"):
                self._emit({"event": "afk" if is_afk else "back", "ts": now})

        if self.afk_now:
            self.live_key = (None, None, "afk", "离开中")
            return self.live_key, False

        # ── 番茄钟推进（离开时不走，人不在不算专注）──
        if self.pomodoro.tick(now) == "done":
            self._emit({
                "event": "pomodoro_done",
                "ts": now,
                "minutes": self.pomodoro.minutes,
            })
        # ── 并发层（较重：枚举全部窗口 + 可见性采样，只在 heavy 轮做）──
        if heavy:
            side_min_area = float(cfg.get("side_min_area", 0.15))
            wins = enum_visible_windows(side_min_area)
            apps = {w.exe.lower() for w in wins
                    if w.exe and w.exe.lower() != SELF_EXE}

            # 并列可见：分屏 / 多显示器时，除键盘焦点之外还真实看得见的窗口。
            # 键盘焦点全系统只有一个，但另一块屏或分屏的另一半同样在被使用。
            if cfg.get("side_enabled", True):
                side_min_vis = float(cfg.get("side_min_visible", 0.5))
                fg_hwnd = user32.GetForegroundWindow()
                side = {w.exe.lower() for w in wins
                        if w.exe and w.exe.lower() != SELF_EXE
                        and w.hwnd != fg_hwnd
                        and w.area >= side_min_area
                        and w.visible >= side_min_vis}
            else:
                side = set()
            if side != self.side:
                self.store.side_sync(now, side)
            self.side = side

            if apps != self.online:
                self.store.online_sync(now, apps)
            self.online = apps

            media = detect_media(wins)
            if media != self.media:
                self.store.media_switch(now, *(media or (None, None, None)))
                self.media = media

            if self.last_concurrent is not None:
                delta = now - self.last_concurrent
                if 0 < delta < 120:      # 睡眠/挂起后的大跳变不计入
                    for a in apps:
                        self.concurrent[a] += delta
                    for a in side:
                        self.side_totals[a] += delta
                    if self.media:
                        self.media_totals[self.media] += delta
            self.last_concurrent = now

        # ── 焦点层：正在操作的那个窗口（每轮都做，所以能跟得紧）──
        exe, title = active_window()

        # 追踪器自己在最前面时不计入统计（否则会把自己记成 python.exe）
        if exe and exe.lower() == SELF_EXE:
            self.last_tick = None
            self.live_key = self.stable or (
                "ActivityTracker.exe", "活动追踪器", "system", "本程序")
            return self.live_key, False

        if is_blocked(exe, title, cfg):
            key = ("__blocked__", None, "blocked", "已屏蔽")
        else:
            cat, label = classify(exe, self.rules, title)
            key = (exe, title, cat, label)

        if self.last_tick is not None and self.last_key is not None:
            delta = now - self.last_tick
            self.sampled += delta
            self.totals[self.last_key[2]] += delta
            if self.last_key[0] and self.last_key[2] != "blocked":
                self.app_totals[self.last_key[0]] += delta
        self.last_tick = now
        self.last_key = key
        self.live_key = key

        changed = False
        if self.stable and key == self.stable:
            self.pending = None
        elif self.pending != key:
            self.pending = key
            self.pending_since = now
        elif now - self.pending_since >= cfg["debounce"]:
            self.stable = key
            self.stable_since = now
            self.pending = None
            changed = True
            self.timeline.appendleft({
                "ts": now,
                "exe": key[0],
                "title": key[1],
                "cat": key[2],
                "label": key[3],
            })
            self.store.focus_switch(now, key[0], key[2], key[3])
            if cfg.get("server"):
                self._emit(dict(type="status", **self.current_status()))

        # 定期心跳：让服务器知道本地还在线
        if cfg.get("server") and now - self.last_heartbeat >= float(
                cfg.get("report_heartbeat", 30)):
            self.last_heartbeat = now
            self._emit(dict(type="heartbeat", **self.current_status()))

        return key, changed

    def snapshot(self):
        now = time.time()
        held = (now - self.stable_since) if self.stable_since else 0.0
        live = self.live_key or self.stable
        return {
            "current": self.stable,
            "live": live,
            "confirmed": bool(self.stable and live == self.stable),
            "held": held,
            "totals": dict(self.totals),
            "app_totals": dict(self.app_totals),
            "timeline": list(self.timeline)[:12],
            "sampled": self.sampled,
            "uptime": now - self.started,
            "fail": self.report_fail,
            "concurrent": dict(self.concurrent),
            "online": sorted(self.online),
            "side": sorted(self.side),
            "side_totals": dict(self.side_totals),
            "media": self.media,
            "afk": self.afk_now,
            "idle": self.idle,
            "afk_total": self.afk_total,
            "media_totals": dict(self.media_totals),
            "audio": self.audio_active,
            "fullscreen": self.fullscreen,
            "pomodoro": self.pomodoro.snapshot(),
        }

    # ── 番茄钟控制（供界面调用）──
    def pomodoro_start(self, minutes=None):
        if self.pomodoro.start(minutes):
            self._emit({"event": "pomodoro_start",
                                "ts": time.time(),
                                "minutes": self.pomodoro.minutes})
            return True
        return False

    def pomodoro_pause(self):
        return self.pomodoro.pause()

    def pomodoro_resume(self):
        return self.pomodoro.resume()

    def pomodoro_stop(self):
        prev = self.pomodoro.stop()
        if prev in ("running", "paused"):
            self._emit({"event": "pomodoro_abort",
                                "ts": time.time(),
                                "minutes": self.pomodoro.minutes})
        return prev

    def run(self):
        self.audio = AudioMeter()      # COM 对象必须在本线程创建
        # 两级采样频率：焦点只查前台窗口，很轻，可以快；
        # 窗口枚举 + 可见性采样较重，按 interval 走。
        heavy_every = max(0.2, float(self.cfg.get("interval", 2.0)))
        focus_every = max(0.1, float(self.cfg.get("focus_interval", 0.5)))
        last_heavy = 0.0
        try:
            while not self.stop_flag.is_set():
                if self.paused.is_set():
                    time.sleep(0.2)
                    continue
                try:
                    now = time.time()
                    heavy = (now - last_heavy) >= heavy_every
                    self._sample(heavy=heavy)
                    if heavy:
                        last_heavy = now
                    self.q.put(("snap", self.snapshot()))
                except Exception as e:
                    self.q.put(("error", str(e)))
                # 分片 sleep，保证停止响应及时
                end = time.time() + focus_every
                while time.time() < end and not self.stop_flag.is_set():
                    time.sleep(0.03)
        finally:
            try:
                self.store.close()          # 闭合未完成的时段
            except Exception:
                pass


# ══════════════════════════ 上报客户端 ══════════════════════════

class Reporter(threading.Thread):
    """把本地状态/事件推给服务器，并长轮询接收服务器下发的指令。

    零依赖：只用标准库 urllib。上报走 POST，接收走长轮询
    （Python 标准库没有 WebSocket 客户端，长轮询延迟相当且不用引依赖）。
    """

    def __init__(self, cfg, tracker, gui_queue):
        super().__init__(daemon=True)
        self.cfg = cfg
        self.tracker = tracker
        self.gui = gui_queue
        self.stop_flag = threading.Event()

        self.base = (cfg.get("server") or "").rstrip("/")
        self.token = cfg.get("token") or ""
        self.pending = deque(maxlen=500)   # 发失败或待发的积压
        self.last_id = 0
        self.connected = False
        self.fail_count = 0
        self.sent = 0
        self.last_error = ""

    def stop(self):
        self.stop_flag.set()

    # ── HTTP 基元 ──
    def _request(self, path, data=None, timeout=10):
        url = self.base + path
        body = (json.dumps(data, ensure_ascii=False).encode("utf-8")
                if data is not None else None)
        req = urllib.request.Request(
            url, data=body, method="POST" if body else "GET")
        req.add_header("Content-Type", "application/json; charset=utf-8")
        if self.token:
            req.add_header("Authorization", f"Bearer {self.token}")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
        return json.loads(raw.decode("utf-8")) if raw else {}

    # ── 收集 / 发送 / 接收 ──
    def _collect(self):
        """把 Tracker 的事件队列搬进本地积压队列"""
        while True:
            try:
                self.pending.append(self.tracker.events.get_nowait())
            except queue.Empty:
                return

    def _flush(self):
        """按序发送积压；一旦失败就停下，留到下一轮重试"""
        while self.pending and not self.stop_flag.is_set():
            msg = self.pending[0]
            self._request("/report", msg, timeout=8)
            self.pending.popleft()
            self.sent += 1

    def _poll(self):
        """长轮询：服务器 hold 住直到有指令或超时。

        超时故意设短（5 秒）——每轮循环都要先 flush 新事件，
        如果这里阻塞 25 秒，状态变化就会积压到下一轮才发出去。
        """
        data = self._request(f"/poll?since={self.last_id}&timeout=5",
                             timeout=12)
        for m in (data.get("messages") or []):
            try:
                self.last_id = max(self.last_id, int(m.get("id", 0)))
            except (TypeError, ValueError):
                pass
            self._handle(m)

    def _handle(self, m):
        kind = m.get("type")
        if kind == "query":
            # 群友查询：把当前状态回给服务器
            self.pending.append({
                "type": "query_result",
                "id": m.get("id"),
                "status": self.tracker.current_status(),
            })
        elif kind == "cheer":
            self.gui.put(("cheer", m))
        elif kind == "control":
            self.gui.put(("control", m))

    def run(self):
        while not self.stop_flag.is_set():
            if not self.base:
                time.sleep(1.0)
                continue
            try:
                self._collect()
                self._flush()
                self.connected = True
                self.fail_count = 0
                self.last_error = ""
                self._poll()               # 阻塞到有指令或超时
            except Exception as e:
                self.connected = False
                self.fail_count += 1
                self.last_error = str(e)[:80]
                wait = min(60.0, 2.0 ** min(self.fail_count, 6))
                end = time.time() + wait
                while time.time() < end and not self.stop_flag.is_set():
                    time.sleep(0.2)

    def snapshot(self):
        return {
            "connected": self.connected,
            "pending": len(self.pending),
            "sent": self.sent,
            "fail": self.fail_count,
            "error": self.last_error,
        }


# ══════════════════════════ 小控件 ══════════════════════════

def card(parent, **kw):
    """带边框的卡片容器"""
    return tk.Frame(parent, bg=C.SURFACE, highlightbackground=C.BORDER,
                    highlightthickness=1, bd=0, **kw)


class FlatButton(tk.Label):
    """扁平按钮（用 Label 模拟，配色完全可控）"""

    def __init__(self, parent, text, command, kind="ghost", width=None):
        self.kind = kind
        self.command = command
        self.enabled = True
        colors = {
            "primary": (C.ACCENT, "#1a1a24", "#93b5ff"),
            "danger":  (C.RED, "#1a1a24", "#ff8fa3"),
            "ghost":   (C.SURFACE2, C.TEXT, C.BORDER),
        }
        self.bg_n, self.fg_n, self.bg_h = colors[kind]
        super().__init__(parent, text=text, bg=self.bg_n, fg=self.fg_n,
                         font=F_SMALL, padx=14, pady=6, cursor="hand2")
        if width:
            self.configure(width=width)
        self.bind("<Enter>", lambda e: self.enabled and self.configure(bg=self.bg_h))
        self.bind("<Leave>", lambda e: self.enabled and self.configure(bg=self.bg_n))
        self.bind("<Button-1>", lambda e: self.enabled and self.command())

    def set_enabled(self, on):
        self.enabled = on
        self.configure(bg=self.bg_n if on else C.SURFACE2,
                       fg=self.fg_n if on else C.MUTED,
                       cursor="hand2" if on else "arrow")


def hline(parent, color=C.BORDER):
    f = tk.Frame(parent, bg=color, height=1)
    f.pack(fill="x")
    return f


def fmt_dur(sec):
    sec = int(sec)
    if sec < 60:
        return f"{sec}s"
    if sec < 3600:
        return f"{sec // 60}m {sec % 60:02d}s"
    return f"{sec // 3600}h {(sec % 3600) // 60:02d}m"


def fmt_clock(sec):
    """秒 → mm:ss"""
    sec = max(0, int(sec))
    return "%02d:%02d" % (sec // 60, sec % 60)


# ══════════════════════════ 主界面 ══════════════════════════

class App:
    def __init__(self, root, cfg):
        self.root = root
        self.cfg = cfg
        self.q = queue.Queue()
        self.tracker = None
        self.reporter = None
        self.last_snap = None

        root.title("活动追踪器")
        root.geometry("1100x760")
        root.minsize(980, 640)
        root.configure(bg=C.BG)

        self._build_header()
        self._build_current()
        self._build_pomodoro()
        self._build_distribution()
        self._build_timeline()
        self._build_statusbar()

        self.root.after(150, self._drain)
        self.start()

    # ---------- 头部 ----------
    def _build_header(self):
        h = tk.Frame(self.root, bg=C.BG)
        h.pack(fill="x", padx=18, pady=(16, 10))

        left = tk.Frame(h, bg=C.BG)
        left.pack(side="left")
        self.dot = tk.Canvas(left, width=12, height=12, bg=C.BG,
                             highlightthickness=0)
        self.dot.pack(side="left", pady=(4, 0))
        self.dot_id = self.dot.create_oval(2, 2, 11, 11, fill=C.MUTED, outline="")
        tk.Label(left, text="活动追踪器", bg=C.BG, fg=C.TEXT,
                 font=("Microsoft YaHei UI", 14, "bold")).pack(side="left", padx=(8, 0))

        right = tk.Frame(h, bg=C.BG)
        right.pack(side="right")
        self.btn_pause = FlatButton(right, "暂停", self.toggle_pause, "ghost")
        self.btn_pause.pack(side="left", padx=(0, 8))
        self.btn_settings = FlatButton(right, "设置", self.open_settings, "ghost")
        self.btn_settings.pack(side="left")

    # ---------- 当前活动 ----------
    def _build_current(self):
        wrap = tk.Frame(self.root, bg=C.BG)
        wrap.pack(fill="x", padx=18, pady=(0, 12))

        self.cur_card = card(wrap)
        self.cur_card.pack(fill="x")
        inner = tk.Frame(self.cur_card, bg=C.SURFACE)
        inner.pack(fill="x", padx=20, pady=18)

        top = tk.Frame(inner, bg=C.SURFACE)
        top.pack(fill="x")

        self.cur_dot = tk.Canvas(top, width=16, height=16, bg=C.SURFACE,
                                 highlightthickness=0)
        self.cur_dot.pack(side="left", pady=(10, 0))
        self.cur_dot_id = self.cur_dot.create_oval(2, 2, 15, 15,
                                                   fill=C.MUTED, outline="")

        self.lbl_hero = tk.Label(top, text="等待采样…", bg=C.SURFACE, fg=C.TEXT,
                                 font=F_HERO, anchor="w")
        self.lbl_hero.pack(side="left", padx=(12, 0))

        self.lbl_held = tk.Label(top, text="", bg=C.SURFACE, fg=C.ACCENT,
                                 font=("Consolas", 13, "bold"))
        self.lbl_held.pack(side="right", pady=(8, 0))

        self.lbl_app = tk.Label(inner, text="", bg=C.SURFACE, fg=C.SUBTEXT,
                                font=F_UI, anchor="w")
        self.lbl_app.pack(fill="x", pady=(10, 0))

        self.lbl_title = tk.Label(inner, text="", bg=C.SURFACE, fg=C.MUTED,
                                  font=F_SMALL, anchor="w")
        self.lbl_title.pack(fill="x", pady=(2, 0))

        self.lbl_meta = tk.Label(inner, text="", bg=C.SURFACE, fg=C.MUTED,
                                 font=F_SMALL, anchor="w")
        self.lbl_meta.pack(fill="x", pady=(9, 0))

    # ---------- 今日分布 ----------
    # ---------- 番茄钟 ----------
    def _build_pomodoro(self):
        wrap = tk.Frame(self.root, bg=C.BG)
        wrap.pack(fill="x", padx=18, pady=(0, 12))

        self.pomo_card = card(wrap)
        self.pomo_card.pack(fill="x")
        inner = tk.Frame(self.pomo_card, bg=C.SURFACE)
        inner.pack(fill="x", padx=20, pady=12)

        # 左：状态 + 进度条
        left = tk.Frame(inner, bg=C.SURFACE)
        left.pack(side="left", fill="x", expand=True)

        row = tk.Frame(left, bg=C.SURFACE)
        row.pack(fill="x")
        self.pomo_dot = tk.Canvas(row, width=12, height=12, bg=C.SURFACE,
                                  highlightthickness=0)
        self.pomo_dot.pack(side="left", pady=(3, 0))
        self.pomo_dot_id = self.pomo_dot.create_oval(1, 1, 11, 11,
                                                     fill=C.MUTED, outline="")
        self.lbl_pomo = tk.Label(row, text="番茄钟 · 未开始", bg=C.SURFACE,
                                 fg=C.SUBTEXT, font=F_SMALL)
        self.lbl_pomo.pack(side="left", padx=(7, 0))
        self.lbl_pomo_time = tk.Label(row, text="", bg=C.SURFACE, fg=C.MUTED,
                                      font=F_MONO)
        self.lbl_pomo_time.pack(side="right")

        self.pomo_track = tk.Frame(left, bg=C.SURFACE2, height=8)
        self.pomo_track.pack(fill="x", pady=(9, 0))
        self.pomo_track.pack_propagate(False)
        self.pomo_bar = tk.Frame(self.pomo_track, bg=C.ACCENT)
        self.pomo_bar.place(x=0, y=0, relwidth=0.0, relheight=1)

        # 右：按钮
        btns = tk.Frame(inner, bg=C.SURFACE)
        btns.pack(side="right", padx=(20, 0))
        self.btn_pomo_start = FlatButton(btns, "开始专注", self._pomo_start,
                                         "primary")
        self.btn_pomo_start.pack(side="left")
        self.btn_pomo_pause = FlatButton(btns, "暂停", self._pomo_pause, "ghost")
        self.btn_pomo_pause.pack(side="left", padx=(8, 0))
        self.btn_pomo_stop = FlatButton(btns, "停止", self._pomo_stop, "ghost")
        self.btn_pomo_stop.pack(side="left", padx=(8, 0))

    def _pomo_start(self):
        if self.tracker:
            self.tracker.pomodoro_start(self.cfg.get("pomodoro_minutes", 25))

    def _pomo_pause(self):
        if not self.tracker:
            return
        if self.tracker.pomodoro.state == "paused":
            self.tracker.pomodoro_resume()
        else:
            self.tracker.pomodoro_pause()

    def _pomo_stop(self):
        if self.tracker:
            self.tracker.pomodoro_stop()

    def _render_pomodoro(self, s):
        p = s.get("pomodoro") or {}
        state = p.get("state", "idle")
        rem = p.get("remaining", 0.0)
        total = p.get("total", 1.0) or 1.0
        prog = p.get("progress", 0.0)
        done = p.get("completed", 0)

        if state == "running":
            self.pomo_dot.itemconfig(self.pomo_dot_id, fill=C.GREEN)
            self.lbl_pomo.configure(text="专注中", fg=C.TEXT)
            self.lbl_pomo_time.configure(
                text="%s / %s" % (fmt_clock(rem), fmt_clock(total)), fg=C.GREEN)
            self.pomo_bar.configure(bg=C.GREEN)
            self.pomo_bar.place_configure(relwidth=max(0.002, min(1.0, prog)))
            self.btn_pomo_start.set_enabled(False)
            self.btn_pomo_pause.configure(text="暂停")
            self.btn_pomo_pause.set_enabled(True)
            self.btn_pomo_stop.set_enabled(True)
        elif state == "paused":
            self.pomo_dot.itemconfig(self.pomo_dot_id, fill=C.YELLOW)
            self.lbl_pomo.configure(text="已暂停", fg=C.TEXT)
            self.lbl_pomo_time.configure(
                text="%s / %s" % (fmt_clock(rem), fmt_clock(total)), fg=C.YELLOW)
            self.pomo_bar.configure(bg=C.YELLOW)
            self.pomo_bar.place_configure(relwidth=max(0.002, min(1.0, prog)))
            self.btn_pomo_start.set_enabled(False)
            self.btn_pomo_pause.configure(text="继续")
            self.btn_pomo_pause.set_enabled(True)
            self.btn_pomo_stop.set_enabled(True)
        elif state == "done":
            self.pomo_dot.itemconfig(self.pomo_dot_id, fill=C.ACCENT)
            self.lbl_pomo.configure(
                text="完成一段 · 今日 %d 段 · %s" % (done, fmt_dur(p.get("focus_seconds", 0))),
                fg=C.TEXT)
            self.lbl_pomo_time.configure(text=fmt_clock(total), fg=C.ACCENT)
            self.pomo_bar.configure(bg=C.ACCENT)
            self.pomo_bar.place_configure(relwidth=1.0)
            self.btn_pomo_start.set_enabled(True)
            self.btn_pomo_pause.set_enabled(False)
            self.btn_pomo_stop.set_enabled(True)
        else:
            self.pomo_dot.itemconfig(self.pomo_dot_id, fill=C.MUTED)
            today = ("今日 %d 段 · %s" % (done, fmt_dur(p.get("focus_seconds", 0)))
                     if done else "番茄钟 · 未开始")
            self.lbl_pomo.configure(text=today, fg=C.SUBTEXT)
            self.lbl_pomo_time.configure(text="%d 分钟" % p.get("minutes", 25),
                                         fg=C.MUTED)
            self.pomo_bar.place_configure(relwidth=0.0)
            self.btn_pomo_start.set_enabled(True)
            self.btn_pomo_pause.set_enabled(False)
            self.btn_pomo_stop.set_enabled(False)

    def _build_distribution(self):
        wrap = tk.Frame(self.root, bg=C.BG)
        wrap.pack(fill="x", padx=18, pady=(0, 12))
        for i in range(3):
            wrap.columnconfigure(i, weight=1, uniform="cols")

        # ── 1：今日分布（焦点时长，互斥，总和 = 采样时长）──
        left = tk.Frame(wrap, bg=C.BG)
        left.grid(row=0, column=0, sticky="nsew", padx=(0, 5))

        head = tk.Frame(left, bg=C.BG)
        head.pack(fill="x", pady=(0, 8))
        tk.Label(head, text="今日分布", bg=C.BG, fg=C.TEXT, font=F_H2).pack(side="left")
        tk.Label(head, text="焦点", bg=C.BG, fg=C.MUTED,
                 font=F_TINY).pack(side="left", padx=(6, 0))
        self.lbl_total = tk.Label(head, text="", bg=C.BG, fg=C.MUTED, font=F_SMALL)
        self.lbl_total.pack(side="right")

        self.dist_card = card(left)
        self.dist_card.pack(fill="both", expand=True)
        self.dist_body = tk.Frame(self.dist_card, bg=C.SURFACE)
        self.dist_body.pack(fill="x", padx=14, pady=14)

        self.dist_rows = {}
        self.dist_empty = tk.Label(self.dist_body, text="还没有数据，稍等几秒…",
                                   bg=C.SURFACE, fg=C.MUTED, font=F_SMALL, anchor="w")
        self.dist_empty.pack(fill="x")

        # ── 2：同时在线（挂机时长，可重叠）──
        mid = tk.Frame(wrap, bg=C.BG)
        mid.grid(row=0, column=1, sticky="nsew", padx=5)

        head2 = tk.Frame(mid, bg=C.BG)
        head2.pack(fill="x", pady=(0, 8))
        tk.Label(head2, text="同时在线", bg=C.BG, fg=C.TEXT, font=F_H2).pack(side="left")
        tk.Label(head2, text="挂机", bg=C.BG, fg=C.MUTED,
                 font=F_TINY).pack(side="left", padx=(6, 0))
        self.lbl_online = tk.Label(head2, text="", bg=C.BG, fg=C.MUTED, font=F_SMALL)
        self.lbl_online.pack(side="right")

        self.conc_card = card(mid)
        self.conc_card.pack(fill="both", expand=True)
        self.conc_body = tk.Frame(self.conc_card, bg=C.SURFACE)
        self.conc_body.pack(fill="x", padx=14, pady=14)

        self.conc_rows = {}
        self.conc_empty = tk.Label(self.conc_body, text="等待采样…",
                                   bg=C.SURFACE, fg=C.MUTED, font=F_SMALL, anchor="w")
        self.conc_empty.pack(fill="x")

        # ── 3：并列可见（分屏/多屏时真正看得见的另一半）──
        right = tk.Frame(wrap, bg=C.BG)
        right.grid(row=0, column=2, sticky="nsew", padx=(5, 0))

        head3 = tk.Frame(right, bg=C.BG)
        head3.pack(fill="x", pady=(0, 8))
        tk.Label(head3, text="并列可见", bg=C.BG, fg=C.TEXT, font=F_H2).pack(side="left")
        tk.Label(head3, text="分屏/多屏", bg=C.BG, fg=C.MUTED,
                 font=F_TINY).pack(side="left", padx=(6, 0))
        self.lbl_side = tk.Label(head3, text="", bg=C.BG, fg=C.MUTED, font=F_SMALL)
        self.lbl_side.pack(side="right")

        self.side_card = card(right)
        self.side_card.pack(fill="both", expand=True)
        self.side_body = tk.Frame(self.side_card, bg=C.SURFACE)
        self.side_body.pack(fill="x", padx=14, pady=14)

        self.side_rows = {}
        self.side_empty = tk.Label(self.side_body, text="未检测到分屏",
                                   bg=C.SURFACE, fg=C.MUTED, font=F_SMALL, anchor="w")
        self.side_empty.pack(fill="x")

    # ---------- 时间线 ----------
    def _build_timeline(self):
        wrap = tk.Frame(self.root, bg=C.BG)
        wrap.pack(fill="both", expand=True, padx=18, pady=(0, 12))

        tk.Label(wrap, text="活动时间线", bg=C.BG, fg=C.TEXT,
                 font=F_H2).pack(anchor="w", pady=(0, 8))

        self.tl_card = card(wrap)
        self.tl_card.pack(fill="both", expand=True)
        self.tl_body = tk.Frame(self.tl_card, bg=C.SURFACE)
        self.tl_body.pack(fill="both", expand=True, padx=20, pady=14)

        self.tl_empty = tk.Label(self.tl_body, text="状态稳定超过去抖阈值后，会出现在这里",
                                 bg=C.SURFACE, fg=C.MUTED, font=F_SMALL, anchor="w")
        self.tl_empty.pack(fill="x")

    # ---------- 状态栏 ----------
    def _build_statusbar(self):
        hline(self.root)
        bar = tk.Frame(self.root, bg=C.BG)
        bar.pack(fill="x", padx=18, pady=10)
        self.lbl_status = tk.Label(bar, text="", bg=C.BG, fg=C.MUTED,
                                   font=F_TINY, anchor="w")
        self.lbl_status.pack(side="left")
        self.lbl_right = tk.Label(bar, text="", bg=C.BG, fg=C.MUTED,
                                  font=F_TINY, anchor="e")
        self.lbl_right.pack(side="right")

    # ---------- 控制 ----------
    def start(self):
        if self.tracker and self.tracker.is_alive():
            return
        self.tracker = Tracker(self.cfg, self.q)
        self.tracker.start()
        if self.cfg.get("server"):
            self.reporter = Reporter(self.cfg, self.tracker, self.q)
            self.reporter.start()
        self.dot.itemconfig(self.dot_id, fill=C.GREEN)
        self.btn_pause.configure(text="暂停")
        self.btn_pause.set_enabled(True)

    def toggle_pause(self):
        if not self.tracker:
            return
        if self.tracker.paused.is_set():
            self.tracker.paused.clear()
            self.dot.itemconfig(self.dot_id, fill=C.GREEN)
            self.btn_pause.configure(text="暂停")
        else:
            self.tracker.paused.set()
            self.dot.itemconfig(self.dot_id, fill=C.YELLOW)
            self.btn_pause.configure(text="继续")

    def open_settings(self):
        SettingsWindow(self.root, self.cfg, self._apply_settings)

    def _apply_settings(self):
        save_config(self.cfg)
        was_running = self.tracker and self.tracker.is_alive()
        if self.reporter:
            self.reporter.stop()
            self.reporter = None
        if was_running:
            self.tracker.stop()
            self.tracker.join(timeout=1.5)
        self.tracker = None
        self.start()

    # ---------- 队列消费 ----------
    def _drain(self):
        try:
            while True:
                kind, payload = self.q.get_nowait()
                if kind == "snap":
                    self.last_snap = payload
                    self._render(payload)
                elif kind == "error":
                    self.lbl_status.configure(text=f"采样异常: {payload}", fg=C.RED)
                elif kind == "cheer":
                    self._show_toast("群友给你加油", payload)
                elif kind == "control":
                    self._handle_control(payload)
        except queue.Empty:
            pass
        self.root.after(200, self._drain)

    # ---------- 通知 / 远程指令 ----------
    def _show_toast(self, title, m):
        """右下角弹一个无边框小通知，几秒后自动消失"""
        try:
            top = tk.Toplevel(self.root)
            top.overrideredirect(True)
            top.attributes("-topmost", True)
            top.configure(bg=C.ACCENT)

            body = tk.Frame(top, bg=C.SURFACE)
            body.pack(fill="both", expand=True, padx=2, pady=2)
            tk.Label(body, text=title, bg=C.SURFACE, fg=C.ACCENT,
                     font=F_H2).pack(anchor="w", padx=16, pady=(12, 2))
            tk.Label(body,
                     text="%s：%s" % (m.get("from", "群友"), m.get("text", "")),
                     bg=C.SURFACE, fg=C.TEXT, font=F_SMALL,
                     wraplength=260, justify="left").pack(
                anchor="w", padx=16, pady=(0, 14))

            top.update_idletasks()
            w, h = top.winfo_width(), top.winfo_height()
            sw, sh = top.winfo_screenwidth(), top.winfo_screenheight()
            top.geometry("+%d+%d" % (max(0, sw - w - 24), max(0, sh - h - 64)))
            top.after(6000, lambda: top.winfo_exists() and top.destroy())
        except Exception:
            pass

    def _handle_control(self, m):
        """服务器下发的控制指令（白名单）"""
        if not self.tracker:
            return
        action = m.get("action")
        if action == "start_pomodoro":
            self.tracker.pomodoro_start(
                m.get("minutes") or self.cfg.get("pomodoro_minutes", 25))
            self._show_toast("远程指令", {"from": m.get("from", "群友"),
                                          "text": "帮你开了一个番茄钟"})
        elif action == "pause_pomodoro":
            self.tracker.pomodoro_pause()
        elif action == "resume_pomodoro":
            self.tracker.pomodoro_resume()
        elif action == "stop_pomodoro":
            self.tracker.pomodoro_stop()

    # ---------- 渲染 ----------
    def _render(self, s):
        if s.get("afk"):
            self.cur_dot.itemconfig(self.cur_dot_id, fill=C.YELLOW)
            self.lbl_hero.configure(text="离开中", fg=C.MUTED)
            self.lbl_held.configure(text=fmt_dur(s.get("idle", 0)))
            self.lbl_app.configure(text="超过设定时间没有键鼠输入，已暂停记录")
            self.lbl_title.configure(text="")
        else:
            # 显示用实时观测值，保证切换窗口后立刻能看到；
            # 时长和统计仍然只认已确认的稳定状态。
            cur = s.get("live") or s.get("current")
            if cur:
                exe, title, cat, label = cur
                color = CATEGORY_COLOR.get(cat, C.MUTED)
                self.cur_dot.itemconfig(self.cur_dot_id, fill=color)
                self.lbl_hero.configure(text=label, fg=C.TEXT)
                if s.get("confirmed", True):
                    self.lbl_held.configure(text=fmt_dur(s["held"]), fg=C.ACCENT)
                else:
                    self.lbl_held.configure(text="…", fg=C.MUTED)
                if cat == "blocked":
                    self.lbl_app.configure(text="🔒 该窗口命中隐私黑名单，不记录也不上报")
                    self.lbl_title.configure(text="")
                else:
                    self.lbl_app.configure(text=exe or "未知进程")
                    t = title or ""
                    if self.cfg["hide_title"]:
                        t = "(标题已隐藏)"
                    elif len(t) > 78:
                        t = t[:75] + "…"
                    self.lbl_title.configure(text=t)
            else:
                self.lbl_hero.configure(text="等待采样…")

        # 元信息行：同时在线数量 + 正在播放的媒体
        online = s.get("online") or []
        media = s.get("media")
        parts = [f"同时在线 {len(online)} 个应用"]
        if media:
            app, song, artist = media
            parts.append(f"♪ {app} — {song}" + (f" / {artist}" if artist else ""))
        else:
            parts.append("♪ 未检测到播放")
        # 并列可见（分屏时另一半也真在看）
        side_now = s.get("side") or []
        if side_now:
            parts.append("⬒ 并列 " + "、".join(a[:14] for a in side_now[:3]))
        # 空闲较久但被豁免时，说明为什么还没判离开
        if s.get("idle", 0) >= 120:
            if s.get("audio"):
                parts.append("🔊 有声音输出，不判离开")
            if s.get("fullscreen"):
                parts.append("⛶ 全屏中，不判离开")
        self.lbl_meta.configure(text="     ·     ".join(parts))

        self._render_distribution(s)
        self._render_concurrent(s)
        self._render_side(s)
        self._render_pomodoro(s)
        self._render_timeline(s)
        self._render_status(s)

    def _render_distribution(self, s):
        totals = s["totals"]
        total = sum(totals.values())
        if total <= 0:
            return
        if self.dist_empty.winfo_ismapped():
            self.dist_empty.pack_forget()

        self.lbl_total.configure(text=f"累计 {fmt_dur(total)}")

        rows = sorted(totals.items(), key=lambda kv: -kv[1])[:6]
        for cat, secs in rows:
            ratio = secs / total
            if cat not in self.dist_rows:
                self._make_dist_row(cat)
            r = self.dist_rows[cat]
            r["label"].configure(text=CATEGORY_LABEL.get(cat, cat))
            r["dot"].itemconfig(r["dot_id"], fill=CATEGORY_COLOR.get(cat, C.MUTED))
            r["bar"].place_configure(relwidth=max(0.004, ratio))
            r["bar"].configure(bg=CATEGORY_COLOR.get(cat, C.MUTED))
            r["val"].configure(text=f"{fmt_dur(secs)}   {ratio * 100:4.1f}%")
            r["frame"].pack(fill="x", pady=3)

        for cat, r in self.dist_rows.items():
            if cat not in dict(rows):
                r["frame"].pack_forget()

    def _make_dist_row(self, cat):
        f = tk.Frame(self.dist_body, bg=C.SURFACE)

        dot = tk.Canvas(f, width=10, height=10, bg=C.SURFACE, highlightthickness=0)
        dot.pack(side="left", pady=(4, 0))
        dot_id = dot.create_oval(1, 1, 9, 9, fill=C.MUTED, outline="")

        label = tk.Label(f, text="", bg=C.SURFACE, fg=C.SUBTEXT,
                         font=F_SMALL, anchor="w", width=9)
        label.pack(side="left", padx=(7, 12))

        val = tk.Label(f, text="", bg=C.SURFACE, fg=C.SUBTEXT,
                       font=F_MONO, anchor="e", width=16)
        val.pack(side="right")

        track = tk.Frame(f, bg=C.SURFACE2, height=9)
        track.pack(side="left", fill="x", expand=True, pady=(5, 0))
        track.pack_propagate(False)
        bar = tk.Frame(track, bg=C.ACCENT)
        bar.place(x=0, y=0, relwidth=0.01, relheight=1)

        self.dist_rows[cat] = {"frame": f, "label": label, "dot": dot,
                               "dot_id": dot_id, "bar": bar, "val": val}

    # ---------- 同时在线 ----------
    def _render_concurrent(self, s):
        conc = s.get("concurrent") or {}
        online = s.get("online") or []
        side_now = set(s.get("side") or [])
        self.lbl_online.configure(text=f"当前 {len(online)} 个")

        if not conc:
            return
        if self.conc_empty.winfo_ismapped():
            self.conc_empty.pack_forget()

        rows = sorted(conc.items(), key=lambda kv: -kv[1])[:5]
        top = rows[0][1] if rows else 1.0

        for app, secs in rows:
            if app not in self.conc_rows:
                self._make_conc_row(app)
            r = self.conc_rows[app]
            name = app if len(app) <= 20 else app[:19] + "…"
            if app in side_now:
                r["label"].configure(text="⬒ " + name[:18], fg=C.ACCENT)
            else:
                r["label"].configure(text=name, fg=C.SUBTEXT)
            r["val"].configure(text=fmt_dur(secs))
            r["bar"].place_configure(relwidth=max(0.01, secs / top if top else 0.01))
            r["frame"].pack(fill="x", pady=2)

        shown = {a for a, _ in rows}
        for app, r in self.conc_rows.items():
            if app not in shown:
                r["frame"].pack_forget()

    def _make_conc_row(self, app):
        f = tk.Frame(self.conc_body, bg=C.SURFACE)

        label = tk.Label(f, text="", bg=C.SURFACE, fg=C.SUBTEXT,
                         font=F_TINY, anchor="w", width=21)
        label.pack(side="left")

        val = tk.Label(f, text="", bg=C.SURFACE, fg=C.MUTED,
                       font=F_TINY, anchor="e", width=7)
        val.pack(side="right")

        track = tk.Frame(f, bg=C.SURFACE2, height=6)
        track.pack(side="left", fill="x", expand=True, padx=(6, 8), pady=(4, 0))
        track.pack_propagate(False)
        bar = tk.Frame(track, bg=C.MUTED)
        bar.place(x=0, y=0, relwidth=0.01, relheight=1)

        self.conc_rows[app] = {"frame": f, "label": label, "bar": bar, "val": val}

    # ---------- 并列可见 ----------
    def _render_side(self, s):
        totals = s.get("side_totals") or {}
        now_side = s.get("side") or []
        self.lbl_side.configure(text=f"当前 {len(now_side)} 个")

        if not totals:
            if not self.side_empty.winfo_ismapped():
                self.side_empty.pack(fill="x")
            return
        if self.side_empty.winfo_ismapped():
            self.side_empty.pack_forget()

        rows = sorted(totals.items(), key=lambda kv: -kv[1])[:5]
        top = rows[0][1] if rows else 1.0

        for app, secs in rows:
            if app not in self.side_rows:
                self._make_side_row(app)
            r = self.side_rows[app]
            r["label"].configure(text=app if len(app) <= 19 else app[:18] + "…")
            r["val"].configure(text=fmt_dur(secs))
            r["bar"].place_configure(relwidth=max(0.01, secs / top if top else 0.01))
            r["frame"].pack(fill="x", pady=2)

        shown = {a for a, _ in rows}
        for app, r in self.side_rows.items():
            if app not in shown:
                r["frame"].pack_forget()

    def _make_side_row(self, app):
        f = tk.Frame(self.side_body, bg=C.SURFACE)

        label = tk.Label(f, text="", bg=C.SURFACE, fg=C.ACCENT,
                         font=F_TINY, anchor="w", width=20)
        label.pack(side="left")

        val = tk.Label(f, text="", bg=C.SURFACE, fg=C.MUTED,
                       font=F_TINY, anchor="e", width=7)
        val.pack(side="right")

        track = tk.Frame(f, bg=C.SURFACE2, height=6)
        track.pack(side="left", fill="x", expand=True, padx=(6, 8), pady=(4, 0))
        track.pack_propagate(False)
        bar = tk.Frame(track, bg=C.ACCENT)
        bar.place(x=0, y=0, relwidth=0.01, relheight=1)

        self.side_rows[app] = {"frame": f, "label": label, "bar": bar, "val": val}

    def _render_timeline(self, s):
        items = s["timeline"]
        if not items:
            return
        if self.tl_empty.winfo_ismapped():
            self.tl_empty.pack_forget()

        stamp = tuple((round(i["ts"]), i["exe"]) for i in items)
        if getattr(self, "_tl_stamp", None) == stamp:
            return
        self._tl_stamp = stamp

        for w in self.tl_body.winfo_children():
            if w is not self.tl_empty:
                w.destroy()

        for i, it in enumerate(items):
            row = tk.Frame(self.tl_body, bg=C.SURFACE)
            row.pack(fill="x", pady=1)

            tk.Label(row, text=datetime.fromtimestamp(it["ts"]).strftime("%H:%M:%S"),
                     bg=C.SURFACE, fg=C.MUTED, font=F_MONO, width=9,
                     anchor="w").pack(side="left")

            dot = tk.Canvas(row, width=10, height=10, bg=C.SURFACE,
                            highlightthickness=0)
            dot.pack(side="left", padx=(4, 8), pady=(2, 0))
            dot.create_oval(1, 1, 9, 9, fill=CATEGORY_COLOR.get(it["cat"], C.MUTED),
                            outline="")

            tk.Label(row, text=it["label"], bg=C.SURFACE, fg=C.TEXT,
                     font=F_SMALL, width=10, anchor="w").pack(side="left")

            tk.Label(row, text=it["exe"] or "?", bg=C.SURFACE, fg=C.SUBTEXT,
                     font=F_SMALL, width=24, anchor="w").pack(side="left")

            t = it["title"] or ""
            if self.cfg["hide_title"]:
                t = "(标题已隐藏)"
            elif len(t) > 38:
                t = t[:36] + "…"
            tk.Label(row, text=t, bg=C.SURFACE, fg=C.MUTED, font=F_TINY,
                     anchor="w").pack(side="left", fill="x", expand=True)

    def _render_status(self, s):
        state = "运行中"
        if self.tracker and self.tracker.paused.is_set():
            state = "已暂停"
        focus_total = sum((s.get("totals") or {}).values())
        afk = s.get("afk_total", 0.0)
        if s.get("afk"):
            state = "离开中"
        line = (f"● {state}   ·   轮询 {self.cfg['interval']}s   ·   "
                f"今日累计 {fmt_dur(focus_total)}")
        if afk > 60:
            line += f"   ·   离开 {fmt_dur(afk)}"
        self.lbl_status.configure(text=line)
        if not self.cfg.get("server"):
            self.lbl_right.configure(text="上报 未配置", fg=C.MUTED)
        elif self.reporter:
            rep = self.reporter.snapshot()
            if rep["connected"]:
                txt = "上报 已连接"
                if rep["pending"]:
                    txt += f" · 积压 {rep['pending']}"
                self.lbl_right.configure(text=txt, fg=C.GREEN)
            else:
                txt = f"上报 断开 ×{rep['fail']}"
                if rep["error"]:
                    txt += f" · {rep['error'][:28]}"
                self.lbl_right.configure(text=txt, fg=C.RED)
        else:
            self.lbl_right.configure(text="上报 启动中…", fg=C.MUTED)


# ══════════════════════════ 设置窗口 ══════════════════════════

class SettingsWindow(tk.Toplevel):
    def __init__(self, parent, cfg, on_save):
        super().__init__(parent)
        self.cfg = cfg
        self.on_save = on_save

        self.title("设置")
        self.geometry("640x760")
        self.configure(bg=C.BG)
        self.transient(parent)
        self.grab_set()

        pad = tk.Frame(self, bg=C.BG)
        pad.pack(fill="both", expand=True, padx=20, pady=18)

        # --- 采样 ---
        tk.Label(pad, text="采样", bg=C.BG, fg=C.TEXT, font=F_H2).pack(anchor="w")
        row = tk.Frame(pad, bg=C.BG)
        row.pack(fill="x", pady=(8, 14))
        self.v_interval = self._num_field(row, "窗口枚举 (秒)", cfg["interval"])
        self.v_focus = self._num_field(row, "焦点轮询 (秒)",
                                       cfg.get("focus_interval", 0.5))
        self.v_debounce = self._num_field(row, "去抖阈值 (秒)", cfg["debounce"])

        row2 = tk.Frame(pad, bg=C.BG)
        row2.pack(fill="x", pady=(0, 14))
        self.v_afk = self._num_field(row2, "离开判定 (秒)",
                                     cfg.get("afk_threshold", 300))
        self.v_offline = tk.BooleanVar(value=cfg.get("track_offline", True))
        tk.Checkbutton(row2, text="启用离开检测（无键鼠输入超过阈值即暂停记录）",
                       variable=self.v_offline, bg=C.BG, fg=C.SUBTEXT,
                       font=F_SMALL, selectcolor=C.SURFACE2,
                       activebackground=C.BG, activeforeground=C.TEXT,
                       highlightthickness=0, bd=0).pack(side="left", padx=(20, 0),
                                                         pady=(14, 0))

        row3 = tk.Frame(pad, bg=C.BG)
        row3.pack(fill="x", pady=(0, 14))
        self.v_ignore_audio = tk.BooleanVar(value=cfg.get("afk_ignore_audio", True))
        tk.Checkbutton(row3, text="有声音输出时不判离开（看视频/听歌）",
                       variable=self.v_ignore_audio, bg=C.BG, fg=C.SUBTEXT,
                       font=F_SMALL, selectcolor=C.SURFACE2,
                       activebackground=C.BG, activeforeground=C.TEXT,
                       highlightthickness=0, bd=0).pack(side="left")
        self.v_ignore_fs = tk.BooleanVar(
            value=cfg.get("afk_ignore_fullscreen", True))
        tk.Checkbutton(row3, text="全屏时不判离开",
                       variable=self.v_ignore_fs, bg=C.BG, fg=C.SUBTEXT,
                       font=F_SMALL, selectcolor=C.SURFACE2,
                       activebackground=C.BG, activeforeground=C.TEXT,
                       highlightthickness=0, bd=0).pack(side="left", padx=(18, 0))

        hline(pad, C.BORDER)

        # --- 并列可见 ---
        tk.Label(pad, text="并列可见（分屏 / 多显示器）", bg=C.BG, fg=C.TEXT,
                 font=F_H2).pack(anchor="w", pady=(14, 4))
        tk.Label(pad, text="键盘焦点全系统只有一个；另一块屏或分屏的另一半同时满足下面两个阈值时，记为并列可见",
                 bg=C.BG, fg=C.MUTED, font=F_TINY).pack(anchor="w", pady=(0, 8))

        row4 = tk.Frame(pad, bg=C.BG)
        row4.pack(fill="x", pady=(0, 14))
        self.v_side_area = self._num_field(row4, "占所在屏比例 ≥",
                                           cfg.get("side_min_area", 0.15))
        self.v_side_vis = self._num_field(row4, "真实可见比例 ≥",
                                          cfg.get("side_min_visible", 0.5))
        self.v_side_on = tk.BooleanVar(value=cfg.get("side_enabled", True))
        tk.Checkbutton(row4, text="启用", variable=self.v_side_on,
                       bg=C.BG, fg=C.SUBTEXT, font=F_SMALL,
                       selectcolor=C.SURFACE2, activebackground=C.BG,
                       activeforeground=C.TEXT, highlightthickness=0,
                       bd=0).pack(side="left", padx=(20, 0), pady=(14, 0))

        hline(pad, C.BORDER)

        # --- 隐私 ---
        tk.Label(pad, text="隐私黑名单", bg=C.BG, fg=C.TEXT,
                 font=F_H2).pack(anchor="w", pady=(14, 4))
        tk.Label(pad, text="命中的应用与标题关键词完全不会被记录或上报",
                 bg=C.BG, fg=C.MUTED, font=F_TINY).pack(anchor="w", pady=(0, 8))

        tk.Label(pad, text="屏蔽的应用 (每行一个 exe)", bg=C.BG, fg=C.SUBTEXT,
                 font=F_SMALL).pack(anchor="w")
        self.t_block_apps = self._text(pad, "\n".join(cfg["block_apps"]), height=4)

        tk.Label(pad, text="屏蔽的标题关键词 (每行一个)", bg=C.BG, fg=C.SUBTEXT,
                 font=F_SMALL).pack(anchor="w", pady=(8, 0))
        self.t_block_kw = self._text(pad, "\n".join(cfg["block_keywords"]), height=5)

        self.v_hide = tk.BooleanVar(value=cfg["hide_title"])
        tk.Checkbutton(pad, text="不记录窗口标题（只留应用名）", variable=self.v_hide,
                       bg=C.BG, fg=C.SUBTEXT, font=F_SMALL, selectcolor=C.SURFACE2,
                       activebackground=C.BG, activeforeground=C.TEXT,
                       highlightthickness=0, bd=0).pack(anchor="w", pady=(8, 0))

        hline(pad, C.BORDER)

        # --- 上报 ---
        tk.Label(pad, text="上报", bg=C.BG, fg=C.TEXT,
                 font=F_H2).pack(anchor="w", pady=(14, 8))
        self.v_server = self._entry_field(pad, "服务器地址", cfg.get("server", ""),
                                          "https://your-server/report")
        self.v_token = self._entry_field(pad, "Token", cfg.get("token", ""), "Bearer token")

        # --- 按钮 ---
        btns = tk.Frame(pad, bg=C.BG)
        btns.pack(fill="x", side="bottom", pady=(16, 0))
        FlatButton(btns, "保存并重启采样", self._save, "primary").pack(side="right")
        FlatButton(btns, "取消", self.destroy, "ghost").pack(side="right", padx=(0, 8))

    def _num_field(self, parent, label, value):
        f = tk.Frame(parent, bg=C.BG)
        f.pack(side="left", padx=(0, 20))
        tk.Label(f, text=label, bg=C.BG, fg=C.SUBTEXT, font=F_SMALL).pack(anchor="w")
        var = tk.StringVar(value=str(value))
        tk.Entry(f, textvariable=var, width=12, bg=C.SURFACE2, fg=C.TEXT,
                 insertbackground=C.TEXT, relief="flat", font=F_UI).pack(pady=(3, 0))
        return var

    def _entry_field(self, parent, label, value, hint):
        tk.Label(parent, text=label, bg=C.BG, fg=C.SUBTEXT,
                 font=F_SMALL).pack(anchor="w")
        var = tk.StringVar(value=value)
        tk.Entry(parent, textvariable=var, bg=C.SURFACE2, fg=C.TEXT,
                 insertbackground=C.TEXT, relief="flat", font=F_UI).pack(
            fill="x", pady=(3, 10), ipady=5)
        return var

    def _text(self, parent, value, height):
        t = tk.Text(parent, height=height, bg=C.SURFACE2, fg=C.TEXT,
                    insertbackground=C.TEXT, relief="flat", font=F_MONO,
                    padx=8, pady=6, wrap="none")
        t.pack(fill="x", pady=(3, 0))
        t.insert("1.0", value)
        return t

    def _save(self):
        try:
            self.cfg["interval"] = max(0.5, float(self.v_interval.get()))
            self.cfg["debounce"] = max(0.0, float(self.v_debounce.get()))
        except ValueError:
            self.cfg["interval"], self.cfg["debounce"] = 2.0, 2.0
        try:
            self.cfg["focus_interval"] = min(2.0, max(0.1,
                                                      float(self.v_focus.get())))
        except ValueError:
            self.cfg["focus_interval"] = 0.5
        try:
            self.cfg["afk_threshold"] = max(10.0, float(self.v_afk.get()))
        except ValueError:
            self.cfg["afk_threshold"] = 300.0
        self.cfg["track_offline"] = bool(self.v_offline.get())
        self.cfg["afk_ignore_audio"] = bool(self.v_ignore_audio.get())
        self.cfg["afk_ignore_fullscreen"] = bool(self.v_ignore_fs.get())

        self.cfg["side_enabled"] = bool(self.v_side_on.get())
        try:
            self.cfg["side_min_area"] = min(1.0, max(0.01,
                                                    float(self.v_side_area.get())))
        except ValueError:
            self.cfg["side_min_area"] = 0.15
        try:
            self.cfg["side_min_visible"] = min(1.0, max(0.0,
                                                        float(self.v_side_vis.get())))
        except ValueError:
            self.cfg["side_min_visible"] = 0.5
        self.cfg["hide_title"] = bool(self.v_hide.get())
        self.cfg["server"] = self.v_server.get().strip()
        self.cfg["token"] = self.v_token.get().strip()
        self.cfg["block_apps"] = [l.strip() for l in
                                  self.t_block_apps.get("1.0", "end").splitlines()
                                  if l.strip()]
        self.cfg["block_keywords"] = [l.strip() for l in
                                      self.t_block_kw.get("1.0", "end").splitlines()
                                      if l.strip()]
        self.destroy()
        self.on_save()


# ══════════════════════════ 窗口截图（自检用） ══════════════════════════

def capture_window(hwnd, path):
    """用 PrintWindow 把窗口内容画到内存 DC，不依赖窗口是否在屏幕可见区域"""
    from PIL import Image

    gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
    gdi32.CreateCompatibleDC.argtypes = [wintypes.HDC]
    gdi32.CreateCompatibleDC.restype = wintypes.HDC
    gdi32.CreateCompatibleBitmap.argtypes = [wintypes.HDC, ctypes.c_int, ctypes.c_int]
    gdi32.CreateCompatibleBitmap.restype = wintypes.HBITMAP
    gdi32.SelectObject.argtypes = [wintypes.HDC, wintypes.HGDIOBJ]
    gdi32.SelectObject.restype = wintypes.HGDIOBJ
    gdi32.GetDIBits.argtypes = [wintypes.HDC, wintypes.HBITMAP, wintypes.UINT,
                                wintypes.UINT, ctypes.c_void_p, ctypes.c_void_p,
                                wintypes.UINT]
    gdi32.GetDIBits.restype = ctypes.c_int
    gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
    gdi32.DeleteObject.restype = wintypes.BOOL
    gdi32.DeleteDC.argtypes = [wintypes.HDC]
    gdi32.DeleteDC.restype = wintypes.BOOL

    rect = wintypes.RECT()
    if not user32.GetWindowRect(hwnd, ctypes.byref(rect)):
        return False
    w = rect.right - rect.left
    h = rect.bottom - rect.top
    if w <= 0 or h <= 0:
        return False

    hdc = user32.GetWindowDC(hwnd)
    memdc = gdi32.CreateCompatibleDC(hdc)
    bitmap = gdi32.CreateCompatibleBitmap(hdc, w, h)
    gdi32.SelectObject(memdc, bitmap)

    PW_RENDERFULLCONTENT = 0x00000002
    user32.PrintWindow(hwnd, memdc, PW_RENDERFULLCONTENT)

    class BMIH(ctypes.Structure):
        _fields_ = [
            ("biSize", wintypes.DWORD), ("biWidth", wintypes.LONG),
            ("biHeight", wintypes.LONG), ("biPlanes", wintypes.WORD),
            ("biBitCount", wintypes.WORD), ("biCompression", wintypes.DWORD),
            ("biSizeImage", wintypes.DWORD), ("biXPelsPerMeter", wintypes.LONG),
            ("biYPelsPerMeter", wintypes.LONG), ("biClrUsed", wintypes.DWORD),
            ("biClrImportant", wintypes.DWORD),
        ]

    bmi = BMIH()
    bmi.biSize = ctypes.sizeof(BMIH)
    bmi.biWidth = w
    bmi.biHeight = -h          # 负值 = top-down
    bmi.biPlanes = 1
    bmi.biBitCount = 32
    bmi.biCompression = 0      # BI_RGB

    buf = ctypes.create_string_buffer(w * h * 4)
    gdi32.GetDIBits(memdc, bitmap, 0, h, buf, ctypes.byref(bmi), 0)

    img = Image.frombuffer("RGBA", (w, h), buf, "raw", "BGRA", 0, 1)
    img.convert("RGB").save(path)

    gdi32.DeleteObject(bitmap)
    gdi32.DeleteDC(memdc)
    user32.ReleaseDC(hwnd, hdc)
    return True


# ══════════════════════════ 入口 ══════════════════════════

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--screenshot", default=None, help="截图保存路径后退出")
    ap.add_argument("--shot-delay", type=float, default=7.0, help="截图前等待秒数")
    args = ap.parse_args()

    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        pass

    cfg = load_config()
    root = tk.Tk()
    app = App(root, cfg)

    root.after(200, lambda: enable_dark_titlebar(root))

    if args.screenshot:
        prev_fg = user32.GetForegroundWindow()
        root.after(400, lambda: topmost_noactivate(root))
        # 把前台还给之前的窗口，这样采到的是用户真实在用的程序而不是本程序
        root.after(700, lambda: user32.SetForegroundWindow(prev_fg))

        def shot():
            try:
                root.update_idletasks()
                root.update()
                x, y = root.winfo_rootx(), root.winfo_rooty()
                w, h = root.winfo_width(), root.winfo_height()
                print(f"window rect: ({x},{y}) {w}x{h}", flush=True)

                GA_ROOT = 2
                hwnd = user32.GetAncestor(root.winfo_id(), GA_ROOT)
                ok = bool(hwnd) and capture_window(hwnd, args.screenshot)
                print(f"PrintWindow: {ok}  hwnd={hwnd}", flush=True)

                if not ok:
                    from PIL import ImageGrab
                    img = ImageGrab.grab(bbox=(x, y, x + w, y + h))
                    img.save(args.screenshot)
                    print("fallback ImageGrab used", flush=True)
            except Exception as e:
                print(f"screenshot failed: {e}", flush=True)
            root.destroy()
        root.after(int(args.shot_delay * 1000), shot)

    root.mainloop()


if __name__ == "__main__":
    try:
        main()
    except BaseException:
        import traceback
        try:
            _base = (Path(sys.executable).resolve().parent
                     if getattr(sys, "frozen", False)
                     else Path(__file__).resolve().parent)
            (_base / "crash.log").write_text(traceback.format_exc(),
                                             encoding="utf-8")
        except Exception:
            pass
        raise
