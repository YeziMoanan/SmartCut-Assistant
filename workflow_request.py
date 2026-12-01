"""Normalized request shared by desktop, queue, CLI and Premiere tasks."""
from dataclasses import asdict, dataclass
import os

import audio_selection
import cut_strength
import edit_modes
import workflow_engine


@dataclass(frozen=True)
class EditRequest:
    source: str
    mode: str
    level: str
    keep_ratio: float
    tracks: tuple[int, ...] | None
    workflow: str
    use_bgm: bool
    burn_subs: bool
    loudness_norm: bool | None
    model_editor: bool
    analysis_tracks: tuple[int, ...] | None

    @classmethod
    def build(cls, src, mode, level, ratio, tracks, workflow,
              use_bgm, burn_subs, loudness_norm, model_editor,
              analysis_tracks=audio_selection.FOLLOW_OUTPUT):
        from llm_gateway import api_enabled
        if workflow not in workflow_engine.WORKFLOW_TYPES:
            raise ValueError("不支持的交付类型：%s" % workflow)
        ratio = cut_strength.normalize_ratio(
            cut_strength.LEGACY_KEEP_RATIO.get(str(level).lower()) if ratio is None else ratio)
        tracks = audio_selection.normalized(tracks)
        analysis_tracks = (tracks if analysis_tracks is audio_selection.FOLLOW_OUTPUT
                           else audio_selection.normalized(analysis_tracks))
        return cls(os.path.abspath(src), edit_modes.normalize(mode),
                   cut_strength.level_for_ratio(ratio), ratio, tracks, workflow,
                   bool(use_bgm), bool(burn_subs), loudness_norm,
                   bool(model_editor) or api_enabled(), analysis_tracks)

    def metadata(self):
        return {"schema": 2, **asdict(self)}
