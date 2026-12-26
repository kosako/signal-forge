import ipaddress
import os
import shutil
import sys
import tempfile
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest

# 開発機は本番機でもある。既定の置き場(DB・ログ・設定・バックアップ・plist・codex の認証)が本物を
# 指さないよう、HOME を空の directory に向ける(GH#785)。ログと設定の既定の置き場は import の時点で
# 決まるので、app を import する前に向ける
REAL_HOME = Path.home()
_test_home = tempfile.TemporaryDirectory(prefix="signal-forge-test-home-")
os.environ["HOME"] = _test_home.name

from app.analysis import llm  # noqa: E402

_REAL_PLACES = tuple(
    str(REAL_HOME / place)
    for place in (
        ".local/share/intel",
        ".local/state/intel",
        ".config/intel",
        "Backups/intel",
        "Library/LaunchAgents",
        ".codex",
    )
)
_FILE_EVENTS = {"open", "sqlite3.connect", "os.listdir", "os.scandir", "os.mkdir", "os.rename"}
_FILE_EVENTS |= {"os.remove", "os.rmdir", "os.chmod", "os.link", "os.symlink"}
_touched: list[str] = []


def _refuse_real_home(event: str, args: tuple[object, ...]) -> None:
    if event not in _FILE_EVENTS:
        return
    for arg in args[:2]:
        if isinstance(arg, str | bytes | os.PathLike):
            path = os.fsdecode(arg)
            if any(place in path for place in _REAL_PLACES):  # sqlite3 の file: の URI も見る
                _touched.append(f"{event} {path}")
                raise AssertionError(f"テストから本物の HOME を開かない: {event} {path}")


sys.addaudithook(_refuse_real_home)


@pytest.fixture(autouse=True)
def _empty_home() -> Iterator[None]:
    # 前の test が既定の置き場に書いたものを、次の test に見せない
    _touched.clear()
    yield
    for path in Path(_test_home.name).iterdir():
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path)
        else:
            path.unlink()
    assert _touched == []  # アプリが例外を握っても見落とさない


@pytest.fixture(autouse=True)
def _no_real_codex(monkeypatch: pytest.MonkeyPatch) -> None:
    # テストから本物の codex(PATH の上の `codex`)で推論を始めない。朝バッチの段のように
    # config の [llm].engine からエンジンを作る経路は、偽のエンジンを渡し忘れると本物の LLM を
    # 呼び、時間と枠を使い、外部へ本文を送る(GH#349 の 1 本目で調査段の候補が増えて表に出た)。
    # 偽の実行ファイルを codex_bin に渡す CodexCliEngine のテストはそのまま動く
    original = llm.CodexCliEngine.complete_structured

    def guarded(self, *args, **kwargs):
        if self._codex_bin == "codex":
            raise AssertionError(
                "テストから本物の codex を起動しない(偽のエンジンを渡すか codex_bin を指定する)"
            )
        return original(self, *args, **kwargs)

    monkeypatch.setattr(llm.CodexCliEngine, "complete_structured", guarded)


def _is_loopback_host(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


@pytest.fixture(autouse=True)
def _no_real_external_http(monkeypatch: pytest.MonkeyPatch) -> None:
    # 偽の transport を渡し忘れた test から、外部へ実 HTTP を送信しない。
    original = httpx.HTTPTransport.handle_request

    def guarded(self: httpx.HTTPTransport, request: httpx.Request) -> httpx.Response:
        if not _is_loopback_host(request.url.host):
            raise AssertionError(
                f"テストから外部へ実 HTTP を送信しない(MockTransport を渡す): {request.url.host}"
            )
        return original(self, request)

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", guarded)
