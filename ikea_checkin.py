#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""宜家家居小程序每日自动签到（Windows / 微信 4.x / UIA 元素级自动化）

流程: 打开小程序 -> 我的 -> 可用积分 -> 签到赚积分 -> 每日签到(签到页) -> 点今天格子签到
说明: 通过 Windows UI Automation 读取小程序页面文本与结构，按元素定位点击，
      不注入、不逆向、不修改小程序本身。

用法:
    python ikea_checkin.py             # 执行签到（日志写入 logs/）
    python ikea_checkin.py --verbose   # 执行签到并输出详细过程
    python ikea_checkin.py --open      # 只打开宜家小程序
    python ikea_checkin.py --doctor    # 诊断：打印当前活动页结构与签到状态
    python ikea_checkin.py --auto      # 定时任务模式（无交互，退出码表示结果）
"""
from __future__ import annotations

import argparse
import ctypes
import ctypes.wintypes as wt
import json
import re
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

try:
    import uiautomation as auto
except ImportError:
    print("缺少依赖 uiautomation，请先执行: python -m pip install uiautomation")
    raise

from PIL import ImageGrab

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

# PyInstaller --onefile 打包后，config/logs 需落在 exe 同级目录，而非临时解包目录
if getattr(sys, "frozen", False):
    BASE = Path(sys.executable).resolve().parent
else:
    BASE = Path(__file__).resolve().parent
LOG_DIR = BASE / "logs"
TEMP_DIR = BASE / ".temp"
LOG_DIR.mkdir(exist_ok=True)
TEMP_DIR.mkdir(exist_ok=True)

u32 = ctypes.windll.user32
u32.SetProcessDPIAware()

EXIT_OK = 0
EXIT_ALREADY = 2
EXIT_FAIL = 1

_log_lines: list[str] = []
_verbose = False

# Win32 签名（避免 64 位下 HWND 参数被截断）
try:
    u32.SetWindowPos.argtypes = [wt.HWND, wt.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_uint]
    u32.SetWindowPos.restype = wt.BOOL
    u32.SetForegroundWindow.argtypes = [wt.HWND]
    u32.SetForegroundWindow.restype = wt.BOOL
    u32.ShowWindow.argtypes = [wt.HWND, ctypes.c_int]
    u32.ShowWindow.restype = wt.BOOL
    u32.BringWindowToTop.argtypes = [wt.HWND]
    u32.BringWindowToTop.restype = wt.BOOL
    u32.AttachThreadInput.argtypes = [wt.DWORD, wt.DWORD, wt.BOOL]
    u32.AttachThreadInput.restype = wt.BOOL
    u32.GetWindowThreadProcessId.argtypes = [wt.HWND, ctypes.POINTER(wt.DWORD)]
    u32.GetWindowThreadProcessId.restype = wt.DWORD
except Exception:
    pass

HWND_TOPMOST = ctypes.c_void_p(-1)
HWND_NOTOPMOST = ctypes.c_void_p(-2)
SWP_NOSIZE = 0x0001
SWP_NOMOVE = 0x0002
SWP_SHOWWINDOW = 0x0040


# ---------------------------------------------------------------- 基础工具

def log(msg: str, level: str = "INFO") -> None:
    line = f"{datetime.now():%Y-%m-%d %H:%M:%S} [{level}] {msg}"
    _log_lines.append(line)
    if _verbose or level in ("WARN", "ERROR"):
        try:
            print(line)
        except Exception:
            pass


def flush_log(status: str, detail: str = "") -> None:
    day = datetime.now().strftime("%Y%m%d")
    try:
        with (LOG_DIR / f"checkin-{day}.log").open("a", encoding="utf-8") as f:
            f.write("\n".join(_log_lines) + "\n")
    except Exception:
        pass
    try:
        (LOG_DIR / "last_result.json").write_text(
            json.dumps(
                {"time": datetime.now().isoformat(timespec="seconds"), "status": status, "detail": detail},
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
    except Exception:
        pass


def win_rect(hwnd):
    r = wt.RECT()
    u32.GetWindowRect(hwnd, ctypes.byref(r))
    return r


def proc_context() -> str:
    """进程运行环境：会话/窗口站/桌面/DPI/光标（计划任务与普通进程可能不同）"""
    parts = []
    try:
        sid = wt.DWORD()
        ctypes.windll.kernel32.ProcessIdToSessionId(ctypes.windll.kernel32.GetCurrentProcessId(), ctypes.byref(sid))
        parts.append(f"session={sid.value}")
    except Exception:
        pass
    try:
        need = wt.DWORD()
        hwinsta = u32.GetProcessWindowStation()
        b1 = ctypes.create_unicode_buffer(256)
        u32.GetUserObjectInformationW(hwinsta, 2, b1, 512, ctypes.byref(need))
        hdesk = u32.GetThreadDesktop(ctypes.windll.kernel32.GetCurrentThreadId())
        b2 = ctypes.create_unicode_buffer(256)
        u32.GetUserObjectInformationW(hdesk, 2, b2, 512, ctypes.byref(need))
        parts.append(f"winsta={b1.value} desk={b2.value}")
    except Exception:
        pass
    try:
        parts.append(f"dpi={u32.GetDpiForSystem()}")
    except Exception:
        pass
    try:
        pt = wt.POINT()
        u32.GetCursorPos(ctypes.byref(pt))
        parts.append(f"cursor=({pt.x},{pt.y})")
    except Exception:
        pass
    return " ".join(parts)


def click_point(x: int, y: int) -> None:
    u32.SetCursorPos(int(x), int(y))
    time.sleep(0.12)
    u32.mouse_event(0x0002, 0, 0, 0, 0)
    time.sleep(0.05)
    u32.mouse_event(0x0004, 0, 0, 0, 0)


def is_cloaked(hwnd: int) -> bool:
    """窗口是否被 DWM 隐藏（托盘隐藏的窗口常处于 cloaked 状态：可见性返回 True 但屏幕上没有内容）"""
    try:
        val = wt.DWORD(0)
        ctypes.windll.dwmapi.DwmGetWindowAttribute(wt.HWND(hwnd), 14, ctypes.byref(val), ctypes.sizeof(val))
        return bool(val.value)
    except Exception:
        return False


def input_desktop_locked() -> bool:
    """当前输入桌面是否不是 Default（锁屏 / UAC 安全桌面）"""
    try:
        hdesk = u32.OpenInputDesktop(0, False, 0x0100)  # DESKTOP_READOBJECTS
        if not hdesk:
            return True
        name = ctypes.create_unicode_buffer(256)
        needed = wt.DWORD()
        u32.GetUserObjectInformationW(hdesk, 2, name, 512, ctypes.byref(needed))  # UOI_NAME
        u32.CloseDesktop(hdesk)
        return name.value != "Default"
    except Exception:
        return False


def screen_sig(box):
    """屏幕区域指纹（灰度缩略图），用于判断界面是否真的发生变化"""
    try:
        img = ImageGrab.grab(bbox=box).convert("L").resize((48, 48))
        return bytes(img.tobytes())
    except Exception:
        return b""


def sig_diff(a, b) -> float:
    if not a or not b or len(a) != len(b):
        return 1.0
    diff = sum(1 for x, y in zip(a, b) if abs(x - y) > 14)
    return diff / len(a)


def set_topmost(hwnd: int, on: bool) -> None:
    """保持/取消置顶：置顶期间不会被其他置顶窗口（输入法、工具条、视频等）盖住"""
    try:
        u32.SetWindowPos(hwnd, HWND_TOPMOST if on else HWND_NOTOPMOST, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE | SWP_SHOWWINDOW)
    except Exception:
        pass


def bring_to_front(hwnd: int) -> bool:
    """把窗口强行带到前台（计划任务等后台进程调用时，SetForegroundWindow 常被前台锁拒绝）

    依次尝试：cloked/隐藏检测与还原 -> 临时置顶 -> BringWindowToTop -> AttachThreadInput
    -> ALT 键解锁 -> 点击标题栏；每步后校验是否真的成为前台。返回是否成功。
    """
    if not hwnd:
        return False
    if u32.GetForegroundWindow() == hwnd and not is_cloaked(hwnd):
        return True

    if is_cloaked(hwnd) or not u32.IsWindowVisible(hwnd):
        u32.ShowWindow(hwnd, 5)  # SW_SHOW
        u32.SetWindowPos(hwnd, HWND_NOTOPMOST, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE | SWP_SHOWWINDOW)
        time.sleep(0.5)
        if is_cloaked(hwnd) or not u32.IsWindowVisible(hwnd):
            summon_wechat(hwnd)  # 托盘隐藏的微信优先用全局热键召出
            time.sleep(0.5)
        if is_cloaked(hwnd) or not u32.IsWindowVisible(hwnd):
            u32.ShowWindow(hwnd, 9)  # SW_RESTORE（托盘还原）
            time.sleep(0.5)

    set_topmost(hwnd, True)
    u32.BringWindowToTop(hwnd)
    time.sleep(0.15)

    # AttachThreadInput：借用前台线程的输入状态，绕过前台锁
    fg = u32.GetForegroundWindow()
    tid_fg = u32.GetWindowThreadProcessId(fg, None)
    tid_self = ctypes.windll.kernel32.GetCurrentThreadId()
    attached = False
    if tid_fg and tid_fg != tid_self:
        attached = bool(u32.AttachThreadInput(tid_self, tid_fg, True))
    try:
        u32.SetForegroundWindow(hwnd)
        u32.BringWindowToTop(hwnd)
    finally:
        if attached:
            u32.AttachThreadInput(tid_self, tid_fg, False)
    time.sleep(0.35)
    if u32.GetForegroundWindow() == hwnd and not is_cloaked(hwnd):
        return True

    # ALT 键按下/抬起可解除系统的前台锁限制
    u32.keybd_event(0x12, 0, 0, 0)
    time.sleep(0.05)
    u32.keybd_event(0x12, 0, 2, 0)
    u32.SetForegroundWindow(hwnd)
    time.sleep(0.35)
    if u32.GetForegroundWindow() == hwnd and not is_cloaked(hwnd):
        return True

    # 兜底：窗口已置顶，点一下标题栏即可激活（鼠标注入不受 UIPI 限制）
    set_topmost(hwnd, True)
    u32.BringWindowToTop(hwnd)
    time.sleep(0.2)
    r = win_rect(hwnd)
    tx, ty = (r.left + r.right) // 2, r.top + 14
    click_point(tx, ty)
    time.sleep(0.5)
    pt = wt.POINT()
    u32.GetCursorPos(ctypes.byref(pt))
    log(f"点击标题栏 ({tx},{ty})，光标实际 ({pt.x},{pt.y})")
    if abs(pt.x - tx) > 3 or abs(pt.y - ty) > 3:
        log("鼠标未能移到目标位置（可能与目标不在同一桌面/会话）", "WARN")
    return u32.GetForegroundWindow() == hwnd and not is_cloaked(hwnd)


def top_windows():
    out = []

    @ctypes.WINFUNCTYPE(ctypes.c_bool, wt.HWND, wt.LPARAM)
    def cb(hwnd, _):
        buf = ctypes.create_unicode_buffer(512)
        u32.GetWindowTextW(hwnd, buf, 512)
        title = buf.value
        u32.GetClassNameW(hwnd, buf, 512)
        cls = buf.value
        pid = wt.DWORD()
        u32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        out.append((hwnd, cls, title, pid.value, bool(u32.IsWindowVisible(hwnd))))
        return True

    u32.EnumWindows(cb, 0)
    return out


def child_windows(parent: int):
    out = []

    @ctypes.WINFUNCTYPE(ctypes.c_bool, wt.HWND, wt.LPARAM)
    def cb(hwnd, _):
        buf = ctypes.create_unicode_buffer(512)
        u32.GetWindowTextW(hwnd, buf, 512)
        title = buf.value
        u32.GetClassNameW(hwnd, buf, 512)
        cls = buf.value
        out.append((hwnd, cls, title, bool(u32.IsWindowVisible(hwnd))))
        return True

    u32.EnumChildWindows(parent, cb, 0)
    return out


# ---------------------------------------------------------------- 窗口定位

def wechat_main_window():
    fallback = None
    for hwnd, cls, title, pid, vis in top_windows():
        if cls.startswith("Qt51514QWindowIcon") and title.strip() in ("微信", "WeChat"):
            if vis:
                return hwnd
            fallback = fallback or hwnd
    return fallback


def wechat_login_window() -> bool:
    """微信是否停在未登录（扫码）界面：登录窗口明显小于主窗口"""
    for hwnd, cls, title, pid, vis in top_windows():
        if cls.startswith("Qt51514QWindowIcon"):
            r = win_rect(hwnd)
            if (r.right - r.left) < 420 and (r.bottom - r.top) < 520:
                return True
    return False


def press_hotkey(vk_mods, vk) -> None:
    for m in vk_mods:
        u32.keybd_event(m, 0, 0, 0)
    time.sleep(0.06)
    u32.keybd_event(vk, 0, 0, 0)
    time.sleep(0.08)
    u32.keybd_event(vk, 0, 2, 0)
    for m in reversed(vk_mods):
        u32.keybd_event(m, 0, 2, 0)


def summon_wechat(hwnd) -> bool:
    """微信收在托盘（窗口隐藏）时，用全局热键 Ctrl+Alt+W 召出主窗口"""
    if u32.IsWindowVisible(hwnd):
        return True
    log("微信窗口隐藏（托盘），用热键 Ctrl+Alt+W 召出", "WARN")
    for _ in range(3):
        press_hotkey([0x11, 0x12], 0x57)  # Ctrl+Alt+W：微信默认“打开微信”热键
        time.sleep(1.2)
        if u32.IsWindowVisible(hwnd):
            return True
    return u32.IsWindowVisible(hwnd)


def ensure_wechat() -> int:
    hwnd = wechat_main_window()
    if hwnd:
        if not u32.IsWindowVisible(hwnd):
            summon_wechat(hwnd)
        return hwnd
    for p in (r"C:\Program Files\Tencent\Weixin\Weixin.exe", r"C:\Program Files (x86)\Tencent\Weixin\Weixin.exe"):
        exe = Path(p)
        if exe.exists():
            # 必须用 explorer（普通权限外壳）启动：管理员权限运行的微信会卡死
            log(f"微信未运行，通过 explorer 以普通权限启动 {exe}")
            subprocess.Popen(["explorer.exe", str(exe)])
            for _ in range(40):
                time.sleep(1.5)
                hwnd = wechat_main_window()
                if hwnd:
                    break
            if not hwnd:
                raise RuntimeError("微信启动超时，请手动打开微信")
            if wechat_login_window():
                raise RuntimeError("微信处于未登录（扫码）界面：请先用手机扫码登录微信，再重新运行")
            if not u32.IsWindowVisible(hwnd):
                summon_wechat(hwnd)
            return hwnd
    raise RuntimeError("未找到微信，请确认微信已安装/已登录")


def miniprogram_window(cfg) -> int | None:
    keys = cfg["mini_program"]["title_keywords"]
    cands = []
    for hwnd, cls, title, pid, vis in top_windows():
        if cls.startswith("Chrome_WidgetWin_0") and any(k in title for k in keys):
            cands.append((hwnd, title, vis))
    wx = wechat_main_window()
    if wx:
        for hwnd, cls, title, vis in child_windows(wx):
            if cls.startswith("Chrome_WidgetWin_0") and any(k in title for k in keys):
                r = win_rect(hwnd)
                if r.right - r.left > 200 and vis:
                    cands.append((hwnd, title, vis))
    if not cands:
        return None
    visible = [c for c in cands if c[2]]
    return (visible or cands)[0][0]


def _yellow_clusters(shot, r_thr=210, g_lo=170, g_hi=240, b_thr=95):
    """把截图中的亮黄色像素做连通块聚类，返回 [(x1,y1,x2,y2,像素数), ...]"""
    px = shot.load()
    w, h = shot.width, shot.height
    mask = [[False] * w for _ in range(h)]
    pts = []
    for y in range(h):
        row = mask[y]
        for x in range(w):
            cr, cg, cb = px[x, y]
            if cr > r_thr and g_lo < cg < g_hi and cb < b_thr:
                row[x] = True
                pts.append((x, y))
    if not pts:
        return []
    visited = [[False] * w for _ in range(h)]
    clusters = []
    for x0, y0 in pts:
        if visited[y0][x0]:
            continue
        stack = [(x0, y0)]
        visited[y0][x0] = True
        xs, ys, n = [x0], [y0], 0
        while stack:
            x, y = stack.pop()
            n += 1
            for dx in (-2, -1, 0, 1, 2):
                for dy in (-2, -1, 0, 1, 2):
                    nx, ny = x + dx, y + dy
                    if 0 <= nx < w and 0 <= ny < h and mask[ny][nx] and not visited[ny][nx]:
                        visited[ny][nx] = True
                        stack.append((nx, ny))
                        xs.append(nx)
                        ys.append(ny)
        clusters.append((min(xs), min(ys), max(xs), max(ys), n))
    return clusters


def _type_search(wx, kw, click_box=False) -> None:
    """输入搜索词。微信 4.2 实测：焦点在聊天输入框时 Ctrl+F 不生效，点击搜索框才可靠；
    且搜索面板打开有延迟，需要外部轮询等待。"""
    r = win_rect(wx)
    if click_box:
        # 搜索框中心：窗口坐标约 (0.23w, 0.115h)，按窗口尺寸自适应
        click_point(r.left + int((r.right - r.left) * 0.23), r.top + int((r.bottom - r.top) * 0.115))
        time.sleep(0.8)
    auto.SetClipboardText(kw)
    if click_box:
        auto.SendKeys("{Ctrl}a", waitTime=0.2)
        auto.SendKeys("{Ctrl}v", waitTime=1.3)
    else:
        auto.SendKeys("{Ctrl}f", waitTime=0.9)
        auto.SendKeys("{Ctrl}a", waitTime=0.2)
        auto.SendKeys("{Ctrl}v", waitTime=1.3)
    time.sleep(1.0)


def _find_search_candidates(wx, panel):
    """在搜索面板区域找“图标大小”的黄色连通块（宜家 LOGO）"""
    shot = ImageGrab.grab(bbox=panel).convert("RGB")
    clusters = _yellow_clusters(shot, 210)
    cands = [
        c for c in clusters
        if 200 <= c[4] <= 8000 and 16 <= (c[2] - c[0]) <= 110 and 16 <= (c[3] - c[1]) <= 130
    ]
    cands.sort(key=lambda c: (c[1], c[0]))
    return clusters, cands


def _search_and_open_once(cfg, wx, kw, round_idx=1) -> int | None:
    """一轮：激活微信 -> 输入搜索词 -> 校验输入生效 -> 聚类找图标 -> 点击 -> 等窗口出现"""
    log(f"微信窗口状态: {window_info(wx)}")
    set_topmost(wx, True)
    try:
        return _search_and_open_once_inner(cfg, wx, kw, round_idx)
    finally:
        set_topmost(wx, False)


def _search_and_open_once_inner(cfg, wx, kw, round_idx=1) -> int | None:
    if not bring_to_front(wx):
        log("无法把微信切到前台（前台锁/窗口被遮挡）", "WARN")
        return None
    time.sleep(0.4)

    r = win_rect(wx)
    w, h = r.right - r.left, r.bottom - r.top
    # 搜索面板区域（会话列表一侧的上半部）
    panel = (r.left + 40, r.top + 40, r.left + int(w * 0.55), r.top + int(h * 0.75))

    cands = []
    # 第一步：点击搜索框 + 粘贴（Ctrl+F 在聊天焦点下不可靠）
    _type_search(wx, kw, click_box=True)
    # 第二步：轮询等待搜索面板打开（微信 4.2 面板打开有明显延迟）
    deadline = time.time() + 18
    while time.time() < deadline:
        if u32.GetForegroundWindow() != wx:
            log("搜索过程中微信失去了前台", "WARN")
            if not bring_to_front(wx):
                return None
        clusters, cands = _find_search_candidates(wx, panel)
        if cands:
            log(f"图标大小的候选簇: {cands}")
            break
        time.sleep(1.0)
    if not cands:
        # 补一次：Ctrl+F + 重输，再等一轮
        log("搜索面板未出现图标，Ctrl+F 重试一次", "WARN")
        _type_search(wx, kw, click_box=False)
        deadline = time.time() + 12
        while time.time() < deadline:
            clusters, cands = _find_search_candidates(wx, panel)
            if cands:
                log(f"重试后候选簇: {cands}")
                break
            time.sleep(1.0)
    if not cands:
        try:
            ImageGrab.grab(bbox=(r.left, r.top, r.right, r.bottom)).save(TEMP_DIR / f"open_fail_r{round_idx}.png")
        except Exception:
            pass
        log("搜索面板未出现宜家入口，本轮放弃", "WARN")
        return None

    for idx, c in enumerate(cands):
        if idx:
            # 上一轮点到别处（下拉可能关闭），重新进入搜索状态再点下一个候选
            if not bring_to_front(wx):
                return None
            _type_search(wx, kw, click_box=True)
            time.sleep(1.0)
            if u32.GetForegroundWindow() != wx:
                return None
        cx = (c[0] + c[2]) // 2 + r.left + 40
        cy = (c[1] + c[3]) // 2 + r.top + 40
        log(f"点击候选图标簇 ({cx},{cy})，簇={c}")
        click_point(cx, cy)
        for _ in range(8):
            time.sleep(1.0)
            hwnd = miniprogram_window(cfg)
            if hwnd:
                log(f"小程序窗口已就绪 hwnd=0x{hwnd:08X}")
                return hwnd
    return None


def open_miniprogram(cfg) -> int:
    """通过微信搜索打开宜家小程序（多轮重试 + 每轮校验前台与搜索结果）

    入口定位：把搜索下拉面板里的亮黄色像素做连通块聚类，筛选出“图标大小”的簇
    （宜家 LOGO 是亮黄色圆形），逐个点击并验证小程序窗口是否出现，避免聊天记录
    里的黄色头像/表情干扰。计划任务从后台运行时前台锁会拦截 SetForegroundWindow，
    因此每轮都强制激活并校验，失败则重来。
    """
    wx = ensure_wechat()
    kw = cfg["mini_program"]["search_keyword"]
    for attempt in range(1, 4):
        log(f"打开小程序 第 {attempt}/3 轮")
        if input_desktop_locked():
            raise RuntimeError("屏幕已锁定（或处于 UAC 安全桌面），无法进行界面操作，请解锁后重试")
        hwnd = _search_and_open_once(cfg, wx, kw, attempt)
        if hwnd:
            return hwnd
        auto.SendKeys("{Esc}", waitTime=0.6)  # 收起残留搜索面板
        time.sleep(1.0)
    raise RuntimeError("打开小程序失败：微信未能切到前台或搜索不到“宜家家居”小程序（详见日志）")


def require_front(hwnd: int) -> None:
    """确保窗口在前台，否则抛错——避免在锁屏/前台锁限制下盲点误伤其他程序"""
    if not bring_to_front(hwnd):
        raise RuntimeError("无法将微信/小程序窗口切到前台（可能锁屏、前台锁限制或被其他置顶窗口遮挡）")


def ensure_miniprogram(cfg) -> tuple[int, bool]:
    hwnd = miniprogram_window(cfg)
    if hwnd:
        require_front(hwnd)
        return hwnd, False
    hwnd = open_miniprogram(cfg)
    require_front(hwnd)
    return hwnd, True


# ---------------------------------------------------------------- UIA 结构

def _children(ctrl):
    try:
        return ctrl.GetChildren()
    except Exception:
        return []


def _aid(ctrl):
    try:
        return ctrl.AutomationId or ""
    except Exception:
        return ""


def _name(ctrl):
    try:
        return (ctrl.Name or "").strip()
    except Exception:
        return ""


def find_aid(ctrl, aid, depth=0):
    if _aid(ctrl) == aid:
        return ctrl
    if depth > 30:
        return None
    for c in _children(ctrl):
        hit = find_aid(c, aid, depth + 1)
        if hit is not None:
            return hit
    return None


def active_page(win):
    stack = find_aid(win, "page_stack")
    if stack is None:
        return None
    kids = _children(stack)
    return kids[-1] if kids else None


def iter_nodes(win, active, max_depth=45, budget=30000):
    """遍历窗口：活动页 + 窗口自身框架（跳过被压住的旧页面）"""
    skip = set()
    stack = find_aid(win, "page_stack")
    if stack is not None:
        for k in _children(stack):
            if active is None or _aid(k) != _aid(active):
                skip.add(_aid(k))
    out = []

    def rec(ctrl, depth):
        if depth > max_depth or len(out) > budget:
            return
        if _aid(ctrl) in skip:
            return
        out.append((ctrl, depth))
        for c in _children(ctrl):
            rec(c, depth + 1)

    rec(win, 0)
    return out


def rect_of(ctrl):
    try:
        r = ctrl.BoundingRectangle
        if r.right - r.left <= 1 or r.bottom - r.top <= 1:
            return None
        return r
    except Exception:
        return None


def window_rect_of(win):
    try:
        return win_rect(win.NativeWindowHandle)
    except Exception:
        return None


def page_name(win) -> str:
    """活动页名称：H5 页面取 webview 文档标题；原生页返回 'native'"""
    active = active_page(win)
    if active is None:
        return "unknown"
    names = []

    def rec(ctrl, depth):
        if depth > 25:
            return
        try:
            if ctrl.ControlTypeName == "DocumentControl":
                n = _name(ctrl)
                if n and n not in ("AppIndex", "Page-Frame", "Context"):
                    names.append(n)
        except Exception:
            pass
        for c in _children(ctrl):
            rec(c, depth + 1)

    rec(active, 0)
    return names[-1] if names else "native"


def find_text(win, names, exact=True, max_depth=45):
    active = active_page(win)
    winr = window_rect_of(win)
    hits = []
    for ctrl, depth in iter_nodes(win, active, max_depth=max_depth):
        name = _name(ctrl)
        if not name:
            continue
        if exact:
            if name not in names:
                continue
        else:
            if not any(t in name for t in names):
                continue
        r = rect_of(ctrl)
        if r is None or winr is None:
            continue
        if r.right <= winr.left or r.left >= winr.right or r.bottom <= winr.top or r.top >= winr.bottom:
            continue
        try:
            if ctrl.IsOffscreen:
                continue
        except Exception:
            pass
        hits.append((depth, ctrl, r, name))
    if not hits:
        return None
    hits.sort(key=lambda x: (-x[0], (x[2].right - x[2].left) * (x[2].bottom - x[2].top)))
    return hits[0]


def wait_text(win, names, timeout=25.0, exact=True):
    deadline = time.time() + timeout
    while time.time() < deadline:
        hit = find_text(win, names, exact=exact)
        if hit:
            return hit
        time.sleep(0.6)
    return None


def wait_page(win, page_names, timeout=25.0):
    if isinstance(page_names, str):
        page_names = [page_names]
    deadline = time.time() + timeout
    while time.time() < deadline:
        if page_name(win) in page_names:
            return True
        time.sleep(0.6)
    return False


def dump_page(win, path=None):
    active = active_page(win)
    winr = window_rect_of(win)
    rows = []
    for ctrl, depth in iter_nodes(win, active):
        r = rect_of(ctrl)
        if r is None or winr is None:
            continue
        if r.right <= winr.left or r.left >= winr.right or r.bottom <= winr.top or r.top >= winr.bottom:
            continue
        name = _name(ctrl)
        if not name:
            continue
        try:
            if ctrl.IsOffscreen:
                continue
        except Exception:
            pass
        rows.append((name, ctrl.ControlTypeName, depth, r))
    rows.sort(key=lambda x: (x[3].top, x[3].left))
    if path is not None:
        with Path(path).open("w", encoding="utf-8") as f:
            for name, ctype, depth, rr in rows:
                f.write(f"{ctype:14s} depth={depth:2d} rect={rr.left},{rr.top},{rr.right},{rr.bottom} name={name!r}\n")
    return rows


def read_points(win, rows=None):
    if rows is None:
        rows = dump_page(win)
    label = None
    for name, ctype, depth, r in rows:
        if name in ("可用积分", "我的积分", "积分余额"):
            label = r
            break
    if label is None:
        return None
    best = None
    for name, ctype, depth, r in rows:
        if re.fullmatch(r"\d{1,6}", name):
            dx = abs((r.left + r.right) / 2 - (label.left + label.right) / 2)
            dy = abs(r.top - label.top)
            if dx < 240 and dy < 150 and (best is None or dy < best[0]):
                best = (dy, int(name))
    return best[1] if best else None


# ---------------------------------------------------------------- 签到状态

def today_cell(win, today_label="今天"):
    """返回 (状态class, 格子rect, 标签文本)，找不到返回 (None, None, None)"""
    active = active_page(win)
    if active is None:
        return None, None, None
    target = None
    for ctrl, depth in iter_nodes(win, active):
        if _name(ctrl) == today_label:
            target = ctrl
            break
    if target is None:
        return None, None, None
    try:
        label = target.GetParentControl()
        container = label.GetParentControl()
        kids = _children(container)
        idx = None
        for i, k in enumerate(kids):
            try:
                if k == label or (_aid(k) == _aid(label) and _name(k) == _name(label) and rect_of(k) == rect_of(label)):
                    idx = i
                    break
            except Exception:
                continue
        if idx is None and kids:
            # 退化：按位置找上一个矩形重叠的格子
            lr = rect_of(label)
            for i, k in enumerate(kids):
                kr = rect_of(k)
                if lr and kr and kr.bottom <= lr.top + 2 and kr.bottom >= lr.top - 60:
                    idx = i
                    break
        cell = kids[idx - 1] if idx and idx > 0 else None
        state = None
        cellrect = None
        if cell is not None:
            try:
                state = cell.ClassName or None
            except Exception:
                state = None
            cellrect = rect_of(cell)
        return state, cellrect, _name(target)
    except Exception:
        return None, None, None


def sign_state_text(rows):
    """从页面文本里判断是否有“已签到/明日再来”等提示"""
    joined = " | ".join(n for n, t, d, r in rows)
    return joined


# ---------------------------------------------------------------- 导航

def go_back(win, hwnd) -> None:
    """点小程序导航栏左上角返回箭头"""
    r = window_rect_of(win)
    if r is None:
        return
    click_point(r.left + 22, r.top + 32)


def ensure_mine_page(win, hwnd, nav) -> None:
    """确保处于“我的”页"""
    rows = dump_page(win)
    if nav["mine_page_marker"] in [n for n, *_ in rows]:
        log("已在“我的”页")
        return
    for attempt in range(1, 5):
        hit = find_text(win, [nav["tab_mine"]], exact=True)
        if hit:
            depth, ctrl, rect, name = hit
            require_front(hwnd)
            click_point((rect.left + rect.right) // 2, (rect.top + rect.bottom) // 2)
            log(f"点击底部 Tab「{name}」")
            if wait_text(win, [nav["mine_page_marker"]], timeout=15):
                return
        else:
            log(f"未找到「{nav['tab_mine']}」，尝试返回上一页 ({attempt}/4)", "WARN")
            go_back(win, hwnd)
            time.sleep(2.5)
    raise RuntimeError("无法进入“我的”页")


def click_until_page(win, hwnd, hit, target_pages, label, timeout_each=7.0):
    """对同一个入口尝试多种点击位置，直到页面切换成功"""
    depth, ctrl, rect, name = hit
    cx, cy = (rect.left + rect.right) // 2, (rect.top + rect.bottom) // 2
    pts = [(cx, cy), (cx, cy + 16), (cx, cy + 32), (cx, cy + 48), (cx, cy - 12)]
    # 追加父容器中心（卡片整体往往才是可点区域）
    p = ctrl
    for _ in range(3):
        try:
            p = p.GetParentControl()
        except Exception:
            break
        if p is None:
            break
        pr = rect_of(p)
        cr = rect_of(ctrl)
        if pr is None or cr is None:
            continue
        area_p = (pr.right - pr.left) * (pr.bottom - pr.top)
        area_c = (cr.right - cr.left) * (cr.bottom - cr.top)
        if area_c and 2 < area_p / area_c < 400:
            pts.append(((pr.left + pr.right) // 2, (pr.top + pr.bottom) // 2))
    for i, (x, y) in enumerate(pts, 1):
        require_front(hwnd)
        click_point(x, y)
        log(f"点击「{label}」尝试{i} @({x},{y})")
        if wait_page(win, target_pages, timeout=timeout_each):
            return True
    return False


def open_points_page(win, hwnd, nav) -> None:
    """从“我的”页进入“积分商城”页"""
    if page_name(win) == nav["points_page"]:
        log(f"已在「{nav['points_page']}」页")
        return
    hit = wait_text(win, [nav["points_entry"]], timeout=20)
    if not hit:
        raise RuntimeError("未找到「可用积分」入口")
    if not click_until_page(win, hwnd, hit, nav["points_page"], nav["points_entry"]):
        raise RuntimeError("点击「可用积分」后未进入积分商城页")


def open_sign_page(win, hwnd, nav) -> None:
    """从积分商城逐级进入“签到”页：签到赚积分 -> 成长乐园 -> 每日签到"""
    page = page_name(win)
    if page == nav["sign_page"]:
        log(f"已在「{nav['sign_page']}」页")
        return
    if page == nav["points_page"]:
        hit = wait_text(win, [nav["sign_entry"]], timeout=20)
        if not hit:
            raise RuntimeError("未找到「签到赚积分」入口")
        if not click_until_page(win, hwnd, hit, [nav["play_page"], nav["sign_page"]], nav["sign_entry"]):
            raise RuntimeError("点击「签到赚积分」后未进入成长乐园页")
    if page_name(win) == nav["play_page"]:
        hit = wait_text(win, [nav["sign_module"]], timeout=25)
        if not hit:
            raise RuntimeError("成长乐园页未找到「每日签到」模块")
        if not click_until_page(win, hwnd, hit, nav["sign_page"], nav["sign_module"]):
            raise RuntimeError("未进入签到页")
        return
    raise RuntimeError(f"当前页面为 {page}，无法进入签到页")


# ---------------------------------------------------------------- 主流程

def do_sign(win, hwnd, nav) -> int:
    # 等待签到页日历渲染完成（刚进入时内容是异步加载的）
    state, cellrect, label = None, None, None
    deadline = time.time() + 30
    while time.time() < deadline:
        state, cellrect, label = today_cell(win, nav["today_label"])
        if state is not None:
            break
        time.sleep(1.0)
    log(f"签到页今天格子状态: {state!r} rect={cellrect}")
    if state == "success":
        log("今天已签到（日历今日格为 success）")
        return EXIT_ALREADY
    rows = dump_page(win)
    joined = sign_state_text(rows)
    if "明日再来" in joined or "今日已签到" in joined:
        log("页面提示今日已签到")
        return EXIT_ALREADY

    # 未签到 -> 点击今天格子；失败再尝试页面上的签到按钮
    attempts = []
    if cellrect is not None:
        cx, cy = (cellrect.left + cellrect.right) // 2, (cellrect.top + cellrect.bottom) // 2
        attempts += [(cx, cy), (cx, cy + 12), (cx, cellrect.bottom - 8)]
    require_front(hwnd)
    for i, (x, y) in enumerate(attempts, 1):
        click_point(x, y)
        log(f"点击今日格子 ({x},{y}) 尝试 {i}")
        for _ in range(20):
            time.sleep(0.8)
            state, cellrect, _ = today_cell(win, nav["today_label"])
            if state == "success":
                log("今日格子变为 success，签到成功")
                return EXIT_OK
            rows = dump_page(win)
            joined = sign_state_text(rows)
            if any(m in joined for m in ("签到成功", "签到完成", "明日再来", "今日已签到")):
                log("检测到签到成功提示")
                return EXIT_OK
    # 兜底：找签到按钮文本（排除导航标题）
    btn = None
    for cand in ("立即签到", "签到领积分", "去签到", "点击签到"):
        hit = find_text(win, [cand], exact=True)
        if hit:
            btn = hit
            break
    if btn:
        depth, ctrl, rect, name = btn
        require_front(hwnd)
        click_point((rect.left + rect.right) // 2, (rect.top + rect.bottom) // 2)
        log(f"点击签到按钮「{name}」")
        for _ in range(20):
            time.sleep(0.8)
            state, _, _ = today_cell(win, nav["today_label"])
            if state == "success":
                return EXIT_OK
    log("签到未成功，请查看 .temp/sign_page_after.txt", "WARN")
    dump_page(win, TEMP_DIR / "sign_page_after.txt")
    return EXIT_FAIL


def window_info(hwnd: int) -> str:
    """窗口状态描述，便于日志定位问题"""
    if not hwnd:
        return "none"
    try:
        buf = ctypes.create_unicode_buffer(512)
        u32.GetWindowTextW(hwnd, buf, 512)
        title = buf.value
        u32.GetClassNameW(hwnd, buf, 512)
        cls = buf.value
        r = win_rect(hwnd)
        return (f"{cls!r} {title!r} rect=({r.left},{r.top},{r.right},{r.bottom}) "
                f"vis={bool(u32.IsWindowVisible(hwnd))} cloaked={is_cloaked(hwnd)} iconic={bool(u32.IsIconic(hwnd))}")
    except Exception:
        return "?"


def run(cfg, do_open_only=False) -> int:
    nav = cfg["nav"]
    prev_fg = u32.GetForegroundWindow()
    try:
        log(f"环境: 锁定={input_desktop_locked()} 前台={window_info(prev_fg)} 进程={proc_context()}")
        if input_desktop_locked():
            raise RuntimeError("屏幕已锁定（或处于 UAC 安全桌面），无法进行界面操作，请解锁后重试")
        if wechat_login_window():
            raise RuntimeError("微信处于未登录（扫码）界面：请先用手机扫码登录微信，再重新运行")
        hwnd, opened = ensure_miniprogram(cfg)
        log(f"小程序窗口 hwnd=0x{hwnd:08X}（本次新打开={opened}）")
        require_front(hwnd)
        set_topmost(hwnd, True)  # 操作期间置顶，避免被其他置顶窗口遮挡导致点击/截图落空
        if do_open_only:
            log("仅打开模式，结束")
            return EXIT_OK

        win = auto.ControlFromHandle(hwnd)
        time.sleep(2.0)
        log(f"当前页面: {page_name(win)}")

        if page_name(win) != nav["sign_page"]:
            ensure_mine_page(win, hwnd, nav)
            open_points_page(win, hwnd, nav)
            open_sign_page(win, hwnd, nav)
        log(f"已到达签到页: {page_name(win)}")
        code = do_sign(win, hwnd, nav)
        rows = dump_page(win, TEMP_DIR / "sign_page_after.txt")
        log(f"签到页文本摘要: {' | '.join(n for n, *_ in rows)[:200]}")
        return code
    finally:
        try:
            set_topmost(hwnd, False)
        except Exception:
            pass
        # 归还前台，避免把用户正在用的窗口抢走后不还
        if prev_fg and prev_fg != u32.GetForegroundWindow() and u32.IsWindow(prev_fg):
            try:
                u32.SetForegroundWindow(prev_fg)
            except Exception:
                pass


def doctor(cfg) -> int:
    hwnd = miniprogram_window(cfg)
    if not hwnd:
        print("宜家小程序窗口未打开。可先执行: python ikea_checkin.py --open")
        return EXIT_FAIL
    bring_to_front(hwnd)
    win = auto.ControlFromHandle(hwnd)
    r = win_rect(hwnd)
    print(f"窗口 hwnd=0x{hwnd:08X} rect=({r.left},{r.top},{r.right},{r.bottom})")
    print(f"当前页面: {page_name(win)}")
    state, cellrect, label = today_cell(win, cfg["nav"]["today_label"])
    print(f"今日格子状态: {state!r} rect={cellrect}")
    rows = dump_page(win, TEMP_DIR / "page_dump.txt")
    print(f"可见文本节点 {len(rows)} 个 -> {TEMP_DIR / 'page_dump.txt'}")
    for name, ctype, depth, rr in rows[:60]:
        print(f"  {ctype:14s} ({rr.left},{rr.top}) {name[:36]!r}")
    return EXIT_OK


def main() -> int:
    global _verbose
    ap = argparse.ArgumentParser(description="宜家家居小程序每日自动签到")
    ap.add_argument("--verbose", action="store_true", help="输出详细日志")
    ap.add_argument("--open", action="store_true", help="仅打开小程序")
    ap.add_argument("--doctor", action="store_true", help="诊断当前页面结构")
    ap.add_argument("--auto", action="store_true", help="定时任务模式")
    args = ap.parse_args()
    _verbose = args.verbose

    status, detail = "failed", ""
    try:
        cfg_path = BASE / "config.json"
        if not cfg_path.exists():
            log(f"找不到配置文件: {cfg_path}（请确认 config.json 与程序放在同一目录）", "ERROR")
            return EXIT_FAIL
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        auto.SetGlobalSearchTimeout(2.0)

        if args.doctor:
            return doctor(cfg)
        code = run(cfg, do_open_only=args.open)
        status = {EXIT_OK: "success", EXIT_ALREADY: "already_signed"}.get(code, "failed")
        detail = _log_lines[-1] if _log_lines else ""
        return code
    except Exception as e:
        log(f"执行失败: {e}", "ERROR")
        detail = str(e)
        return EXIT_FAIL
    finally:
        flush_log(status, detail)


if __name__ == "__main__":
    sys.exit(main())
