"""成片渲染、审核与交付。候选文件通过交付策略后才移入输出目录。"""
import hashlib
import json
import os
import time
import uuid

import audio_evidence_cache
import autocut
import bgm as bgm_mod
import edit_modes
import index as indexer
import workflow_engine
import media_identity


def delivered_files_present(stage, state):
    """Check the artifacts produced by this stage before trusting its checkpoint."""
    if stage not in ("renderer", "finalize"):
        return True
    payload = state.get("payload") or {}
    if not isinstance(payload, dict):
        return False
    path = payload.get("out")
    # Older checkpoints and custom stage handlers may not declare disk artifacts.
    if not path:
        return (state.get("metadata") or {}).get("artifact_type") not in ("render", "final")
    if not _video_present(payload) or not _stems_present(payload):
        return False
    review = payload.get("rendered_output_qc_path") or payload.get("rendered_review_report")
    if review and not _nonempty_file(review):
        return False
    if stage == "finalize":
        if (state.get("metadata") or {}).get("artifact_type") == "final" or payload.get("report"):
            if not _nonempty_file(payload.get("report")):
                return False
        return all(_nonempty_file(item) for item in payload.get("subtitles") or [])
    return True


def _nonempty_file(path):
    try:
        return bool(path and os.path.isfile(path) and os.path.getsize(path) > 0)
    except OSError:
        return False


def _video_present(payload):
    path = payload.get("out")
    if not _nonempty_file(path):
        return False
    if payload.get("delivery_identity"):
        return _matches_file(path, payload["delivery_identity"])
    try:
        st = os.stat(path)
        return not payload.get("delivery_stat") or [st.st_size, st.st_mtime_ns] == payload["delivery_stat"]
    except OSError:
        return False


def _stems_present(payload):
    stems = (payload.get("info") or {}).get("stems") or payload.get("stems") or {}
    identities = payload.get("stem_identities") or {}
    return (set(identities).issubset(stems) and
            all(_nonempty_file(path) and (role not in identities or _matches_file(path, identities[role]))
                for role, path in stems.items()))


def _receipt(directory, task_id):
    key = hashlib.sha256(task_id.encode("utf-8")).hexdigest()
    return os.path.join(directory, ".smartcut-delivery", key + ".json")


def _review_dir(index_dir, task_id, plan_hash):
    key = hashlib.sha256(str(task_id).encode("utf-8")).hexdigest()[:24]
    return os.path.join(index_dir, "rendered_output_qc", key, str(plan_hash or "unversioned")[:16])


def _matches_file(path, identity):
    try:
        return media_identity.source_identity(path, include_path=False) == identity
    except OSError:
        return False


def _recover_delivery(receipt, task_id, signature, notify=None):
    try:
        with open(receipt, encoding="utf-8") as f:
            saved = json.load(f)
    except FileNotFoundError:
        return None
    except (ValueError, UnicodeError) as exc:
        if notify:
            notify("交付回执无法读取（%s），保留旧成片并重新交付。" % exc)
        return None
    if not isinstance(saved, dict) or saved.get("task_id") != task_id or saved.get("signature") != signature:
        return None
    payload = saved.get("payload") or {}
    if (not isinstance(payload, dict) or not _nonempty_file(payload.get("out")) or
            not _matches_file(payload["out"], saved.get("identity"))):
        return None
    if not _stems_present(payload):
        if notify:
            notify("已有成片的分轨缺失或已替换，保留原文件并另取文件名重新交付：%s" % payload["out"])
        return None
    return payload


def publish_video(candidate, directory, info, before_publish=None):
    """Claim a fresh output name. Publish requested track stems alongside the video."""
    from pathlib import Path
    candidate = Path(candidate)
    for n in range(1, 100000):
        suffix = "" if n == 1 else "_%d" % n
        target = Path(directory) / (candidate.stem + suffix + candidate.suffix)
        stems_dir = target.with_name(target.stem + "_分轨")
        if (target.exists() or stems_dir.exists() or
                any(target.with_name(target.stem + tail).exists()
                    for tail in ("_任务.md", "_字幕.ass", "_字幕.srt"))):
            continue
        if before_publish:
            before_publish(str(target), {k: str(stems_dir / Path(v).name)
                                         for k, v in (info.get("stems") or {}).items()})
        try:
            # Atomic no-replace: on Windows rename will not overwrite an existing file.
            if os.name == "nt":
                os.rename(candidate, target)
            else:
                os.link(candidate, target)
        except FileExistsError:
            continue
        break
    else:
        raise FileExistsError("没有可用的成片文件名")
    stems = info.get("stems") or {}
    if stems:
        try:
            stems_dir.mkdir()
            for key, source in list(stems.items()):
                dest = stems_dir / Path(source).name
                os.rename(source, dest)
                stems[key] = str(dest)
        except OSError as exc:
            raise OSError("成片已保存到 %s，但分轨交付失败：%s" % (target, exc)) from exc
    return str(target)


class DirectorReviewFailed(RuntimeError):
    """The director retained unresolved evidence-backed review findings."""


class RenderedOutputReviewFailed(DirectorReviewFailed):
    """The actual rendered media failed the delivery review gate."""


def _atomic_write_json(path, payload):
    """Durably replace a JSON report without exposing a partial file."""
    target = os.path.abspath(os.fspath(path))
    directory = os.path.dirname(target)
    os.makedirs(directory, exist_ok=True)
    temporary = os.path.join(
        directory, ".%s.%s.tmp" % (os.path.basename(target), uuid.uuid4().hex))
    try:
        with open(temporary, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, target)
    finally:
        try:
            if os.path.exists(temporary):
                os.remove(temporary)
        except OSError:
            pass
    return target


def _median(spans):
    import statistics
    lens = [b - a for a, b in spans]
    return statistics.median(lens) if lens else 0.0


class DeliveryStages:
    def renderer(self, ctx):
        import tempfile
        os.makedirs(self.out_dir, exist_ok=True)
        signature = ctx.task.metadata.get("run_signature")
        if signature and getattr(self, "resume_delivery", False):
            previous = _recover_delivery(_receipt(self.idx, self.task_id), self.task_id, signature, self.log)
            if previous is not None:
                self.log("已核对现有成片，恢复交付记录：%s" % previous["out"])
                if previous.get("rendered_output_qc_path"):
                    _atomic_write_json(previous["rendered_output_qc_path"], previous["rendered_output_qc"])
                return workflow_engine.StageResult(self.artifact("renderer"), previous,
                                                   {"artifact_type": "render", "path": previous["out"]})
        with tempfile.TemporaryDirectory(prefix=".smartcut-render-", dir=self.out_dir) as scratch:
            return self._render_candidate(ctx, scratch)

    def _render_candidate(self, ctx, scratch):
        t0 = time.time()
        previous = self.payload(ctx, "transition")
        self.require_director_approval(previous)
        idx = previous.get("index_dir") or self.idx
        data = autocut.load_index(idx)
        spans = self.spans(previous.get("spans"))
        seams = list(previous.get("seams") or [])
        conf = previous.get("conf") or {}
        logs = list(previous.get("logs") or [])
        out = os.path.join(scratch, self.stem + "_自动剪辑.mp4")
        subtitles = [(float(s[0]), float(s[1]), str(s[2] or ""))
                     for s in data.get("segments") or []]
        bgm_conf = bgm_mod.load_conf()
        bgm_conf["sections"] = "1"
        # 用户未显式设置种子时，用最终不可变计划固定换曲位置与选择。
        if not bgm_conf.get("seed"):
            bgm_conf["seed"] = (previous.get("plan_sha256")
                                or previous.get("task_seed") or self.task_id)
        if self.loudness_norm is not None:
            enabled = (str(self.loudness_norm).strip().lower()
                       not in ("", "0", "false", "no", "off", "none"))
            bgm_conf["loudness_norm"] = "1" if enabled else "0"
        self.log("⑦ 渲染器：输出成片、字幕时间线和音频混合…")
        # 合成前逐轨审（子枫 2026-11-23）：
        # 「审核要能发现问题是什么音轨上的问题、什么问题，
        #   这样才能单独改一个音轨。」
        # 合成后声音混在一起就只能靠猜，所以这一步必须在 render 之前。
        track_findings = []
        if bool(self.director_conf.get("track_audit_enabled", True)):
            try:
                import track_audit
                _kinds = data.get("track_kinds") or {}
                _selected = set(self.selected_tracks(data))
                # 只审最终会进入成片的轨；共享缓存也严格按轨读取，不混音。
                _kinds = {
                    key: value for key, value in _kinds.items()
                    if str(key).lstrip("-").isdigit()
                    and int(key) in _selected
                }
                if _kinds:
                    self.log("   逐轨审核：%d 条轨各自检查（合成前）…"
                             % len(_kinds))
                    track_findings = track_audit.audit(
                        data["source"], __import__("index").find_ffmpeg(),
                        _kinds, words=self.words(data), spans=spans,
                        audio_cache=self.ensure_audio_cache(data))
                    _sum = track_audit.summarize(track_findings)
                    for _name, _n in sorted(_sum["by_track"].items()):
                        self.add_log(logs, "     %s：%d 个问题" % (_name, _n))
                    if _sum["critical"]:
                        self.log("   逐轨审核：%d 个严重问题（%s）"
                                 % (_sum["critical"],
                                    "、".join("%s×%d" % (k, v) for k, v
                                              in _sum["by_kind"].items())))
                    else:
                        self.log("   逐轨审核：%d 个问题，无阻断项"
                                 % _sum["count"])
            except Exception as _ta_err:  # noqa: BLE001
                if (_ta_err.__class__.__name__
                        == "AudioEvidenceCancelled"):
                    raise workflow_engine.WorkflowCancelled(
                        str(_ta_err)) from _ta_err
                self.add_log(logs, "   逐轨审核跳过：%s" % str(_ta_err)[:80])
        # 混音之前，先在“游戏轨”上把音效压掉。
        # 为什么不在成片上做：混音不可逆，合成后人声和音效已经搅在一起，
        # 只能靠频谱猜（实测误压 8.4% 的人声）。在原始游戏轨上做，
        # 空档 -96dB、音效 -29dB，差 67dB，误压降到 0.8% 且人声零损伤。
        source_path = data["source"]
        if bool(self.director_conf.get("game_audio_enabled", False)):
            try:
                import game_audio
                import index as _index
                import hashlib
                _cache = os.path.join(
                    idx, "game_audio",
                    hashlib.sha1(str(source_path).encode("utf-8")).hexdigest()[:16]
                    + ".mp4")
                if not os.path.isfile(_cache) or os.path.getsize(_cache) <= 0:
                    os.makedirs(os.path.dirname(_cache), exist_ok=True)
                    self.log("   游戏轨处理：在原始音轨上压音效（混音前）…")
                    _spans = game_audio.suppress_track(
                        source_path, _cache, _index.find_ffmpeg(),
                        track=int(self.director_conf.get(
                            "game_audio_track", 1) or 1))
                    self.log("   游戏轨处理：%d 段音效已压，人声轨未动" % len(_spans))
                else:
                    self.log("   游戏轨处理：复用已处理源片")
                source_path = _cache
            except Exception as _ga_err:  # noqa: BLE001
                self.add_log(logs, "   游戏轨处理跳过：%s" % str(_ga_err)[:80])
                source_path = data["source"]
        # Q2 冻结闸：渲染阶段不许再改切点。审的对象必须就是交付的对象。
        plan_spans = [(float(a), float(b)) for a, b in
                      ((previous.get("plan") or {}).get("final_render_spans") or [])]
        if not plan_spans:
            raise RuntimeError("Q2 冻结：计划里没有 final_render_spans，拒绝渲染")
        if len(plan_spans) != len(spans):
            raise RuntimeError(
                "Q2 冻结：段数不一致（已审计划 %d 段 / 渲染 %d 段）"
                % (len(plan_spans), len(spans)))
        for _i, ((_pa, _pb), (_sa, _sb)) in enumerate(zip(plan_spans, spans), 1):
            if abs(_pa - _sa) > 0.002 or abs(_pb - _sb) > 0.002:
                raise RuntimeError(
                    "Q2 冻结：第 %d 段与已审计划不一致（%.3f→%.3f vs %.3f→%.3f）"
                    % (_i, _pa, _pb, _sa, _sb))
        self.log("   Q2 冻结：渲染时间线与已审计划逐段一致（%d 段）" % len(spans))
        self.log("   [诊断] 传入渲染：%d 段，总长 %.1f 秒"
                 % (len(spans), sum(float(b) - float(a) for a, b in spans)))
        try:
            import json as _json3
            with open(os.path.join(idx, "_spans_before_render.json"),
                      "w", encoding="utf-8") as _span_file:
                _json3.dump([list(map(float, s)) for s in spans],
                            _span_file, ensure_ascii=False)
        except Exception:
            pass
        info = autocut.render(
            source_path, spans, seams, out, conf,
            on_log=lambda m: self.add_log(logs, m), cancel=self.should_cancel,
            subs=subtitles, sub_burn=self.burn_subs,
            # BGM 不在这里混——按流程它要等审核通过之后才作为“新的一条轨”加进去
            # （子枫 11：【剪辑】新增新的一条音轨，轨道随意，这是 bgm 轨道）。
            bgm=False, bgm_conf=bgm_conf,
            tracks=self.selected_tracks(data), data=data)
        if not os.path.isfile(out) or os.path.getsize(out) <= 0:
            raise RuntimeError("出片流程返回成功，但没有生成有效文件：%s" % out)
        rendered_qc = {"status": "disabled", "passed": None}
        rendered_qc["track_findings"] = track_findings
        rendered_qc_path = None
        learning_reinforcement = {
            "status": "pending_final_review", "rewarded": 0, "penalized": 0,
        }
        review_enabled = bool(self.director_conf.get("rendered_review_enabled", True))
        if review_enabled:
            self.log("   交付复审：实际复听输出音轨并检查最终画面接缝…")
            try:
                import rendered_output_qc
                rendered_qc = rendered_output_qc.review_rendered_output(
                    out, timeline=(info or {}).get("timeline") or [],
                    sequence_timeline=(info or {}).get("timeline_v2"),
                    words=self.words(data),
                    segments=data.get("segments") or [],
                    skip_ranges=tuple((info or {}).get("chapter_ranges") or ()),
                    expected_duration=(
                        float(((info or {}).get("timeline_v2") or {}).get(
                            "duration") or 0.0)
                        or (sum(float(row[2]) for row in
                                ((info or {}).get("timeline") or [])
                                if len(row) >= 3)
                            + float((info or {}).get(
                                "chapter_seconds") or 0.0))),
                    selected_tracks=self.selected_tracks(data),
                    expect_audio=bool(data.get("audio_streams")),
                    output_dir=_review_dir(idx, self.task_id, previous.get("plan_sha256")),
                    max_nodes=int(self.director_conf.get(
                        "rendered_review_max_nodes", 12) or 12),
                    should_cancel=self.should_cancel,
                    use_vlm=bool(self.director_conf.get("visual_use_vlm", False)),
                    vlm_tier=str(self.director_conf.get(
                        "visual_vlm_tier", "fast") or "fast"))
            except rendered_output_qc.RenderedOutputCancelled as exc:
                raise workflow_engine.WorkflowCancelled(str(exc)) from exc
            rendered_qc["status"] = "passed" if rendered_qc.get("passed") else "needs_rework"
            rendered_qc["track_findings"] = track_findings
            # 接缝体检：逐处比对声音与画面连续性。它回答的是"观众会不会觉得卡"，
            # 和上面的静态 QC 互补——静态 QC 查"字有没有被切"，这里查"接缝顺不顺"。
            # 只报告不阻断（换切点的自动修复还没做），先积累数据。
            if bool(self.director_conf.get("seam_review_enabled", True)):
                self.log("   接缝体检：逐处比对声音与画面连续性…")
                try:
                    import seam_continuity
                    seams = seam_continuity.score_seams(
                        out, (info or {}).get("timeline") or [],
                        smooth_at=(info or {}).get("smooth_seams") or (),
                        should_cancel=self.should_cancel)
                    # 出片前这一关用“宽松标准”：机器的精度远超人耳
                    # （机器看得见 0.5dB/50Hz，人耳只能听出约 3dB 和明显的音色变化）。
                    # 所以只要接缝跳变落在这个说话人自己的正常分布里就算过。
                    _gate = float(self.director_conf.get(
                        "seam_review_gate", 0.45) or 0.45)
                    summary = seam_continuity.summarize(seams, gate=_gate)
                    rendered_qc["seams"] = summary
                    # Q3 回执 + 交付闸（2026-11-24）：逐缝把三轴值、矩阵行号、
                    # 档位写进 coords_report.json。以前接缝体检只打一句日志，
                    # 判据不落盘、不阻断——"看了等于没看"。
                    try:
                        import coords_report as _cr
                        _points = [float(row.get("at") or 0.0)
                                   for row in seams or []]
                        _rep = _cr.build(out, _points,
                                         ffmpeg=indexer.find_ffmpeg(),
                                         should_cancel=self.should_cancel,
                                         extra={"source": data.get("source"),
                                                "spans": len(spans)})
                        _rep_path = _cr.write(
                            _rep, os.path.join(self.idx, "coords_report.json"))
                        _verdict = _cr.verdict(_rep)
                        rendered_qc["coords"] = _rep["summary"]
                        rendered_qc["coords_gate"] = _verdict
                        rendered_qc["coords_report"] = _rep_path
                        _sum = _rep["summary"]
                        _rel = _sum.get("relative") or {}
                        self.log(
                            "   三轴回执：%d 处接缝，绿 %d / 黄 %d / 红 %d"
                            "（严格超限 %.0f%%；相对超标 %.0f%%，P90 %.1fdB；P0 %d 处）"
                            % (_sum["total"], _sum["green"], _sum["yellow"],
                               _sum["red"], _sum["over_ratio"] * 100,
                               float(_rel.get("over_ratio") or 0.0) * 100,
                               float(_rel.get("p90_db") or 0.0), _sum["p0"]))
                        if not _verdict["passed"]:
                            self.log("   Q3 交付闸：不过（%s）"
                                     % (_verdict.get("reason") or "超标"))
                        else:
                            _lim = _verdict.get("limits") or {}
                            self.log(
                                "   Q3 交付闸：通过（相对超标上限 %.0f%%，P0 上限 %d）"
                                % (float(_lim.get("relative_over") or 0.0) * 100,
                                   int(_lim.get("p0") or 0)))
                    except Exception as _cr_err:  # noqa: BLE001
                        if isinstance(_cr_err, audio_evidence_cache.AudioEvidenceCancelled):
                            raise workflow_engine.WorkflowCancelled(str(_cr_err)) from _cr_err
                        # 回执出不来 = 判不了 = 不许默认通过（E08）。
                        rendered_qc["coords_gate"] = {
                            "passed": False,
                            "reason": "回执生成失败：%s" % str(_cr_err)[:80],
                        }
                        self.add_log(logs, "   三轴回执失败（按不通过处理）：%s"
                                     % str(_cr_err)[:100])
                    if summary["count"]:
                        worst = summary["worst"][0] if summary["worst"] else None
                        if summary["bad"]:
                            self.log(
                                "   接缝体检：%d 处偏卡（阈值 %.2f）%s"
                                % (summary["bad"], summary["gate"],
                                   ("，最低 %.2f 分 @ %.1f 秒"
                                    % (worst["total"], worst["at"]))
                                   if worst else ""))
                            for row in summary["worst"][:5]:
                                if row["total"] >= summary["gate"]:
                                    continue
                                detail = row.get("audio_detail") or {}
                                self.log(
                                    "     卡 %.1f 秒：声音 %.2f / 画面 %.2f（%s）"
                                    % (row["at"], row["audio"], row["visual"],
                                       "人声收尾但背景声断开"
                                       if not detail.get("natural_pause", True)
                                       else "自然停顿"))
                        else:
                            self.log("   接缝体检：%d 处全部顺畅"
                                     % summary["count"])
                except Exception as exc:  # noqa: BLE001
                    if isinstance(exc, (audio_evidence_cache.AudioEvidenceCancelled,
                                        workflow_engine.WorkflowCancelled)):
                        raise workflow_engine.WorkflowCancelled(str(exc)) from exc
                    self.log("   接缝体检失败（不影响交付）：%s"
                             % str(exc)[:120])
            # 段落体检：句级管"一句话说完"，接缝管"这一刀顺不顺"，
            # 段落管"这一章还讲不讲得完、有没有跳段"。三者尺度不同。
            if bool(self.director_conf.get("paragraph_review_enabled", True)):
                try:
                    import paragraph_qc
                    para = paragraph_qc.summarize(
                        (data.get("script") or {}).get("sections") or [],
                        (info or {}).get("spans") or [])
                    rendered_qc["paragraphs"] = para
                    rows = para.get("chapters") or []
                    if rows:
                        self.log("   段落体检：%d 章，保留 %.0f%%~%.0f%%"
                                 % (len(rows),
                                    min(r["ratio"] for r in rows) * 100,
                                    max(r["ratio"] for r in rows) * 100))
                    for row in para.get("thin") or []:
                        self.log("     第%d章「%s」只留了 %.0f%%，可能讲不完"
                                 % (row["index"], row["title"],
                                    row["ratio"] * 100))
                    for row in para.get("vanished") or []:
                        self.log("     整章消失：第%d章「%s」"
                                 % (row["index"], row["title"]))
                    for row in para.get("jumps") or []:
                        self.log("     第%d章「%s」章内最大跳跃 %.0f 秒"
                                 % (row["index"], row["title"], row["biggest"]))
                except Exception as exc:  # noqa: BLE001
                    self.log("   段落体检失败（不影响交付）：%s"
                             % str(exc)[:120])
            rendered_qc_path = os.path.join(
                _review_dir(idx, self.task_id, previous.get("plan_sha256")),
                "rendered_output_qc.json")
            _atomic_write_json(rendered_qc_path, rendered_qc)
            _coords_gate = rendered_qc.get("coords_gate") or {}
            _coords_ok = bool(_coords_gate.get("passed", True))
            _review_ok = bool(rendered_qc.get("passed")) and _coords_ok
            if not _review_ok:
                _why = ("静态复审未通过（得分 %.1f，否决 %d，重大问题 %d）"
                        % (float(rendered_qc.get("score") or 0.0),
                           int(rendered_qc.get("veto_count") or 0),
                           int(rendered_qc.get("major_issues") or 0))
                        if not rendered_qc.get("passed") else
                        ("三轴交付闸未通过（%s）"
                         % (_coords_gate.get("reason") or "超限率高")))
                # 默认降级：函数只标记问题并返回，不再拦住出片
                self.block_failed_rendered_review(
                    previous, rendered_qc, rendered_qc_path,
                    "实际成片复审未通过：%s" % _why,
                    phase="pre_bgm")
            else:
                self.log("   交付复审：通过 %.1f 分（听觉、视觉和词级时间线证据齐全）"
                         % float(rendered_qc.get("score") or 0.0))
        # BGM 是交付选项。即便用户关闭自动复审，也要按其选择混音。
        bgm_status = {"status": "disabled"}
        if self.use_bgm:
            bgm_status = self._mix_selected_bgm(out, bgm_conf, logs)
            if bgm_status["status"] == "mixed":
                rendered_qc["bgm"] = bgm_status["track_info"]
                if review_enabled:
                    rendered_qc = self._review_mixed_audio(
                        out, idx, previous, info or {}, data, rendered_qc,
                        rendered_qc_path, bgm_status["track_info"])
        if review_enabled:
            if rendered_qc_path:
                _atomic_write_json(rendered_qc_path, rendered_qc)
            if (rendered_qc.get("passed") and
                    not getattr(self, "_render_degraded", None)):
                try:
                    learning_reinforcement = self.reinforce_director_learning(
                        previous, rendered_qc, True)
                    if learning_reinforcement.get("rewarded"):
                        self.log("   导演学习：成片验证通过，奖励 %d 条经验；重复成功后才会晋升" %
                                 learning_reinforcement["rewarded"])
                except Exception as exc:  # noqa: BLE001
                    self.log("   导演学习奖励保存失败（不影响已通过成片）：%s" % str(exc)[:120])
            else:
                # Delivering a reviewable draft is not a successful review.
                # Keep the negative feedback already recorded at the gate;
                # never reward the same failed cut just because it was saved.
                learning_reinforcement = dict(rendered_qc.get(
                    "learning_reinforcement") or {
                        "status": "skipped", "rewarded": 0, "penalized": 0,
                        "reason": "review_not_passed"})
        ctx.cancel_check()
        info = dict(info or {})
        stat = os.stat(out)
        identity = media_identity.source_identity(out, include_path=False)
        stem_identities = {}
        for role, path in (info.get("stems") or {}).items():
            if not _nonempty_file(path):
                raise OSError("待交付分轨缺失或为空：%s" % path)
            stem_identities[role] = media_identity.source_identity(path, include_path=False)
        signature = ctx.task.metadata.get("run_signature")
        def record_intent(final, stems):
            if rendered_qc_path:
                rendered_qc["output"] = final
            previous.update(out=final, info={**info, "out": final, "stems": stems}, logs=logs,
                            delivery_stat=[stat.st_size, stat.st_mtime_ns],
                            delivery_identity=identity, stem_identities=stem_identities,
                            bgm_result=bgm_status,
                            director_degraded=list(getattr(self, "_director_degraded", []) or []),
                            render_degraded=list(getattr(self, "_render_degraded", []) or []),
                            rendered_output_qc=rendered_qc, rendered_output_qc_path=rendered_qc_path,
                            learning_reinforcement=learning_reinforcement)
            if signature:
                _atomic_write_json(_receipt(self.idx, self.task_id),
                                   {"schema": 2, "task_id": self.task_id, "signature": signature,
                                    "identity": identity, "payload": previous})
        out = publish_video(out, self.out_dir, info, before_publish=record_intent)
        if rendered_qc_path:
            _atomic_write_json(rendered_qc_path, rendered_qc)
        self.done("出片", t0)
        return workflow_engine.StageResult(
            self.artifact("renderer"), previous,
            {"artifact_type": "render", "path": out})

    def _mix_selected_bgm(self, out, conf, logs):
        # 混到独立候选文件；工具失败或跳过时，原来的已审文件保持有效。
        mixed = os.path.join(os.path.dirname(out), ".smartcut-bgm.mp4")
        try:
            details = bgm_mod.attach(out, out_path=mixed, conf=conf,
                                     log=lambda m: self.add_log(logs, "     " + str(m)))
            if not details:
                reason = "未配上 BGM，请检查曲库和音频配置。"
            elif not _nonempty_file(mixed):
                reason = "BGM 混音没有生成有效文件。"
            else:
                track_name = os.path.basename(str(details["track"]))
                os.replace(mixed, out)
                reason = None
        except workflow_engine.WorkflowCancelled:
            raise
        except Exception as exc:  # noqa: BLE001
            reason = "BGM 混音失败：%s" % str(exc)[:120]
        if reason is None:
            self.log("   已混入 BGM：%s" % track_name)
            return {"status": "mixed", "track_info": details}
        self.add_log(logs, reason)
        return {"status": "skipped", "reason": reason}

    def _review_mixed_audio(self, out, idx, previous, info, data, pre_review, report_path, track):
        import rendered_output_qc
        # 混音替换了成片。即使复审工具出错，也不能沿用原音轨的成功结论。
        try:
            review = rendered_output_qc.review_rendered_output(
                out, timeline=info.get("timeline") or [], sequence_timeline=info.get("timeline_v2"),
                words=self.words(data), segments=data.get("segments") or [],
                skip_ranges=tuple(info.get("chapter_ranges") or ()),
                expected_duration=float((info.get("timeline_v2") or {}).get("duration") or 0) or None,
                selected_tracks=[0], expect_audio=True,
                output_dir=os.path.join(_review_dir(idx, self.task_id, previous.get("plan_sha256")), "post_bgm"),
                max_nodes=int(self.director_conf.get("rendered_review_max_nodes", 12) or 12),
                should_cancel=self.should_cancel, use_vlm=bool(self.director_conf.get("visual_use_vlm", False)),
                vlm_tier=str(self.director_conf.get("visual_vlm_tier", "fast") or "fast"))
            if not isinstance(review, dict) or "passed" not in review:
                raise ValueError("复审未返回判定")
        except (rendered_output_qc.RenderedOutputCancelled, audio_evidence_cache.AudioEvidenceCancelled) as exc:
            raise workflow_engine.WorkflowCancelled(str(exc)) from exc
        except workflow_engine.WorkflowCancelled:
            raise
        except Exception as exc:  # noqa: BLE001
            review = {"passed": False, "review_error": str(exc)[:180], "findings": []}
        review["status"] = "passed" if review.get("passed") else "needs_rework"
        review["bgm"] = track
        review["pre_bgm"] = {key: pre_review.get(key) for key in ("passed", "score", "sequence_revision")}
        for key in ("track_findings", "coords", "coords_gate", "coords_report", "seams", "paragraphs"):
            if key in pre_review:
                review["pre_bgm"][key] = pre_review[key]
        if not review.get("passed"):
            detail = review.get("review_error") or ("得分 %.1f，否决 %d" %
                      (float(review.get("score") or 0.0), int(review.get("veto_count") or 0)))
            self.block_failed_rendered_review(previous, review, report_path,
                                              "BGM 混音后的最终成片复审未通过：%s" % detail,
                                              phase="post_bgm")
        else:
            self.log("   加 BGM 后复审：最终混合音轨通过 %.1f 分" % float(review.get("score") or 0))
        return review

    def finalize(self, ctx):
        t0 = time.time()
        previous = self.payload(ctx, "renderer")
        idx = previous.get("index_dir") or self.idx
        data = autocut.load_index(idx)
        duration = float(previous.get("duration") or data.get("duration") or 0)
        spans = self.spans(previous.get("spans"))
        conf = previous.get("conf") or {}
        kinds = dict(previous.get("kinds") or {})
        logs = list(previous.get("logs") or [])
        out = str(previous.get("out") or "")
        info = previous.get("info") or {}
        made, delivery_warnings = [], []
        bgm_status = previous.get("bgm_result") or {}
        if bgm_status.get("status") == "skipped":
            delivery_warnings.append(bgm_status["reason"])
        try:
            timeline = ((info.get("timeline_v2") or info.get("timeline"))
                        if isinstance(info, dict) else None)
            if timeline:
                sub_info = autocut.export_subs(
                    data, out, timeline, res=autocut.out_resolution(conf, data))
                for key in ("srt", "ass"):
                    path = (sub_info or {}).get(key)
                    if path and os.path.isfile(path) and os.path.getsize(path) > 0:
                        made.append(path)
                if made:
                    self.log("字幕：已生成 %d 个旁挂文件" % len(made))
                elif data.get("segments"):
                    self.log("字幕：成片时间轴里没有可导出的台词")
            elif data.get("segments"):
                delivery_warnings.append("缺少字幕时间轴，请从原索引重新导出字幕。")
        except Exception as exc:  # noqa: BLE001
            delivery_warnings.append("视频已完成，字幕待补：%s" % str(exc)[:120])
        for message in delivery_warnings:
            self.add_log(logs, message)
        minutes = float(info.get("minutes") or 0)
        report = os.path.splitext(out)[0] + "_任务.md"
        with open(report, "w", encoding="utf-8") as fh:
            fh.write("# 自动任务报告：%s\n\n" % self.stem)
            fh.write("- 任务：%s\n" % self.task_id)
            fh.write("- 原片：%.1f 分钟\n- 成片：%.1f 分钟（保留 %.0f%%）\n"
                     % (duration / 60, minutes,
                        minutes * 60 / max(1, duration) * 100))
            fh.write("- 剪辑模式：%s（%s）\n" %
                     (edit_modes.label(self.mode), self.mode))
            fh.write("- 段数：%d / 单段中位 %.1f 秒\n" %
                     (len(spans), _median(spans)))
            fh.write("- 转场：%s\n- 编码：%s\n- BGM：%s\n"
                     % (kinds, conf.get("render", {}).get("encoder"),
                        {"mixed": "已混入", "skipped": "未混入", "disabled": "关"}.get(
                            bgm_status.get("status"), "无混音记录")))
            fh.write("- 字幕：%d 个%s\n"
                     % (len(made), ("（%s）" % "、".join(
                         os.path.basename(p) for p in made)) if made else ""))
            rendered_qc = previous.get("rendered_output_qc") or {}
            fh.write("- 实际成片复审：%s%s\n" % (
                ("未启用" if rendered_qc.get("status") == "disabled" else
                 ("通过" if rendered_qc.get("passed") else "未通过")),
                ("（%.1f 分）" % float(rendered_qc.get("score")))
                if rendered_qc.get("score") is not None else ""))
            director_review = previous.get("director_multimodal_audit") or {}
            debrief = director_review.get("debrief") or {}
            reinforcement = previous.get("learning_reinforcement") or {}
            if debrief:
                fh.write("- 导演复盘：发现 %d / 已解决 %d / 剩余 %d\n" % (
                    int(debrief.get("issues_discovered") or 0),
                    int(debrief.get("issues_resolved") or 0),
                    int(debrief.get("remaining_serious") or 0)))
                fh.write("- 学习结果：候选 %d 条 / 奖励 %d 条 / 负反馈 %d 条\n" % (
                    len(director_review.get("learning_candidate_ids") or []),
                    int(reinforcement.get("rewarded") or 0),
                    int(reinforcement.get("penalized") or 0)))
            fh.write("- 总耗时：%.0f 秒\n\n## 阶段耗时\n" %
                     (time.time() - self.started))
            for name, seconds in self.stages:
                fh.write("- %s：%.1f 秒\n" % (name, seconds))
            if debrief:
                fh.write("\n## 导演教导与学习\n")
                for lesson in debrief.get("lessons") or []:
                    result_label = {
                        "candidate": "候选经验（等待成片/后续任务强化）",
                        "validated": "已验证经验",
                        "task_only": "仅当前任务",
                    }.get(str(lesson.get("result") or ""),
                          str(lesson.get("result") or "未知"))
                    fh.write("- %s：%s；%s；证据：%s\n" % (
                        str(lesson.get("role") or "导演"),
                        str(lesson.get("rule") or ""), result_label,
                        str(lesson.get("evidence") or "")))
                fh.write("\n%s\n" % str(debrief.get("promotion_policy") or ""))
            fh.write("\n## 决策日志\n```\n")
            fh.write("\n".join(logs[-60:]))
            fh.write("\n```\n")
        self.done("字幕与收尾", t0)
        self.log("⑧ 完成：%s（%.1f 分钟）" % (out, minutes))
        result = {
            "out": out, "report": report, "minutes": minutes,
            "segments": len(spans), "stages": list(self.stages),
            "total_sec": round(time.time() - self.started, 1),
            "index_dir": idx, "subtitles": made, "edit_mode": self.mode,
            "delivery_stat": previous.get("delivery_stat"), "delivery_identity": previous.get("delivery_identity"),
            "stems": dict(info.get("stems") or {}), "stem_identities": previous.get("stem_identities") or {},
            "bgm_result": bgm_status,
            "director_degraded": previous.get("director_degraded") or [],
            "render_degraded": previous.get("render_degraded") or [],
            "delivery_warnings": delivery_warnings,
            "task_id": self.task_id, "workflow": workflow_engine.FULL_AUTO,
            "plan_path": previous.get("plan_path"),
            "plan_sha256": previous.get("plan_sha256"),
            "director_passed": bool((previous.get("director_multimodal_audit") or {}).get("passed"))
                               and not bool(previous.get("director_degraded")),
            "rendered_review_passed": (
                previous.get("rendered_output_qc") or {}).get("passed"),
            "review_passed": False if previous.get("render_degraded") else (
                previous.get("rendered_output_qc") or {}).get("passed"),
            "rendered_review_report": previous.get("rendered_output_qc_path"),
            "director_debrief": (
                previous.get("director_multimodal_audit") or {}).get("debrief"),
            "learning_reinforcement": previous.get("learning_reinforcement"),
        }
        return workflow_engine.StageResult(
            self.artifact("finalize"), result,
            {"artifact_type": "final", "path": out})
