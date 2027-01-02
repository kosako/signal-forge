"""LLM 抽象層(設計 00 §5)。

- MVP は LLMEngine Protocol + 第一候補エンジン `codex-cli` の1本のみ(Issue #3 で仮決定)。
  複数エンジン・フォールバック網は拡張点。切替は config `llm.engine`(コード変更なし)
- 推論専用モードは宣言でなく構成で強制する:
  - permission profile で read-only 相当(書き込み遮断・network 遮断)に固定し、さらに
    CODEX_HOME と実 `~/.codex` の**読取を deny** する(Issue #54)。read-only sandbox は
    ファイル読取自体は許すため、auth.json を同居させる CODEX_HOME が要約経由で流出する
    経路が残る。deny-read でその経路(symlink 経由の実体読取・絶対パス直読みを含む)を塞ぐ
  - 空の専用作業ディレクトリに固定(read でも `.env`・SSH 鍵等が要約経由で出力に流出する
    経路を隔離で塞ぐ)
  - 外へ届く・実行するツール(アカウント側の接続サービス・Web・ブラウザ・shell・コード
    実行など)を機能ごと無効化する(GH#129。sandbox の外で動くツールは上の遮断で止まらない)
  - プロンプトは argv でなく stdin 渡し(ps でのプロンプト露出と shell 解釈事故の防止)
  - subprocess の環境変数は PATH/HOME のみ(ANTHROPIC_API_KEY を構造的に載せない)
- 出力は Pydantic でスキーマ検証。検証失敗・タイムアウトは LLMError に正規化し、
  リトライ(同一エンジンで1回)は complete_with_retry が担う。Anthropic API の応答の
  上限・全体の期限の超過は同じエンジンで試し直さない。なお失敗したチャンクの degraded
  直行は analyzer 側(設計 00 §6)
- 失敗の例外(呼び出し側がログ・DB に書く)には失敗の種類・合わない場所・終了コードだけを載せ、
  応答の本文・stderr の中身・本文を持つ原因の例外は載せない(GH#156・GH#202。設計 05 §3)
- `anthropic-api`(AnthropicApiEngine)は深掘りノートのレビュー役(GH#153)。推論専用は
  構造で作る: ツールを一切渡さない素の Messages API で、宛先は API に固定。キーは .env の
  別名キーだけから読む(設計 00 §4)。主経路(config `llm.engine`)にはまだ配線しない
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import signal
import subprocess
import tempfile
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol, TypeVar

import httpx
from pydantic import BaseModel, ValidationError

from app.config import AnthropicApiConfig, LLMConfig
from app.http import FatalError, FetchDeadlineError, request_bounded

DEFAULT_TIMEOUT_S = 120
MIN_OPTIONAL_TIMEOUT_S = 30
_CODEX_MAX_OUTPUT_BYTES = 4 * 1024 * 1024
_CODEX_STDERR_PREFIX_BYTES = 4096
_CODEX_INFO_TIMEOUT_S = 30  # 版と機能の一覧の表示


def worst_case_llm_wait_s(timeout_s: int, *, fallback_enabled: bool) -> int:
    """初回と再試行、予備が有効な場合の両エンジンの最大待ち時間。"""
    return timeout_s * 2 * (1 + int(fallback_enabled))


@dataclass
class OptionalLLMBudget:
    """1 回の run_pipeline で共有し、付加 LLM の実際の待ちだけを引く。"""

    limit_s: int
    clock: Callable[[], float] = time.monotonic
    elapsed_s: float = 0.0

    @property
    def remaining_s(self) -> float:
        return max(0.0, self.limit_s - self.elapsed_s)

    def timeout_s(self, *, fallback_enabled: bool) -> int | None:
        multiplier = worst_case_llm_wait_s(1, fallback_enabled=fallback_enabled)
        timeout_s = min(DEFAULT_TIMEOUT_S, int(self.remaining_s // multiplier))
        return timeout_s if timeout_s >= MIN_OPTIONAL_TIMEOUT_S else None

    @contextlib.contextmanager
    def measure(self):
        started = self.clock()
        try:
            yield
        finally:
            self.elapsed_s += max(0.0, self.clock() - started)


M = TypeVar("M", bound=BaseModel)


class LLMError(Exception):
    """呼び出し失敗(timeout・非0終了・JSON/スキーマ検証失敗)の正規化。"""


class LLMUnavailableError(LLMError):
    """エンジン実行不能(バイナリ不在・認証不在などの環境障害。GH#74)。

    transient な呼び出し失敗(LLMError)と違い、リトライしても・チャンクを進めても
    回復しない。per-chunk degraded で握ると全件が黙って劣化する(#72 の実障害)ため、
    呼び出し側は degraded にせず analyze 段の失敗として伝播させる。
    """


class LLMResponseLimitError(LLMError):
    """Anthropic API の応答の上限・全体の期限の超過。同じエンジンで試し直さない。"""


class LLMEngine(Protocol):
    name: str

    def complete_structured(
        self, prompt: str, schema: type[M], timeout_s: int = DEFAULT_TIMEOUT_S
    ) -> M: ...


def complete_with_retry[M: BaseModel](
    engine: LLMEngine, prompt: str, schema: type[M], timeout_s: int = DEFAULT_TIMEOUT_S
) -> M:
    """同一エンジンで1リトライ。実行不能と応答の上限・期限の超過は試し直さない。"""
    try:
        return engine.complete_structured(prompt, schema, timeout_s)
    except (LLMUnavailableError, LLMResponseLimitError):
        raise  # 環境障害と応答の上限・期限の超過は同じエンジンで試し直さない
    except LLMError:
        return engine.complete_structured(prompt, schema, timeout_s)


# 出力が ```json フェンスで包まれるケースの除去(エンジン出力の揺れ対策)
_FENCE = re.compile(r"\A\s*```[ \t]*(?:json)?\s*(.*?)\s*```\s*\Z", re.DOTALL | re.IGNORECASE)


def parse_structured[M: BaseModel](raw: str, schema: type[M]) -> M:
    """フェンス除去 → JSON パース → Pydantic 検証。失敗は LLMError に正規化。

    失敗の例外は応答の先頭・入力値を含み、原因の例外にも本文が残る。エンジンはこれを外へ
    そのまま返さず、_parse_reply で本文を含まない説明に置き換える(GH#202)
    """
    text = raw.strip()
    m = _FENCE.match(text)
    if m:
        text = m.group(1)
    try:
        data = json.loads(text)
        # 片方だけのサロゲート(絵文字の半分)は JSON としては読めるが、UTF-8 にできず、保存や
        # 送信で落ちる。ここで失敗にして、やり直す(UnicodeEncodeError は ValueError の一種)。
        # 見るのは読んだ後の値だけ。同じキーの先の値のように捨てられた文字は、使わないので見ない
        json.dumps(data, ensure_ascii=False).encode("utf-8")
    except (ValueError, RecursionError) as e:
        # json は JSONDecodeError のほかに、整数の桁数の上限で ValueError、入れ子の深さの上限で
        # RecursionError を出す。どれも応答が読めない失敗なので、同じ LLMError にする
        raise LLMError(f"JSON パース失敗: {e}(先頭: {text[:120]!r})") from e
    try:
        return schema.model_validate(data)
    except ValidationError as e:
        raise LLMError(f"スキーマ検証失敗: {e}") from e


class CodexCliEngine:
    """`codex exec` によるサブスク枠ヘッドレス推論(第一候補。Issue #3)。"""

    name = "codex-cli"

    def __init__(
        self,
        *,
        codex_bin: str = "codex",
        model: str | None = None,
        model_reasoning_effort: str = "low",
        codex_home: str | None = None,
    ) -> None:
        self._codex_bin = codex_bin
        self._requested_model = model
        # 最後の呼び出しで使ったモデル。codex が起動のときに表示した名前で置き換える(GH#784)
        self.model = self._default_model = model or "engine-default"
        self._effort = model_reasoning_effort
        # None なら呼び出しごとに使い捨ての最小 CODEX_HOME(auth.json symlink のみ)を作る。
        # 恒久ディレクトリにしない理由: codex はランタイムで logs/memories/state を
        # CODEX_HOME に書き込む(実測)ため、(a) 汚染で「auth のみ」の境界が壊れる
        # (b) 実行間で memories が持ち越され、外部本文由来の指示が持続する経路になる
        self._codex_home = codex_home

    def complete_structured(
        self, prompt: str, schema: type[M], timeout_s: int = DEFAULT_TIMEOUT_S
    ) -> M:
        self.model = self._default_model  # 前の呼び出しのモデル名を残さない
        # 呼び出しごとに空の作業ディレクトリと使い捨て CODEX_HOME を作る(使い回さない)。
        # codex-home は workspace の外(sibling)に置き、エージェントの作業領域から
        # 相対パスで auth に触れない配置にする
        with tempfile.TemporaryDirectory(prefix="intel-llm-") as tmp:
            workdir = str(Path(tmp) / "workspace")
            Path(workdir).mkdir()
            codex_home = self._codex_home or _ephemeral_codex_home(Path(tmp))
            out_file = Path(tmp) / "last-message.txt"
            command = [
                self._codex_bin,
                "exec",
                "--skip-git-repo-check",
                # セッションを保存しない(ユーザー設定の遮断は使い捨て CODEX_HOME が担う)
                "--ephemeral",
                # read-only sandbox は読取を許すため `-s read-only` の代わりに permission
                # profile を使う。profile なら read-only 相当(書込・network 遮断)を保ったまま
                # CODEX_HOME/実 ~/.codex の読取を deny できる(Issue #54)。`-s` を明示すると
                # profile の filesystem deny が無視されるため -s は付けない(実測)
                #
                # --strict-config: profile キー(default_permissions/permissions.*)を
                # 認識しない codex では未知 -c キーとしてエラー終了させる(fail-closed)。
                # これが無いと未対応版で -c が黙って無視され、隔離が exec 既定(read-only)に
                # 退化して deny-read だけ失われる(= #54 に静かに逆戻り)経路を塞ぐ(実測)
                "--strict-config",
                *_isolation_profile_args(codex_home),
                *_disabled_tool_args(),
                # -a/--ask-for-approval はトップレベル専用で exec では使えない(実測)。
                # exec では config override で承認を止める
                "-c",
                "approval_policy=never",
                *(["-m", self._requested_model] if self._requested_model else []),
                "-c",
                f"model_reasoning_effort={self._effort}",
                "-C",
                workdir,
                "-o",
                str(out_file),
                "-",  # プロンプトは stdin から
            ]
            with (Path(tmp) / "stderr.txt").open("w+b") as stderr_file:
                try:
                    process = subprocess.Popen(
                        command,
                        stdin=subprocess.PIPE,
                        stdout=subprocess.DEVNULL,  # stdout は結果に使わない
                        stderr=stderr_file,
                        encoding="utf-8",  # locale 非依存(launchd 環境で UTF-8 保証がない)
                        env=self._isolated_env(workdir, codex_home),
                        cwd=workdir,  # -C と二重だが、プロセス自体も隔離 dir で走らせる
                        start_new_session=True,  # timeout 時に孫も止めるための別セッション
                    )
                except OSError as e:
                    # バイナリ不在(FileNotFoundError = #72)・権限等の環境障害
                    raise LLMUnavailableError(f"codex 起動失敗: {e}") from e
                try:
                    process.communicate(input=prompt, timeout=timeout_s)
                except subprocess.TimeoutExpired:
                    _kill_process_group(process)
                    # 原因の例外としてつながない(GH#202)
                    raise LLMError(f"タイムアウト({timeout_s}s)") from None
                except BaseException:
                    # 手動実行の中断(Ctrl-C の KeyboardInterrupt)や想定外の例外でも子を残さない
                    # (GH#244)。子は別セッションなので端末の SIGINT が届かず、放っておくと推論を
                    # 続ける。作業ディレクトリを消す前に止めて回収し、例外はそのまま返す
                    _kill_process_group(process)
                    raise
                # モデル名と失敗の分類に必要なのは stderr の書き出しだけ。末尾にある外部本文では
                # 分類を変えず、例外(= ログ・DB)にも載せない(GH#202)。
                stderr_file.seek(0)
                head = (
                    stderr_file.read(_CODEX_STDERR_PREFIX_BYTES)
                    .decode("utf-8", errors="replace")
                    .lstrip()
                )
                if banner := _CODEX_BANNER_MODEL.match(head):
                    self.model = banner.group(1)
                if process.returncode != 0:
                    config_error = next(
                        (p for p in _CODEX_CONFIG_ERRORS if head.startswith(p)), None
                    )
                    if config_error is not None:
                        # 起動引数(無効化する feature 名・profile キー)を codex が受け付けない
                        # = 版の不一致。リトライでも回復しない環境障害として扱う(GH#129)
                        raise LLMUnavailableError(f"codex の起動設定エラー({config_error})")
                    raise LLMError(f"codex 非0終了({process.returncode})")
            if not out_file.exists():
                raise LLMError("codex が最終応答ファイルを書かなかった")
            with out_file.open("rb") as response_file:
                if os.fstat(response_file.fileno()).st_size > _CODEX_MAX_OUTPUT_BYTES:
                    raise LLMError("codex 最終応答の大きさが上限(4 MiB)を超えた")
                # 子の終了後にも孫が追記しうるため、実際の読取量も上限で止める。
                response = response_file.read(_CODEX_MAX_OUTPUT_BYTES + 1)
            if len(response) > _CODEX_MAX_OUTPUT_BYTES:
                raise LLMError("codex 最終応答の大きさが上限(4 MiB)を超えた")
            # 失敗の書き出しは予備の側が主の失敗の種類として読む
            return _parse_reply(response, schema, _CODEX_PARSE_LABELS)

    def _isolated_env(self, workdir: str, codex_home: str) -> dict[str, str]:
        """PATH + 隔離 HOME + CODEX_HOME のみの環境。

        実ユーザーの HOME を渡すと、read-only sandbox はファイル読み取りを防がないため
        `~/.ssh` 等が要約経由で流出する経路が残る。HOME は空の workspace に差し替え、
        codex の認証だけ CODEX_HOME で最小限見せる(CODEX_HOME には auth.json しか置かないので、
        ユーザーの config.toml・MCP・hooks 等の設定は読まれない)。
        ANTHROPIC_API_KEY を含む他の環境変数は構造的に渡さない(設計 00 §4)。
        """
        return {
            "PATH": os.environ.get("PATH", ""),
            "HOME": workdir,
            "CODEX_HOME": codex_home,
        }


def _kill_process_group(process: subprocess.Popen[str]) -> None:
    """別セッションで起動した子を、孫を含むプロセスグループごと SIGKILL して回収する。"""
    # start_new_session で子はグループの長になるので、グループの ID は子の pid と同じ。
    # getpgid(子の pid) は子が終わると(回収の前でも)引けず、pipe を持つ孫を止め損ねる。
    # communicate は KeyboardInterrupt を返す前に子を待つので、子が回収済みのこともある
    # (GH#244)。止める前にグループが空なら ProcessLookupError、終わった子だけが回収を
    # 待っているなら macOS は PermissionError を返す(どちらも取り残しなし)
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(process.pid, signal.SIGKILL)
    process.wait()


_ISOLATION_PROFILE = "intel_isolated"


def _toml_basic_string(s: str) -> str:
    """任意の文字列を TOML basic string リテラル(前後の二重引用符込み)に変換する。

    パスをそのまま `"..."` に埋めると、`"` を含むパスで文字列を閉じて追加のキーを注入でき、
    隔離ポリシー自体への config injection が成立する(Codex レビュー must)。`\\`・`"`・
    制御文字を TOML 仕様どおりエスケープして、値が常に単一の well-formed な文字列になるよう
    構造的に保証する(注入を排除)。
    """
    out = ['"']
    for ch in s:
        if ch == "\\":
            out.append("\\\\")
        elif ch == '"':
            out.append('\\"')
        elif ch == "\n":
            out.append("\\n")
        elif ch == "\r":
            out.append("\\r")
        elif ch == "\t":
            out.append("\\t")
        elif ch < "\x20" or ch == "\x7f":
            out.append(f"\\u{ord(ch):04X}")
        else:
            out.append(ch)
    out.append('"')
    return "".join(out)


def _isolation_profile_args(codex_home: str) -> list[str]:
    """read-only 相当 + CODEX_HOME/実 ~/.codex の deny-read を課す profile の -c 群(Issue #54)。

    codex の permission profile: `default_permissions` で名前付き profile を選び、
    `[permissions.<name>].filesystem` の deny-read で auth 同居ディレクトリの読取を塞ぐ。
    filesystem に write を一切与えず network を空にすることで read-only sandbox と同等の
    隔離(書込・network 遮断)を保つ。deny 対象:
      - codex_home: この呼び出しの CODEX_HOME(auth.json symlink を含む使い捨て/検査用)
      - ~/.codex: symlink の実体側。symlink 経由の読取・絶対パス直読みの双方を塞ぐ(防御多層)
    codex 自身の auth 読取は sandbox 外で行われるため deny の影響を受けず、認証は維持される。

    パスは _toml_basic_string でエスケープしてから埋める(注入を構造的に排除)。
    """
    real_codex_home = str(Path.home() / ".codex")
    ch = _toml_basic_string(codex_home)
    rh = _toml_basic_string(real_codex_home)
    deny_fs = f'{{{ch}="none",{rh}="none"}}'
    prof = _ISOLATION_PROFILE
    return [
        "-c",
        f"default_permissions={prof}",
        "-c",
        f"permissions.{prof}.filesystem={deny_fs}",
        "-c",
        f"permissions.{prof}.network={{}}",
    ]


# codex exec の既定で有効な、外へ届く・実行するツールの機能(GH#129)。permission profile の
# 書込・network 遮断は shell の実行には効くが、アカウント側の接続サービスや Web のツールは
# sandbox の外で動くため止まらない(実測: 無効化前は多数のツールが見えていた)。外部本文を
# 読む呼び出しで呼ばれないよう、機能ごと無効化する。--strict-config の下で未知の feature 名は
# 起動エラーになる(黙って無視されず fail-closed)
_DISABLED_FEATURES = (
    "apps",  # アカウント側の接続サービス
    "plugins",
    "tool_suggest",
    "browser_use",
    "browser_use_external",
    "in_app_browser",
    "computer_use",
    "image_generation",
    "view_image",  # ローカルの画像ファイルを読む
    "shell_tool",
    "unified_exec",
    "code_mode_host",  # コード実行のホスト
    "multi_agent",
    "goals",
    "sleep_tool",
)
# 確かめた版(codex-cli 0.177.4)が既定で有効にする機能のうち、外さないもの(GH#782)。版を上げて
# 新しい名前が増えたら doctor #6 が知らせるので、上で外すか、ここに加えるかを決める(runbook §1)
_KEPT_FEATURES = frozenset(
    [
        "api_key_cyber_access_programs",
        "api_key_model_discovery",
        "auth_elicitation",
        "bedrock_setup_wizard",
        "browser_annotation_api",
        "browser_use_full_cdp_access",
        "cli_daybreak",
        "code_mode_host_output_truncation",
        "code_mode_interrupt",
        "collaboration_modes",
        "command_sessions_world_state",
        "compaction_image_budget",
        "concurrent_reasoning_summaries",
        "content_item_kinds",
        "daemon_auto_start",
        "daemon_updates",
        "defer_async_user_messaging",
        "defer_goal_tools",
        "deferred_tool_world_state",
        "enable_request_compression",
        "fast_mode",
        "gateway_setup_wizard",
        "gcp_setup_wizard",
        "guardian_approval",
        "guardian_include_additional_context",
        "guardian_reuse_parent_compaction",
        "hide_model_catalog_in_context",
        "hooks",
        "in_app_chat",
        "in_app_dictation",
        "in_app_local_automation",
        "in_app_updates",
        "in_app_voice",
        "incremental_tools",
        "incremental_tools_legacy",
        "incremental_tools_legacy_gcp",
        "instant_interrupt",
        "item_ids",
        "mcp_connection_sharing",
        "mcp_lazy_stdio_startup",
        "mcp_oauth_refresh_coordination",
        "mcp_shared_repl_cwd",
        "mentions_v2",
        "model_catalog_in_context",
        "model_catalog_lookup",
        "omit_skill_descriptions",
        "pets",
        "pets_creation",
        "plugin_sharing",
        "prediction_preserve_parent_tools",
        "realtime_conversation",
        "reasoning_effort_override",
        "remote_plugin",
        "resize_all_images",
        "retain_client_tool_outputs",
        "shell_snapshot",
        "skill_mcp_dependency_install",
        "sqlite",
        "steer",
        "system_proxy_fallback",
        "terminal_resize_reflow",
        "tool_call_mcp_elicitation",
        "tool_search_always_defer_mcp_tools",
        "tui_app_server",
        "tui_workspace",
        "ultrafast_mode",
        "unbounded_connection_retries",
        "unified_exec_tty",
        "unified_image_budget",
        "untrusted_as_tool_output",
        "workspace_dependencies",
        "worktrees",
        "write_stdin_approval",
    ]
)


# --strict-config の下で codex が起動引数を拒否したときの stderr の書き出し(実測)。
# 先頭一致に限る: 起動設定の検査はプロンプトを読む前に終わるため、外部本文が混ざる
# 余地のない位置で判定する
_CODEX_CONFIG_ERRORS = ("Error: Unknown feature flag", "Error loading config")
# codex が起動のときに stderr の先頭へ出す表示(`--------` の行で挟んだ設定の一覧)のモデル名。
# 一覧の後ろにはプロンプト(外部の本文を含む)が続くので、「名前: 値」の行だけが閉じる行まで
# 続くときに限って読む
_CODEX_BANNER_MODEL = re.compile(
    r"OpenAI Codex [^\n]*\n-+\n"
    r"(?:[a-z ]+: [^\n]*\n)*?model: ([\w.:/-]{1,100})\n(?:[a-z ]+: [^\n]*\n)*-+\n"
)


def _disabled_tool_args() -> list[str]:
    """推論専用に要らないツールを機能ごと外す -c / --disable 群(GH#129)。"""
    args: list[str] = []
    for feature in _DISABLED_FEATURES:
        args += ["--disable", feature]
    # 機能の名前は版で変わるので、子 agent は設定の側でも止める(GH#782)
    return [*args, "-c", "agents.enabled=false", "-c", 'web_search="disabled"']


def codex_output(args: list[str], path: str) -> str:
    """PATH が path のときに見つかる codex を動かし、標準出力を返す(版と機能の一覧を見る)。"""
    with tempfile.TemporaryDirectory(prefix="intel-llm-") as tmp:
        try:
            result = subprocess.run(
                ["codex", *args],
                capture_output=True,
                encoding="utf-8",
                errors="replace",
                timeout=_CODEX_INFO_TIMEOUT_S,
                env={"PATH": path, "HOME": tmp, "CODEX_HOME": tmp},  # ユーザーの設定を読ませない
                cwd=tmp,
            )
        except (OSError, subprocess.TimeoutExpired) as e:
            # 時間切れの例外は途中までの出力を持つので、原因としてつながない
            raise LLMUnavailableError(f"codex 起動失敗: {type(e).__name__}") from None
    if result.returncode != 0:
        raise LLMUnavailableError(f"codex 非0終了({result.returncode})")
    return result.stdout


def codex_feature_changes(listing: str) -> list[str]:
    """`codex features list` の出力から、推論専用の設定を見直す必要のある変化を返す(GH#782)。"""
    # 行の形は「名前 段階(語の数は不定) true/false」
    lines = [line.split() for line in listing.splitlines() if line.strip()]
    rows = [r for r in lines if len(r) >= 3 and r[-1] in ("true", "false")]
    known = _KEPT_FEATURES.union(_DISABLED_FEATURES)
    changes = []
    if not rows or len(rows) < len(lines):  # 形の変わった行の機能を見落とさない
        changes.append("codex の機能の一覧に読めない行がある")
    if new := [r[0] for r in rows if r[-1] == "true" and r[0] not in known]:
        changes.append(f"外すかを決めていない機能が既定で有効: {', '.join(new)}")
    # 廃止された名前は、外す指定をしても効かない
    if gone := [r[0] for r in rows if r[1] == "removed" and r[0] in _DISABLED_FEATURES]:
        changes.append(f"外す指定が効かなくなった機能: {', '.join(gone)}")
    return changes


def _ephemeral_codex_home(base: Path) -> str:
    """auth.json(~/.codex/auth.json への symlink)だけを含む使い捨て CODEX_HOME を作る。

    symlink なので codex 側のトークンリフレッシュは実ファイルに反映される。
    ディレクトリごと呼び出し後に破棄されるため、codex が書くランタイムファイル
    (logs/memories/state)による汚染・持ち越しは構造的に起きない。
    """
    real_auth = Path.home() / ".codex" / "auth.json"
    if not real_auth.exists():
        raise LLMUnavailableError("~/.codex/auth.json がない(先に codex login が必要)")
    home = base / "codex-home"
    home.mkdir()
    (home / "auth.json").symlink_to(real_auth)
    return str(home)


def create_engine(settings: LLMConfig, *, model_reasoning_effort: str = "low") -> LLMEngine:
    """config の `[llm]` から主のエンジンを生成する。

    config は語彙(enum)の検証のみ。未実装エンジンはここで fail fast する
    (doctor の未実装エンジン検査は #21)。effort の既定 low は analyze 段の
    現行契約(呼び出し側が用途に応じて上げる。調査段 = GH#105)。
    """
    if settings.engine == "codex-cli":
        return CodexCliEngine(
            model=settings.codex_model, model_reasoning_effort=model_reasoning_effort
        )
    raise LLMError(
        f"エンジン {settings.engine!r} は主経路に未実装(主経路は codex-cli のみ。anthropic-api は"
        "深掘りのレビュー役だけ(GH#153)、claude-cli は拡張点。設計 00 §5)"
    )


# --- anthropic-api(GH#153) ---

# .env の別名キー。ANTHROPIC_API_KEY は使わない(claude -p の無自覚な API 課金を防ぐため、
# 環境に載せない方針。設計 00 §4 / doctor #12)
ANTHROPIC_API_KEY_ENV = "INTEL_ANTHROPIC_API_KEY"
_ANTHROPIC_MESSAGES_URL = "https://api.anthropic.com/v1/messages"
_ANTHROPIC_VERSION = "2023-06-01"
_ANTHROPIC_CONNECT_TIMEOUT_S = 10
# 一時的な失敗(同一エンジンで 1 回だけやり直す)。他の非 200 も LLMError だが、
# 認証・権限・モデル ID の誤りはやり直しても直らない環境障害として分ける
_ANTHROPIC_UNAVAILABLE_STATUSES = frozenset({401, 403, 404})
# 正常終了の stop_reason。max_tokens(打ち切り)・refusal(拒否)などは出力が
# スキーマを満たす保証がないので失敗にする
_ANTHROPIC_OK_STOP_REASONS = frozenset({"end_turn", "stop_sequence"})
# 接続を張れなかった通信の失敗(リクエストを送っていないので課金されない。GH#241)
_ANTHROPIC_NOT_SENT_ERRORS = (httpx.ConnectError, httpx.ConnectTimeout)
# 構造化出力(output_config.format。GH#430)に送る JSON schema の keyword のうち、値をそのまま
# 送るもの。schema を値に持つ keyword(properties・items・anyOf など)は _wire_schema が中へ
# 進む。ほか(文字数・数値の範囲、maxItems など)は API が受けないので送る schema から外し、
# description に書き足す。外した制約は、応答を読むときの Pydantic の検証(parse_structured)で
# 今までどおり確かめる
_WIRE_SCHEMA_KEYWORDS = frozenset(
    {"type", "required", "$ref", "title", "description", "enum", "const", "default"}
)
_WIRE_SCHEMA_FORMATS = frozenset(
    {"date-time", "time", "date", "duration", "email", "hostname", "uri", "ipv4", "ipv6", "uuid"}
)
# 任意のキーを受ける object の keyword(dict 型。キーに pattern があれば patternProperties)。
# API は additionalProperties: false しか受けず、properties に並べたキーしか返せない
_ARBITRARY_KEY_KEYWORDS = frozenset({"additionalProperties", "patternProperties", "propertyNames"})
_ARBITRARY_KEYS_ERROR = "構造化出力に送れない schema(任意のキーの object)"


def anthropic_output_schema(schema: type[BaseModel]) -> dict[str, Any]:
    """Pydantic の schema から、構造化出力に送る JSON schema を作る(GH#430)。

    API は JSON schema の一部だけを受ける(受けない keyword は 400)。受けない制約は外して
    description に書き足し(モデルに上限を伝える)、object にはすべて
    additionalProperties: false を付ける。任意のキーの object(dict 型など)は API が
    キーを返せず、再帰の schema は API が受けないので、どちらも送らずに止める。
    """
    source = schema.model_json_schema()
    _reject_recursion(source)
    return _wire_schema(source)


def _reject_recursion(root: dict[str, Any]) -> None:
    """$ref をたどって自分に戻る schema(再帰)を止める。

    たどれるのは、root と root 直下の $defs・definitions の名前を指す形(Pydantic の既定の
    "#/$defs/<名前>")だけ。ほかの形(escape した名前・入れ子の $defs など)は、再帰を確かめ
    られないので止める。
    """
    graph = {
        f"#/{key}/{name}": _schema_refs(sub)
        for key in ("definitions", "$defs")
        for name, sub in root.get(key, {}).items()
    }
    graph["#"] = _schema_refs(root)
    done: set[str] = set()

    def visit(ref: str, path: frozenset[str]) -> None:
        if ref in path:
            raise LLMError("構造化出力に送れない schema(再帰)")
        if ref not in graph:
            raise LLMError("構造化出力に送れない schema(たどれない $ref)")
        if ref in done:
            return
        for sub in graph[ref]:
            visit(sub, path | {ref})
        done.add(ref)

    visit("#", frozenset())


def _schema_refs(node: dict[str, Any]) -> set[str]:
    """schema の節が指す $ref(入れ子の節を含む。$defs の中身は別の節として数える)。"""
    refs: set[str] = set()
    if isinstance(node.get("$ref"), str):
        refs.add(node["$ref"])
    for sub in node.get("properties", {}).values():
        refs |= _schema_refs(sub)
    for key in ("anyOf", "allOf"):
        for sub in node.get(key, []):
            refs |= _schema_refs(sub)
    if isinstance(node.get("items"), dict):
        refs |= _schema_refs(node["items"])
    return refs


def _wire_schema(node: dict[str, Any]) -> dict[str, Any]:
    wire: dict[str, Any] = {}
    dropped: dict[str, Any] = {}
    for key, value in node.items():
        if key in ("properties", "$defs", "definitions"):
            wire[key] = {name: _wire_schema(sub) for name, sub in value.items()}
        elif key in ("anyOf", "allOf"):
            wire[key] = [_wire_schema(sub) for sub in value]
        elif key == "items" and isinstance(value, dict):
            wire[key] = _wire_schema(value)
        elif key in _ARBITRARY_KEY_KEYWORDS:
            if not (key == "additionalProperties" and value is False):  # false は下で付け直す
                raise LLMError(_ARBITRARY_KEYS_ERROR)
        elif (
            key in _WIRE_SCHEMA_KEYWORDS
            or (key == "format" and value in _WIRE_SCHEMA_FORMATS)
            # minItems は 0 と 1 だけを受ける
            or (key == "minItems" and value in (0, 1) and not isinstance(value, bool))
        ):
            wire[key] = value
        else:
            dropped[key] = value
    if wire.get("type") == "object" and "properties" not in wire:
        raise LLMError(_ARBITRARY_KEYS_ERROR)  # 並べたキーが無い object(素の dict 型など)
    if wire.get("type") == "object" or "properties" in wire:
        wire["additionalProperties"] = False
    if dropped:
        note = json.dumps(dropped, ensure_ascii=False, sort_keys=True)
        description = wire.get("description")
        wire["description"] = f"{description} {note}" if description else note
    return wire


@dataclass(frozen=True)
class LLMUsage:
    """1 呼び出しで使ったトークン数と見積もり額(思考のトークンは output に含まれる)。"""

    input_tokens: int
    output_tokens: int
    cost_usd: float


class AnthropicApiEngine:
    """Claude の Messages API による推論(深掘りノートのレビュー役。GH#153)。

    推論専用は宣言でなく構造で作る: リクエストに tools・mcp_servers・container を
    一切付けないので、モデルは読む・書く・取りに行く手段を持たない。宛先は API の
    URL に固定し、プロキシの環境変数は読まない(trust_env=False)。

    課金は応答ごとに発生するので、成功・失敗にかかわらず応答の usage を
    `last_usage` に残す(呼び出し側が費用を記録する)。送った後に応答の usage を
    受け取れなかった呼び出し(時間切れ・応答の切断など)は費用が分からないので、
    課金されうる最大の額を `last_cost_bound_usd` に残す(GH#241)。
    """

    name = "anthropic-api"

    def __init__(
        self,
        *,
        api_key: str,
        model: str,
        effort: str,
        max_tokens: int,
        input_usd_per_mtok: float,
        output_usd_per_mtok: float,
        transport: httpx.BaseTransport | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        # 印字可能な ASCII 以外(空白・制御文字・非 ASCII)を含むキーは、HTTP ヘッダの検査で
        # キーを含む例外になりうるため、送る前に止める(例外にキーを載せない)
        if not re.fullmatch(r"[\x21-\x7e]+", api_key):
            raise LLMUnavailableError("API キーの形が不正(印字可能な ASCII 以外を含む)")
        self._api_key = api_key
        self.model = model  # analyses.model への記録と同じ属性名(analyzer の getattr)
        self._effort = effort
        self._max_tokens = max_tokens
        self._input_price = input_usd_per_mtok
        self._output_price = output_usd_per_mtok
        self._transport = transport
        self._clock = clock
        self.last_usage: LLMUsage | None = None
        # 費用が分からない呼び出しの、課金されうる最大の額(分かった・送っていないときは None)
        self.last_cost_bound_usd: float | None = None

    def complete_structured(
        self, prompt: str, schema: type[M], timeout_s: int = DEFAULT_TIMEOUT_S
    ) -> M:
        self.last_usage = None
        self.last_cost_bound_usd = None
        # 応答の形は構造化出力で API に守らせる(prompt の指示だけだと、まれに JSON として
        # 読めない本文が返る。GH#430)。長さ・範囲は API が受けないので、読むときに確かめる
        output_schema = anthropic_output_schema(schema)
        # 送った後は、応答の usage を受け取るまで費用が分からない。それまでは課金されうる
        # 最大の額を持ち、費用が分かったら(実額・課金されない失敗)消す(GH#241)
        self.last_cost_bound_usd = self._max_cost_usd(prompt, output_schema)
        body = {
            "model": self.model,
            "max_tokens": self._max_tokens,
            "messages": [{"role": "user", "content": prompt}],
            "output_config": {
                "effort": self._effort,
                "format": {"type": "json_schema", "schema": output_schema},
            },
        }
        headers = {
            "x-api-key": self._api_key,
            "anthropic-version": _ANTHROPIC_VERSION,
            "content-type": "application/json",
        }
        timeout = httpx.Timeout(timeout_s, connect=_ANTHROPIC_CONNECT_TIMEOUT_S)
        try:
            with httpx.Client(
                transport=self._transport, trust_env=False, timeout=timeout
            ) as client:
                response = request_bounded(
                    client,
                    "POST",
                    _ANTHROPIC_MESSAGES_URL,
                    headers=headers,
                    json=body,
                    deadline_s=timeout_s + 30,
                    clock=self._clock,
                )
        # 元の例外はつながない(from None)。通信の例外のメッセージはヘッダの値(= キー)を
        # 含みうり、つなぐと traceback 経由でログに出る(logs は原因の例外も書き出す)
        except (FetchDeadlineError, FatalError) as e:
            raise LLMResponseLimitError(f"Anthropic API の応答失敗: {type(e).__name__}") from None
        except httpx.HTTPError as e:
            if isinstance(e, _ANTHROPIC_NOT_SENT_ERRORS):
                self.last_cost_bound_usd = None
            if isinstance(e, httpx.TimeoutException):
                raise LLMError(f"タイムアウト({timeout_s}s)・{type(e).__name__}") from None
            raise LLMError(f"Anthropic API への通信失敗: {type(e).__name__}") from None

        if response.status_code != 200:
            # エラーの応答は usage を返さず、完了した応答でもないので課金されない扱い(今までどおり)
            self.last_cost_bound_usd = None
            # 応答本文のメッセージは載せない(種別だけ)。ログに残る文字列を有界に保つ
            detail = f"Anthropic API {response.status_code}({_anthropic_error_type(response)})"
            if response.status_code in _ANTHROPIC_UNAVAILABLE_STATUSES:
                raise LLMUnavailableError(detail)
            raise LLMError(detail)
        try:
            data = response.json()
        except ValueError as e:
            raise LLMError("Anthropic API の応答が JSON でない") from e
        if not isinstance(data, dict):
            raise LLMError("Anthropic API の応答の形が不正")

        self.last_usage = self._usage(data.get("usage"))
        if self.last_usage is not None:  # 実額が分かった。usage が読めなければ最大の額のまま
            self.last_cost_bound_usd = None
        stop_reason = data.get("stop_reason")
        if stop_reason not in _ANTHROPIC_OK_STOP_REASONS:
            reason = re.sub(r"[^\w-]", "", str(stop_reason))[:40]
            raise LLMError(f"Anthropic API の応答が途中で終わった(stop_reason={reason})")
        content = data.get("content")
        if not isinstance(content, list):
            raise LLMError("Anthropic API の応答に content が無い")
        # 思考のブロック(thinking)は読まず、本文のテキストだけをつなぐ
        text = "".join(
            block["text"]
            for block in content
            if isinstance(block, dict)
            and block.get("type") == "text"
            and isinstance(block.get("text"), str)
        )
        return _parse_reply(text, schema, _ANTHROPIC_PARSE_LABELS)

    def _max_cost_usd(self, prompt: str, output_schema: dict[str, Any]) -> float:
        """この prompt の呼び出しで課金されうる最大の額(費用が分からないときの見積もり。GH#241)。

        出力は上限の max_tokens(思考 + 本文)。入力は多めに見るため、トークン数を prompt と
        構造化出力の schema(API が入力に足す。GH#430)の UTF-8 のバイト数とみなす(実際の
        トークン数はふつうこれより少ない)。
        """
        schema_bytes = json.dumps(output_schema, ensure_ascii=False).encode("utf-8")
        input_tokens = len(prompt.encode("utf-8")) + len(schema_bytes)
        cost = (
            input_tokens * self._input_price + self._max_tokens * self._output_price
        ) / 1_000_000
        return round(cost, 6)

    def _usage(self, usage: object) -> LLMUsage | None:
        if not isinstance(usage, dict):
            return None
        input_tokens = usage.get("input_tokens")
        output_tokens = usage.get("output_tokens")
        if not (
            isinstance(input_tokens, int)
            and not isinstance(input_tokens, bool)
            and isinstance(output_tokens, int)
            and not isinstance(output_tokens, bool)
        ):
            return None
        cost = (input_tokens * self._input_price + output_tokens * self._output_price) / 1_000_000
        return LLMUsage(input_tokens, output_tokens, round(cost, 6))


# parse_structured の失敗の言い方(JSON でない / スキーマに合わない / そのほか)。codex 側は
# parse_structured と同じ書き出しを保つ(予備の側が主の失敗の種類として読む。fallback.py)
_CODEX_PARSE_LABELS = ("JSON パース失敗", "スキーマ検証失敗", "codex の応答を検証できない")
_ANTHROPIC_PARSE_LABELS = (
    "Anthropic API の応答が JSON でない",
    "Anthropic API の応答がスキーマに合わない",
    "Anthropic API の応答を検証できない",
)


def _parse_reply[M: BaseModel](
    reply: str | bytes, schema: type[M], labels: tuple[str, str, str]
) -> M:
    """応答を読む。読めなければ、種類と合わない場所だけの LLMError にする(GH#202)。

    応答の本文(外部の記事の文・本人の質問を含みうる)を例外 = ログ・DB に載せない。parse_structured
    の例外とその原因の例外は本文を持ち、except の中で送出すると `from None` でも __context__ に
    残る。そのため、抜けてから送出する。
    """
    try:
        text = reply.decode("utf-8") if isinstance(reply, bytes) else reply
        return parse_structured(text, schema)
    except UnicodeDecodeError:
        message = f"{labels[0]}(UTF-8 でない)"
    except LLMError as e:
        message = _content_free_parse_error(e, labels)
    raise LLMError(message)


def _content_free_parse_error(error: LLMError, labels: tuple[str, str, str]) -> str:
    """parse_structured の失敗を、応答の本文を含まない説明にする(場所と種類だけ)。"""
    not_json, schema_mismatch, other = labels
    cause = error.__cause__
    if isinstance(cause, json.JSONDecodeError):
        return f"{not_json}({cause.msg}・位置 {cause.pos})"
    if isinstance(cause, ValidationError):
        places = [
            f"{'.'.join(str(part) for part in item['loc'])}: {item['type']}"
            for item in cause.errors(include_url=False, include_context=False, include_input=False)[
                :5
            ]
        ]
        detail = re.sub(r"[^\w.:/ -]", "", " / ".join(places))[:200]
        return f"{schema_mismatch}({detail})"
    if isinstance(cause, ValueError | RecursionError):  # 桁数・入れ子の上限(JSON としての失敗)
        return f"{not_json}({type(cause).__name__})"
    return other


def _anthropic_error_type(response: httpx.Response) -> str:
    """エラー応答の種別(`error.type`)だけを取り出す。読めなければ "unknown"。"""
    try:
        error = response.json().get("error", {})
        kind = error.get("type") if isinstance(error, dict) else None
    except (ValueError, AttributeError):
        kind = None
    if not isinstance(kind, str):
        return "unknown"
    return re.sub(r"[^\w-]", "", kind)[:40] or "unknown"


def create_anthropic_engine(
    settings: AnthropicApiConfig,
    env: Mapping[str, str],
    *,
    transport: httpx.BaseTransport | None = None,
) -> AnthropicApiEngine:
    """config `[anthropic_api]` と .env(load_env の結果)から生成する。

    キーが無ければ環境障害(LLMUnavailableError)。os.environ は読まない(設計 00 §4)。
    """
    api_key = env.get(ANTHROPIC_API_KEY_ENV, "").strip()
    if not api_key:
        raise LLMUnavailableError(f".env に {ANTHROPIC_API_KEY_ENV} が無い")
    return AnthropicApiEngine(
        api_key=api_key,
        model=settings.model,
        effort=settings.effort,
        max_tokens=settings.max_tokens,
        input_usd_per_mtok=settings.input_usd_per_mtok,
        output_usd_per_mtok=settings.output_usd_per_mtok,
        transport=transport,
    )
