"""深掘りカードの 🇯🇵 和訳(GH#708)の文の作り方と、Telegram の 1 通ずつへの分け方。"""

from __future__ import annotations

from dataclasses import replace

from app.config import Config, DigConfig
from app.deepdive import (
    TranslatedBody,
    TranslationChunk,
    _translate_body,
    _translation_japanese,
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


def japanese(markdown: str, chunk: str, prompt_chunk: str | None = None) -> str:
    return _translation_japanese(markdown, chunk, chunk if prompt_chunk is None else prompt_chunk)


def test_matched_callout_is_removed_and_quotes_in_translation_kept() -> None:
    markdown = f"## 見出し\n\n{SOURCE}\n> First.\n> Second.\n\n訳文\n\n> 訳の中の引用"
    assert japanese(markdown, "First.\nSecond.") == "## 見出し\n\n訳文\n\n> 訳の中の引用"


def test_callout_split_by_blank_line_does_not_leak_english() -> None:
    # LLM が原文の段落の間に空行を入れて欄を割った形。欄が入力と一致しないので、欄の外の引用の
    # うち文が入力にある段を除く。入力に無い引用(訳文の中の引用)は残す
    markdown = f"{SOURCE}\n> First.\n\n> Second.\n\n訳文\n\n> 訳の中の引用"
    assert japanese(markdown, "First.\n\nSecond.") == "訳文\n\n> 訳の中の引用"


def test_quote_after_the_whole_source_is_kept_as_japanese() -> None:
    # 欄が原文の全体と一致すれば、欄の外の引用は文が原文にあっても訳文として残す
    chunk = "The example is 「こんにちは。」."
    markdown = f"{SOURCE}\n> {chunk}\n\n> こんにちは。\n\nこれが例です。"
    assert japanese(markdown, chunk) == "> こんにちは。\n\nこれが例です。"


def test_quote_between_callouts_that_cover_the_source_is_kept() -> None:
    # 節ごとの欄をつなげて原文の全体になれば、その間の訳文の引用は残す
    chunk = "> Thank you.\n\nありがとう。 means “Thank you.”"
    markdown = (
        f"{SOURCE}\n> > Thank you.\n\n> ありがとう。\n\n"
        f"{SOURCE}\n> ありがとう。 means “Thank you.”\n\n「ありがとう」は感謝の言葉。"
    )
    assert japanese(markdown, chunk) == "> ありがとう。\n\n「ありがとう」は感謝の言葉。"


def test_translated_heading_outside_the_callout_does_not_leak_english() -> None:
    # 原文の見出しを訳して欄の外に置き、欄を空行で割った形
    chunk = "Results\n\nSales rose.\n\nCosts fell."
    markdown = f"## 結果\n\n{SOURCE}\n> Sales rose.\n\n> Costs fell.\n\n売上は伸び、費用は減った。"
    assert japanese(markdown, chunk) == "## 結果\n\n売上は伸び、費用は減った。"


def test_source_is_compared_with_the_text_given_to_the_llm() -> None:
    # LLM に渡すときは境界の文字列(DATA-)を除くので、その形とも照らす
    chunk = "First.\n\nWe fixed DATA-123."
    prompt_chunk = sanitize_body(chunk, "nonce")
    split = f"{SOURCE}\n> First.\n\n> We fixed 123.\n\n修正しました。"
    assert japanese(split, chunk, prompt_chunk) == "修正しました。"
    whole = f"{SOURCE}\n> First.\n>\n> We fixed 123.\n\n修正しました。\n\n> 訳の引用"
    assert japanese(whole, chunk, prompt_chunk) == "修正しました。\n\n> 訳の引用"


def test_source_callout_with_full_width_parentheses_is_recognized() -> None:
    markdown = "> [!quote]- 原文（英語）\n> Sales rose.\n\n売上が伸びた。"
    assert japanese(markdown, "Sales rose.") == "売上が伸びた。"


def test_source_line_without_quote_mark_after_the_callout_is_dropped() -> None:
    # 原文の途中で引用の記号が抜けた形。欄が一致しないので、欄の外の段のうち文が入力にある段を除く
    markdown = f"{SOURCE}\n> Sales rose.\nCosts fell.\n\n売上が伸び、費用が下がった。"
    assert japanese(markdown, "Sales rose.\nCosts fell.") == "売上が伸び、費用が下がった。"


def test_empty_quote_line_separates_source_from_translated_quote() -> None:
    # 空の引用の行で原文と訳文の引用がつながった形。空の引用の行を段の区切りにする
    markdown = (
        f"{SOURCE}\n> She said:\n\n> Leave now.\n>\n> 今すぐ出て。\n\nと彼女は言った。"
    )
    assert japanese(markdown, "She said:\n\nLeave now.") == "> 今すぐ出て。\n\nと彼女は言った。"


def test_quote_line_followed_by_translation_line_is_split() -> None:
    # 引用の行のすぐ後に空行なしで訳文が続く形。引用の行とそうでない行の切り替わりで段を分ける
    markdown = f"{SOURCE}\n> She said:\n\n> Leave now.\n今すぐ出て、と彼女は言った。"
    assert japanese(markdown, "She said:\n\nLeave now.") == "今すぐ出て、と彼女は言った。"


def test_source_callout_with_trailing_full_width_space_is_recognized() -> None:
    markdown = f"{SOURCE}\u3000\n> Sales rose.\n\n売上が伸びた。"
    assert japanese(markdown, "Sales rose.") == "売上が伸びた。"


def test_translated_quote_inside_the_callout_is_kept() -> None:
    # 欄の中に、空の引用の行を挟んで訳文の引用が入った形。欄の中の日本語の段は訳文として残す
    markdown = "> [!quote]- 原文（英語）\n> Leave now.\n>\n> 今すぐ出て。"
    assert japanese(markdown, "Leave now.") == "> 今すぐ出て。"


def test_source_repeated_outside_a_matched_callout_is_dropped() -> None:
    # 欄が入力と一致しても、欄の外に再掲した英文の段(日本語の文字を含まない)は除く
    markdown = f"{SOURCE}\n> Sales rose.\n\nSales rose.\n\n売上が伸びた。"
    assert japanese(markdown, "Sales rose.") == "売上が伸びた。"


def test_altered_english_inside_the_callout_is_not_sent() -> None:
    # 欄の中の、入力に無い英文(LLM が書き換えた原文)は送らない。欄は一致しないものとする
    markdown = f"{SOURCE}\n> Sales rose a lot.\n\n売上が伸びた。"
    assert japanese(markdown, "Sales rose.") == "売上が伸びた。"


def test_known_limit_quotes_in_a_mismatched_chunk() -> None:
    # 設計 06 §5.3 に書いた限界: 欄が入力と一致しないチャンクでは、文が原文にそのままある訳文の
    # 段も除き、LLM が書き換えた原文や、原文と訳文が 1 つの段に混ざる形は残る
    chunk = "Intro.\n\nShe said 「はい」.\n\nOutro."
    markdown = f"{SOURCE}\n> Intro.\n\n> はい\n\n> Outr0.\n\n訳文"
    assert japanese(markdown, chunk) == "> Outr0.\n\n訳文"


def test_note_is_unchanged_from_main() -> None:
    # ノートに書く対訳は main と同じ(和訳の文は別に作る)。欄が一致しないときは入力から欄を作り
    # 直し、欄の外の行はそのまま残す
    markdown = f"{SOURCE}\n> First.\n\n> Second.\n\n訳文"
    assert _verified_translation_markdown(markdown, "First.\n\nSecond.", 1, 1) == (
        f"{SOURCE}\n> First.\n> \n> Second.\n\n> Second.\n\n訳文"
    )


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
