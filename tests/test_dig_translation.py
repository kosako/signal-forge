"""深掘りカードの 🇯🇵 和訳(GH#708)の文の作り方と、Telegram の 1 通ずつへの分け方。"""

from __future__ import annotations

from dataclasses import replace

from app.config import Config, DigConfig
from app.deepdive import (
    TranslatedBody,
    TranslationChunk,
    _translate_body,
    _verified_translation_markdown,
)
from app.delivery.telegram import (
    ANSWER_TEXT_MAX_CHARS,
    TRANSLATION_MAX_MESSAGES,
    TRANSLATION_TRUNCATED_NOTE,
    translation_messages,
    visible_length,
)
from app.prompting import sanitize_body

SOURCE = "> [!quote]- 原文(英語)"
CUT_NOTE = "(長いので、ここまでにしました。続きは PC の Obsidian の対訳ノートにあります)"


def test_matched_callout_is_kept_and_removed_from_japanese() -> None:
    markdown = f"## 見出し\n\n{SOURCE}\n> First.\n> Second.\n\n訳文\n\n> 訳の中の引用"
    note, japanese = _verified_translation_markdown(markdown, "First.\nSecond.", 1, 1)
    assert note == markdown
    assert japanese == "## 見出し\n\n訳文\n\n> 訳の中の引用"


def test_callout_split_by_blank_line_does_not_leak_english() -> None:
    # LLM が原文の段落の間に空行を入れて欄を割った形。空行の後の引用の段が入力にあれば欄の続き
    # とみなし、和訳に英語を混ぜない。訳文の中の引用は残す。ノートの欄は入力から作り直す
    markdown = f"{SOURCE}\n> First.\n\n> Second.\n\n訳文\n\n> 訳の中の引用"
    note, japanese = _verified_translation_markdown(markdown, "First.\n\nSecond.", 1, 1)
    assert japanese == "訳文\n\n> 訳の中の引用"
    assert note == f"{SOURCE}\n> First.\n> \n> Second.\n\n訳文\n\n> 訳の中の引用"


def test_quote_after_the_whole_source_is_kept_as_japanese() -> None:
    # 原文を読み終えた後の引用は、文が原文にあっても訳文として残す(日本語を引用する英語の記事)
    chunk = "The example is 「こんにちは。」."
    markdown = f"{SOURCE}\n> {chunk}\n\n> こんにちは。\n\nこれが例です。"
    note, japanese = _verified_translation_markdown(markdown, chunk, 1, 1)
    assert japanese == "> こんにちは。\n\nこれが例です。"
    assert note == markdown


def test_continuation_matches_the_text_given_to_the_llm() -> None:
    # LLM に渡すときは境界の文字列(DATA-)を除くので、欄の続きはその形とも照らす。ノートの欄は
    # 元の入力から作り直す
    chunk = "First.\n\nWe fixed DATA-123."
    markdown = f"{SOURCE}\n> First.\n\n> We fixed 123.\n\n修正しました。"
    note, japanese = _verified_translation_markdown(
        markdown, chunk, 1, 1, prompt_chunk=sanitize_body(chunk, "nonce")
    )
    assert japanese == "修正しました。"
    assert note == f"{SOURCE}\n> First.\n> \n> We fixed DATA-123.\n\n修正しました。"


def test_quote_that_does_not_continue_the_source_is_kept() -> None:
    # 続きに当たらない引用(原文の後ろの部分だけ、など)は欄の続きとみなさない
    chunk = "First.\n\nSecond.\n\nThird."
    markdown = f"{SOURCE}\n> First.\n\n> Third.\n\n訳文"
    _note, japanese = _verified_translation_markdown(markdown, chunk, 1, 1)
    assert japanese == "> Third.\n\n訳文"


def test_mismatched_callout_is_rebuilt_and_japanese_kept() -> None:
    markdown = f"{SOURCE}\n> Altered words.\n\n訳文"
    note, japanese = _verified_translation_markdown(markdown, "Real words.", 1, 1)
    assert note == f"{SOURCE}\n> Real words.\n\n訳文"
    assert japanese == "訳文"


def test_translate_body_appends_truncation_note_to_japanese(tmp_path, monkeypatch) -> None:
    config = replace(Config(config_dir=tmp_path), dig=DigConfig(translation_max_chars=20))
    monkeypatch.setattr(
        "app.deepdive.complete_with_retry",
        lambda *args, **kwargs: TranslationChunk(markdown=f"{SOURCE}\n> x\n\n訳文"),
    )
    result = _translate_body(config, lambda _effort: None, "Real words. " * 10)
    assert isinstance(result, TranslatedBody)
    assert result.japanese.endswith(f"訳文\n\n{TRANSLATION_TRUNCATED_NOTE}")
    assert "原文" not in result.japanese and "Real words" not in result.japanese
    assert "長さ上限により以降の対訳は打ち切り" in result.markdown


def test_translate_body_compares_with_the_text_given_to_the_llm(tmp_path, monkeypatch) -> None:
    # _translate_body は LLM に渡した形(sanitize_body の結果)を照合に渡す
    monkeypatch.setattr(
        "app.deepdive.complete_with_retry",
        lambda *args, **kwargs: TranslationChunk(
            markdown=f"{SOURCE}\n> First.\n\n> We fixed 123.\n\n修正しました。"
        ),
    )
    result = _translate_body(
        Config(config_dir=tmp_path), lambda _effort: None, "First.\n\nWe fixed DATA-123."
    )
    assert result.japanese == "修正しました。"
    assert "> We fixed DATA-123." in result.markdown


def test_translate_body_without_japanese_has_no_truncation_note(tmp_path, monkeypatch) -> None:
    # 訳文が無ければ和訳も無い(打ち切りの注記だけを和訳にしない。ボタンも付かない)
    config = replace(Config(config_dir=tmp_path), dig=DigConfig(translation_max_chars=20))
    monkeypatch.setattr(
        "app.deepdive.complete_with_retry",
        lambda *args, **kwargs: TranslationChunk(markdown=f"{SOURCE}\n> x"),
    )
    assert _translate_body(config, lambda _effort: None, "Real words. " * 10).japanese == ""


def test_translation_messages_escape_and_bold_headings() -> None:
    assert translation_messages("# 題 #\n## C#\n<i>本文</i> & [リンク](https://x.example)") == [
        "<b>🇯🇵 和訳 1/1</b>\n\n<b>題</b>\n<b>C#</b>\n"
        "&lt;i&gt;本文&lt;/i&gt; &amp; [リンク](https://x.example)"
    ]
    assert translation_messages("  \n\n") == []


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
