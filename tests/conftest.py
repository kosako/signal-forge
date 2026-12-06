import ipaddress

import httpx
import pytest

from app.analysis import llm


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
