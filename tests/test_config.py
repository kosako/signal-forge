from dataclasses import fields
from pathlib import Path

import pytest

from app.config import _SECTIONS, Config, ConfigError, load_config, load_env


def write_config(tmp_path: Path, body: str) -> Path:
    (tmp_path / "config.toml").write_text(body, encoding="utf-8")
    return tmp_path


def empty_config(tmp_path: Path) -> Path:
    """空の config.toml だけを置いた別の設定ディレクトリ(全キーが既定値になる)。"""
    config_dir = tmp_path / "empty"
    config_dir.mkdir()
    return write_config(config_dir, "")


def test_missing_file_fails_with_searched_path(tmp_path: Path) -> None:
    # 既定値で続けると、--config-dir の誤指定や設定の消失で既定の DB を変更する(GH#338)
    with pytest.raises(ConfigError, match="config.toml が存在しない") as e:
        load_config(tmp_path / "nowhere")
    assert str(tmp_path / "nowhere" / "config.toml") in str(e.value)


def test_empty_file_returns_defaults(tmp_path: Path) -> None:
    config = load_config(write_config(tmp_path, ""))
    assert isinstance(config, Config)
    assert config.digest.max_items == 10
    assert config.retention.cache_ttl_days == 30
    assert config.retention.x_cache_ttl_days == 7
    assert config.llm.engine == "codex-cli"
    assert config.run.pre_delivery_budget_s == 1680
    assert config.run.optional_llm_budget_s == 300
    assert config.x.enabled is False
    assert config.db_path == Path.home() / ".local" / "share" / "intel" / "intel.db"


@pytest.mark.parametrize("value", ["0", "-1", "1.5", "true"])
def test_run_budget_requires_positive_integer(tmp_path: Path, value: str) -> None:
    write_config(tmp_path, f"[run]\npre_delivery_budget_s = {value}\n")
    with pytest.raises(ConfigError):
        load_config(tmp_path)
    write_config(tmp_path, "[run]\npre_delivery_budget_s = 900\n")
    assert load_config(tmp_path).run.pre_delivery_budget_s == 900


@pytest.mark.parametrize("value", ["0", "-1", "1.5", "true"])
def test_optional_llm_budget_requires_positive_integer(tmp_path: Path, value: str) -> None:
    write_config(tmp_path, f"[run]\noptional_llm_budget_s = {value}\n")
    with pytest.raises(ConfigError):
        load_config(tmp_path)
    write_config(tmp_path, "[run]\noptional_llm_budget_s = 180\n")
    assert load_config(tmp_path).run.optional_llm_budget_s == 180


def test_analysis_section_lists_become_tuples(tmp_path: Path) -> None:
    write_config(
        tmp_path,
        '[analysis]\nblock_domains = ["spam.example"]\nblock_keywords = ["宣伝"]\n'
        "daily_llm_limit = 100\n",
    )
    config = load_config(tmp_path)
    assert config.analysis.block_domains == ("spam.example",)
    assert config.analysis.block_keywords == ("宣伝",)
    assert config.analysis.daily_llm_limit == 100


@pytest.mark.parametrize("keyword", ['""', '" "', '"\\t"'])
def test_analysis_rejects_empty_block_keyword(tmp_path: Path, keyword: str) -> None:
    write_config(tmp_path, f'[analysis]\nblock_keywords = ["宣伝", {keyword}]\n')
    with pytest.raises(ConfigError) as exc:
        load_config(tmp_path)
    assert "[analysis].block_keywords" in str(exc.value)
    assert "すべてのタイトル" in str(exc.value)


@pytest.mark.parametrize(
    ("keywords", "expected"),
    [('" 宣伝"', (" 宣伝",)), ("", ())],
)
def test_analysis_accepts_nonempty_or_empty_block_keywords(
    tmp_path: Path, keywords: str, expected: tuple[str, ...]
) -> None:
    write_config(tmp_path, f"[analysis]\nblock_keywords = [{keywords}]\n")
    assert load_config(tmp_path).analysis.block_keywords == expected


def test_analysis_rejects_nonpositive_and_bad_list(tmp_path: Path) -> None:
    write_config(tmp_path, "[analysis]\ndaily_llm_limit = 0\n")
    with pytest.raises(ConfigError, match="正の整数"):
        load_config(tmp_path)
    write_config(tmp_path, "[analysis]\nblock_domains = [1, 2]\n")
    with pytest.raises(ConfigError, match="型が不正"):
        load_config(tmp_path)


def test_x_search_parse_and_defaults(tmp_path: Path) -> None:
    write_config(tmp_path, '[x_search]\nslots = ["ai agents", "llm"]\n')
    config = load_config(tmp_path)
    assert config.x_search.slots == ("ai agents", "llm")
    assert config.x_search.daily_read_cap == 35
    assert config.x.combined_daily_read_cap == 165
    assert load_config(empty_config(tmp_path)).x_search.slots == ()  # 既定 = 検索無効


def test_x_search_slots_validation(tmp_path: Path) -> None:
    write_config(tmp_path, '[x_search]\nslots = ["a", "b", "c", "d"]\n')
    with pytest.raises(ConfigError, match="最大 3 本"):  # 増やさない設計の担保(ADR 0001)
        load_config(tmp_path)
    write_config(tmp_path, '[x_search]\nslots = ["a", "a"]\n')
    with pytest.raises(ConfigError, match="重複"):
        load_config(tmp_path)
    write_config(tmp_path, '[x_search]\nslots = ["a", " "]\n')
    with pytest.raises(ConfigError, match="空のクエリ"):
        load_config(tmp_path)
    write_config(tmp_path, f'[x_search]\nslots = ["{"x" * 500}"]\n')
    with pytest.raises(ConfigError, match="長すぎる"):  # 括弧と自動付加分込みで 512 超
        load_config(tmp_path)


def test_x_search_slot_length_counts_grouping_parens(tmp_path: Path) -> None:
    # 送るクエリは「(スロット) -is:retweet -is:reply」(GH#230)。括弧の 2 字も 512 字に数える:
    # 512 - len("() -is:retweet -is:reply") = 488 字までのスロットは通し、489 字は止める
    write_config(tmp_path, f'[x_search]\nslots = ["{"x" * 488}"]\n')
    assert load_config(tmp_path).x_search.slots == ("x" * 488,)
    write_config(tmp_path, f'[x_search]\nslots = ["{"x" * 489}"]\n')
    with pytest.raises(ConfigError, match="長すぎる"):
        load_config(tmp_path)


@pytest.mark.parametrize(
    "slot",
    [
        "ai) OR (llm",  # 囲むと (ai) OR (llm) -is:retweet -is:reply → 除外が llm の側だけ
        "(ai OR llm",
        "ai OR llm)",
        '"ai OR llm',  # 閉じていない引用符が囲んだ閉じ括弧と除外句を飲み込む
    ],
)
def test_x_search_slot_rejects_unbalanced_parens_or_quotes(tmp_path: Path, slot: str) -> None:
    # 括弧で囲んでも途中で閉じるスロットは、除外句が全体に掛からない(GH#230)。起動時に止める
    write_config(tmp_path, f"[x_search]\nslots = ['{slot}']\n")  # TOML のリテラル文字列
    with pytest.raises(ConfigError, match="対応していない"):
        load_config(tmp_path)


def test_x_search_slot_accepts_nested_parens_and_parens_in_quotes(tmp_path: Path) -> None:
    slots = ("((ai OR llm) agents) lang:ja", '"ai :)" OR llm')  # 引用符の中の括弧は数えない
    write_config(tmp_path, f"[x_search]\nslots = ['{slots[0]}', '{slots[1]}']\n")
    assert load_config(tmp_path).x_search.slots == slots


def test_x_search_cap_requires_min_page_per_slot(tmp_path: Path) -> None:
    # 20 // 3 = 6 < 10(search/recent の max_results 下限)→ 黙って 0 件にせず起動時に止める
    write_config(tmp_path, '[x_search]\nslots = ["a", "b", "c"]\ndaily_read_cap = 20\n')
    with pytest.raises(ConfigError, match="少なすぎる"):
        load_config(tmp_path)


def test_x_combined_cap_cross_validation(tmp_path: Path) -> None:
    # slots ありで内訳合計(130 + 40)が合算 cap 165 を超える → エラー(ADR 0001 予算配分)
    write_config(tmp_path, '[x_search]\nslots = ["a"]\ndaily_read_cap = 40\n')
    with pytest.raises(ConfigError, match="combined_daily_read_cap"):
        load_config(tmp_path)
    # slots が空なら検索 cap は合算に数えない(130 ≤ 165 で通る)
    write_config(tmp_path, "[x_search]\ndaily_read_cap = 40\n")
    assert load_config(tmp_path).x_search.daily_read_cap == 40
    # 合算 cap 自体を上げれば通る(単一ノブ)
    write_config(
        tmp_path,
        '[x]\ncombined_daily_read_cap = 170\n[x_search]\nslots = ["a"]\ndaily_read_cap = 40\n',
    )
    assert load_config(tmp_path).x.combined_daily_read_cap == 170


def test_db_path_configurable(tmp_path: Path) -> None:
    write_config(tmp_path, f'[storage]\ndb_path = "{tmp_path}/custom.db"\n')
    assert load_config(tmp_path).db_path == tmp_path / "custom.db"


def test_valid_config_overrides_defaults(tmp_path: Path) -> None:
    write_config(
        tmp_path,
        """
        [digest]
        max_items = 5

        [x]
        enabled = true
        daily_read_cap = 100
        unit_price_usd = 0.001

        [llm]
        engine = "claude-cli"

        [telegram]
        owner_user_id = 12345
        """,
    )
    config = load_config(tmp_path)
    assert config.digest.max_items == 5
    assert config.x.enabled is True
    assert config.x.unit_price_usd == 0.001
    assert config.llm.engine == "claude-cli"
    assert config.telegram.owner_user_id == 12345
    assert config.telegram.owner_chat_id is None


@pytest.mark.parametrize("value", ["0", "-12345", "true", "false"])
def test_telegram_owner_user_id_requires_positive_integer(tmp_path: Path, value: str) -> None:
    write_config(tmp_path, f"[telegram]\nowner_user_id = {value}\n")
    with pytest.raises(ConfigError) as excinfo:
        load_config(tmp_path)
    detail = str(excinfo.value).removeprefix(f"{tmp_path / 'config.toml'}: ")
    assert "[telegram].owner_user_id" in detail
    assert "1 以上の整数" in detail
    assert value.capitalize() not in detail


@pytest.mark.parametrize("value", [1, 12345])
def test_telegram_owner_user_id_accepts_positive_integer(tmp_path: Path, value: int) -> None:
    write_config(tmp_path, f"[telegram]\nowner_user_id = {value}\n")
    assert load_config(tmp_path).telegram.owner_user_id == value


@pytest.mark.parametrize("value", ["0", "true", "false"])
def test_telegram_owner_chat_id_requires_nonzero_integer(tmp_path: Path, value: str) -> None:
    write_config(tmp_path, f"[telegram]\nowner_chat_id = {value}\n")
    with pytest.raises(ConfigError) as excinfo:
        load_config(tmp_path)
    detail = str(excinfo.value).removeprefix(f"{tmp_path / 'config.toml'}: ")
    assert "[telegram].owner_chat_id" in detail
    assert "ゼロ以外の整数" in detail
    assert value.capitalize() not in detail


@pytest.mark.parametrize("value", [-12345, 1, 12345])
def test_telegram_owner_chat_id_accepts_nonzero_integer(tmp_path: Path, value: int) -> None:
    write_config(tmp_path, f"[telegram]\nowner_chat_id = {value}\n")
    assert load_config(tmp_path).telegram.owner_chat_id == value


def test_telegram_owner_ids_can_be_unset(tmp_path: Path) -> None:
    config = load_config(write_config(tmp_path, "[telegram]\n"))
    assert config.telegram.owner_user_id is None
    assert config.telegram.owner_chat_id is None


def test_unknown_section_fails(tmp_path: Path) -> None:
    write_config(tmp_path, "[degist]\nmax_items = 5\n")
    with pytest.raises(ConfigError, match="不明なセクション"):
        load_config(tmp_path)


def test_unknown_key_fails(tmp_path: Path) -> None:
    write_config(tmp_path, "[digest]\nmax_item = 5\n")
    with pytest.raises(ConfigError, match="不明なキー"):
        load_config(tmp_path)


def test_wrong_type_fails(tmp_path: Path) -> None:
    write_config(tmp_path, '[digest]\nmax_items = "ten"\n')
    with pytest.raises(ConfigError, match="型が不正"):
        load_config(tmp_path)


def test_bool_is_not_int(tmp_path: Path) -> None:
    write_config(tmp_path, "[digest]\nmax_items = true\n")
    with pytest.raises(ConfigError, match="型が不正"):
        load_config(tmp_path)


def test_invalid_engine_fails(tmp_path: Path) -> None:
    write_config(tmp_path, '[llm]\nengine = "gpt-web"\n')
    with pytest.raises(ConfigError, match="engine"):
        load_config(tmp_path)


@pytest.mark.parametrize("model", ["", " ", "--oss", "gpt 6"])
def test_codex_model_must_look_like_a_model_name(tmp_path: Path, model: str) -> None:
    write_config(tmp_path, f'[llm]\ncodex_model = "{model}"\n')
    with pytest.raises(ConfigError, match="codex_model"):
        load_config(tmp_path)


def test_nonpositive_value_fails(tmp_path: Path) -> None:
    write_config(tmp_path, "[digest]\nmax_items = 0\n")
    with pytest.raises(ConfigError, match="正の整数"):
        load_config(tmp_path)


def test_broken_toml_fails(tmp_path: Path) -> None:
    write_config(tmp_path, "[digest\n")
    with pytest.raises(ConfigError, match="構文エラー"):
        load_config(tmp_path)


def write_env(tmp_path: Path, body: str, mode: int = 0o600) -> Path:
    path = tmp_path / ".env"
    path.write_text(body, encoding="utf-8")
    path.chmod(mode)
    return path


def test_load_env_parses_and_strips_quotes(tmp_path: Path) -> None:
    write_env(tmp_path, '# comment\nX_API_KEY=abc123\nTELEGRAM_BOT_TOKEN="tok:en"\n\n')
    env = load_env(tmp_path)
    assert env == {"X_API_KEY": "abc123", "TELEGRAM_BOT_TOKEN": "tok:en"}


def test_load_env_rejects_world_readable(tmp_path: Path) -> None:
    write_env(tmp_path, "X_API_KEY=abc\n", mode=0o644)
    with pytest.raises(ConfigError, match="chmod 600"):
        load_env(tmp_path)


def test_load_env_accepts_stricter_than_600(tmp_path: Path) -> None:
    write_env(tmp_path, "X_API_KEY=abc\n", mode=0o400)
    assert load_env(tmp_path) == {"X_API_KEY": "abc"}


def test_load_env_missing_file_returns_empty(tmp_path: Path) -> None:
    assert load_env(tmp_path) == {}


def test_load_env_rejects_malformed_line(tmp_path: Path) -> None:
    write_env(tmp_path, "JUST_A_KEY\n")
    with pytest.raises(ConfigError, match="KEY=VALUE"):
        load_env(tmp_path)


def test_load_env_malformed_line_does_not_echo_content(tmp_path: Path) -> None:
    # 区切りの無い行は secret の一部(token の途中の改行・値だけの貼り付け)でありうるので、
    # 行番号と種別だけを出し、行の内容は先頭も含めて出さない(GH#205)
    write_env(tmp_path, "X_API_KEY=abc\nQz7Wk3Rv9Lm2Xp5Tn8Hd4Fj6\n")
    with pytest.raises(ConfigError, match=r"\.env:2: KEY=VALUE") as excinfo:
        load_env(tmp_path)
    assert "Qz7W" not in str(excinfo.value)


def test_telegram_timer_times_validated(tmp_path: Path) -> None:
    write_config(tmp_path, '[telegram]\nsurvey_time = "21:30"\nwatchdog_time = "07:15"\n')
    config = load_config(tmp_path)
    assert config.telegram.survey_time == "21:30"
    assert config.telegram.watchdog_time == "07:15"
    write_config(tmp_path, '[telegram]\nsurvey_time = "25:00"\n')
    with pytest.raises(ConfigError, match="HH:MM"):
        load_config(tmp_path)
    write_config(tmp_path, '[telegram]\nwatchdog_time = "7時"\n')
    with pytest.raises(ConfigError, match="HH:MM"):
        load_config(tmp_path)


def test_load_env_preserves_inner_and_unpaired_quotes(tmp_path: Path) -> None:
    # 剥がすのは「対になった囲みクォート」1組のみ。値に正当に含まれる引用符は壊さない
    env_path = tmp_path / ".env"
    env_path.write_text(
        "\n".join(
            [
                'PAIRED="abc"',
                "UNPAIRED='abc",
                "TRAILING=abc'",
                "INNER=a'b\"c",
                "NESTED='\"abc\"'",
            ]
        ),
        encoding="utf-8",
    )
    env_path.chmod(0o600)
    env = load_env(tmp_path)
    assert env["PAIRED"] == "abc"
    assert env["UNPAIRED"] == "'abc"
    assert env["TRAILING"] == "abc'"
    assert env["INNER"] == "a'b\"c"
    assert env["NESTED"] == '"abc"'  # 外側の1組だけ剥がす


def test_x_oauth2_parse_and_defaults(tmp_path: Path) -> None:
    config = load_config(
        write_config(tmp_path, '[x_oauth2]\nclient_id = "cid"\ncallback_port = 9000\n')
    )
    assert config.x_oauth2.client_id == "cid"
    assert config.x_oauth2.callback_port == 9000
    # 既定: 未設定 = S1 未セットアップ(x-auth 側で fail fast)
    default = load_config(empty_config(tmp_path)).x_oauth2
    assert default.client_id is None
    assert default.callback_port == 8791


def test_x_oauth2_validation(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="callback_port"):
        load_config(write_config(tmp_path, "[x_oauth2]\ncallback_port = 0\n"))
    with pytest.raises(ConfigError, match="client_id"):
        load_config(write_config(tmp_path, '[x_oauth2]\nclient_id = " "\n'))


def test_obsidian_vault_path_rejects_blank(tmp_path: Path) -> None:
    # 空文字は Path("") = 実行ディレクトリに解決され、ノートが Vault に届かない。
    # 未設定はキーの省略で表す(GH#251)
    for blank in ("", "  "):
        with pytest.raises(ConfigError, match=r"\[obsidian\].vault_path"):
            load_config(write_config(tmp_path, f'[obsidian]\nvault_path = "{blank}"\n'))
    config = load_config(write_config(tmp_path, '[obsidian]\nvault_path = "~/vault"\n'))
    assert config.obsidian.vault_path == "~/vault"
    assert load_config(write_config(tmp_path, "[obsidian]\n")).obsidian.vault_path is None


@pytest.mark.parametrize(
    "folder", ["/tmp/SignalForge", "../outside", "SignalForge/../..", "a/../b", "", "  ", ".", "./"]
)
def test_obsidian_folder_rejects_path_outside_vault(tmp_path: Path, folder: str) -> None:
    # folder は vault の中の相対パスに限る。絶対パス・`..` は vault の外を指し、空は vault の
    # 直下に散らばる(GH#204)
    with pytest.raises(ConfigError, match=r"\[obsidian\].folder"):
        load_config(write_config(tmp_path, f'[obsidian]\nfolder = "{folder}"\n'))


@pytest.mark.parametrize(
    "folder", ["SignalForge", "Notes/SignalForge", "SignalForge/", "./SignalForge", "Signal Forge"]
)
def test_obsidian_folder_accepts_relative_path(tmp_path: Path, folder: str) -> None:
    # 既存の正しい設定(既定・入れ子の相対パス)は通す(GH#204)
    config = load_config(write_config(tmp_path, f'[obsidian]\nfolder = "{folder}"\n'))
    assert config.obsidian.folder == folder
    assert load_config(write_config(tmp_path, "[obsidian]\n")).obsidian.folder == "SignalForge"


def test_x_signals_cap_counts_toward_combined_budget(tmp_path: Path) -> None:
    # S1b 取込も合算予算の単一ノブの内側(ADR 0001)。既定 0 は挙動不変
    assert load_config(empty_config(tmp_path)).x_signals.daily_read_cap == 0
    config = load_config(write_config(tmp_path, "[x_signals]\ndaily_read_cap = 35\n"))
    assert config.x_signals.daily_read_cap == 35  # 130 + 35 = 165 ちょうどは OK
    with pytest.raises(ConfigError, match="combined_daily_read_cap"):
        load_config(write_config(tmp_path, "[x_signals]\ndaily_read_cap = 36\n"))


def test_x_signals_cap_below_page_min_rejected(tmp_path: Path) -> None:
    # 1〜4 は全 kind が黙って skip になる設定なので fail fast(0 = 無効は OK)
    with pytest.raises(ConfigError, match="daily_read_cap"):
        load_config(write_config(tmp_path, "[x_signals]\ndaily_read_cap = 4\n"))


def test_x_signals_weights_validation(tmp_path: Path) -> None:
    config = load_config(
        write_config(tmp_path, "[x_signals]\nweight_like = 2.0\nhalf_life_days = 7\n")
    )
    assert config.x_signals.weight_like == 2.0
    assert config.x_signals.half_life_days == 7
    with pytest.raises(ConfigError, match="half_life_days"):
        load_config(write_config(tmp_path, "[x_signals]\nhalf_life_days = 0\n"))
    with pytest.raises(ConfigError, match="weight_bookmark"):
        load_config(write_config(tmp_path, "[x_signals]\nweight_bookmark = -1.0\n"))


def test_x_signals_weights_reject_non_finite(tmp_path: Path) -> None:
    # nan/inf は TOML として合法だがスコア・順位を壊す
    with pytest.raises(ConfigError, match="half_life_days"):
        load_config(write_config(tmp_path, "[x_signals]\nhalf_life_days = nan\n"))
    with pytest.raises(ConfigError, match="weight_like"):
        load_config(write_config(tmp_path, "[x_signals]\nweight_like = inf\n"))


def test_x_expansion_prices_defaults_overrides_and_range(tmp_path: Path) -> None:
    # GH#386: includes の物の単価(X の従量課金の通常の単価)。上書きでき、負は受けない
    x = load_config(write_config(tmp_path, "")).x
    assert (x.expansion_user_price_usd, x.expansion_post_price_usd) == (0.010, 0.005)
    assert x.expansion_other_price_usd == 0.005
    body = "[x]\nexpansion_user_price_usd = 0.02\nexpansion_post_price_usd = 0\n"
    x = load_config(write_config(tmp_path, body)).x
    assert (x.expansion_user_price_usd, x.expansion_post_price_usd) == (0.02, 0)
    for key in (
        "expansion_user_price_usd",
        "expansion_post_price_usd",
        "expansion_other_price_usd",
    ):
        write_config(tmp_path, f"[x]\n{key} = -0.001\n")
        with pytest.raises(ConfigError, match=rf"\[x\]\.{key} は 0 以上"):
            load_config(tmp_path)


@pytest.mark.parametrize("bad", ["nan", "inf", "-inf"])
def test_float_settings_reject_non_finite(tmp_path: Path, bad: str) -> None:
    # nan は大小比較が常に偽、inf は「0 以上」「正」を満たすので、値域の検証より先に
    # 有限値だけを受ける。ランキングの閾値・係数と予算に限らず、浮動小数点の設定すべてに
    # 掛かる(GH#198)
    float_settings = [
        (section, f.name)
        for section, cls in _SECTIONS.items()
        for f in fields(cls)
        if f.type == "float"
    ]
    assert {("ranking", "min_score"), ("budget", "monthly_cap_usd")} <= set(float_settings)
    for section, key in float_settings:
        write_config(tmp_path, f"[{section}]\n{key} = {bad}\n")
        with pytest.raises(ConfigError, match=rf"\[{section}\]\.{key} は有限値"):
            load_config(tmp_path)


def test_dig_defaults_and_overrides(tmp_path: Path) -> None:
    assert load_config(write_config(tmp_path, "")).dig.daily_cap == 2  # 設計 06 §3 の既定
    config = load_config(
        write_config(tmp_path, '[dig]\ndaily_cap = 0\nreasoning_effort = "high"\n')
    )
    assert config.dig.daily_cap == 0
    assert config.dig.reasoning_effort == "high"
    assert config.dig.answer_reasoning_effort == "low"  # 返事は応答の速さ優先(GH#126)
    assert config.dig.answer_daily_cap == 20
    assert config.dig.translation_daily_cap == 20


def test_collect_and_extract_limits_defaults_and_overrides(tmp_path: Path) -> None:
    # 件数と時間の上限(GH#340)。既定は RSS 1 ソース 1 回 100 件・段ごとに 10 分
    # 設定ファイルが無いと止まる(GH#338)ので、既定値は空の config.toml で確かめる
    default = load_config(write_config(tmp_path, ""))
    assert (default.collect.rss_max_items, default.collect.time_budget_s) == (100, 600)
    assert default.extract.time_budget_s == 600
    config = load_config(
        write_config(
            tmp_path,
            "[collect]\nrss_max_items = 30\ntime_budget_s = 300\n[extract]\ntime_budget_s = 120\n",
        )
    )
    assert (config.collect.rss_max_items, config.collect.time_budget_s) == (30, 300)
    assert config.extract.time_budget_s == 120


@pytest.mark.parametrize(
    "body",
    [
        "[collect]\nrss_max_items = 0\n",
        "[collect]\ntime_budget_s = 0\n",
        "[extract]\ntime_budget_s = -1\n",
    ],
)
def test_collect_and_extract_limits_reject_nonpositive(tmp_path: Path, body: str) -> None:
    with pytest.raises(ConfigError, match="正の整数"):
        load_config(write_config(tmp_path, body))


def test_dig_answer_rejects_bad_values(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match=r"\[dig\].answer_reasoning_effort"):
        load_config(write_config(tmp_path, '[dig]\nanswer_reasoning_effort = "ultra"\n'))
    with pytest.raises(ConfigError, match=r"\[dig\].answer_source_max_chars"):
        load_config(write_config(tmp_path, "[dig]\nanswer_source_max_chars = 0\n"))
    with pytest.raises(ConfigError, match=r"\[dig\].answer_daily_cap"):
        load_config(write_config(tmp_path, "[dig]\nanswer_daily_cap = -1\n"))
    with pytest.raises(ConfigError, match=r"\[dig\].translation_daily_cap"):
        load_config(write_config(tmp_path, "[dig]\ntranslation_daily_cap = -1\n"))


def test_dig_rejects_bad_values(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="reasoning_effort"):
        load_config(write_config(tmp_path, '[dig]\nreasoning_effort = "ultra"\n'))
    with pytest.raises(ConfigError, match=r"\[dig\].daily_cap"):
        load_config(write_config(tmp_path, "[dig]\ndaily_cap = -1\n"))
    with pytest.raises(ConfigError, match=r"\[dig\].timeout_s"):
        load_config(write_config(tmp_path, "[dig]\ntimeout_s = 0\n"))


def test_anthropic_api_defaults_and_overrides(tmp_path: Path) -> None:
    default = load_config(write_config(tmp_path, "")).anthropic_api
    assert (default.model, default.effort) == ("claude-opus-5-5", "medium")
    assert default.max_tokens == 16_000
    assert (default.input_usd_per_mtok, default.output_usd_per_mtok) == (4.0, 20.0)
    write_config(
        tmp_path,
        '[anthropic_api]\nmodel = "claude-sonnet-5-5"\neffort = "high"\nmax_tokens = 8000\n'
        "input_usd_per_mtok = 2\noutput_usd_per_mtok = 10.0\n",
    )
    config = load_config(tmp_path).anthropic_api
    assert (config.model, config.effort, config.max_tokens) == ("claude-sonnet-5-5", "high", 8000)
    assert (config.input_usd_per_mtok, config.output_usd_per_mtok) == (2, 10.0)


@pytest.mark.parametrize(
    ("body", "match"),
    [
        ('effort = "minimal"', "effort"),  # codex の語彙は Claude API に無い
        ('model = " "', "model"),
        ("max_tokens = 0", "正の整数"),
        ("input_usd_per_mtok = -1", "input_usd_per_mtok"),
        ("output_usd_per_mtok = nan", "output_usd_per_mtok"),
    ],
)
def test_anthropic_api_rejects_bad_values(tmp_path: Path, body: str, match: str) -> None:
    write_config(tmp_path, f"[anthropic_api]\n{body}\n")
    with pytest.raises(ConfigError, match=match):
        load_config(tmp_path)


def test_dig_review_defaults_and_validation(tmp_path: Path) -> None:
    default = load_config(write_config(tmp_path, "")).dig
    assert (default.review, default.review_monthly_cap_usd) == (False, 10.0)
    write_config(tmp_path, "[dig]\nreview = true\nreview_monthly_cap_usd = 3\n")
    config = load_config(tmp_path).dig
    assert (config.review, config.review_monthly_cap_usd) == (True, 3)
    for bad in ("0", "-1", "inf"):
        write_config(tmp_path, f"[dig]\nreview_monthly_cap_usd = {bad}\n")
        with pytest.raises(ConfigError, match="review_monthly_cap_usd"):
            load_config(tmp_path)


def test_llm_fallback_defaults_and_overrides(tmp_path: Path) -> None:
    default = load_config(write_config(tmp_path, "")).llm_fallback
    assert (default.engine, default.model, default.max_tokens) == ("", "claude-sonnet-5-5", 16_000)
    assert (default.input_usd_per_mtok, default.output_usd_per_mtok) == (2.0, 10.0)
    assert default.monthly_cap_usd == 10.0
    write_config(
        tmp_path,
        '[llm_fallback]\nengine = "anthropic-api"\nmodel = "claude-haiku-5-5"\n'
        "input_usd_per_mtok = 0.1\noutput_usd_per_mtok = 0.5\nmonthly_cap_usd = 3\n",
    )
    config = load_config(tmp_path).llm_fallback
    assert (config.engine, config.model, config.monthly_cap_usd) == (
        "anthropic-api",
        "claude-haiku-5-5",
        3,
    )


@pytest.mark.parametrize(
    ("body", "match"),
    [
        ('engine = "codex-cli"', "engine"),  # 主と同じエンジンは予備にならない
        ('model = ""', "model"),
        ("max_tokens = 0", "正の整数"),
        ("output_usd_per_mtok = -0.5", "output_usd_per_mtok"),
        ("monthly_cap_usd = 0", "monthly_cap_usd"),
        ("monthly_cap_usd = nan", "monthly_cap_usd"),
    ],
)
def test_llm_fallback_rejects_bad_values(tmp_path: Path, body: str, match: str) -> None:
    write_config(tmp_path, f"[llm_fallback]\n{body}\n")
    with pytest.raises(ConfigError, match=match):
        load_config(tmp_path)


def test_analysis_review_defaults_and_overrides(tmp_path: Path) -> None:
    # 分析の確かめ(GH#423): 既定は off・Sonnet 5.5・effort low・月 $30
    default = load_config(empty_config(tmp_path)).analysis_review
    assert (default.enabled, default.model, default.effort) == (False, "claude-sonnet-5-5", "low")
    assert (default.max_tokens, default.timeout_s, default.monthly_cap_usd) == (16_000, 300, 30.0)
    assert (default.input_usd_per_mtok, default.output_usd_per_mtok) == (2.0, 10.0)
    write_config(
        tmp_path,
        '[analysis_review]\nenabled = true\neffort = "medium"\nmonthly_cap_usd = 12.5\n',
    )
    config = load_config(tmp_path).analysis_review
    assert (config.enabled, config.effort, config.monthly_cap_usd) == (True, "medium", 12.5)


@pytest.mark.parametrize(
    ("body", "match"),
    [
        ('effort = "minimal"', "effort"),
        ('model = " "', "model"),
        ("max_tokens = 0", "max_tokens"),
        ("timeout_s = 0", "timeout_s"),
        ("input_usd_per_mtok = -1", "input_usd_per_mtok"),
        ("monthly_cap_usd = 0", "monthly_cap_usd"),
        ("monthly_cap_usd = inf", "monthly_cap_usd"),
    ],
)
def test_analysis_review_rejects_bad_values(tmp_path: Path, body: str, match: str) -> None:
    write_config(tmp_path, f"[analysis_review]\n{body}\n")
    with pytest.raises(ConfigError, match=match):
        load_config(tmp_path)


def test_investigate_x_defaults_and_bounds(tmp_path: Path) -> None:
    # 出来事の調査の X の反応(GH#415 の 3 本目): 1 回 20 件・月 $5(ユーザーの判断)
    config = load_config(empty_config(tmp_path))
    assert (config.investigate.x_posts, config.investigate.x_monthly_cap_usd) == (20, 5.0)
    for body in ("x_posts = 0\nx_monthly_cap_usd = 0\n", "x_posts = 10\n", "x_posts = 100\n"):
        write_config(tmp_path, f"[investigate]\n{body}")
        load_config(tmp_path)
    for body, message in (
        ("x_posts = 9\n", "x_posts は 0 か 10〜100"),  # search/recent の max_results の範囲
        ("x_posts = 101\n", "x_posts は 0 か 10〜100"),
        ("x_monthly_cap_usd = -1\n", "x_monthly_cap_usd は 0 以上の有限値"),
        ("x_monthly_cap_usd = inf\n", "x_monthly_cap_usd は有限値"),
    ):
        write_config(tmp_path, f"[investigate]\n{body}")
        with pytest.raises(ConfigError, match=message):
            load_config(tmp_path)


def test_weekly_defaults_and_validation(tmp_path: Path) -> None:
    # 週の仮説の問い(GH#440)は既定で off。問いの数は 1〜10(日曜の夜に届くメッセージの数)
    weekly = load_config(empty_config(tmp_path)).weekly
    assert (weekly.enabled, weekly.max_questions) == (False, 8)
    config = load_config(write_config(tmp_path, "[weekly]\nenabled = true\nmax_questions = 10\n"))
    assert (config.weekly.enabled, config.weekly.max_questions) == (True, 10)
    for body in ("[weekly]\nmax_questions = 0\n", "[weekly]\nmax_questions = 11\n"):
        with pytest.raises(ConfigError, match="max_questions"):
            load_config(write_config(tmp_path, body))
    with pytest.raises(ConfigError, match="enabled"):
        load_config(write_config(tmp_path, '[weekly]\nenabled = "yes"\n'))


def test_focus_defaults_and_validation(tmp_path: Path) -> None:
    # 今の重点(GH#433)は既定で off。外れる値が入る値より高い設定は、入った日に外れるので止める
    focus = load_config(empty_config(tmp_path)).focus
    assert (focus.enabled, focus.enter_score, focus.exit_score) == (False, 6.0, 3.0)
    assert (focus.score_bonus, focus.bonus_items) == (15.0, 5)
    assert (focus.hn_items, focus.hn_min_points, focus.hn_window_hours) == (5, 5, 48)
    config = load_config(
        write_config(tmp_path, "[focus]\nenabled = true\nenter_score = 4\nexit_score = 4\n")
    )
    assert (config.focus.enabled, config.focus.exit_score) == (True, 4.0)
    for body, key in (
        ("[focus]\nexit_score = 7.0\n", "exit_score"),
        ("[focus]\nhalf_life_days = 0\n", "half_life_days"),
        ("[focus]\nhalf_life_days = nan\n", "half_life_days"),
        ("[focus]\nmax_active = 0\n", "max_active"),
        ("[focus]\nwindow_days = 0\n", "window_days"),
        ("[focus]\nweight_note = -1.0\n", "weight_note"),
        ("[focus]\nscore_bonus = -1.0\n", "score_bonus"),
        ("[focus]\nscore_bonus = inf\n", "score_bonus"),
        ("[focus]\nbonus_items = -1\n", "bonus_items"),
        ("[focus]\nhn_items = -1\n", "hn_items"),
        ("[focus]\nhn_min_points = -1\n", "hn_min_points"),
        ("[focus]\nhn_window_hours = 0\n", "hn_window_hours"),
        ("[focus]\nhn_window_hours = 169\n", "hn_window_hours"),
    ):
        with pytest.raises(ConfigError, match=key):
            load_config(write_config(tmp_path, body))


@pytest.mark.parametrize(
    ("toml", "match"),
    [
        ("[dig]\nbacklog_old_max_rows = 11\n", "backlog_old_max_rows は 10 以下"),
        ("[dig]\nbacklog_old_max_rows = -1\n", "backlog_old_max_rows は 0 以上"),
        ("[dig]\nbacklog_old_min_days = -1\n", "backlog_old_min_days は 0 以上"),
    ],
)
def test_dig_backlog_old_limits_are_validated(tmp_path, toml, match) -> None:
    (tmp_path / "config.toml").write_text(toml, encoding="utf-8")
    with pytest.raises(ConfigError, match=match):
        load_config(tmp_path)


def test_dig_backlog_old_defaults(tmp_path) -> None:
    (tmp_path / "config.toml").write_text("", encoding="utf-8")
    dig = load_config(tmp_path).dig
    assert (dig.backlog_old_min_days, dig.backlog_old_max_rows) == (30, 5)
