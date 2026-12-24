"""⭐ 保存版の一覧(`intel kept`。GH#757)。"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
from typer.testing import CliRunner

from app.cli import app
from app.config import Config, ObsidianConfig
from app.db import apply_migrations, connect
from app.keep_list import render_kept
from tests.test_delivery import add_item


@pytest.fixture
def conn(tmp_path: Path) -> sqlite3.Connection:
    db_path = tmp_path / "intel.db"
    conn = connect(db_path)
    apply_migrations(conn, db_path)
    conn.execute("INSERT INTO sources (type, name) VALUES ('rss', 'feed')")  # id=2
    yield conn
    conn.close()


@pytest.fixture
def config(tmp_path: Path) -> Config:
    return Config(config_dir=tmp_path, obsidian=ObsidianConfig(vault_path="/vault"))


def keep(conn, item_id: int, kept_at: str) -> None:
    conn.execute("INSERT INTO item_keeps (item_id, kept_at) VALUES (?, ?)", (item_id, kept_at))


def add_dig(conn, item_id: int, name: str, *, source: str | None = None, published=True) -> None:
    conn.execute(
        "INSERT INTO dig_results (item_id, note_name, source_note_name, card_text, published_at)"
        " VALUES (?, ?, ?, 'カード', ?)",
        (item_id, name, source, "2026-12-01T00:00:00Z" if published else None),
    )


def test_lists_kept_items_newest_first(conn, config) -> None:
    dug = add_item(
        conn, "https://a.example/dug", title="Raw", title_ja="掘った記事", summary="要約A"
    )
    plain = add_item(conn, "https://a.example/plain", title="読んだ記事", summary="要約B")
    add_item(conn, "https://a.example/other", title="付けていない記事")
    conn.execute("UPDATE analyses SET topic = '話題X' WHERE item_id = ?", (dug,))
    keep(conn, dug, "2026-12-01T00:00:00Z")
    keep(conn, plain, "2026-12-02T16:00:00Z")  # JST では翌日
    add_dig(conn, dug, "前の深掘り")
    add_dig(conn, dug, "掘り直し", source="掘り直し-対訳")
    add_dig(conn, dug, "未公開", published=False)
    conn.execute(
        "INSERT INTO item_notes (item_id, note, created_at)"
        " VALUES (?, '比べ方の観点が良い', '2026-12-01T03:00:00Z')",
        (dug,),
    )

    lines = render_kept(conn, config).split("\n")

    assert lines[0] == "⭐ 保存版(全 2 件。付けた日の新しい順)"
    assert "データとして扱う" in lines[1]
    assert lines[2:] == [
        "",
        f"■ 2026-12-03 読んだ記事(item {plain})",
        "  URL: https://a.example/plain",
        "  分野: 課題直結",
        "  要約: 要約B",
        "",
        f"■ 2026-12-01 掘った記事(item {dug})",
        "  URL: https://a.example/dug",
        "  分野: 課題直結 / 話題X",
        "  要約: 要約A",
        "  自分のリプライ(2026-12-01): 比べ方の観点が良い",
        "  深掘り: /vault/SignalForge/DeepDive/掘り直し.md",
        "  原文・対訳: /vault/SignalForge/DeepDive/掘り直し-対訳.md",
        "  深掘り: /vault/SignalForge/DeepDive/前の深掘り.md",
    ]


def test_shows_the_latest_analysis_once(conn, config) -> None:
    item = add_item(conn, "https://a.example/1", title_ja="前の題名", summary="前の要約")
    conn.execute(
        "INSERT INTO analyses (item_id, title_ja, summary, category, relevance_score, novelty,"
        " recommendation_reason, implication, engine, model, prompt_version, input_hash,"
        " analyzed_at) VALUES (?, '今の題名', '今の要約', '課題直結', 80, 'new', '理由', '示唆',"
        " 'codex-cli', 'm', 'analyze-v001', 'h2', '2099-01-01T00:00:00Z')",
        (item,),
    )
    keep(conn, item, "2026-12-01T00:00:00Z")

    text = render_kept(conn, config)

    assert "今の題名" in text and "今の要約" in text
    assert "前の題名" not in text and "前の要約" not in text
    assert "全 1 件" in text and text.count("■") == 1


def test_external_text_stays_on_one_line_without_control_characters(conn, config) -> None:
    # 外部由来の題名と要約で、一覧の行を偽ったり、端末を操作したりできない
    esc, csi = chr(0x1B), chr(0x9B)
    item = add_item(
        conn,
        "https://a.example/1",
        title=f"題名{esc}[31m赤\n■ 2026-12-31 偽の記事(item 9)",
        summary=f"1 行目\r\n  深掘り: /etc/passwd{csi}2J",
    )
    keep(conn, item, "2026-12-01T00:00:00Z")

    text = render_kept(conn, config)

    assert not [c for c in text if (ord(c) < 32 and c != "\n") or 0x7F <= ord(c) <= 0x9F]
    assert [line for line in text.split("\n") if line.startswith("■")] == [
        f"■ 2026-12-01 題名 [31m赤 ■ 2026-12-31 偽の記事(item 9)(item {item})"
    ]
    assert not [line for line in text.split("\n") if line.startswith("  深掘り:")]


def test_note_path_keeps_spaces_and_stays_on_one_line(conn, tmp_path) -> None:
    # 連続する空白は path の一部。1 個に潰すと、表示した path でノートを開けない
    vault = "/My  Vault" + chr(0x0A) + chr(0x1B) + chr(0x2028) + "x"
    item = add_item(conn, "https://a.example/1")
    keep(conn, item, "2026-12-01T00:00:00Z")
    add_dig(conn, item, "二つ  空白")
    config = Config(config_dir=tmp_path, obsidian=ObsidianConfig(vault_path=vault))

    escaped = "/My  Vault@n@x1b@u2028x".replace("@", chr(0x5C))
    line = f"  深掘り: {escaped}/SignalForge/DeepDive/二つ  空白.md"
    assert render_kept(conn, config).split(chr(0x0A))[-1] == line


def test_all_parts_are_read_at_the_same_point_in_time(conn, config, tmp_path) -> None:
    # 記事を読んだ直後に、受信デーモンが ⭐ を外した
    item = add_item(conn, "https://a.example/1")
    keep(conn, item, "2026-12-01T00:00:00Z")
    add_dig(conn, item, "ノート")
    reader = sqlite3.connect(tmp_path / "intel.db")
    reader.row_factory = sqlite3.Row

    def undo_before_notes(statement: str) -> None:
        if "FROM item_notes" in statement:
            conn.execute("DELETE FROM item_keeps")

    reader.set_trace_callback(undo_before_notes)
    text = render_kept(reader, config)
    reader.set_trace_callback(None)

    assert "深掘り: /vault/SignalForge/DeepDive/ノート.md" in text
    assert render_kept(reader, config).startswith("⭐ 保存版にした記事はありません")
    reader.close()


def test_item_without_analysis_and_vault(conn, tmp_path) -> None:
    # 分析の前に送った URL の投入などでも、保存版の行は落とさない
    item = conn.execute(
        "INSERT INTO items (source_id, url, canonical_url, content_hash) "
        "VALUES (2, 'https://a.example/1', 'https://a.example/1', 'sha256:x')"
    ).lastrowid
    keep(conn, item, "2026-12-01T00:00:00Z")
    add_dig(conn, item, "ノート")

    text = render_kept(conn, Config(config_dir=tmp_path))

    assert f"(タイトルなし)(item {item})" in text
    assert "要約: (まだ分析していない)" in text
    assert "分野:" not in text
    assert "深掘り: SignalForge/DeepDive/ノート.md" in text


def test_empty_list_tells_how_to_add(conn, config) -> None:
    add_item(conn, "https://a.example/1")
    assert render_kept(conn, config).startswith("⭐ 保存版にした記事はありません")


def write_config(tmp_path: Path, db_name: str = "intel.db") -> Path:
    conf = tmp_path / "conf"
    conf.mkdir()
    (conf / "config.toml").write_text(
        f'[storage]\ndb_path = "{tmp_path / db_name}"\n', encoding="utf-8"
    )
    return conf


def test_cli_only_reads_the_db(conn, tmp_path) -> None:
    keep(conn, add_item(conn, "https://a.example/1"), "2026-12-01T00:00:00Z")
    conn.commit()
    conn.close()
    before = (tmp_path / "intel.db").read_bytes()

    result = CliRunner().invoke(app, ["kept", "--config-dir", str(write_config(tmp_path))])

    assert result.exit_code == 0
    assert "⭐ 保存版(全 1 件" in result.output
    assert (tmp_path / "intel.db").read_bytes() == before


def test_cli_does_not_create_or_migrate_the_db(tmp_path) -> None:
    conf = write_config(tmp_path)
    result = CliRunner().invoke(app, ["kept", "--config-dir", str(conf)])
    assert isinstance(result.exception, SystemExit) and result.exit_code == 1
    assert "DB がまだ無い" in result.output
    assert not (tmp_path / "intel.db").exists()

    sqlite3.connect(tmp_path / "intel.db").execute("CREATE TABLE items (id INTEGER)").close()
    before = (tmp_path / "intel.db").read_bytes()
    result = CliRunner().invoke(app, ["kept", "--config-dir", str(conf)])
    assert isinstance(result.exception, SystemExit) and result.exit_code == 1
    assert "migration" in result.output
    assert (tmp_path / "intel.db").read_bytes() == before


@pytest.mark.parametrize("command", ["kept", "x-insights", "focus", "weekly"])
@pytest.mark.parametrize("name", ["intel.db#2", "intel.db?mode=rwc", "100%41.db"])
def test_display_commands_open_the_configured_file(tmp_path, command, name) -> None:
    # URI の区切りになる文字を含む名前でも、別の file を開いたり作ったりしない
    conf = write_config(tmp_path, name)
    result = CliRunner().invoke(app, [command, "--config-dir", str(conf)])
    assert isinstance(result.exception, SystemExit) and result.exit_code == 1
    assert "DB がまだ無い" in result.output
    assert [path.name for path in tmp_path.iterdir()] == ["conf"]

    db_path = tmp_path / name
    conn = connect(db_path)
    apply_migrations(conn, db_path)
    conn.close()
    result = CliRunner().invoke(app, [command, "--config-dir", str(conf)])
    assert result.exit_code == 0, result.output
