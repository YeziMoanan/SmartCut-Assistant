# -*- coding: utf-8 -*-
"""SmartCut 智能剪辑助手 · 指定目录安装器

把整套程序复制到你选的目录，然后在那个目录里建环境、装依赖、检测用户已有媒体工具、
建桌面快捷方式。装完双击桌面「SmartCut 智能剪辑助手」就能用。

用法：
    python 安装器.py                                  # 图形界面
    python 安装器.py --dir "D:\\Apps\\SmartCut" --silent
    python 安装器.py --dir "D:\\Apps\\SmartCut" --silent --no-setup   # 只复制文件

选项：
    --dir PATH      安装到哪（默认 我的文档\\SmartCut 智能剪辑助手）
    --silent        不弹界面，命令行直接装
    --no-setup      只复制文件，不建环境（排查用）
    --no-shortcut   不建桌面快捷方式
    --launch        装完直接启动
    --force         目标目录里已经有东西也照装
"""
from __future__ import annotations

import argparse
from pathlib import Path
import release_policy as policy
import os
import queue
import shutil
import subprocess
import sys
import tempfile
import threading
import time

from product_info import (FULL_FEATURE_DESIGNER_URL, ORIGINAL_CREATOR_URL,
                          PRODUCT_NAME, VERSION, credits_plain_text)

BASE = os.path.dirname(os.path.abspath(__file__))
APP_NAME = PRODUCT_NAME
PACKAGED_EXES = ("SmartCut 智能剪辑助手.exe", "智能剪辑助手.exe")

REQUIRED_PROGRAM_FILES = (
    "app_main.py", "cards_ui.py", "index.py", "autocut.py", "dedupe.py", "bgm.py",
    "media_tools.py", "state_store.py", "release_policy.py", "build_tools/release-files.json",
    "installer.py", "requirements.txt", "constraints-runtime.txt", "product_info.py",
    "README.md", "NOTICE.md", "启动SmartCut.bat", "brains/__init__.py",
    "brains/audio_brain.py", "conf/decision.json", "conf/coords_matrix.json",
    "conf/spec_manifest.json", "conf/editor_model.json",
)
def log(msg=""):
    print(msg, flush=True)


# --------------------------------------------------------------------------
# 复制文件
# --------------------------------------------------------------------------
def scan_package(src=None):
    root = Path(src or BASE)
    rules = policy.inventory(root)
    policy.check_receipt(root, rules)
    names = set(rules["files"])
    for name in names:
        policy.check_member(name, policy.read_source(root, name), rules)
    # Never copy real user settings. Fresh installs use built-in defaults.
    return sorted(names - policy.PRIVATE)


def copy_package(target, progress=log):
    files = scan_package()
    target = Path(target)
    target.mkdir(parents=True, exist_ok=True)
    # These closures reject linked parents/files that would write outside the installation.
    def destination(name):
        path = target / name
        if path.resolve() != target.resolve() / name:
            raise OSError("目标文件是链接，未写入：" + name)
        return path
    files = [n for n in files if not (
        n.startswith("conf/") and destination(n).exists() and
        n not in {"conf/spec_manifest.json", "conf/coords_matrix.json", "conf/settings.example.json"})]
    total = 0
    with tempfile.TemporaryDirectory(prefix="_安装暂存_", dir=target) as tmp:
        stage = Path(tmp)
        for rel in files:
            destination(rel)
            path = stage / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(Path(BASE) / rel, path)
            total += path.stat().st_size
        # Move old code and legacy launchers aside before activating the new source.
        retiring = [name for name in (*PACKAGED_EXES, "_internal") if (target / name).exists()]
        old = [name for name in files if (target / name).exists()] + retiring
        backup = Path(tempfile.mkdtemp(prefix="_安装备份_", dir=target)) if old else None
        moved, activated = [], []
        try:
            for name in old:
                prev = destination(name)
                dest = backup / name
                dest.parent.mkdir(parents=True, exist_ok=True)
                os.replace(prev, dest)
                moved.append(name)
            for name in files:
                dest = destination(name)
                dest.parent.mkdir(parents=True, exist_ok=True)
                os.replace(stage / name, dest)
                activated.append(name)
        except OSError:
            for name in reversed(activated):
                (target / name).unlink()
            for name in reversed(moved):
                os.replace(backup / name, target / name)
            raise
        if old:
            progress("  原有程序文件已备份：" + str(backup))
    return len(files), total


# --------------------------------------------------------------------------
# 在目标目录里跑安装器的建环境步骤
# --------------------------------------------------------------------------
def run_setup(target, extra_args=None, progress=log):
    inst = os.path.join(target, "installer.py")
    if not os.path.isfile(inst):
        progress("  [X] 目标目录里没有 installer.py，复制不完整")
        return False
    if bool(getattr(sys, "frozen", False)):
        args = [sys.executable, "--run-script", inst, "--no-launch"]
    else:
        args = [sys.executable, inst, "--no-launch"]
    args += list(extra_args or [])
    progress("  开始建环境、装依赖（首次约 3~10 分钟，需要联网）…")
    proc = subprocess.Popen(args, cwd=target, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, text=True,
                            encoding="utf-8", errors="replace",
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    tail = []
    for line in proc.stdout:
        line = line.rstrip()
        if line:
            progress("  " + line)
            tail.append(line)
            tail = tail[-40:]
    rc = proc.wait()
    if rc != 0:
        progress("  [X] 安装脚本退出码 %d" % rc)
        return False
    return True


def verify(target):
    miss = [f for f in REQUIRED_PROGRAM_FILES if not (Path(target) / f).is_file()]
    pyw = os.path.join(target, ".venv", "Scripts", "pythonw.exe")
    py = os.path.join(target, ".venv", "Scripts", "python.exe")
    return miss, (os.path.isfile(py) and os.path.isfile(pyw))


def launch_installed(target):
    args = [os.path.join(target, ".venv", "Scripts", "pythonw.exe"),
            os.path.join(target, "app_main.py")]
    subprocess.Popen(args, cwd=target)


# --------------------------------------------------------------------------
# 主流程（界面和命令行共用）
# --------------------------------------------------------------------------
def install(target, do_setup=True, no_shortcut=False, launch=False, force=False,
            no_model=False, progress=log):
    target = os.path.abspath(os.path.expanduser(target))
    missing = [f for f in REQUIRED_PROGRAM_FILES
               if not os.path.isfile(os.path.join(BASE, f))]
    if missing:
        progress("[X] 安装包不完整，缺少：%s。请重新下载完整项目。" % "、".join(missing))
        return 1
    if os.path.normcase(os.path.abspath(BASE)) == os.path.normcase(target):
        progress("[X] 安装目录不能就是当前这个目录（就地安装请运行 setup_windows.ps1）")
        return 1
    if os.path.isdir(target) and os.listdir(target) and not force:
        if os.path.isfile(os.path.join(target, "cards_ui.py")) or \
                os.path.isfile(os.path.join(target, "启动SmartCut.bat")):
            progress("[X] %s 里已经有一套程序了。\n"
                     "    要覆盖安装加 --force；要换目录请重新指定。" % target)
            return 1

    progress("%s %s" % (APP_NAME, VERSION))
    progress(credits_plain_text())
    progress("安装目录：%s" % target)
    progress("")
    progress("[1/3] 复制发行清单中的源码和资源 …")
    try:
        n, size = copy_package(target, progress=progress)
    except (OSError, ValueError, KeyError) as exc:
        progress("[X] 安装未完成：%s" % exc)
        return 1
    progress("  共 %d 个文件，%.0f MB" % (n, size / 1048576))

    if do_setup:
        progress("")
        progress("[2/3] 建运行环境 …")
        extra = []
        if no_shortcut:
            extra.append("--no-shortcut")
        if no_model:
            extra.append("--no-model")
        if not run_setup(target, extra, progress):
            progress("")
            progress("[X] 环境没装好。可以再运行一次（会接着装），或看 logs 里的日志。")
            return 1
    else:
        progress("")
        progress("[2/3] 跳过建环境（--no-setup）")

    progress("")
    progress("[3/3] 自查 …")
    miss, has_py = verify(target)
    if miss:
        progress("  [X] 缺少文件：%s" % "、".join(miss))
        return 1
    progress("  关键文件齐全；运行环境：" + ("已就绪" if has_py else "未建"))
    progress("")
    progress("=" * 58)
    progress("  安装完成：%s" % target)
    progress("  以后双击桌面「%s」，或这个目录里的 启动SmartCut.bat" % APP_NAME)
    if has_py:
        progress("  自检：%s selftest_cut.py" %
                 os.path.join(target, ".venv", "Scripts", "python.exe"))
    progress("=" * 58)
    if launch and has_py:
        launch_installed(target)
    return 0


# --------------------------------------------------------------------------
# 图形界面
# --------------------------------------------------------------------------
def gui():
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk

    default = os.path.join(os.path.expanduser("~"), "Documents", APP_NAME)

    root = tk.Tk()
    root.title(APP_NAME + " · 安装")
    root.geometry("800x570")
    root.minsize(720, 520)

    tk.Label(root, text=APP_NAME, font=("Microsoft YaHei", 16, "bold")).pack(
        anchor="w", padx=16, pady=(14, 2))
    tk.Label(root, text="选择安装目录，把整套程序装到这里（以后从这里启动）。",
             fg="#555").pack(anchor="w", padx=16)
    import webbrowser
    tk.Label(root, text="版本 %s · Copyright © 2026 瓜子神教大主教、不无聊的子枫哥" % VERSION,
             fg="#666").pack(anchor="w", padx=16, pady=(4, 0))
    for text, url in (("软件初版、创意提供：瓜子神教大主教", ORIGINAL_CREATOR_URL),
                      ("后续全功能完善、所有剪辑模型结构提供者：不无聊的子枫哥", FULL_FEATURE_DESIGNER_URL)):
        link = tk.Label(root, text=text, fg="#2464a3", cursor="hand2")
        link.pack(anchor="w", padx=16)
        link.bind("<Button-1>", lambda _event, address=url: webbrowser.open(address))
    tk.Label(root, text="AI辅助开发：DeepSeek、OpenAI Codex", fg="#666").pack(
        anchor="w", padx=16)

    row = tk.Frame(root)
    row.pack(fill="x", padx=16, pady=10)
    var = tk.StringVar(value=default)
    tk.Label(row, text="安装目录").pack(side="left")
    ent = tk.Entry(row, textvariable=var)
    ent.pack(side="left", fill="x", expand=True, padx=8)

    def browse():
        d = filedialog.askdirectory(title="选择安装目录", initialdir=var.get() or "C:\\")
        if d:
            var.set(os.path.join(d, APP_NAME) if os.path.basename(d).lower()
                    != APP_NAME else d)

    tk.Button(row, text="选择…", command=browse, width=8).pack(side="left")

    opt = tk.Frame(root)
    opt.pack(fill="x", padx=16)
    shortcut_var = tk.BooleanVar(value=True)
    launch_var = tk.BooleanVar(value=True)
    tk.Label(opt, text="媒体工具由用户提供，可在软件设置中选择。").pack(side="left")
    tk.Checkbutton(opt, text="创建桌面快捷方式",
                   variable=shortcut_var).pack(side="left", padx=12)
    tk.Checkbutton(opt, text="装完直接打开",
                   variable=launch_var).pack(side="left")

    logbox = tk.Text(root, height=16, wrap="word", state="disabled",
                     bg="#111", fg="#ddd", font=("Consolas", 9))
    logbox.pack(fill="both", expand=True, padx=16, pady=10)

    btn = tk.Button(root, text="开始安装", height=2,
                    bg="#2d7d46", fg="white", font=("Microsoft YaHei", 11, "bold"))
    btn.pack(fill="x", padx=16, pady=(0, 14))

    q = queue.Queue()

    def put(msg):
        q.put(str(msg))

    def pump():
        try:
            while True:
                msg = q.get_nowait()
                logbox.configure(state="normal")
                logbox.insert("end", msg + "\n")
                logbox.see("end")
                logbox.configure(state="disabled")
        except queue.Empty:
            pass
        root.after(120, pump)

    def start():
        target = var.get().strip()
        if not target:
            messagebox.showwarning("还没选目录", "先选一个安装目录。")
            return
        btn.configure(state="disabled", text="正在安装…")
        logbox.configure(state="normal")
        logbox.delete("1.0", "end")
        logbox.configure(state="disabled")

        def work():
            rc = install(target, do_setup=True, no_shortcut=not shortcut_var.get(),
                         launch=False, force=False, progress=put)
            put("")
            put("完成，退出码 %d" % rc)
            def done():
                btn.configure(state="normal", text="开始安装")
                if rc == 0:
                    if launch_var.get():
                        launch_installed(os.path.abspath(target))
                else:
                    messagebox.showerror("安装没完成", "看下面的日志，或再运行一次接着装。")
            root.after(0, done)

        threading.Thread(target=work, daemon=True).start()

    btn.configure(command=start)
    pump()
    root.mainloop()
    return 0


def main(argv=None):
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
    ap = argparse.ArgumentParser(description=APP_NAME + " · 指定目录安装")
    ap.add_argument("--dir", default=None, help="安装目录")
    ap.add_argument("--silent", action="store_true", help="不弹界面")
    ap.add_argument("--no-setup", action="store_true", help="只复制文件")
    ap.add_argument("--no-model", action="store_true",
                    help="不预先下载语音模型（第一次识别时再下）")
    ap.add_argument("--no-shortcut", action="store_true")
    ap.add_argument("--launch", action="store_true")
    ap.add_argument("--force", action="store_true")
    args = ap.parse_args(argv)

    if not args.silent and not args.dir:
        return gui()
    target = args.dir or os.path.join(os.path.expanduser("~"), "Documents", APP_NAME)
    return install(target, do_setup=not args.no_setup, no_shortcut=args.no_shortcut,
                   launch=args.launch, force=args.force, no_model=args.no_model)


if __name__ == "__main__":
    sys.exit(main())
