"""SimpleSummarizer：不用任何 API 的離線「結構統計」，讓整條流程可以先測試。

它不解讀語意：只數句數、列出發言者與行號範圍，並附開頭幾行原文摘錄。
決定與待辦一律留空，不用關鍵字、正規表示式或標點去猜；要抽取決定、待辦、負責人和期限，
請改用 OpenAISummarizer（或其他由模型解讀的實作）。
"""

from __future__ import annotations

from collections import Counter
from typing import Mapping, Sequence

from .interface import MeetingLine, MeetingSummary

EXCERPT_LINES = 3
LABEL = "離線結構統計，未解讀內容，未產生決定或待辦"


class SimpleSummarizer:
    name = "offline-stats"
    prompt_version = "stats-1"

    def summarize(self, lines: Sequence[MeetingLine], speakers: Mapping[str, str]) -> MeetingSummary:
        if not lines:
            return MeetingSummary(summary="這場錄音沒有任何發言。")

        counts = Counter(line.speaker for line in lines)
        who = "、".join(f"{speakers.get(s, s)}（{n} 句）" for s, n in counts.most_common())
        ids = [line.line_id for line in lines]
        uncertain = sum(1 for line in lines if line.uncertain)
        excerpt = "；".join(f"[{line.line_id}] {line.text}" for line in lines[:EXCERPT_LINES])
        summary = (
            f"共 {len(lines)} 句（行 {min(ids)}–{max(ids)}），發言：{who}。"
            f"可能聽錯 {uncertain} 句。開頭原文摘錄：{excerpt}。（{LABEL}）"
        )
        return MeetingSummary(summary)
