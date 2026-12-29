#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""宜家小程序签到助手 - 图形界面

把项目的全部常用操作集中到一个窗口：
  - 立即签到 / 只打开小程序 / 页面诊断
  - Windows 计划任务：安装(可改时间) / 删除 / 查看状态
  - 运行日志实时输出、最近签到结果、打开日志与调试目录
  - config.json 在线编辑

用法:
    python gui.py            # 打开图形界面
    python gui.py --auto     # 无界面执行一次签到（计划任务/命令行调用）
    打包后: IKEA-Checkin.exe [--auto]
"""
from __future__ import annotations

import ctypes
import json
import os
import queue
import re
import subprocess
import sys
import threading
import tkinter as tk
from datetime import datetime
from pathlib import Path
from tkinter import messagebox, scrolledtext, ttk

try:
    import ikea_checkin as ck
except Exception as e:  # 依赖缺失时给出可读提示
    try:
        import tkinter as _tk
        from tkinter import messagebox as _mb

        _r = _tk.Tk()
        _r.withdraw()
        _mb.showerror("启动失败", f"导入主程序失败：{e}\n请先执行: python -m pip install uiautomation pillow")
        _r.destroy()
    except Exception:
        pass
    raise

APP_TITLE = "宜家小程序签到助手"
TASK_NAME = "IKEA_Impulse_Checkin"
CONFIG_PATH = ck.BASE / "config.json"
LOG_Q: "queue.Queue[str]" = queue.Queue()
DONE_TOKEN = "__DONE__"

STATUS_TEXT = {0: "签到成功", 2: "今日已签到", 1: "失败（详见日志）"}


# ---------------------------------------------------------------- 日志与运行

def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def run_in_thread(fn, *args):
    threading.Thread(target=fn, args=args, daemon=True).start()


def _checkin_worker(mode: str) -> None:
    """在工作线程里调用主程序逻辑，日志同时进 GUI 与日志文件"""
    try:
        ctypes.windll.ole32.CoInitialize(None)  # UIA 需要 COM
    except Exception:
        pass
    ck._log_lines.clear()
    ck._verbose = True

    def hook(msg, level="INFO"):
        line = f"{_now()} [{level}] {msg}"
        ck._log_lines.append(line)
        LOG_Q.put(line)

    ck.log = hook
    status, detail = "failed", ""
    try:
        cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        ck.auto.SetGlobalSearchTimeout(2.0)
        if mode == "doctor":
            for line in _doctor_text(cfg).splitlines():
                LOG_Q.put(line)
            return
        code = ck.run(cfg, do_open_only=(mode == "open"))
        status = {ck.EXIT_OK: "success", ck.EXIT_ALREADY: "already_signed"}.get(code, "failed")
        LOG_Q.put(f"结束：{STATUS_TEXT.get(code, code)}")
    except Exception as e:
        hook(f"执行失败: {e}", "ERROR")
        detail = str(e)
    finally:
        ck.flush_log(status, detail)
        LOG_Q.put(DONE_TOKEN)


def _doctor_text(cfg) -> str:
    hwnd = ck.miniprogram_window(cfg)
    if not hwnd:
        return "诊断：宜家小程序窗口未打开。可先点「只打开小程序」再诊断。"
    ck.bring_to_front(hwnd)
    win = ck.auto.ControlFromHandle(hwnd)
    state, cellrect, label = ck.today_cell(win, cfg["nav"]["today_label"])
    rows = ck.dump_page(win, ck.TEMP_DIR / "page_dump.txt")
    out = [
        f"诊断完成：窗口 hwnd=0x{hwnd:08X}，当前页面: {ck.page_name(win)}",
        f"今天格子状态: {state!r}（success=已签到）",
        f"可见文本节点 {len(rows)} 个，已保存到 {ck.TEMP_DIR / 'page_dump.txt'}",
    ]
    out += [f"  {n[:44]!r}" for n, *_ in rows[:40]]
    return "\n".join(out)


# ---------------------------------------------------------------- 计划任务（PowerShell）

def _ps_quote(s) -> str:
    return "'" + str(s).replace("'", "''") + "'"


def _ps_run(script: str) -> str:
    p = subprocess.run(
        ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", script],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        cwd=str(ck.BASE),
    )
    return ((p.stdout or "") + (p.stderr or "")).strip()


def ps_install_script(time_str: str) -> str:
    """生成“提权安装计划任务”的 PowerShell 脚本（必须 RunLevel Highest：
    管理员窗口在前台时 UIPI 会拦掉普通权限进程的全部模拟输入）"""
    if getattr(sys, "frozen", False):
        exe = Path(sys.executable).resolve()
        argument = "--auto"
    else:
        pydir = Path(sys.executable).resolve().parent
        pythonw = pydir / "pythonw.exe"
        exe = pythonw if pythonw.exists() else Path(sys.executable).resolve()
        argument = f'"{ck.BASE / "ikea_checkin.py"}" --auto'
    action = (
        f"New-ScheduledTaskAction -Execute {_ps_quote(exe)} "
        f"-Argument {_ps_quote(argument)} -WorkingDirectory {_ps_quote(ck.BASE)}"
    )
    return f"""
$ErrorActionPreference = 'Stop'
$act = {action}
$trg = New-ScheduledTaskTrigger -Daily -At '{time_str}'
$set = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable -ExecutionTimeLimit (New-TimeSpan -Hours 1)
$pr = New-ScheduledTaskPrincipal -UserId $env:USERNAME -LogonType Interactive -RunLevel Highest
Register-ScheduledTask -TaskName '{TASK_NAME}' -Action $act -Trigger $trg -Settings $set -Principal $pr -Force | Out-Null
Write-Output ('Installed: daily at ' + '{time_str}' + '  RunLevel: Highest')
Get-ScheduledTask -TaskName '{TASK_NAME}' | Get-ScheduledTaskInfo | Format-List TaskName,NextRunTime,LastRunTime,LastTaskResult
""".strip()


def run_ps_elevated(script: str) -> str:
    """把脚本写入临时 .ps1 并以管理员权限执行（会弹 UAC 提示）"""
    tmp = ck.TEMP_DIR / "gui_task.ps1"
    ck.TEMP_DIR.mkdir(exist_ok=True)
    tmp.write_text(script, encoding="ascii", errors="replace")
    launcher = (
        "$p = Start-Process powershell -Verb RunAs -ArgumentList "
        f"'-NoProfile','-ExecutionPolicy','Bypass','-File','{tmp}' -Wait -PassThru; "
        "Write-Output ('ElevatedExit: ' + $p.ExitCode)"
    )
    return _ps_run(launcher)


PS_STATUS = f"""
$t = Get-ScheduledTask -TaskName '{TASK_NAME}' -ErrorAction SilentlyContinue
if ($t) {{
  Write-Output ('State: ' + $t.State)
  $t | Get-ScheduledTaskInfo | Format-List TaskName,NextRunTime,LastRunTime,LastTaskResult
}} else {{
  Write-Output 'NOT_INSTALLED'
}}
""".strip()

PS_REMOVE = f"""
$t = Get-ScheduledTask -TaskName '{TASK_NAME}' -ErrorAction SilentlyContinue
if ($t) {{
  Unregister-ScheduledTask -TaskName '{TASK_NAME}' -Confirm:$false
  Write-Output 'Removed.'
}} else {{
  Write-Output 'Task does not exist.'
}}
""".strip()


def _task_worker(script: str, ok_msg: str, elevated: bool = False) -> None:
    out = run_ps_elevated(script) if elevated else _ps_run(script)
    LOG_Q.put(out or "(无输出；若安装失败请确认已点击 UAC 提示中的“是”)")
    if ok_msg:
        LOG_Q.put(ok_msg)
    LOG_Q.put(DONE_TOKEN)


# ---------------------------------------------------------------- GUI

class App:
    def __init__(self) -> None:
        self.root = tk.Tk()
        self.root.title(APP_TITLE)
        self.root.geometry("780x580")
        self.root.minsize(680, 480)
        self.busy = False
        self._build()
        self.refresh_status()
        self.root.after(150, self._poll)

    # ---------------- 界面搭建 ----------------

    def _build(self) -> None:
        pad = {"padx": 8, "pady": 6}
        nb = ttk.Notebook(self.root)
        nb.pack(fill="both", expand=True, padx=6, pady=6)

        # Tab 1: 签到
        f1 = ttk.Frame(nb)
        nb.add(f1, text=" 签到 ")
        top = ttk.Frame(f1)
        top.pack(fill="x", **pad)
        self.btn_checkin = ttk.Button(top, text="立即签到", command=self.on_checkin)
        self.btn_checkin.pack(side="left", padx=(0, 6))
        self.btn_open = ttk.Button(top, text="只打开小程序", command=self.on_open)
        self.btn_open.pack(side="left", padx=(0, 6))
        self.btn_doctor = ttk.Button(top, text="诊断页面", command=self.on_doctor)
        self.btn_doctor.pack(side="left", padx=(0, 6))
        ttk.Button(top, text="打开日志文件夹", command=lambda: self.open_dir(ck.LOG_DIR)).pack(side="right")

        st = ttk.Frame(f1)
        st.pack(fill="x", **pad)
        ttk.Label(st, text="最近一次结果：").pack(side="left")
        self.status_var = tk.StringVar(value="（暂无记录）")
        ttk.Label(st, textvariable=self.status_var, font=("", 10, "bold")).pack(side="left")
        ttk.Button(st, text="刷新", command=self.refresh_status).pack(side="right")
        ttk.Label(
            f1,
            text="提示：签到过程会移动鼠标点击，运行期间请勿操作电脑；需要电脑解锁、微信保持登录。",
            wraplength=720,
        ).pack(fill="x", padx=8)

        self.log_box = scrolledtext.ScrolledText(f1, height=18, state="disabled", font=("Consolas", 9))
        self.log_box.pack(fill="both", expand=True, **pad)

        # Tab 2: 计划任务
        f2 = ttk.Frame(nb)
        nb.add(f2, text=" 计划任务 ")
        row1 = ttk.Frame(f2)
        row1.pack(fill="x", **pad)
        ttk.Label(row1, text="每天签到时间：").pack(side="left")
        self.time_var = tk.StringVar(value="11:00")
        ttk.Entry(row1, textvariable=self.time_var, width=8).pack(side="left", padx=(0, 6))
        self.btn_install = ttk.Button(row1, text="安装 / 更新任务", command=self.on_install_task)
        self.btn_install.pack(side="left", padx=(0, 6))
        self.btn_remove = ttk.Button(row1, text="删除任务", command=self.on_remove_task)
        self.btn_remove.pack(side="left", padx=(0, 6))
        self.btn_taskstat = ttk.Button(row1, text="查看任务状态", command=self.on_task_status)
        self.btn_taskstat.pack(side="left")
        ttk.Label(
            f2,
            text="说明：任务名 IKEA_Impulse_Checkin；允许电池供电运行，错过时间点（关机/未解锁）会在条件满足后自动补跑一次。",
            wraplength=720,
        ).pack(fill="x", padx=8)
        self.task_box = scrolledtext.ScrolledText(f2, height=16, state="disabled", font=("Consolas", 9))
        self.task_box.pack(fill="both", expand=True, **pad)

        # Tab 3: 配置
        f3 = ttk.Frame(nb)
        nb.add(f3, text=" 配置 ")
        row3 = ttk.Frame(f3)
        row3.pack(fill="x", **pad)
        ttk.Button(row3, text="保存配置", command=self.on_save_config).pack(side="left", padx=(0, 6))
        ttk.Button(row3, text="重新加载", command=self.load_config).pack(side="left")
        ttk.Label(
            f3,
            text="config.json：各页面入口文字与页面名。小程序改版导致签到失败时，先跑「诊断页面」，再按页面实际文字修改这里即可适配。",
            wraplength=720,
        ).pack(fill="x", padx=8)
        self.cfg_box = scrolledtext.ScrolledText(f3, height=22, font=("Consolas", 9))
        self.cfg_box.pack(fill="both", expand=True, **pad)
        self.load_config()

    # ---------------- 通用 ----------------

    def append_log(self, text: str) -> None:
        for box in (self.log_box, self.task_box):
            box.configure(state="normal")
            box.insert("end", text + "\n")
            box.see("end")
            box.configure(state="disabled")

    def _poll(self) -> None:
        try:
            while True:
                line = LOG_Q.get_nowait()
                if line == DONE_TOKEN:
                    self.busy = False
                    for b in (self.btn_checkin, self.btn_open, self.btn_doctor,
                              self.btn_install, self.btn_remove, self.btn_taskstat):
                        b.state(["!disabled"])
                    self.refresh_status()
                else:
                    self.append_log(line)
        except queue.Empty:
            pass
        self.root.after(150, self._poll)

    def _start(self, target, *args, tip: str) -> None:
        if self.busy:
            messagebox.showinfo(APP_TITLE, "有任务正在运行，请稍候…")
            return
        self.busy = True
        for b in (self.btn_checkin, self.btn_open, self.btn_doctor,
                  self.btn_install, self.btn_remove, self.btn_taskstat):
            b.state(["disabled"])
        if tip:
            self.append_log(tip)
        run_in_thread(target, *args)

    def open_dir(self, path: Path) -> None:
        path.mkdir(exist_ok=True)
        os.startfile(str(path))

    # ---------------- 签到相关 ----------------

    def on_checkin(self) -> None:
        self._start(_checkin_worker, "checkin",
                    tip=f"== {_now()} 开始签到，过程约 1~2 分钟 ==")

    def on_open(self) -> None:
        self._start(_checkin_worker, "open", tip=f"== {_now()} 打开宜家小程序 ==")

    def on_doctor(self) -> None:
        self._start(_checkin_worker, "doctor", tip=f"== {_now()} 诊断当前页面 ==")

    def refresh_status(self) -> None:
        try:
            data = json.loads((ck.LOG_DIR / "last_result.json").read_text(encoding="utf-8"))
            m = {"success": "成功", "already_signed": "今日已签到", "failed": "失败"}
            self.status_var.set(f"{data.get('time', '?')}  {m.get(data.get('status'), data.get('status'))}"
                                + (f"（{data['detail']}）" if data.get("detail") else ""))
        except Exception:
            self.status_var.set("（暂无记录）")

    # ---------------- 计划任务 ----------------

    def on_install_task(self) -> None:
        t = self.time_var.get().strip()
        if not re.fullmatch(r"\d{1,2}:\d{2}", t):
            messagebox.showwarning(APP_TITLE, "时间格式应为 HH:MM，例如 09:30")
            return
        self._start(_task_worker, ps_install_script(t), "", True,
                    tip=f"== {_now()} 安装计划任务（每天 {t}，会弹 UAC 提示，请点“是”） ==")

    def on_remove_task(self) -> None:
        self._start(_task_worker, PS_REMOVE, "", tip=f"== {_now()} 删除计划任务 ==")

    def on_task_status(self) -> None:
        self._start(_task_worker, PS_STATUS, "", tip=f"== {_now()} 查询计划任务状态 ==")

    # ---------------- 配置 ----------------

    def load_config(self) -> None:
        self.cfg_box.delete("1.0", "end")
        try:
            self.cfg_box.insert("1.0", CONFIG_PATH.read_text(encoding="utf-8"))
        except Exception as e:
            messagebox.showerror(APP_TITLE, f"读取 config.json 失败：{e}")

    def on_save_config(self) -> None:
        text = self.cfg_box.get("1.0", "end")
        try:
            data = json.loads(text)
            if not isinstance(data, dict) or "nav" not in data:
                raise ValueError("缺少 nav 配置段")
            CONFIG_PATH.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            messagebox.showinfo(APP_TITLE, "配置已保存，下次签到生效。")
        except Exception as e:
            messagebox.showerror(APP_TITLE, f"配置无效，未保存：{e}")

    def run(self) -> None:
        self.root.mainloop()


def main() -> int:
    if "--auto" in sys.argv[1:]:  # 计划任务/无界面模式，复用主程序逻辑
        try:
            return ck.main()
        except SystemExit as e:  # argparse 参数错误等
            return e.code if isinstance(e.code, int) else 1
        except Exception as e:  # 兜底：保证异常也写入日志，而不是弹窗挂住计划任务
            ck._log_lines.append(f"{_now()} [ERROR] --auto 运行异常: {e}")
            ck.flush_log("failed", str(e))
            return 1
    App().run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
