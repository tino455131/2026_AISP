import json
from types import SimpleNamespace

import pytest

from meeting_ai import MeetingLine, MeetingSummary, SummaryError, get_summarizer, render_markdown
from meeting_ai.interface import ActionItem
from meeting_ai.llm import PROMPT_VERSION, SYSTEM_PROMPT
from meeting_ai.openai import OpenAISummarizer, format_transcript
from meeting_ai.simple import SimpleSummarizer
from meeting_ai.summarize_session import summarize_session
from sqlite_api import NewLine, SQLiteStore

LINES = [
    MeetingLine(1, "S1", "2026-11-18T06:00:01+00:00", "大家好我們先看這週的進度"),
    MeetingLine(2, "S2", "2026-11-18T06:00:05+00:00", "我週五之前會把測試報告上傳到 Notion"),
    MeetingLine(3, "S1", "2026-11-18T06:00:09+00:00", "好那我們決定下週一 merge"),
    MeetingLine(4, "S2", "2026-11-18T06:00:12+00:00", "我來處理 token 的設定", uncertain=True),
    MeetingLine(5, "S1", "2026-11-18T06:00:15+00:00", "語音的部分做完了嗎？"),
]


class FixtureSummarizer:
    """Explicit fixture standing in for a model: returns a fixed task with source and owner."""

    name = "fixture"
    prompt_version = "fixture-1"

    def summarize(self, lines, speakers):
        return MeetingSummary(
            "確認明天上傳報告",
            action_items=(ActionItem("我明天會把報告上傳", "S2", "明天", (2,)),),
        )


def test_simple_summarizer_gives_offline_stats_without_interpretation():
    summary = SimpleSummarizer().summarize(LINES, {"S1": "組長"})
    assert "組長（3 句）" in summary.summary and "S2（2 句）" in summary.summary
    assert "共 5 句（行 1–5）" in summary.summary and "可能聽錯 1 句" in summary.summary
    assert "[1] 大家好我們先看這週的進度" in summary.summary and "[3] 好那我們決定下週一 merge" in summary.summary
    assert "[4]" not in summary.summary  # only the opening excerpt
    assert "未解讀" in summary.summary
    # no keyword/punctuation guessing: even explicit-sounding lines give no decision or task
    assert summary.decisions == () and summary.action_items == ()
    assert SimpleSummarizer().summarize([], {}).action_items == ()


def test_summary_json_round_trip_drops_invented_sources():
    data = {
        "summary": "討論進度",
        "decisions": [{"text": "下週一 merge", "source_line_ids": [3, 99]}],
        "action_items": [{"task": "上傳報告", "owner": "S2", "due": "週五", "source_line_ids": [2]}],
    }
    summary = MeetingSummary.from_dict(data, valid_ids={1, 2, 3})
    assert summary.decisions[0].source_line_ids == (3,)
    assert MeetingSummary.from_dict(json.loads(summary.to_json())) == summary


def test_render_markdown_uses_mentions_for_owners():
    summary = MeetingSummary(
        "討論進度",
        action_items=(ActionItem("我週五之前會把測試報告上傳到 Notion", "S2", "週五之前", (2,)),),
    )
    text = render_markdown(summary, {"S2": "<@222>"})
    assert "- <@222>：我週五之前會把測試報告上傳到 Notion（週五之前）" in text


def test_render_markdown_names_every_owner_of_a_shared_task():
    from meeting_ai.interface import ActionItem

    summary = MeetingSummary("", action_items=(ActionItem("檢查教室", "S1、S12", "", ()),))
    text = render_markdown(summary, {"S1": "<@1>", "S12": "<@12>", "S2": "<@2>"})
    assert "- <@1>、<@12>：檢查教室" in text  # S12 is not read as S1 + "2"


def test_get_summarizer_picks_by_name(monkeypatch):
    monkeypatch.delenv("MEETING_SUMMARIZER", raising=False)
    assert isinstance(get_summarizer(), SimpleSummarizer)
    assert isinstance(get_summarizer("openai"), OpenAISummarizer)
    monkeypatch.setenv("MEETING_SUMMARIZER", "openai")
    monkeypatch.setenv("MEETING_SUMMARY_MODEL", "gpt-6.2-sol")
    assert get_summarizer().name == "gpt-6.2-sol"
    with pytest.raises(ValueError, match="請改用 openai"):
        get_summarizer("claude")
    with pytest.raises(ValueError):
        get_summarizer("gpt")


class FakeOpenAI:
    """Stands in for OpenAI(): returns a fixed Responses API reply, no network."""

    def __init__(self, reply=None, status="completed", reason=None, text=None, refusal=False):
        self.reply, self.status, self.reason, self.text, self.refusal = reply, status, reason, text, refusal
        self.calls = []
        self.responses = SimpleNamespace(create=self._create)

    def _create(self, **kwargs):
        self.calls.append(kwargs)
        output_text = self.text if self.text is not None else json.dumps(self.reply)
        content = [SimpleNamespace(type="refusal" if self.refusal else "output_text")]
        return SimpleNamespace(
            status=self.status,
            incomplete_details=SimpleNamespace(reason=self.reason),
            output=[SimpleNamespace(type="message", content=content)],
            output_text=output_text,
        )


def test_openai_summarizer_sends_transcript_and_parses_json(monkeypatch):
    monkeypatch.delenv("MEETING_SUMMARY_MODEL", raising=False)
    fake = FakeOpenAI(
        {
            "summary": "確認測試報告與 merge 時間",
            "decisions": [{"text": "下週一 merge", "source_line_ids": [3]}],
            "action_items": [{"task": "上傳測試報告", "owner": "S2", "due": "週五前", "source_line_ids": [2, 42]}],
        }
    )
    summarizer = OpenAISummarizer(client=fake)
    summary = summarizer.summarize(LINES, {"S1": "組長"})

    call = fake.calls[0]
    assert call["model"] == summarizer.name == "gpt-6-luna"
    assert summarizer.prompt_version == PROMPT_VERSION  # the shared prompt in llm.py
    assert call["text"]["format"]["type"] == "json_schema"
    assert call["text"]["format"]["strict"] is True
    assert call["text"]["format"]["schema"]["required"] == ["summary", "decisions", "action_items"]
    assert call["store"] is False
    assert call["instructions"] == SYSTEM_PROMPT  # same rules as claude-code
    assert "[1] S1（組長）：大家好" in call["input"]
    assert "[4] S2：我來處理 token 的設定（可能聽錯）" in call["input"]
    assert summary.action_items[0].source_line_ids == (2,)  # 42 is not a real line


def test_openai_generate_serves_other_ai_features():
    fake = FakeOpenAI(text='{"answer": "C"}')
    schema = {"type": "object", "properties": {"answer": {"type": "string"}}, "required": ["answer"]}
    assert OpenAISummarizer(client=fake).generate("你是助理", "誰負責？", schema) == '{"answer": "C"}'
    assert fake.calls[0]["instructions"] == "你是助理" and fake.calls[0]["text"]["format"]["schema"] == schema


def test_openai_refusal_raises():
    with pytest.raises(SummaryError, match="拒絕"):
        OpenAISummarizer(client=FakeOpenAI(refusal=True)).summarize(LINES, {})


def test_openai_incomplete_reply_raises():
    with pytest.raises(SummaryError, match="截斷"):
        OpenAISummarizer(client=FakeOpenAI(status="incomplete", reason="max_output_tokens")).summarize(LINES, {})


@pytest.mark.parametrize("text", ["", "not JSON", "[]"])
def test_openai_empty_or_invalid_reply_raises(text):
    with pytest.raises(SummaryError):
        OpenAISummarizer(client=FakeOpenAI(text=text)).summarize(LINES, {})


def test_openai_empty_transcript_does_not_call_api():
    fake = FakeOpenAI()
    summary = OpenAISummarizer(client=fake).summarize([], {})
    assert summary.summary == "這場錄音沒有任何發言。"
    assert fake.calls == []


def test_openai_without_api_key_raises_clear_error(monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    with pytest.raises(SummaryError, match="OPENAI_API_KEY"):
        OpenAISummarizer().summarize(LINES, {})


def test_format_transcript_without_names():
    assert format_transcript(LINES[:1], {}) == "[1] S1：大家好我們先看這週的進度"


def test_summarize_session_saves_summary_with_mentions(tmp_path):
    store = SQLiteStore(tmp_path / "messages.sqlite3")
    store.create_voice_session("rec-1", 10, 301, "2026-11-18T06:00:00+00:00")
    store.add_transcript_lines(
        "rec-1",
        [
            NewLine(111, "2026-11-18T06:00:01+00:00", "2026-11-18T06:00:03+00:00", "先看進度", "先看進度", 0.9),
            NewLine(222, "2026-11-18T06:00:05+00:00", "2026-11-18T06:00:07+00:00",
                           "我明天會把報告上傳", "我明天會把報告上傳", 0.9),
        ],
    )

    result = summarize_session(store, "rec-1", SimpleSummarizer(), names={"111": "組長"})

    assert result["action_items"] == 0 and result["decisions"] == 0  # simple mode never guesses
    saved = store.get_session_summary("rec-1")
    assert saved.model == "offline-stats" and saved.source_line_count == 2
    assert json.loads(saved.content)["action_items"] == []

    result = summarize_session(store, "rec-1", FixtureSummarizer(), names={"111": "組長"})

    assert result["action_items"] == 1
    assert "<@222>：我明天會把報告上傳（明天）" in result["markdown"]
    assert json.loads(store.get_session_summary("rec-1").content)["action_items"][0]["owner"] == "S2"

    openai_summarizer = OpenAISummarizer(
        client=FakeOpenAI({"summary": "確認明天上傳報告", "decisions": [], "action_items": []}),
        model="gpt-6-luna",
    )
    result = summarize_session(store, "rec-1", openai_summarizer)
    saved = store.get_session_summary("rec-1")
    assert result["summarizer"] == saved.model == "gpt-6-luna"
    assert saved.prompt_version == PROMPT_VERSION
    assert json.loads(saved.content)["summary"] == "確認明天上傳報告"
