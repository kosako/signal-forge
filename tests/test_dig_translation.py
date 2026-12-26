"""深掘りカードの 🇯🇵 和訳(GH#708)の文の作り方と、Telegram の 1 通ずつへの分け方。"""

from __future__ import annotations

from dataclasses import replace

import pytest
from pydantic import ValidationError

from app.body_translation import (
    TranslatedBody,
    TranslationChunk,
    TranslationSection,
    _source_units,
    _translation_chunk_markdown,
    translate_body,
)
from app.config import Config, DigConfig
from app.delivery.telegram import (
    ANSWER_TEXT_MAX_CHARS,
    TRANSLATION_MAX_MESSAGES,
    TRANSLATION_TRUNCATED_NOTE,
    translation_messages,
    visible_length,
)

SOURCE = "> [!quote]- 原文(英語)"
CUT_NOTE = "(長いので、ここまでにしました。続きは PC の Obsidian の対訳ノートにあります)"


def chunk_result(*items: tuple[list[int], str, str]) -> TranslationChunk:
    return TranslationChunk(
        sections=[
            TranslationSection(paragraphs=numbers, heading=heading, translation=text)
            for numbers, heading, text in items
        ]
    )


def test_source_units_split_paragraphs_or_lines() -> None:
    assert _source_units("A.\n\nB.\n  \nC.") == (["A.", "B.", "C."], "\n\n")
    assert _source_units("A.\nB.\n\n") == (["A.", "B."], "\n")
    assert _source_units("Only one.") == (["Only one."], "\n\n")


def test_japanese_is_built_from_translations_only() -> None:
    # 和訳の文は、節の見出しの訳と訳文だけで作る(原文は LLM に書かせないので混ざらない)
    units = ["Results", "Sales rose.", "> Quote.", "Costs fell."]
    result = chunk_result(
        ([1, 2, 3], "結果\n(速報)", "売上が伸びた。\n\n> 引用の訳"), ([4], "", "費用は減った。")
    )
    note, japanese = _translation_chunk_markdown(units, "\n\n", result, 1, 1)
    assert japanese == "## 結果 (速報)\n\n売上が伸びた。\n\n> 引用の訳\n\n費用は減った。"
    assert note == (
        f"## 結果 (速報)\n\n{SOURCE}\n> Results\n> \n> Sales rose.\n> \n> > Quote."
        f"\n\n売上が伸びた。\n\n> 引用の訳\n\n{SOURCE}\n> Costs fell.\n\n費用は減った。"
    )


def test_heading_only_section_is_allowed_but_blank_section_is_not() -> None:
    # チャンクの境目で見出しの段落だけが残ると、見出しだけの節になる。見出しも訳文も空白は不可
    note, japanese = _translation_chunk_markdown(
        ["Results"], "\n\n", chunk_result(([1], "結果", "")), 1, 2
    )
    assert note == f"## 結果\n\n{SOURCE}\n> Results"
    assert japanese == "## 結果"
    with pytest.raises(ValidationError):
        TranslationSection(paragraphs=[1], heading=" ", translation="\u3000\n")


def test_translate_body_with_heading_only_chunk(tmp_path, monkeypatch) -> None:
    # 見出しの段落だけが最初のチャンクになる本文でも、深掘りは失敗しない
    results = iter([chunk_result(([1], "結果", "")), chunk_result(([1], "", "売上が伸びた。"))])
    monkeypatch.setattr("app.body_translation.complete_with_retry", lambda *a, **k: next(results))
    monkeypatch.setattr("app.body_translation._TRANSLATE_CHUNK_CHARS", 12)
    config = Config(config_dir=tmp_path)
    result = translate_body(config, lambda _effort: None, "Results\n\nSales rose.")
    assert result.japanese == "## 結果\n\n売上が伸びた。"


def test_translate_body_appends_truncation_note_to_japanese(tmp_path, monkeypatch) -> None:
    config = replace(Config(config_dir=tmp_path), dig=DigConfig(translation_max_chars=20))
    monkeypatch.setattr(
        "app.body_translation.complete_with_retry",
        lambda *args, **kwargs: chunk_result(([1], "", "訳文")),
    )
    result = translate_body(config, lambda _effort: None, "Real words. " * 10)
    assert isinstance(result, TranslatedBody)
    assert result.japanese == f"訳文\n\n{TRANSLATION_TRUNCATED_NOTE}"
    assert "長さ上限により以降の対訳は打ち切り" in result.markdown


def test_translation_messages_escape_and_bold_headings() -> None:
    assert translation_messages("# 題 #\n## C#\n<i>本文</i> & [リンク](https://x.example)") == [
        "<b>🇯🇵 和訳 1/1</b>\n\n<b>題</b>\n<b>C#</b>\n"
        "&lt;i&gt;本文&lt;/i&gt; &amp; [リンク](https://x.example)"
    ]
    assert translation_messages("  \n\n") == []


def test_fragment_of_a_long_line_is_not_read_as_a_heading() -> None:
    # 見出しかどうかは切る前の元の行で決める。切った断片の頭の # は文字のまま
    messages = translation_messages("あ" * 3879 + "C# の例")
    assert len(messages) == 2
    assert messages[1] == "<b>🇯🇵 和訳 2/2</b>\n\n# の例"


def test_translation_messages_split_long_lines_within_the_limit() -> None:
    # 1 行が上限を超えるときだけ行の途中で切る。どの通も返事の上限に収まる(UTF-16 で数える)
    messages = translation_messages("😀" * 5000)
    assert len(messages) == 3
    assert all(visible_length(text) <= ANSWER_TEXT_MAX_CHARS for text in messages)
    joined = "".join(text.split("\n\n", 1)[1] for text in messages)
    assert joined == "😀" * 5000


def test_translation_messages_are_capped_with_a_note() -> None:
    raw = "\n\n".join(f"{index}" + "あ" * 3500 for index in range(TRANSLATION_MAX_MESSAGES + 2))
    messages = translation_messages(raw)
    assert len(messages) == TRANSLATION_MAX_MESSAGES
    assert messages[0].startswith(f"<b>🇯🇵 和訳 1/{TRANSLATION_MAX_MESSAGES}</b>")
    assert messages[-1].endswith(CUT_NOTE)
    assert all(visible_length(text) <= ANSWER_TEXT_MAX_CHARS for text in messages)


def test_truncation_note_is_always_in_the_last_message() -> None:
    # 打ち切りの注記は本文と分け、最後の 1 通に必ず載せる。訳文をすべて送れたときは「続きは
    # Obsidian」と案内しない(ノートにも続きは無い)
    raw = "\n".join(["あ" * 2000] * 7 + ["い" * 3860, TRANSLATION_TRUNCATED_NOTE])
    messages = translation_messages(raw)
    assert len(messages) == TRANSLATION_MAX_MESSAGES
    assert messages[-1].endswith(TRANSLATION_TRUNCATED_NOTE)
    assert CUT_NOTE not in messages[-1]
    assert all(visible_length(text) <= ANSWER_TEXT_MAX_CHARS for text in messages)

    capped = translation_messages(
        "\n\n".join(["あ" * 3500] * (TRANSLATION_MAX_MESSAGES + 1) + [TRANSLATION_TRUNCATED_NOTE])
    )
    assert capped[-1].endswith(f"{CUT_NOTE}\n\n{TRANSLATION_TRUNCATED_NOTE}")
    assert translation_messages(TRANSLATION_TRUNCATED_NOTE) == [
        f"<b>🇯🇵 和訳 1/1</b>\n\n{TRANSLATION_TRUNCATED_NOTE}"
    ]
