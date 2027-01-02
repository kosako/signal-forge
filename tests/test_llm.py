import contextlib
import json
import os
import signal
import stat
import subprocess
import tempfile
import time
import traceback
from pathlib import Path
from typing import Annotated, Literal

import httpx
import pytest
from pydantic import BaseModel, Field

from app.analysis.llm import (
    ANTHROPIC_API_KEY_ENV,
    AnthropicApiEngine,
    CodexCliEngine,
    LLMError,
    LLMResponseLimitError,
    LLMUnavailableError,
    LLMUsage,
    anthropic_output_schema,
    codex_output,
    complete_with_retry,
    create_anthropic_engine,
    create_engine,
    parse_structured,
)
from app.config import AnthropicApiConfig, LLMConfig
from app.http import MAX_RESPONSE_BYTES


class Verdict(BaseModel):
    score: int
    reason: str


VALID = '{"score": 80, "reason": "ok"}'

# 秘密に見える文字列と、外部の記事の文に見える文字列(偽の codex が stderr・応答に再掲する。GH#202)
LEAK_MARKER = "sk-live-SECRET0123456789 記事の本文そのものXYZ"


@pytest.fixture(autouse=True)
def fake_user_home(tmp_path_factory, monkeypatch):
    """既定の使い捨て CODEX_HOME が実ユーザーの ~/.codex に触れないよう HOME を差し替える。"""
    home = tmp_path_factory.mktemp("home")
    (home / ".codex").mkdir()
    (home / ".codex" / "auth.json").write_text("{}")
    monkeypatch.setenv("HOME", str(home))
    return home


def fake_codex(tmp_path: Path, script_body: str) -> str:
    """-o で渡されたファイルに応答を書く codex の偽物。"""
    path = tmp_path / "fake-codex"
    path.write_text("#!/bin/bash\n" + script_body)
    path.chmod(path.stat().st_mode | stat.S_IEXEC)
    return str(path)


OUT_FILE_SNIPPET = """
# -o の次の引数を拾う
while [[ $# -gt 0 ]]; do
  if [[ "$1" == "-o" ]]; then out="$2"; fi
  shift
done
"""


def test_parse_structured_plain_and_fenced() -> None:
    assert parse_structured(VALID, Verdict).score == 80
    assert parse_structured(f"```json\n{VALID}\n```", Verdict).score == 80


def test_parse_structured_rejects_bad_json_and_schema() -> None:
    with pytest.raises(LLMError, match="JSON パース失敗"):
        parse_structured("не json", Verdict)
    with pytest.raises(LLMError, match="スキーマ検証失敗"):
        parse_structured('{"score": "high"}', Verdict)


# JSONDecodeError にならない、使えない応答(読み取りの上限と、UTF-8 にできない文字)
_UNUSABLE_JSON = {
    "digits": ('{"score": ' + "9" * 5_000 + "}", "ValueError"),
    "nesting": ('{"score": ' + "[" * 200_000 + "]" * 200_000 + "}", "RecursionError"),
    "half_emoji": (VALID.replace("}", ', "\\ud83d": ["\\ud83d"]}'), "UnicodeEncodeError"),
}


@pytest.mark.parametrize("case", sorted(_UNUSABLE_JSON))
def test_parse_structured_normalizes_unusable_json(case: str) -> None:
    with pytest.raises(LLMError, match="JSON パース失敗"):
        parse_structured(_UNUSABLE_JSON[case][0], Verdict)


def test_parse_structured_keeps_whole_emoji() -> None:
    reply = '{"score": 80, "reason": "\\ud83d\\ude00 と 😀"}'
    assert parse_structured(reply, Verdict).reason == "😀 と 😀"


def test_parse_structured_ignores_half_emoji_dropped_by_json() -> None:
    # 同じキーが 2 回あると、json は先の値を捨てる。保存にも送信にも使わないので、失敗にしない
    reply = '{"score": 80, "reason": "\\ud83d", "reason": "ok"}'
    assert parse_structured(reply, Verdict).reason == "ok"


@pytest.mark.parametrize("case", sorted(_UNUSABLE_JSON))
def test_unusable_json_is_retried_as_parse_failure(tmp_path: Path, case: str) -> None:
    # 呼び出し側(やり直し・予備への切り替え・チャンクごとの劣化)は LLMError だけを受ける
    from app.analysis.fallback import _primary_failure_kind

    reply, cause = _UNUSABLE_JSON[case]
    (tmp_path / "broken.txt").write_text(reply)
    codex = fake_codex(
        tmp_path,
        OUT_FILE_SNIPPET
        + f"if [[ -e '{tmp_path}/called' ]]; then echo '{VALID}' > \"$out\"\n"
        + f"else touch '{tmp_path}/called'; cp '{tmp_path}/broken.txt' \"$out\"; fi\n",
    )
    engine = CodexCliEngine(codex_bin=codex)
    with pytest.raises(LLMError) as excinfo:
        engine.complete_structured("p", Verdict)
    assert str(excinfo.value) == f"JSON パース失敗({cause})"
    assert excinfo.value.__context__ is None
    assert _primary_failure_kind(excinfo.value) == "JSON パース失敗"

    (tmp_path / "called").unlink()
    assert complete_with_retry(engine, "p", Verdict).score == 80


@pytest.mark.parametrize("case", sorted(_UNUSABLE_JSON))
def test_anthropic_unusable_json_is_parse_failure(case: str) -> None:
    text, cause = _UNUSABLE_JSON[case]
    reply = anthropic_reply(text=text)
    engine = anthropic_engine(lambda request: httpx.Response(200, json=reply))
    with pytest.raises(LLMError) as excinfo:
        engine.complete_structured("p", Verdict)
    assert str(excinfo.value) == f"Anthropic API の応答が JSON でない({cause})"
    assert excinfo.value.__cause__ is None and excinfo.value.__context__ is None


def test_engine_returns_validated_model(tmp_path: Path) -> None:
    codex = fake_codex(tmp_path, OUT_FILE_SNIPPET + f"echo '{VALID}' > \"$out\"\n")
    result = CodexCliEngine(codex_bin=codex).complete_structured("prompt", Verdict)
    assert result == Verdict(score=80, reason="ok")


def test_engine_passes_prompt_via_stdin_not_argv(tmp_path: Path) -> None:
    argv_file = tmp_path / "argv.txt"
    stdin_file = tmp_path / "stdin.txt"
    # argv 退避 → -o 解析(OUT_FILE_SNIPPET は "$@" を消費)→ stdin 保存 → 応答
    codex = fake_codex(
        tmp_path,
        f'echo "$@" > "{argv_file}"\n'
        + OUT_FILE_SNIPPET
        + f'cat > "{stdin_file}"\n'
        + f"echo '{VALID}' > \"$out\"\n",
    )
    secret_prompt = "機密を含むプロンプト本文"
    CodexCliEngine(codex_bin=codex).complete_structured(secret_prompt, Verdict)
    assert secret_prompt in stdin_file.read_text()  # プロンプトは stdin 経由
    assert secret_prompt not in argv_file.read_text()  # argv に露出しない(ps 対策)


def test_isolation_profile_args_exact(tmp_path: Path) -> None:
    # Issue #54 / Codex review: 引数を単位で完全一致検証する(部分文字列でなく)。
    from app.analysis.llm import _isolation_profile_args

    home_codex = str(Path.home() / ".codex")
    args = _isolation_profile_args("/fake/codex-auth")
    assert args == [
        "-c",
        "default_permissions=intel_isolated",
        "-c",
        f'permissions.intel_isolated.filesystem={{"/fake/codex-auth"="none",'
        f'"{home_codex}"="none"}}',
        "-c",
        "permissions.intel_isolated.network={}",
    ]


def test_isolation_profile_args_escapes_toml_injection() -> None:
    # Codex review must: パスに " を含めても文字列を閉じて追加キーを注入できない。
    # 構築した TOML を実際にパースし、悪意あるパスが「単一キー」のまま(=構造注入なし)
    # であることを検証する。
    import tomllib

    from app.analysis.llm import _isolation_profile_args

    evil = '/x"="write"} injected = {"/etc'  # 文字列を閉じてキー注入を狙うパス
    args = _isolation_profile_args(evil)
    fs = next(a for a in args if a.startswith("permissions.intel_isolated.filesystem="))
    inline = fs.split("=", 1)[1]  # {"..."="none",...}
    parsed = tomllib.loads(f"t = {inline}")["t"]
    home_codex = str(Path.home() / ".codex")
    # キーは deny 対象 2 つだけ(injected 等の追加キーが生えていない)。悪意パスは原文のまま
    assert set(parsed) == {evil, home_codex}
    assert parsed[evil] == "none"
    assert "injected" not in parsed


def test_toml_basic_string_escapes_specials() -> None:
    from app.analysis.llm import _toml_basic_string

    assert _toml_basic_string("/plain/path") == '"/plain/path"'
    assert _toml_basic_string('a"b') == '"a\\"b"'
    assert _toml_basic_string("a\\b") == '"a\\\\b"'
    assert _toml_basic_string("a\x01b") == '"a\\u0001b"'
    assert _toml_basic_string("a\nb") == '"a\\nb"'


def test_engine_command_isolation_flags(tmp_path: Path) -> None:
    # Issue #54: engine が実際に組み立てる argv を検証する。
    argv_file = tmp_path / "argv.txt"
    codex = fake_codex(
        tmp_path,
        f'printf "%s\\n" "$@" > "{argv_file}"\n'
        + OUT_FILE_SNIPPET
        + f"echo '{VALID}' > \"$out\"\n",
    )
    CodexCliEngine(codex_bin=codex, codex_home="/fake/codex-auth").complete_structured("p", Verdict)
    argv = argv_file.read_text().splitlines()
    # 未対応 codex で profile を黙って無視させない fail-closed ガード
    assert "--strict-config" in argv
    assert "default_permissions=intel_isolated" in argv
    assert "permissions.intel_isolated.network={}" in argv
    # deny 対象に この呼び出しの CODEX_HOME と実 ~/.codex の双方が入る(防御多層)
    fs = next(a for a in argv if a.startswith("permissions.intel_isolated.filesystem="))
    assert '"/fake/codex-auth"="none"' in fs
    assert f'"{Path.home() / ".codex"}"="none"' in fs
    # -s read-only は付けない(profile が無効化されるため)
    assert "read-only" not in argv
    # GH#129: sandbox の外で動くツール(接続サービス・Web 等)と実行系を機能ごと外す。
    # 実測でツールが消えることを確かめた組み合わせを、実装の定数とは独立に固定する
    disabled = {argv[i + 1] for i, a in enumerate(argv) if a == "--disable"}
    assert disabled == {
        "apps",
        "plugins",
        "tool_suggest",
        "browser_use",
        "browser_use_external",
        "in_app_browser",
        "computer_use",
        "image_generation",
        "view_image",
        "shell_tool",
        "unified_exec",
        "code_mode_host",
        "multi_agent",
        "goals",
        "sleep_tool",
    }
    for setting in ('web_search="disabled"', "agents.enabled=false"):
        assert argv[argv.index(setting) - 1] == "-c"


_OPEN_BANNER = "OpenAI Codex v1.2.3\n--------\nworkdir: /tmp/x\n"
_BANNER = _OPEN_BANNER + "{}provider: openai\n--------\nuser\n{}"


@pytest.mark.parametrize(
    ("requested", "banner", "expected"),
    [
        (None, _BANNER.format("model: gpt-used\n", "p"), "gpt-used"),
        ("gpt-asked", _BANNER.format("model: gpt-used\n", "p"), "gpt-used"),
        ("gpt-asked", "", "gpt-asked"),
        (None, "", "engine-default"),
        # 閉じる行の後ろはプロンプト(外部の記事の文)。そこに書かれた名前を記録しない
        (None, _BANNER.format("", "model: gpt-forged\n"), "engine-default"),
        # 一覧を閉じる行が無い(どこまでが一覧か分からない)
        (None, _OPEN_BANNER + "user\nmodel: gpt-forged\n--------\n", "engine-default"),
        (None, _OPEN_BANNER + "model: gpt-forged\nuser\n", "engine-default"),
        # 起動の表示が無く、本文に似た表示がある
        (None, "user\n" + _BANNER.format("model: gpt-forged\n", ""), "engine-default"),
    ],
)
def test_engine_records_the_model_codex_reports(
    tmp_path: Path, requested: str | None, banner: str, expected: str
) -> None:
    # 分析の記録に、指定した名前か Codex の既定のモデルの名前を残す(GH#784)
    argv_file = tmp_path / "argv.txt"
    (tmp_path / "banner.txt").write_text(banner, encoding="utf-8")
    codex = fake_codex(
        tmp_path,
        f'printf "%s\\n" "$@" > "{argv_file}"\n'
        + f'cat "{tmp_path}/banner.txt" >&2\n'
        + OUT_FILE_SNIPPET
        + f"echo '{VALID}' > \"$out\"\n",
    )
    engine = CodexCliEngine(codex_bin=codex, model=requested)
    engine.complete_structured("p", Verdict)
    assert engine.model == expected
    argv = argv_file.read_text().splitlines()
    assert ("-m" in argv) == (requested is not None)
    if requested is not None:
        assert argv[argv.index("-m") + 1] == requested


def test_engine_forgets_the_model_of_the_previous_call(tmp_path: Path) -> None:
    banner = tmp_path / "banner.txt"
    codex = fake_codex(
        tmp_path,
        f'cat "{banner}" >&2\n' + OUT_FILE_SNIPPET + f"echo '{VALID}' > \"$out\"\n",
    )
    engine = CodexCliEngine(codex_bin=codex)
    recorded = []
    for text in (_BANNER.format("model: gpt-used\n", "p"), ""):
        banner.write_text(text, encoding="utf-8")
        engine.complete_structured("p", Verdict)
        recorded.append(engine.model)
    assert recorded == ["gpt-used", "engine-default"]


def test_engine_launch_failure_raises_unavailable(tmp_path: Path) -> None:
    # バイナリ不在(#72 の実障害)は transient と区別して環境障害に分類する(GH#74)
    with pytest.raises(LLMUnavailableError, match="起動失敗"):
        CodexCliEngine(codex_bin=str(tmp_path / "no-such-codex")).complete_structured("p", Verdict)


def test_missing_auth_raises_unavailable(tmp_path: Path, fake_user_home: Path) -> None:
    (fake_user_home / ".codex" / "auth.json").unlink()
    codex = fake_codex(tmp_path, OUT_FILE_SNIPPET + f"echo '{VALID}' > \"$out\"\n")
    with pytest.raises(LLMUnavailableError, match="auth.json"):
        CodexCliEngine(codex_bin=codex).complete_structured("p", Verdict)


def test_engine_timeout_raises_llmerror(tmp_path: Path) -> None:
    codex = fake_codex(tmp_path, "sleep 5\n")
    with pytest.raises(LLMError, match="タイムアウト"):
        CodexCliEngine(codex_bin=codex).complete_structured("p", Verdict, timeout_s=1)


def test_engine_timeout_does_not_chain_captured_output(tmp_path: Path) -> None:
    # GH#202: TimeoutExpired は読み取り済みの stdout・stderr を属性に持つ。原因の例外として
    # つなぐと、本文を持つ例外が呼び出し側(ログ)へ渡るので、つながない
    codex = fake_codex(
        tmp_path, f"echo 'out {LEAK_MARKER}'\necho 'err {LEAK_MARKER}' >&2\nsleep 5\n"
    )
    with pytest.raises(LLMError) as excinfo:
        CodexCliEngine(codex_bin=codex).complete_structured("p", Verdict, timeout_s=1)
    assert str(excinfo.value) == "タイムアウト(1s)"
    assert excinfo.value.__cause__ is None
    assert "SECRET" not in "".join(traceback.format_exception(excinfo.value))


def _wait_until(cond, timeout_s: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if cond():
            return True
        time.sleep(0.05)
    return bool(cond())


def _group_gone(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return True
    except PermissionError:
        # 止めた孫が回収を待つ間(ゾンビだけのグループ)は、macOS の killpg が signal 0 でも
        # PermissionError を返す。まだ消えていないとして待ち続ける(Codex レビュー round 2)
        return False
    return False


def _is_zombie(pid: int) -> bool:
    # 子が終わって回収を待つ状態(ゾンビ)かを ps で見る。macOS の Python 3.12 には os.waitid が
    # 無い(GH#285)。テストは Popen.communicate を差し替えるので、communicate を通る
    # subprocess.run は使わず、Popen の stdout を直接読む
    with subprocess.Popen(
        ["ps", "-o", "stat=", "-p", str(pid)],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
    ) as ps:
        return ps.stdout.read().strip().startswith("Z")


# 中断の時点の子の状態ごとの、偽の codex の本文({pid_file} に自分の pid を書く)
_INTERRUPT_SCENARIOS = {
    # 推論を続けている: 孫の sleep を起こしてから待つ
    "running": 'sleep 30 &\necho $$ > "{pid_file}"\nwait\n',
    # 子だけ先に終わり、pipe を持つ孫が残る。communicate は KeyboardInterrupt を返す前に
    # 子を待つので、後片付けの時点で子が回収済みのことがある(Codex レビュー)
    "reaped": 'sleep 30 &\necho $$ > "{pid_file}"\n',
    # 子だけ先に終わり、回収はまだ(孫なし)。timeout と kill の間に自然終了したときと同じ形
    "zombie": 'echo $$ > "{pid_file}"\n',
}


@pytest.mark.parametrize("scenario", sorted(_INTERRUPT_SCENARIOS))
@pytest.mark.parametrize("interrupt", [KeyboardInterrupt, RuntimeError])
def test_engine_interrupt_stops_and_reaps_codex(
    tmp_path: Path, monkeypatch, interrupt: type[BaseException], scenario: str
) -> None:
    # GH#244: communicate の途中の中断(手動実行の Ctrl-C)や例外でも、別セッションの codex を
    # 孫ごと止めて回収し、作業ディレクトリはその後に消す。例外は LLMError に変えずに返す
    pid_file = tmp_path / "codex.pid"
    codex = fake_codex(tmp_path, _INTERRUPT_SCENARIOS[scenario].format(pid_file=pid_file))
    started: list[subprocess.Popen[str]] = []
    reaped_at_cleanup: list[bool] = []

    def interrupted_communicate(self, *args, **kwargs):
        started.append(self)
        assert _wait_until(lambda: pid_file.exists() and pid_file.read_text().strip())
        if scenario == "reaped":
            self.wait()
        elif scenario == "zombie":
            assert _wait_until(lambda: _is_zombie(self.pid))  # 終わりを待ち、回収しない
        raise interrupt

    real_exit = tempfile.TemporaryDirectory.__exit__

    def exit_records_reap(self, *exc_info):
        reaped_at_cleanup.append(bool(started) and started[0].returncode is not None)
        return real_exit(self, *exc_info)

    monkeypatch.setattr(subprocess.Popen, "communicate", interrupted_communicate)
    monkeypatch.setattr(tempfile.TemporaryDirectory, "__exit__", exit_records_reap)
    try:
        with pytest.raises(interrupt):
            CodexCliEngine(codex_bin=codex).complete_structured("p", Verdict)
        pgid = int(pid_file.read_text())
        assert started[0].returncode is not None  # 子を回収した
        assert reaped_at_cleanup == [True]  # 作業ディレクトリを消す前に回収した
        assert _wait_until(lambda: _group_gone(pgid))  # 孫の sleep も残らない
    finally:
        # 後片付けの無い(または孫を残す)実装で落ちたときにも、偽の codex を残さない
        for process in started:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(process.pid, signal.SIGKILL)
            process.wait()
            for pipe in (process.stdin, process.stdout, process.stderr):
                if pipe is not None:
                    pipe.close()


def test_engine_nonzero_exit_raises(tmp_path: Path) -> None:
    codex = fake_codex(tmp_path, "echo boom >&2\nexit 3\n")
    with pytest.raises(LLMError, match="非0終了"):
        CodexCliEngine(codex_bin=codex).complete_structured("p", Verdict)


@pytest.mark.parametrize(
    "stderr",
    [
        "Error: Unknown feature flag: view_image",
        "Error loading config.toml: unknown configuration field `x` in -c/--config override",
    ],
)
def test_engine_config_rejection_is_unavailable(tmp_path: Path, stderr: str) -> None:
    # GH#129: 無効化する feature 名や profile キーを codex が受け付けない = 版の不一致。
    # 記事を degraded で進めないよう、リトライでも回復しない環境障害に分類する(GH#74)
    codex = fake_codex(tmp_path, f"echo '{stderr}' >&2\nexit 1\n")
    with pytest.raises(LLMUnavailableError, match="起動設定エラー"):
        CodexCliEngine(codex_bin=codex).complete_structured("p", Verdict)


def test_engine_config_error_text_later_in_stderr_stays_transient(tmp_path: Path) -> None:
    # 先頭以外に現れた同じ文言(外部本文の混入がありうる位置)では分類を変えない
    codex = fake_codex(
        tmp_path, "echo boom >&2\necho 'Error: Unknown feature flag: x' >&2\nexit 1\n"
    )
    with pytest.raises(LLMError, match="非0終了") as excinfo:
        CodexCliEngine(codex_bin=codex).complete_structured("p", Verdict)
    assert not isinstance(excinfo.value, LLMUnavailableError)


def test_engine_missing_output_raises(tmp_path: Path) -> None:
    codex = fake_codex(tmp_path, "exit 0\n")
    with pytest.raises(LLMError, match="最終応答ファイル"):
        CodexCliEngine(codex_bin=codex).complete_structured("p", Verdict)


def test_engine_rejects_oversized_output_before_read(tmp_path: Path, monkeypatch) -> None:
    codex = fake_codex(
        tmp_path,
        OUT_FILE_SNIPPET + 'dd if=/dev/zero of="$out" bs=1048576 count=5 2>/dev/null\n',
    )
    original_open = Path.open

    class GuardedFile:
        def __init__(self, stream):
            self.stream = stream

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return self.stream.__exit__(*args)

        def fileno(self):
            return self.stream.fileno()

        def read(self, size=-1):
            pytest.fail("上限を超えた最終応答を読んだ")

    def guard_output_open(path: Path, *args, **kwargs):
        stream = original_open(path, *args, **kwargs)
        return GuardedFile(stream) if path.name == "last-message.txt" else stream

    monkeypatch.setattr(Path, "open", guard_output_open)
    with pytest.raises(LLMError, match="最終応答.*上限") as excinfo:
        CodexCliEngine(codex_bin=codex).complete_structured("p", Verdict)
    assert type(excinfo.value) is LLMError
    assert excinfo.value.__cause__ is None


def test_engine_discards_stdout_and_bounds_stderr(tmp_path: Path, monkeypatch) -> None:
    codex = fake_codex(
        tmp_path,
        "echo 'Error: Unknown feature flag: x' >&2\n"
        "head -c 8388608 /dev/zero | tr '\\0' x >&2\n"
        "head -c 8388608 /dev/zero\n"
        "exit 1\n",
    )
    original_popen = subprocess.Popen
    original_open = Path.open
    streams = []
    read_sizes = []

    class GuardedStderr:
        def __init__(self, stream):
            self.stream = stream

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return self.stream.__exit__(*args)

        def fileno(self):
            return self.stream.fileno()

        def seek(self, *args):
            return self.stream.seek(*args)

        def read(self, size=-1):
            read_sizes.append(size)
            assert 0 <= size <= 4096
            return self.stream.read(size)

    def guard_stderr_open(path: Path, *args, **kwargs):
        stream = original_open(path, *args, **kwargs)
        return GuardedStderr(stream) if path.name == "stderr.txt" else stream

    def record_streams(*args, **kwargs):
        streams.append((kwargs["stdout"], kwargs["stderr"]))
        return original_popen(*args, **kwargs)

    monkeypatch.setattr(Path, "open", guard_stderr_open)
    monkeypatch.setattr(subprocess, "Popen", record_streams)
    with pytest.raises(LLMUnavailableError, match="起動設定エラー"):
        CodexCliEngine(codex_bin=codex).complete_structured("p", Verdict)
    assert streams[0][0] == subprocess.DEVNULL
    assert streams[0][1] != subprocess.PIPE
    assert read_sizes == [4096]


# (偽の codex の本文, 例外の型, 例外の文言, 予備の側が読む主の失敗の種類)
_CODEX_LEAK_CASES = {
    "not_utf8": (
        OUT_FILE_SNIPPET + f"printf '{LEAK_MARKER}\\xff' > \"$out\"\n",
        LLMError,
        "JSON パース失敗(UTF-8 でない)",
        "JSON パース失敗",
    ),
    "nonzero_exit": (
        f"echo 'boom {LEAK_MARKER}' >&2\nexit 3\n",
        LLMError,
        "codex 非0終了(3)",
        "codex 非0終了(3)",
    ),
    "config_error": (
        f"echo 'Error: Unknown feature flag: {LEAK_MARKER}' >&2\nexit 1\n",
        LLMUnavailableError,
        "codex の起動設定エラー(Error: Unknown feature flag)",
        "codex の起動設定エラー",
    ),
    "not_json": (
        OUT_FILE_SNIPPET + f"echo '{LEAK_MARKER} は JSON ではない' > \"$out\"\n",
        LLMError,
        "JSON パース失敗(Expecting value・位置 0)",
        "JSON パース失敗",
    ),
    "schema_type": (
        OUT_FILE_SNIPPET
        + f'echo \'{{"score": "{LEAK_MARKER}", "reason": "{LEAK_MARKER}"}}\' > "$out"\n',
        LLMError,
        "スキーマ検証失敗(score: int_parsing)",
        "スキーマ検証失敗",
    ),
    "schema_missing": (
        OUT_FILE_SNIPPET + f'echo \'{{"reason": "{LEAK_MARKER}"}}\' > "$out"\n',
        LLMError,
        "スキーマ検証失敗(score: missing)",
        "スキーマ検証失敗",
    ),
}


@pytest.mark.parametrize("case", sorted(_CODEX_LEAK_CASES))
def test_engine_failure_does_not_echo_stderr_or_reply(tmp_path: Path, case: str) -> None:
    # GH#202: stderr・応答の本文(外部の記事の文・本人の質問を含みうる)を例外に載せない。
    # 呼び出し側は例外の文言をログ(traceback を含む)と DB に書くため。種類・場所・終了コードは残す
    from app.analysis.fallback import _primary_failure_kind

    script, error_type, message, kind = _CODEX_LEAK_CASES[case]
    codex = fake_codex(tmp_path, script)
    with pytest.raises(LLMError) as excinfo:
        CodexCliEngine(codex_bin=codex).complete_structured("p", Verdict)
    assert type(excinfo.value) is error_type
    assert str(excinfo.value) == message
    assert excinfo.value.__cause__ is None  # 本文を持つ原因の例外もつながない
    assert excinfo.value.__context__ is None
    rendered = "".join(traceback.format_exception(excinfo.value))
    assert "SECRET" not in rendered
    assert "記事の本文" not in rendered
    # 予備の側(GH#156)が書き出しで主の失敗の種類を見分けられること(文言の契約)
    assert _primary_failure_kind(excinfo.value) == kind


def test_env_is_isolated_no_anthropic_key(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-secret")
    monkeypatch.setenv("SOME_OTHER_SECRET", "x")
    reply = (
        'echo "{\\"score\\": 1, \\"reason\\": '
        '\\"${ANTHROPIC_API_KEY:-ABSENT}-${SOME_OTHER_SECRET:-ABSENT}-${HOME}\\"}" > "$out"\n'
    )
    codex = fake_codex(tmp_path, OUT_FILE_SNIPPET + reply)
    result = CodexCliEngine(codex_bin=codex).complete_structured("p", Verdict)
    absent_a, absent_b, home = result.reason.split("-", 2)
    assert (absent_a, absent_b) == ("ABSENT", "ABSENT")  # 環境変数が構造的に渡らない
    assert "intel-llm" in home  # HOME は実ユーザーの HOME でなく隔離 workdir
    assert os.environ["ANTHROPIC_API_KEY"] == "sk-secret"  # 呼び出し側の環境は不変


def test_default_codex_home_is_ephemeral_and_auth_only(
    tmp_path: Path, fake_user_home: Path
) -> None:
    (fake_user_home / ".codex" / "sessions.db").write_text("secret")  # 見せてはいけない同居物
    reply = (
        'echo "{\\"score\\": 1, \\"reason\\": '
        '\\"$(ls -A "$CODEX_HOME" | tr "\\n" ",")|$CODEX_HOME\\"}" > "$out"\n'
    )
    codex = fake_codex(tmp_path, OUT_FILE_SNIPPET + reply)
    result = CodexCliEngine(codex_bin=codex).complete_structured("p", Verdict)
    contents, home = result.reason.split("|")
    assert contents.strip(",") == "auth.json"  # auth.json のみ(sessions 等は見えない)
    assert "intel-llm-" in home  # 呼び出しごとの使い捨てディレクトリ
    assert not Path(home).exists()  # 呼び出し後に破棄される(汚染・持ち越しなし)


def test_default_codex_home_requires_login(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))  # .codex/auth.json なし
    with pytest.raises(LLMError, match="codex login"):
        CodexCliEngine(codex_bin="/bin/true").complete_structured("p", Verdict)


def test_codex_home_points_to_auth_dir_only(tmp_path: Path) -> None:
    codex = fake_codex(
        tmp_path,
        OUT_FILE_SNIPPET
        + 'echo "{\\"score\\": 1, \\"reason\\": \\"${CODEX_HOME:-ABSENT}\\"}" > "$out"\n',
    )
    engine = CodexCliEngine(codex_bin=codex, codex_home="/fake/codex-auth")
    assert engine.complete_structured("p", Verdict).reason == "/fake/codex-auth"


def test_engine_runs_in_empty_isolated_workdir(tmp_path: Path) -> None:
    codex = fake_codex(
        tmp_path,
        OUT_FILE_SNIPPET
        + 'count=$(ls -A "$PWD" | wc -l | tr -d " ")\n'
        + 'echo "{\\"score\\": $count, \\"reason\\": \\"$PWD\\"}" > "$out"\n',
    )
    result = CodexCliEngine(codex_bin=codex).complete_structured("p", Verdict)
    assert result.score == 0  # 空ディレクトリ
    assert "intel-llm-" in result.reason  # 専用の一時ディレクトリ


def test_complete_with_retry_retries_once(tmp_path: Path) -> None:
    class Flaky:
        name = "flaky"

        def __init__(self) -> None:
            self.calls = 0

        def complete_structured(self, prompt, schema, timeout_s=120):
            self.calls += 1
            if self.calls == 1:
                raise LLMError("一時失敗")
            return schema.model_validate(json.loads(VALID))

    engine = Flaky()
    assert complete_with_retry(engine, "p", Verdict).score == 80
    assert engine.calls == 2


def test_complete_with_retry_gives_up_after_two(tmp_path: Path) -> None:
    class Broken:
        name = "broken"
        calls = 0

        def complete_structured(self, prompt, schema, timeout_s=120):
            Broken.calls += 1
            raise LLMError("常に失敗")

    with pytest.raises(LLMError):
        complete_with_retry(Broken(), "p", Verdict)
    assert Broken.calls == 2


def test_complete_with_retry_no_retry_on_unavailable() -> None:
    class Unavailable:
        name = "unavailable"
        calls = 0

        def complete_structured(self, prompt, schema, timeout_s=120):
            Unavailable.calls += 1
            raise LLMUnavailableError("codex 起動失敗")

    with pytest.raises(LLMUnavailableError):
        complete_with_retry(Unavailable(), "p", Verdict)
    assert Unavailable.calls == 1  # 環境障害はリトライで回復しない(GH#74)


def test_create_engine_only_codex_cli() -> None:
    assert create_engine(LLMConfig()).name == "codex-cli"
    assert create_engine(LLMConfig(codex_model="gpt-test"))._requested_model == "gpt-test"
    with pytest.raises(LLMError, match="未実装"):
        create_engine(LLMConfig(engine="claude-cli"))


def test_codex_output_uses_the_given_path_and_no_user_settings(tmp_path: Path) -> None:
    # doctor は、launchd の PATH で見つかる codex を調べる(GH#794)
    for version in ("1.1.0", "1.2.0"):
        codex = tmp_path / version / "codex"
        codex.parent.mkdir()
        codex.write_text(f'#!/bin/sh\necho "{version} $* $HOME $CODEX_HOME"\n', encoding="utf-8")
        codex.chmod(0o755)
    output = codex_output(["features", "list"], f"{tmp_path}/1.1.0:{tmp_path}/1.2.0:/bin")
    version, *args, home, codex_home = output.split()
    assert (version, args) == ("1.1.0", ["features", "list"])
    assert home == codex_home
    assert not Path(home).exists()


@pytest.mark.parametrize("script", [None, "#!/bin/sh\necho secret >&2\nexit 3\n"])
def test_codex_output_failure_is_unavailable(tmp_path: Path, script: str | None) -> None:
    if script is not None:
        (tmp_path / "codex").write_text(script, encoding="utf-8")
        (tmp_path / "codex").chmod(0o755)
    with pytest.raises(LLMUnavailableError) as error:
        codex_output(["--version"], f"{tmp_path}:/bin")
    assert "secret" not in str(error.value)


def test_codex_output_timeout_does_not_carry_the_output(tmp_path: Path, monkeypatch) -> None:
    (tmp_path / "codex").write_text("#!/bin/sh\necho secret\nexec sleep 30\n", encoding="utf-8")
    (tmp_path / "codex").chmod(0o755)
    monkeypatch.setattr("app.analysis.llm._CODEX_INFO_TIMEOUT_S", 0.5)
    with pytest.raises(LLMUnavailableError, match="TimeoutExpired") as error:
        codex_output(["--version"], f"{tmp_path}:/bin")
    assert error.value.__cause__ is None and error.value.__suppress_context__


# --- anthropic-api(GH#153) ---

FAKE_KEY = "test-key"


def anthropic_reply(text: str = VALID, **overrides) -> dict:
    reply = {
        "type": "message",
        "role": "assistant",
        "content": [
            {"type": "thinking", "thinking": "", "signature": "sig"},
            {"type": "text", "text": text},
        ],
        "stop_reason": "end_turn",
        "usage": {"input_tokens": 12_000, "output_tokens": 3_000},
    }
    reply.update(overrides)
    return reply


def anthropic_engine(handler, **kwargs) -> AnthropicApiEngine:
    params = {
        "api_key": FAKE_KEY,
        "model": "claude-opus-5-5",
        "effort": "medium",
        "max_tokens": 16_000,
        "input_usd_per_mtok": 4.0,
        "output_usd_per_mtok": 20.0,
        "transport": httpx.MockTransport(handler),
    }
    params.update(kwargs)
    return AnthropicApiEngine(**params)


def test_anthropic_request_has_no_tools_and_fixed_destination() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=anthropic_reply())

    result = anthropic_engine(handler).complete_structured("プロンプト本文", Verdict)

    assert result == Verdict(score=80, reason="ok")
    (request,) = seen
    assert str(request.url) == "https://api.anthropic.com/v1/messages"
    assert request.headers["x-api-key"] == FAKE_KEY
    assert request.headers["anthropic-version"] == "2023-06-01"
    body = json.loads(request.content)
    # 推論専用は構造で作る: ツール・MCP・コンテナの類は一切付けない(この 4 キーだけ)。
    # 応答の形は構造化出力で API に守らせる(GH#430)
    assert body == {
        "model": "claude-opus-5-5",
        "max_tokens": 16_000,
        "messages": [{"role": "user", "content": "プロンプト本文"}],
        "output_config": {
            "effort": "medium",
            "format": {
                "type": "json_schema",
                "schema": {
                    "properties": {
                        "score": {"title": "Score", "type": "integer"},
                        "reason": {"title": "Reason", "type": "string"},
                    },
                    "required": ["score", "reason"],
                    "title": "Verdict",
                    "type": "object",
                    "additionalProperties": False,
                },
            },
        },
    }


def test_anthropic_records_usage_and_cost() -> None:
    engine = anthropic_engine(lambda request: httpx.Response(200, json=anthropic_reply()))
    engine.complete_structured("p", Verdict)
    # 12k × $4/M + 3k × $20/M = 0.048 + 0.06
    assert engine.last_usage == LLMUsage(12_000, 3_000, 0.108)


def test_anthropic_joins_text_blocks_and_skips_thinking() -> None:
    reply = anthropic_reply(
        content=[
            # 種別で選ぶ(text の欄を持っていても、本文のブロックでなければ読まない)
            {"type": "thinking", "thinking": "…", "text": '{"score": 1, "reason": "思考"}'},
            {"type": "text", "text": '```json\n{"score": 80,'},
            {"type": "text", "text": ' "reason": "ok"}\n```'},
        ]
    )
    engine = anthropic_engine(lambda request: httpx.Response(200, json=reply))
    assert engine.complete_structured("p", Verdict) == Verdict(score=80, reason="ok")


@pytest.mark.parametrize("stop_reason", ["max_tokens", "refusal", "pause_turn", None])
def test_anthropic_incomplete_stop_is_error_but_usage_kept(stop_reason) -> None:
    reply = anthropic_reply(stop_reason=stop_reason)
    engine = anthropic_engine(lambda request: httpx.Response(200, json=reply))
    with pytest.raises(LLMError, match="途中で終わった") as excinfo:
        engine.complete_structured("p", Verdict)
    assert not isinstance(excinfo.value, LLMUnavailableError)
    assert engine.last_usage == LLMUsage(12_000, 3_000, 0.108)  # 課金は発生している


@pytest.mark.parametrize("status", [401, 403, 404])
def test_anthropic_auth_and_model_errors_are_unavailable(status: int) -> None:
    error = {"type": "error", "error": {"type": "authentication_error", "message": "秘密 key"}}
    engine = anthropic_engine(lambda request: httpx.Response(status, json=error))
    with pytest.raises(LLMUnavailableError) as excinfo:
        engine.complete_structured("p", Verdict)
    assert f"{status}(authentication_error)" in str(excinfo.value)
    assert "秘密" not in str(excinfo.value)  # 応答のメッセージ本文は載せない
    assert engine.last_usage is None


@pytest.mark.parametrize("status", [400, 429, 500, 529])
def test_anthropic_other_errors_are_transient(status: int) -> None:
    engine = anthropic_engine(lambda request: httpx.Response(status, text="<html>"))
    with pytest.raises(LLMError, match=rf"{status}\(unknown\)") as excinfo:
        engine.complete_structured("p", Verdict)
    assert not isinstance(excinfo.value, LLMUnavailableError)


def test_anthropic_timeout_and_transport_errors() -> None:
    def timeout(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow", request=request)

    def refused(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    with pytest.raises(LLMError, match="タイムアウト"):
        anthropic_engine(timeout).complete_structured("p", Verdict, timeout_s=5)
    with pytest.raises(LLMError, match="ConnectError"):
        anthropic_engine(refused).complete_structured("p", Verdict)


@pytest.mark.parametrize("slow", [False, True])
def test_anthropic_response_bounds_keep_cost_estimate(slow: bool) -> None:
    now = [0.0]
    calls = []

    class UnendingStream(httpx.SyncByteStream):
        sent = 0

        def __iter__(self):
            while True:
                self.sent += 1
                if slow:
                    now[0] += 12
                yield b"x" if slow else bytes(1024 * 1024)

    stream = UnendingStream()

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, stream=stream)

    engine = anthropic_engine(handler, clock=lambda: now[0])
    with pytest.raises(LLMError) as excinfo:
        engine.complete_structured("p", Verdict, timeout_s=5)
    expected = "FetchDeadlineError" if slow else "ResponseTooLargeError"
    assert expected in str(excinfo.value)
    assert stream.sent == (3 if slow else MAX_RESPONSE_BYTES // (1024 * 1024) + 1)
    assert len(calls) == 1
    assert engine.last_cost_bound_usd is not None
    assert FAKE_KEY not in str(excinfo.value)


@pytest.mark.parametrize("slow", [False, True])
def test_anthropic_response_bounds_are_not_retried(slow: bool) -> None:
    now = [0.0]
    calls = []

    class UnendingStream(httpx.SyncByteStream):
        sent = 0

        def __iter__(self):
            while True:
                self.sent += 1
                if slow:
                    now[0] += 12
                yield b"x" if slow else bytes(1024 * 1024)

    stream = UnendingStream()

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, stream=stream)

    engine = anthropic_engine(handler, clock=lambda: now[0])
    with pytest.raises(LLMResponseLimitError) as excinfo:
        complete_with_retry(engine, "p", Verdict, timeout_s=5)
    expected = "FetchDeadlineError" if slow else "ResponseTooLargeError"
    assert expected in str(excinfo.value)
    assert stream.sent == (3 if slow else MAX_RESPONSE_BYTES // (1024 * 1024) + 1)
    assert len(calls) == 1
    assert engine.last_cost_bound_usd is not None
    assert excinfo.value.__cause__ is None
    assert FAKE_KEY not in "".join(traceback.format_exception(excinfo.value))


def test_anthropic_malformed_reply_is_error() -> None:
    cases = [
        httpx.Response(200, text="not json"),
        httpx.Response(200, json=["list"]),
        httpx.Response(200, json=anthropic_reply(content="text")),
        httpx.Response(200, json=anthropic_reply(text='{"score": "高い"}')),
    ]
    for response in cases:
        engine = anthropic_engine(lambda request, response=response: response)
        with pytest.raises(LLMError):
            engine.complete_structured("p", Verdict)


def test_anthropic_usage_reset_per_call() -> None:
    replies = iter([anthropic_reply(), anthropic_reply(usage=None)])
    engine = anthropic_engine(lambda request: httpx.Response(200, json=next(replies)))
    engine.complete_structured("p", Verdict)
    engine.complete_structured("p", Verdict)
    assert engine.last_usage is None  # 前回の usage を持ち越さない


def test_anthropic_cost_bound_only_while_cost_is_unknown() -> None:
    # 送った後に usage を受け取れなければ、課金されうる最大の額を残す(GH#241)。実額が
    # 分かった・送っていない呼び出しでは残さず、前回の値も持ち越さない
    def timeout(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow", request=request)

    def refused(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    def answered(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=anthropic_reply())

    outcomes = iter([timeout, answered, refused])
    engine = anthropic_engine(lambda request: next(outcomes)(request))
    with pytest.raises(LLMError):
        engine.complete_structured("p", Verdict)
    # 入力は prompt と送る schema の UTF-8 のバイト数(GH#430)、出力は max_tokens:
    # (1 + schema) × $4/M + 16k × $20/M
    schema_bytes = len(json.dumps(anthropic_output_schema(Verdict), ensure_ascii=False))
    assert engine.last_cost_bound_usd == pytest.approx(
        round((1 + schema_bytes) * 4 / 1_000_000 + 0.32, 6)
    )
    assert schema_bytes > 100
    engine.complete_structured("p", Verdict)
    assert engine.last_cost_bound_usd is None
    with pytest.raises(LLMError):
        engine.complete_structured("p", Verdict)
    assert engine.last_cost_bound_usd is None


def test_create_anthropic_engine_reads_alias_key_only() -> None:
    settings = AnthropicApiConfig(model="claude-sonnet-5-5", effort="high")
    engine = create_anthropic_engine(settings, {ANTHROPIC_API_KEY_ENV: " k "})
    assert (engine.name, engine.model) == ("anthropic-api", "claude-sonnet-5-5")
    for env in ({}, {ANTHROPIC_API_KEY_ENV: "  "}, {"ANTHROPIC_API_KEY": "k"}):
        with pytest.raises(LLMUnavailableError, match=ANTHROPIC_API_KEY_ENV):
            create_anthropic_engine(settings, env)


def test_anthropic_without_mock_transport_cannot_send_http() -> None:
    engine = create_anthropic_engine(AnthropicApiConfig(), {ANTHROPIC_API_KEY_ENV: FAKE_KEY})
    with pytest.raises(AssertionError, match="外部へ実 HTTP を送信しない.*api.anthropic.com"):
        engine.complete_structured("p", Verdict)


def test_create_engine_keeps_anthropic_off_main_path() -> None:
    with pytest.raises(LLMError, match="主経路に未実装"):
        create_engine(LLMConfig(engine="anthropic-api"))


def test_anthropic_transport_error_does_not_chain_key_into_traceback() -> None:
    # 通信の例外のメッセージにキーが入っても、ログ(traceback)に出さない
    def leaky(request: httpx.Request) -> httpx.Response:
        raise httpx.LocalProtocolError(f"Illegal header value {request.headers['x-api-key']!r}")

    def leaky_timeout(request: httpx.Request) -> httpx.Response:
        raise httpx.WriteTimeout(f"stalled {request.headers['x-api-key']}", request=request)

    for handler in (leaky, leaky_timeout):
        with pytest.raises(LLMError) as excinfo:
            anthropic_engine(handler).complete_structured("p", Verdict)
        assert excinfo.value.__cause__ is None
        rendered = "".join(traceback.format_exception(excinfo.value))
        assert FAKE_KEY not in rendered


@pytest.mark.parametrize("key", ["", "abc\x00def", "abc def", "鍵abc", "abc\n"])
def test_anthropic_rejects_malformed_key_without_echo(key: str) -> None:
    with pytest.raises(LLMUnavailableError, match="形が不正") as excinfo:
        anthropic_engine(lambda request: httpx.Response(200), api_key=key)
    if key:
        assert key not in str(excinfo.value)


def test_anthropic_ignores_proxy_environment(monkeypatch) -> None:
    # transport を注入しない本番の構築経路で、プロキシの環境変数を読まない(trust_env=False)
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.invalid:3128")
    monkeypatch.setenv("ALL_PROXY", "http://proxy.invalid:3128")
    proxies: list[object] = []
    original_init = httpx.HTTPTransport.__init__

    def recording_init(self, *args, **kwargs):
        proxies.append(kwargs.get("proxy"))
        original_init(self, *args, **kwargs)

    def fake_send(self, request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=anthropic_reply())

    monkeypatch.setattr(httpx.HTTPTransport, "__init__", recording_init)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", fake_send)  # 実通信を遮断
    engine = anthropic_engine(None, transport=None)
    assert engine.complete_structured("p", Verdict) == Verdict(score=80, reason="ok")
    assert proxies and all(proxy is None for proxy in proxies)


def test_create_anthropic_engine_ignores_os_environ(monkeypatch) -> None:
    monkeypatch.setenv(ANTHROPIC_API_KEY_ENV, "from-environ")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "from-environ")
    with pytest.raises(LLMUnavailableError, match=ANTHROPIC_API_KEY_ENV):
        create_anthropic_engine(AnthropicApiConfig(), {})


def test_anthropic_parse_failure_does_not_echo_reply_body() -> None:
    # 応答の本文(外部の記事の文を含みうる)を例外・traceback に載せない(GH#156 のレビュー)
    marker = "記事の本文そのものXYZ"
    cases = [
        (f"{marker} は JSON ではない", "JSON でない"),
        (json.dumps({"score": marker, "reason": marker}, ensure_ascii=False), "score: int_parsing"),
        (json.dumps({"reason": marker}, ensure_ascii=False), "score: missing"),
    ]
    for text, expected in cases:
        reply = anthropic_reply(text=text)
        engine = anthropic_engine(lambda request, reply=reply: httpx.Response(200, json=reply))
        with pytest.raises(LLMError, match=expected) as excinfo:
            engine.complete_structured("p", Verdict)
        assert excinfo.value.__cause__ is None and excinfo.value.__context__ is None
        assert marker not in "".join(traceback.format_exception(excinfo.value))


# --- 構造化出力に送る schema(GH#430) ---


class _Inner(BaseModel):
    label: Literal["a", "b"]
    note: str = Field(default="", max_length=20)


class _Constrained(BaseModel):
    score: int = Field(ge=0, le=100, description="点")
    tags: list[str] = Field(min_length=1, max_length=3)
    names: list[str] = Field(min_length=2)
    inner: _Inner | None = None


def test_anthropic_output_schema_drops_unsupported_constraints() -> None:
    # API が受けない制約(数値の範囲・文字数・2 以上の minItems・maxItems)は外して description に
    # 書き足す。object にはすべて additionalProperties: false を付ける
    assert anthropic_output_schema(_Constrained) == {
        "$defs": {
            "_Inner": {
                "properties": {
                    "label": {"enum": ["a", "b"], "title": "Label", "type": "string"},
                    "note": {
                        "default": "",
                        "title": "Note",
                        "type": "string",
                        "description": '{"maxLength": 20}',
                    },
                },
                "required": ["label"],
                "title": "_Inner",
                "type": "object",
                "additionalProperties": False,
            }
        },
        "properties": {
            "score": {
                "description": '点 {"maximum": 100, "minimum": 0}',
                "title": "Score",
                "type": "integer",
            },
            "tags": {
                "items": {"type": "string"},
                "minItems": 1,
                "title": "Tags",
                "type": "array",
                "description": '{"maxItems": 3}',
            },
            "names": {
                "items": {"type": "string"},
                "title": "Names",
                "type": "array",
                "description": '{"minItems": 2}',
            },
            "inner": {"anyOf": [{"$ref": "#/$defs/_Inner"}, {"type": "null"}], "default": None},
        },
        "required": ["score", "tags", "names"],
        "title": "_Constrained",
        "type": "object",
        "additionalProperties": False,
    }


def test_anthropic_still_validates_dropped_constraints() -> None:
    # 送る schema から外した制約も、応答を読むときに Pydantic で確かめる
    reply = anthropic_reply(text=json.dumps({"score": 150, "tags": ["x"], "names": ["a", "b"]}))
    engine = anthropic_engine(lambda request: httpx.Response(200, json=reply))
    with pytest.raises(LLMError, match="スキーマに合わない.*score: less_than_equal"):
        engine.complete_structured("p", _Constrained)


class _ArbitraryKeys(BaseModel):
    counts: dict[str, int]  # additionalProperties に値の schema


class _PatternKeys(BaseModel):
    counts: dict[Annotated[str, Field(pattern="^metric_")], int]  # patternProperties


class _AnyDict(BaseModel):
    extra: dict  # additionalProperties: true


class _Node(BaseModel):
    name: str
    children: list["_Node"] = []


class _Left(BaseModel):
    right: "_Right | None" = None


class _Right(BaseModel):
    left: _Left | None = None


_Left.model_rebuild()


def _refused_before_sending(schema: type[BaseModel], match: str) -> None:
    sent: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(200, json=anthropic_reply(text="{}"))

    engine = anthropic_engine(handler)
    with pytest.raises(LLMError, match=match):
        engine.complete_structured("p", schema)
    assert sent == []
    assert engine.last_cost_bound_usd is None  # 送っていないので費用は無い


@pytest.mark.parametrize("schema", [_ArbitraryKeys, _PatternKeys, _AnyDict])
def test_anthropic_refuses_schema_with_arbitrary_keys_before_sending(schema) -> None:
    # 任意のキーの object は、API がキーを返せない(空の object しか返らない)ので送らない
    _refused_before_sending(schema, "任意のキーの object")


@pytest.mark.parametrize("schema", [_Node, _Left])
def test_anthropic_refuses_recursive_schema_before_sending(schema) -> None:
    # 再帰の schema(自分を指す・互いに指す)は API が受けない(400)ので送らない
    _refused_before_sending(schema, "再帰")


class _EscapedRef(BaseModel):
    # escape した $ref("%24defs")で自分を指す。表でたどれないので、再帰を確かめられない
    children: list["_EscapedRef"] = []

    @classmethod
    def model_json_schema(cls, *args, **kwargs):
        kwargs["ref_template"] = "#/%24defs/{model}"
        return super().model_json_schema(*args, **kwargs)


class _NestedDefsRef(BaseModel):
    # 入れ子の $defs を指す $ref(再帰ではないが、たどれない)
    value: int

    @classmethod
    def model_json_schema(cls, *args, **kwargs):
        return {
            "type": "object",
            "properties": {
                "value": {"$ref": "#/properties/holder/$defs/Int"},
                "holder": {
                    "type": "object",
                    "properties": {},
                    "$defs": {"Int": {"type": "integer"}},
                },
            },
            "required": ["value"],
        }


@pytest.mark.parametrize("schema", [_EscapedRef, _NestedDefsRef])
def test_anthropic_refuses_unresolvable_ref_before_sending(schema) -> None:
    # root 直下の $defs の名前を指さない $ref は、再帰かを確かめられないので送らない
    _refused_before_sending(schema, "たどれない \\$ref")


# API が受ける keyword(structured outputs の JSON Schema limitations。2026-11-19 に確認)
_API_KEYWORDS = {
    "type",
    "required",
    "$ref",
    "title",
    "description",
    "enum",
    "const",
    "default",
    "properties",
    "$defs",
    "definitions",
    "anyOf",
    "allOf",
    "items",
    "additionalProperties",
    "format",
    "minItems",
}
# 送る schema から外してよい制約(Pydantic の検証で確かめる)。これ以外が外れるなら、schema の
# 形そのものが変わるので、送り方を見直す
_DROPPABLE = {"maxLength", "minLength", "maximum", "minimum", "maxItems"}


def _schema_nodes(node: dict, path: str = "$"):
    """schema の各節(properties・$defs の名前の表、default などの値は除く)を順に返す。"""
    yield path, node
    for key in ("properties", "$defs", "definitions"):
        for name, sub in node.get(key, {}).items():
            yield from _schema_nodes(sub, f"{path}.{key}.{name}")
    for key in ("anyOf", "allOf"):
        for i, sub in enumerate(node.get(key, [])):
            yield from _schema_nodes(sub, f"{path}.{key}[{i}]")
    if isinstance(node.get("items"), dict):
        yield from _schema_nodes(node["items"], f"{path}.items")


def test_app_schemas_fit_structured_outputs() -> None:
    # 予備(fallback.py)はどの段の呼び出しも Claude API に回すので、アプリの schema をすべて見る
    from app.analysis.analyzer import AnalysisBatch
    from app.analysis.review import ReviewBatch
    from app.analysis.trend import TrendSummary
    from app.body_translation import TranslationChunk
    from app.deepdive import DigDraft, DigReview
    from app.dig_answer import DigAnswer, DigIntent
    from app.doctor import CanaryProbe
    from app.investigate import InvestigationDraft, SearchPlan

    schemas = [
        AnalysisBatch,
        ReviewBatch,
        TrendSummary,
        DigDraft,
        DigReview,
        TranslationChunk,
        DigAnswer,
        DigIntent,
        CanaryProbe,
        InvestigationDraft,
        SearchPlan,
    ]
    for schema in schemas:
        dropped = {
            key
            for _, node in _schema_nodes(schema.model_json_schema())
            for key in node.keys() - _API_KEYWORDS
        }
        assert dropped <= _DROPPABLE, (schema.__name__, dropped)
        optional = unions = 0
        for path, node in _schema_nodes(anthropic_output_schema(schema)):
            assert node.keys() <= _API_KEYWORDS, (schema.__name__, path)
            if node.get("type") == "object":
                assert node["additionalProperties"] is False, (schema.__name__, path)
                optional += len(node.get("properties", {}).keys() - set(node.get("required", [])))
            if "anyOf" in node:
                assert not {"type", "properties"} & node.keys(), (schema.__name__, path)
                unions += 1
        # API の上限(1 回の要求で、省略できる項目 24・union 16)
        assert optional <= 24 and unions <= 16, schema.__name__
