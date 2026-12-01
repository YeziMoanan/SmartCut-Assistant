"""自主剪辑对话框和命令行共用的正式工作流入口。"""
import argparse
import os
import re
import subprocess
import sys

from memory_config import app_home
from media_tools import resolve_tools

BASE = app_home()


def _safe_stdout():
    """打包版（--windowed）里 sys.stdout / sys.stderr 是 None，print 会直接抛错。

    开发环境有控制台，这里什么都不做。
    """
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8")


def _redirect_log(path):
    """把日志写进文件：界面（客户端窗口）按行读它显示进度。

    用 buffering=1（行缓冲）保证界面能及时看到，不会等进程退出才刷出来。
    """
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    handle = open(path, "w", encoding="utf-8", buffering=1)
    sys.stdout = handle
    sys.stderr = handle
    return handle


def duration_of(path):
    probe = subprocess.run([resolve_tools().ffprobe, "-v", "error", "-show_entries",
                            "format=duration", "-of", "default=nw=1:nk=1", path],
                           capture_output=True, text=True, check=True)
    return float(probe.stdout.strip())


def ask(llm, system, user, max_tokens=300):
    return llm.chat(system, user, max_tokens=max_tokens) or ""


def _polish_subs(llm, segs, batch=40):
    """让模型逐句修正转写错字，再拿它的文字做字幕。

    子枫 2026-11-24：
        「新模型的文字输出能力更强了，用这个文字输出做字幕。」

    转写负责时间轴和原始文字；模型只做保守纠错，不再自由重写：
    给它「编号|转写文本」，要求保持行数、只回「编号|修正文本」。
    对不上号、疑似改写或低置信的结果一律退回原文，时间戳始终不变。
    """
    if not segs:
        return segs
    fixed = {}
    changed = 0
    # 复用正式字幕校对的防改写规则：邻句只供理解，真正写回仍只接受
    # 已知术语误写或单字级修正。时间戳从始至终不交给模型修改。
    try:
        import proofread as _proof
        _table, _wrong_set, _kb_all = _proof.load_resources()
        known_pairs = _proof.known_pairs_from_table(_table)
    except Exception:  # noqa: BLE001
        _proof, known_pairs = None, []
    for start in range(0, len(segs), batch):
        part = segs[start:start + batch]
        lines = ["%d|%s" % (start + i + 1, text)
                 for i, (_a, _b, text) in enumerate(part)]
        before = [text for _a, _b, text in segs[max(0, start - 2):start]]
        after_at = start + len(part)
        after = [text for _a, _b, text in segs[after_at:after_at + 2]]
        context = ""
        if before:
            context += "只读上文（不要输出）：\n" + "\n".join(before) + "\n"
        if after:
            context += "只读下文（不要输出）：\n" + "\n".join(after) + "\n"
        prompt = (
            "下面是从视频里转写的台词，可能有错别字（尤其是游戏术语、人名、"
            "物品名）。请逐行修正错别字，保持意思不变。\n"
            "要求：\n"
            "1. 行数、顺序都不变，不合并、不拆句、不删减；\n"
            "2. 只输出「编号|修正后的文字」，一行一条；\n"
            "3. 不要任何解释、不要 Markdown。\n\n"
            + context + "待校对（只输出这些编号）：\n" + "\n".join(lines))
        answer = ask(llm, "你是字幕校对员，只按格式输出。", prompt,
                     max_tokens=min(2000, 80 + len(part) * 40))
        for line in (answer or "").splitlines():
            match = re.match(r"^\s*(\d+)\s*[|｜]\s*(.+?)\s*$", line)
            if not match:
                continue
            index = int(match.group(1))
            if 1 <= index <= len(segs):
                fixed[index] = match.group(2)
    out = []
    for index, (a, b, text) in enumerate(segs, 1):
        new = fixed.get(index, "").strip()
        if new and new != text and _proof is not None:
            if _proof.accept_correction(text, new, known_pairs):
                changed += 1
                text = new
        out.append((a, b, text))
    print("    字幕文字：模型校对 %d 句，改动 %d 句" % (len(segs), changed))
    return out


def run_role_workflow(path, track=None, target=None, burn_subs=False,
                      use_bgm=False, loud=True, out_dir=None, result_path=None):
    """Compatibility adapter from the old dialog to the safe full workflow."""
    import autopilot

    import audio_selection
    picked = audio_selection.configured(track, home=BASE)
    total = duration_of(path)
    if target and total > 0:
        import cut_strength
        ratio = cut_strength.normalize_ratio(float(target) / total)
        level = cut_strength.level_for_ratio(ratio)
        print("目标 %.0f 秒 → 保留 %.0f%% 有效内容；剧情完整性和听觉边界优先"
              % (float(target), ratio * 100.0))
    else:
        ratio = None
        level = "medium"
    stage_map = {"①": 1, "②": 2, "③": 3, "④": 4,
                 "⑤": 5, "⑥": 5, "⑦": 5, "⑧": 6}
    shown = set()

    def log(message):
        text = str(message)
        marker = text.lstrip()[:1]
        stage = stage_map.get(marker)
        if stage and stage not in shown:
            shown.add(stage)
            print("[%d/6] %s" % (stage, text))
        else:
            print(text)

    print("[1/6] 进入正式时间轴工作流…")
    try:
        result = autopilot.run_one(
            path, level=level, mode="gameplay", use_bgm=bool(use_bgm),
            tracks=list(picked) if picked else None, output_dir=out_dir,
            burn_subs=bool(burn_subs), loudness_norm=bool(loud),
            on_log=log, model_editor=True, keep_ratio=ratio)
    except Exception as exc:  # noqa: BLE001
        print("正式工作流失败：%s" % exc)
        return 1
    record = {
        "source": os.path.abspath(path), "out": result.get("out"),
        "total": total, "kept": round(float(result.get("minutes") or 0.0)
                                         * 60.0, 3),
        "burn_subs": bool(burn_subs), "bgm": bool(use_bgm),
        "loud": bool(loud), "workflow": "full_auto_roles",
        "model_editor": True, "director_passed": result.get("director_passed"),
        "rendered_review_passed": result.get("rendered_review_passed"),
        "task_id": result.get("task_id"), "result": result,
    }
    from state_store import atomic_write_json
    atomic_write_json(result_path or os.path.join(BASE, "data", "autoedit_last.json"), record)
    print("[6/6] 完成：%s" % (record.get("out") or ""))
    return 0


def main(argv=None):
    _safe_stdout()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source")
    parser.add_argument("--track", type=int, help="源音轨序号（兼容旧入口，从 0 起）；省略沿用设置")
    parser.add_argument("--target", type=float)
    parser.add_argument("--log")
    parser.add_argument("--result", help="本次任务独立的结果文件")
    parser.add_argument("--outdir", default=os.path.join(BASE, "data"))
    for flag in ("burn-subs", "bgm", "loud"):
        parser.add_argument("--" + flag, action="store_true")
    args = parser.parse_args(argv)
    if args.log:
        _redirect_log(args.log)
    if not os.path.isfile(args.source):
        print("找不到素材：%s" % args.source)
        return 2
    try:
        os.makedirs(args.outdir, exist_ok=True)
        return run_role_workflow(args.source, track=args.track, target=args.target,
                                 burn_subs=args.burn_subs, use_bgm=args.bgm,
                                 loud=args.loud, out_dir=args.outdir, result_path=args.result)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        print("无法完成任务：%s" % exc)
        return 1


if __name__ == "__main__":
    sys.exit(main())
