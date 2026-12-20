"""深掘りカードの 🇯🇵 和訳(GH#708)の文の作り方と、Telegram の 1 通ずつへの分け方。"""

from __future__ import annotations

from app.deepdive import translation_ja_text
from app.delivery.telegram import (
    ANSWER_TEXT_MAX_CHARS,
    TRANSLATION_MAX_MESSAGES,
    translation_messages,
    visible_length,
)

SOURCE = "> [!quote]- 原文(英語)"


def test_translation_text_drops_source_callouts_and_keeps_japanese() -> None:
    translation = (
        f"{SOURCE}\n> First paragraph.\n>\n> Second.\n\n## 見出し\n\n訳の 1 段落目\n\n"
        f"  {SOURCE}\n  > Third.\n\n訳の 2 段落目\n\n> 記事の中の引用(訳)\n\n\n\n"
        "> [!warning] 長さ上限により以降の対訳は打ち切り(原典 URL を参照)\n"
    )
    assert translation_ja_text(translation) == (
        "## 見出し\n\n訳の 1 段落目\n\n訳の 2 段落目\n\n> 記事の中の引用(訳)\n\n"
        "(長さの上限で、ここから後は訳していません。元記事を見てください)"
    )


def test_translation_text_is_none_without_japanese() -> None:
    assert translation_ja_text("") is None
    assert translation_ja_text(f"{SOURCE}\n> Only the source.\n") is None


def test_translation_messages_escape_and_bold_headings() -> None:
    assert translation_messages("# 題 #\n<i>本文</i> & [リンク](https://x.example)") == [
        "<b>🇯🇵 和訳 1/1</b>\n\n<b>題</b>\n&lt;i&gt;本文&lt;/i&gt; &amp; [リンク](https://x.example)"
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
    assert messages[-1].endswith(
        "(長いので、ここまでにしました。続きは PC の Obsidian の対訳ノートにあります)"
    )
    assert all(visible_length(text) <= ANSWER_TEXT_MAX_CHARS for text in messages)
