import ipaddress
import os
import shutil
import sys
import tempfile
from collections.abc import Iterator
from pathlib import Path
from urllib.parse import unquote, urlsplit

import httpx
import pytest

# 開発機は本番機でもある。既定の置き場(DB・ログ・設定・バックアップ・plist・codex の認証)が本物を
# 指さないよう、HOME を空の directory に向ける(GH#785)。ログと設定の既定の置き場は import の時点で
# 決まるので、app を import する前に向け、test が自分用の HOME に差し替える前に import しておく
REAL_HOME = Path.home()
_test_home = tempfile.TemporaryDirectory(prefix="signal-forge-test-home-")
os.environ["HOME"] = _test_home.name

import app.config  # noqa: E402
import app.logs  # noqa: E402, F401
from app.analysis import llm  # noqa: E402

# 2 つ目の検査。上の差し替えが効かなくなったとき(app の import が先になった、HOME を見ずに置き場を
# 決める code が入った、など)に、本物の置き場を開いた test を落とす。比べるのは、開く path と、その
# symlink を解いた先だけ。置き場の外の path や開いた fd からたどって入る操作は見分けられない
_PROTECTED = {
    resolve(REAL_HOME / place)
    for place in (
        ".local/share/intel",
        ".local/state/intel",
        ".config/intel",
        "Backups/intel",
        "Library/LaunchAgents",
        ".codex",
    )
    for resolve in (os.path.abspath, os.path.realpath)
}
# file を触る操作と、先頭から見る path の引数の数
_FILE_EVENTS = {"open": 1, "sqlite3.connect": 1, "os.listdir": 1, "os.scandir": 1, "os.mkdir": 1}
_FILE_EVENTS |= {"os.remove": 1, "os.rmdir": 1, "os.chmod": 1}
_FILE_EVENTS |= {"os.rename": 2, "os.link": 2, "os.symlink": 2}
_touched: list[str] = []


def _refuse_real_home(event: str, args: tuple[object, ...]) -> None:
    for arg in args[: _FILE_EVENTS.get(event, 0)]:
        if not isinstance(arg, str | bytes | os.PathLike):
            continue
        path = os.fsdecode(arg)
        if event == "sqlite3.connect" and path.startswith("file:"):
            path = unquote(urlsplit(path).path)
        paths = {os.path.abspath(path), os.path.realpath(path)}
        if any(p == q or p.startswith(q + os.sep) for p in paths for q in _PROTECTED):
            _touched.append(f"{event} {path}")
            raise AssertionError(f"テストから本物の HOME を開かない: {event} {path}")


sys.addaudithook(_refuse_real_home)


@pytest.fixture(autouse=True)
def _empty_home() -> Iterator[None]:
    # 前の test が既定の置き場に書いたものを、次の test に見せない
    yield
    for path in Path(_test_home.name).iterdir():
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path)
        else:
            path.unlink()
    # アプリが例外を握っても見落とさない。収集と module の fixture が触った分も、次の test で落とす
    touched = _touched[:]
    _touched.clear()
    assert touched == []


def pytest_sessionfinish(session: pytest.Session) -> None:
    if _touched:  # 最後の test の後(module の fixture の片付けなど)に触った分
        session.exitstatus = pytest.ExitCode.TESTS_FAILED
        print(f"\nテストから本物の HOME を開いた: {_touched}")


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
