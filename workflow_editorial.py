"""中立分析、编剧、剪辑和边界岗位；独立于桌面 UI。"""
import copy
import json
import os
import subprocess
import sys
import time

import autocut
import audio_selection
import edit_modes
import edit_plan
import index as indexer
import workflow_engine

BASE = os.path.dirname(os.path.abspath(__file__))


class EditorialStages:
    def analyze(self, ctx):
        t0 = time.time()
        ctx.cancel_check()
        index_json = os.path.join(self.idx, "index.json")
        freshness = None
        rebuild = bool(self.force_reindex or not os.path.isfile(index_json))
        if not rebuild:
            freshness = indexer.index_freshness(
                index_json, self.src, index_path=index_json, analysis_tracks=self.analysis_tracks)
            rebuild = not bool(freshness.get("reusable"))
            if rebuild:
                self.log("① 素材分析员：旧索引已失效（%s），自动重建…"
                         % freshness.get("reason", "素材身份不匹配"))
        if rebuild:
            self.log("① 素材分析员：抽帧、语音识别、中立切片和标签…")
            try:
                indexer.index_video(self.src, self.idx, frame_step=2,
                                    audio_stream=audio_selection.for_index(self.analysis_tracks),
                                    on_status=self.log, should_stop=self.should_cancel)
            except indexer.IndexCancelled as exc:
                raise workflow_engine.WorkflowCancelled(str(exc)) from exc
            ctx.cancel_check()
            if not os.path.isfile(index_json):
                raise RuntimeError("分析阶段没有生成索引")
        else:
            legacy = "（旧版身份规则）" if (freshness or {}).get("legacy") else ""
            self.log("① 素材分析员：已有中立索引且素材身份匹配%s，跳过分析：%s"
                     % (legacy, self.idx))
        data = autocut.load_index(self.idx)
        duration = float(data["duration"])
        self.log("   素材 %.1f 分钟 / %d 句台词" %
                 (duration / 60, len(data.get("segments") or [])))
        self.done("分析", t0)
        return workflow_engine.StageResult(
            self.artifact("analyze"),
            {"index_dir": self.idx, "duration": duration},
            {"artifact_type": "index", "neutral": True})

    def writer(self, ctx):
        t0 = time.time()
        previous = self.payload(ctx, "analyze")
        idx = previous.get("index_dir") or self.idx
        data = autocut.load_index(idx)
        story = bool(edit_modes.profile(self.mode).get("story_structure"))
        complete = bool(data.get("analysis") and data.get("segments"))
        built = False
        if story and complete:
            script = data.get("script") or {}
            import cut_strength
            import source_timeline
            import script_writer
            # Older resumed/test workflow objects may predate the explicit
            # keep_ratio field.  Preserve their script reuse semantics while
            # still giving rebuilt scripts a deterministic percentage.
            explicit_keep_ratio = getattr(self, "keep_ratio", None)
            writer_keep_ratio = cut_strength.normalize_ratio(
                explicit_keep_ratio,
                fallback=cut_strength.LEGACY_KEEP_RATIO.get(self.level, 0.75))
            source_events = script_writer._source_events(data)
            source_revision = source_timeline.revision(source_events)
            from llm_gateway import backend_signature
            mismatch = (str(script.get("cut_level") or "") != self.level
                        or (explicit_keep_ratio is not None
                            and script.get("keep_ratio") != writer_keep_ratio)
                        or str(script.get("mode") or "") != self.mode
                        or script.get("timeline_schema") != source_timeline.SCHEMA
                        or script.get("decision_space")
                        != "source_timeline_event_ids"
                        or script.get("backend_signature", "local") != backend_signature()
                        or script.get("timeline_revision") != source_revision)
            if not script.get("sections") or mismatch:
                self.log("② 编剧：按%s力度整理全片剧本…" % self.level)
                script_writer.build(
                    os.path.join(idx, "index.json"),
                    on_log=lambda m: self.log("   " + str(m)),
                    should_stop=self.should_cancel, level=self.level, mode=self.mode,
                    keep_ratio=writer_keep_ratio)
                built = True
            else:
                self.log("② 编剧：现有剧本已匹配%s力度" % self.level)
        elif story:
            self.log("② 编剧：索引不完整，后续使用兜底剧情策略")
        else:
            self.log("② 编剧：通用模式不强制生成剧情剧本")
        self.done("编剧", t0)
        return workflow_engine.StageResult(
            self.artifact("writer"), {"index_dir": idx},
            {"artifact_type": "script", "built": built,
             "mode": self.mode, "level": self.level})

    def editor(self, ctx):
        # 剪辑师换人：模型看图 + 听声 + 读台词，自己出剪辑单（model_editor.py）
        from llm_gateway import api_enabled
        if getattr(self, "model_editor", False) or api_enabled():
            self.model_editor = True
            import model_editor
            return model_editor.editor_by_model(self, ctx)
        t0 = time.time()
        idx = self.payload(ctx, "writer").get("index_dir") or self.idx
        data = autocut.load_index(idx)
        old_director = data.get("director_info") or {}
        from llm_gateway import backend_signature
        if (str(old_director.get("level") or "") != self.level
                or old_director.get("backend_signature", "local") != backend_signature()
                or str(old_director.get("mode") or "") != self.mode):
            data.pop("director", None)
        duration = float(data["duration"])
        conf = edit_modes.apply_to_conf(copy.deepcopy(autocut.load_conf()), self.mode)
        conf.setdefault("render", {})["scale"] = (
            conf.get("render", {}).get("scale") or "1920:-2")
        logs = []
        self.log("③ 剪辑师：%s / %s力度生成初剪" %
                 (edit_modes.label(self.mode), self.level))
        cuts = (autocut.detect_cuts_by_semantics(data, conf)
                or autocut.detect_cuts(data, conf)[0])
        candidates = autocut.keep_segments(cuts, duration)
        # 力度百分比（子枫 2026-11-23）：20~90%，数值越高成片越长。
        # 从 conf 里读（UI 滑块写进去的 keep_ratio），没设就走原来的三档。
        _kr = self.keep_ratio
        try:
            if _kr is None:
                _kr = (self.director_conf or {}).get("keep_ratio")
            # UI 的滑块写在 conf\settings.json（cards_ui.py save_settings），
            # 导演记忆那份配置里通常没有这个键——两处都要读，不能只读一边。
            if _kr is None:
                _set_path = os.path.join(indexer.BASE_DIR, "conf", "settings.json")
                import state_store
                _kr = state_store.read(_set_path, notify=self.log).get("keep_ratio")
            # 命令行/API 调用方可以直接把 keep_ratio 放进 autocut.json
            if _kr is None:
                _kr = (conf or {}).get("keep_ratio")
            if _kr is not None:
                _kr = max(0.15, min(1.0, float(_kr)))
        except (TypeError, ValueError) as exc:
            self.log("保留比例无效，使用剪辑档位：%s" % exc)
            _kr = None
        if _kr is not None:
            self.log("   力度：保留 %.0f%%（目标约 %.0f 分钟）"
                     % (_kr * 100, (sum(float(b) - float(a) for a, b in candidates)
                                    * _kr) / 60))
        spans = autocut.apply_cut_level(
            dict(data), candidates, conf, self.level,
            on_log=lambda m: self.add_log(logs, m), keep_ratio=_kr)
        if not spans and self.confirmed_no_dialogue(data) and duration > 0:
            # 无对白素材没有可靠的文字语义可供删减。此时保留整条素材，后续
            # 由听觉和关键画面审稿；不能为了“有剪辑结果”而凭能量峰误删剧情。
            spans = [(0.0, duration)]
            self.add_log(logs, "确认无对白：保守保留全片，交由声音和关键画面导演审核")
        plan = edit_plan.build_plan(
            source=self.source_identity(), mode=self.mode, level=self.level,
            config=conf, semantic_spans=spans, versions=self.ARTIFACTS,
            evidence={"index_schema": data.get("schema") or {},
                      "editor": {"candidate_count": len(candidates)}})
        plan_path = self.write_plan("editor", plan, "cut_plan")
        self.done("初剪", t0)
        return workflow_engine.StageResult(
            self.artifact("editor"),
            {"index_dir": idx, "duration": duration, "conf": conf,
             "spans": [[a, b] for a, b in spans], "logs": logs,
             "plan": plan, "plan_path": plan_path,
             "plan_sha256": plan["plan_sha256"],
             "task_seed": plan["task_seed"]},
            {"artifact_type": "cut_plan", "segments": len(spans),
             "plan_sha256": plan["plan_sha256"]})

    def boundary(self, ctx):
        t0 = time.time()
        previous = self.payload(ctx, "editor")
        spans = self.spans(previous.get("spans"))
        idx = previous.get("index_dir") or self.idx
        data = autocut.load_index(idx)
        plan = dict(previous.get("plan") or {})
        self.log("④ 边界精修器：逐词时间 + 真实多音轨 + 画面变化保守定切口…")
        spans, details, summary = self.refine_boundaries(
            data, spans, previous.get("task_seed") or plan.get("task_seed"))
        plan = edit_plan.extend_plan(
            plan, refined_spans=spans,
            evidence={**dict(plan.get("evidence") or {}),
                      "boundary": summary})
        plan_path = self.write_plan(
            "boundary", plan, "boundary", source_stage="editor")
        previous.update({
            "spans": [[a, b] for a, b in spans],
            "boundary_details": details,
            "boundary_info": {"status": "refined", "version": 1, **summary},
            "plan": plan, "plan_path": plan_path,
            "plan_sha256": plan["plan_sha256"],
            "task_seed": plan["task_seed"],
        })
        self.log("   边界：%d 段，词证据 %d，主音轨活动 %d，其他音轨活动 %d"
                 % (len(spans), summary["words"], summary["primary_activity"],
                    summary["secondary_activity"]))
        self.done("边界精修", t0)
        return workflow_engine.StageResult(
            self.artifact("boundary"), previous,
            {"artifact_type": "boundary_plan", "passthrough": False,
             "segments": len(spans), "plan_sha256": plan["plan_sha256"]})
