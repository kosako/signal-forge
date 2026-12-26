"""これまでの深掘りの解説の取り込み(`intel import-explainers`。GH#764)。"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable
from pathlib import Path

import pytest
from typer.testing import CliRunner

from app import deepdive
from app.cli import app
from app.config import Config, ObsidianConfig
from app.dig import DigCandidate
from app.dig_prompt import DigDraft
from app.note_body import EXPLAINER_TAIL, explainer_body
from app.note_import import import_explainers
from app.vault_guard import VaultGuard, VaultStalled
from tests import test_reader_list as listed
from tests.test_deepdive import FULL_NOTE, finding, quote
from tests.test_delivery import add_item

db_path, conn = listed.db_path, listed.conn
WEB, POST = "https://a.example/1", "https://x.com/u/status/1"
QUOTES = [quote("Raw one.", ja="投稿の文その一"), quote("Raw two.", ja="投稿の文その二")]
FINDINGS = (finding(problem="投稿の文を引いた指摘"), finding(problem="投稿の文を引いた別の指摘"))
MEMO = "\n本人のメモ\n" + EXPLAINER_TAIL + "本人のメモ\n"
TAKE = (
    "\n**take**(2026-10-02 09:00・Telegram のリプライ・記録番号 1)\n\n本人の感想\n"
    + EXPLAINER_TAIL
    + "本人のメモ\n"
)


@pytest.fixture
def config(tmp_path: Path, db_path: Path) -> Config:
    vault = tmp_path / "vault"
    (vault / "SignalForge" / "DeepDive").mkdir(parents=True)
    (tmp_path / "config.toml").write_text(
        f'[storage]\ndb_path = "{db_path}"\n[obsidian]\nvault_path = "{vault}"\n'
    )
    return Config(config_dir=tmp_path, obsidian=ObsidianConfig(vault_path=str(vault)))


def folder(config: Config) -> Path:
    return Path(config.obsidian.vault_path) / "SignalForge" / "DeepDive"


def add_note(
    conn,
    config: Config,
    url: str = WEB,
    *,
    quotes: list = QUOTES,
    review: deepdive.ReviewOutcome | None = None,
    note: str = FULL_NOTE,
    edit: Callable[[str], str] = lambda text: text + TAKE,
) -> str:
    """公開済みの深掘りを 1 件加える。今の生成で DB に残る本文(取り込みの正解)を返す。"""
    item_id = add_item(conn, url, title="Raw", title_ja="見出し")
    row_id = conn.execute(
        "INSERT INTO dig_results (item_id, note_name, card_text, review_status, review_findings,"
        " published_at) VALUES (?, ?, 'カード', ?, ?, '2026-10-01T00:00:00Z')",
        (
            item_id,
            f"20261001-{item_id}-見出し",
            review and review.status,
            json.dumps([f.model_dump() for f in review.findings]) if review else None,
        ),
    ).lastrowid
    candidate = DigCandidate(
        item_id=item_id,
        angle=None,
        requested=True,
        queue_updated_at=None,
        queue_requested_at=None,
        title="Raw",
        author="書き手",
        published_at=None,
        canonical_url=url,
        body="Raw one. Raw two.",
        language="en",
        title_ja="見出し",
        summary="要約",
    )
    draft = DigDraft(
        title_ja="見出し",
        writer_stance="w",
        for_you="y",
        for_world="w",
        note_markdown=note,
        quotes=quotes,
    )
    text = deepdive._explainer_note(candidate, draft, None, review)
    (folder(config) / f"20261001-{row_id}-見出し.md").write_text(edit(text), encoding="utf-8")
    kept = deepdive._explainer_note(candidate, draft, None, review, excerpts=url != POST)
    return explainer_body(kept)


def kept(conn) -> list[str | None]:
    return [r[0] for r in conn.execute("SELECT kept_note_markdown FROM dig_results ORDER BY id")]


def run(conn, config, *, write: bool = True):
    report = import_explainers(conn, config, VaultGuard(), write=write)
    return report.imported, report.skipped


@pytest.mark.parametrize("url", [WEB, POST])
@pytest.mark.parametrize("quotes", [QUOTES, []])
@pytest.mark.parametrize(
    "note", [FULL_NOTE, "## 概要\n\n原文から分かること", "## 概要\n\n| a |\n| --- |"]
)
@pytest.mark.parametrize(
    "review",
    [
        None,
        deepdive.ReviewOutcome("clean", "m"),
        deepdive.ReviewOutcome("revised", "m", FINDINGS),
        deepdive.ReviewOutcome("revise_failed", "m", FINDINGS),
        deepdive.ReviewOutcome("failed", "m"),
        deepdive.ReviewOutcome("skipped"),
    ],
)
def test_same_text_as_a_new_explainer(conn, config, url, quotes, note, review) -> None:
    # 今の生成が DB に残す本文と、1 文字も違わない。手書き欄から後ろは入らない
    expected = add_note(conn, config, url, quotes=quotes, review=review, note=note)
    assert run(conn, config) == ([1], {})
    assert kept(conn) == [expected]
    assert "本人の" not in expected and (url == WEB or "投稿の文" not in expected)


def test_import_is_repeatable_and_never_touches_the_vault(conn, config) -> None:
    add_note(conn, config)
    add_note(conn, config, "https://a.example/2")
    conn.execute("UPDATE dig_results SET kept_note_markdown = '今の解説' WHERE id = 1")

    def notes() -> dict[str, tuple[str, int]]:
        return {
            p.name: (hashlib.sha256(p.read_bytes()).hexdigest(), p.stat().st_mtime_ns)
            for p in folder(config).iterdir()
        }

    before = notes()
    assert run(conn, config, write=False) == ([2], {})
    assert kept(conn) == ["今の解説", None]  # 数えるだけなら書かない
    assert run(conn, config) == ([2], {})
    after = kept(conn)
    assert after[0] == "今の解説" and after[1]
    assert run(conn, config) == ([], {})
    assert (kept(conn), notes()) == (after, before)


def test_imported_rows_can_be_told_apart(conn, config) -> None:
    # runbook §23 の戻し方は、今の生成が記帳する文(frontmatter から始まる)を残す
    add_note(conn, config)
    add_note(conn, config, "https://a.example/2")
    conn.execute(
        "UPDATE dig_results SET kept_note_markdown = '---\nid: 2\n---\n\n今の解説' WHERE id = 2"
    )
    run(conn, config)
    runbook = Path("ops/runbook.md").read_text(encoding="utf-8")
    [undo] = re.findall(r'"(UPDATE dig_results SET kept_note_markdown[^"]*;) SELECT', runbook)
    conn.execute(undo)
    assert kept(conn) == [None, "---\nid: 2\n---\n\n今の解説"]


@pytest.mark.parametrize(
    ("url", "edit", "reason"),
    [
        (WEB, lambda t: t.replace(EXPLAINER_TAIL, "\n"), "手書き欄の始まり"),
        (WEB, lambda t: t.replace("id: 1\n", "id: 7\n"), "この深掘りのノートではない"),
        (
            WEB,
            lambda t: t.replace("kind: deepdive\n", "kind: item\n"),
            "この深掘りのノートではない",
        ),
        (WEB, lambda t: "", "この深掘りのノートではない"),
        (WEB, lambda t: t[: t.index("\n---\n") + 5] + EXPLAINER_TAIL, "本文が無い"),
        # 本文に区切り線があると、戻すときに今の生成の文と見分けられないか、手書き欄の始まりと紛れる
        (WEB, lambda t: t.replace("\n---\n", "\n---\n---\nx: 1\n---\n", 1), "区切り線がある"),
        (WEB, lambda t: t.replace("\n---\n", "\n---\n\n---\n\n", 1), "区切り線がある"),
        # 最初の手書き欄の始まりが崩れ、手書き欄の中に同じ文がある
        (WEB, lambda t: t.replace("---\n\n(この下", "---\n(この下") + MEMO, "手書き欄の始まり"),
        (WEB, lambda t: t.replace("---\n\n(この下", "(この下") + MEMO, "手書き欄の始まり"),
        (
            WEB,
            lambda t: t.replace("---\n\n(この下は手書きメモ・take 領域)", "この 下は") + MEMO,
            "手書き欄",
        ),
        (
            WEB,
            lambda t: t.replace("---\n\n(この下は手書きメモ・take 領域)", "手書 きメモ") + MEMO,
            "手書き欄",
        ),
        (
            WEB,
            lambda t: t.replace("---\n\n(この下は手書きメモ・take 領域)", "take領 域") + MEMO,
            "手書き欄",
        ),
        (
            WEB,
            lambda t: t.replace("(この下は手書きメモ・take 領域)", "") + MEMO,
            "手書き欄の始まり",
        ),
        (WEB, lambda t: t.replace(EXPLAINER_TAIL, "\n") + TAKE, "手書き欄の始まり"),
        # 投稿を写した所を、形で見分けられない
        (POST, lambda t: t.replace("→ 一言", "一言"), "引用の節の形"),
        (POST, lambda t: "一言".join(t.rsplit("→ 一言", 1)), "引用の節の形"),
        (POST, lambda t: t.replace("## 原文から\n", "## 原文から \n"), "引用の節の形"),
        (POST, lambda t: t.replace("## 原文から\n", "## 引用\n"), "引用の節の形"),
        (POST, lambda t: t.replace("## 原文から\n", "\n"), "引用の節の形"),
        (POST, lambda t: t.replace("## 概要", "> 投稿の文\n\n## 概要"), "引用の節の形"),
        (POST, lambda t: t.replace("> 投稿の文", "投稿の文").replace("→ ", ""), "引用の節の形"),
        (
            POST,
            lambda t: t.replace("> 投稿の文", "投稿の文").replace("## 原文から", "## 引用"),
            "引用の節の形",
        ),
        (POST, lambda t: t.replace("> 2. ", "> "), "レビューの記録の形"),
        (POST, lambda t: t.replace("\n> 2. ", "\n\n> 2. "), "レビューの記録の形"),
        (
            POST,
            lambda t: t.replace("投稿の文を引いた", "\n> 投稿の文を引いた", 1),
            "レビューの記録の形",
        ),
        (
            POST,
            lambda t: t.replace("投稿の文を引いた別", "\n投稿の文を引いた別"),
            "レビューの記録の形",
        ),
        (POST, lambda t: t.replace("> 2. ", "> 3. "), "レビューの記録の形"),
        (POST, lambda t: t.replace("> [!", "> "), "レビューの記録の形"),
    ],
)
def test_unexpected_note_is_skipped_with_a_reason(conn, config, url, edit, reason) -> None:
    review = deepdive.ReviewOutcome("revised", "m", FINDINGS)
    add_note(conn, config, url, review=review, edit=edit)
    add_note(conn, config, "https://a.example/2")
    imported, skipped = run(conn, config)
    assert imported == [2]  # 残りは続ける
    [(found, ids)] = skipped.items()
    assert reason in found and ids == [1]
    assert kept(conn)[0] is None


def test_remote_embeds_are_escaped(conn, config) -> None:
    # 書き出す前に直すようになる(GH#377)より前のノートにも、外部の画像の読み込みを残さない
    image = "![図](https://img.example/a.png)"
    add_note(conn, config, edit=lambda t: t.replace("## 根拠の強さ", f"{image}\n\n## 根拠の強さ"))
    run(conn, config)
    assert f"\\{image}" in kept(conn)[0] and kept(conn)[0].count(image) == 1


def test_unreadable_notes_are_skipped(conn, config, tmp_path) -> None:
    for number in range(1, 5):
        add_note(conn, config, f"https://a.example/{number}")
    first, second, third, _ = sorted(folder(config).iterdir())
    first.unlink()
    second.write_bytes(b"\xff\xfe")
    (tmp_path / "outside.md").write_text(third.read_text())
    third.unlink()
    third.symlink_to(tmp_path / "outside.md")  # vault の外は読まない
    imported, skipped = run(conn, config)
    assert imported == [4]
    assert list(skipped.values()) == [[1], [2], [3]]


def test_stalled_vault_stops_and_can_be_continued(conn, config) -> None:
    for number in range(1, 4):
        add_note(conn, config, f"https://a.example/{number}")

    class Stalls(VaultGuard):
        calls = 0

        def call(self, fn):
            self.calls += 1
            if self.calls == 2:
                raise VaultStalled("止まった")
            return super().call(fn)

    report = import_explainers(conn, config, Stalls(), write=True)
    assert (report.imported, report.skipped) == ([1], {"vault が応答しない": [2, 3]})
    assert run(conn, config) == ([2, 3], {})


def test_rows_that_are_not_ready_or_withdrawn_are_left_alone(conn, config) -> None:
    add_note(conn, config)
    add_note(conn, config, "https://a.example/2")
    conn.execute("UPDATE dig_results SET published_at = NULL WHERE id = 1")
    conn.execute("INSERT INTO withdrawals (kind, ref_id) VALUES ('item', 2), ('investigation', 1)")
    assert run(conn, config) == ([], {})
    conn.execute("UPDATE dig_results SET published_at = '2026-10-01T00:00:00Z'")
    assert run(conn, config) == ([1], {})


def test_command(conn, config, db_path) -> None:
    add_note(conn, config)
    add_note(conn, config, "https://a.example/2", edit=lambda text: "")

    def command(*args: str):
        result = CliRunner().invoke(
            app, ["import-explainers", "--config-dir", str(config.config_dir), *args]
        )
        assert result.exit_code == 0
        return result.stdout.splitlines()

    counted = command()
    assert counted[0] == "取り込める解説: 1 件"
    assert "1 件(dig_results.id: 2)" in counted[1] and "--write" in counted[2]
    assert kept(conn) == [None, None]
    assert command("--write") == ["取り込んだ解説: 1 件", counted[1]]
    assert kept(conn)[0] and kept(conn)[1] is None


def test_command_needs_a_vault(conn, tmp_path, db_path) -> None:
    (tmp_path / "config.toml").write_text(f'[storage]\ndb_path = "{db_path}"\n')
    result = CliRunner().invoke(app, ["import-explainers", "--config-dir", str(tmp_path)])
    assert result.exit_code == 1 and "vault_path が未設定" in result.stderr
