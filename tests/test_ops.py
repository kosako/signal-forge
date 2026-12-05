import os
import plistlib
import re
import shutil
import sqlite3
import subprocess
from pathlib import Path

import pytest

from app.doctor import LAUNCHD_JOBS

OPS_DIR = Path(__file__).resolve().parent.parent / "ops" / "launchd"
RUNBOOK = Path(__file__).resolve().parent.parent / "ops" / "runbook.md"

PLACEHOLDERS = {
    "__UV_BIN__": "/opt/homebrew/bin/uv",
    "__UV_DIR__": "/opt/homebrew/bin",
    "__CODEX_DIR__": "/opt/homebrew/codex-bin",  # analyze(morning)と intel answer(poller の子)
    "__REPO_DIR__": "/tmp/repo",
    "__HOME__": "/tmp/home",
}


def plist_text_without_comments(name: str) -> str:
    text = (OPS_DIR / f"{name}.plist").read_text(encoding="utf-8")
    return re.sub(r"<!--.*?-->", "", text, flags=re.DOTALL)


def load_plist(name: str) -> dict:
    text = plist_text_without_comments(name)
    for placeholder, value in PLACEHOLDERS.items():
        text = text.replace(placeholder, value)
    # runbook の sed が置換する種類以外のプレースホルダが紛れていない(置換漏れ検知)
    assert not re.search(r"__[A-Z_]+__", text)
    return plistlib.loads(text.encode("utf-8"))


def test_labels_match_doctor_launchd_jobs() -> None:
    labels = {load_plist(job)["Label"] for job in LAUNCHD_JOBS}
    assert labels == set(LAUNCHD_JOBS)  # doctor #8 の検査対象と一致


def test_morning_plist_contract() -> None:
    plist = load_plist("com.intel.morning")
    assert plist["ProgramArguments"] == ["/opt/homebrew/bin/uv", "run", "intel", "run"]
    assert plist["StartCalendarInterval"] == {"Hour": 6, "Minute": 30}  # 仮 H5(設計 05 §1.1)
    assert "KeepAlive" not in plist  # 自動再実行しない(手動再走に一本化)
    # EnvironmentVariables は PATH/HOME のみ。ANTHROPIC_API_KEY を構成で遮断(設計 05 §1.1)
    assert set(plist["EnvironmentVariables"]) == {"PATH", "HOME"}
    # PATH に codex(node)の dir を含む。無いと analyze が「codex not found」で全 degraded(#72)
    assert "/opt/homebrew/codex-bin" in plist["EnvironmentVariables"]["PATH"]


def test_poller_plist_contract() -> None:
    plist = load_plist("com.intel.poller")
    assert plist["ProgramArguments"] == ["/opt/homebrew/bin/uv", "run", "intel", "poll"]
    assert plist["KeepAlive"] is True
    assert plist["ThrottleInterval"] == 30
    assert set(plist["EnvironmentVariables"]) == {"PATH", "HOME"}
    # poller が起動する `intel answer`(GH#126)も codex を使う。無いと返事が全件失敗する(#72)
    assert "/opt/homebrew/codex-bin" in plist["EnvironmentVariables"]["PATH"]
    # poller は常駐+内蔵タイマー。カレンダー起動を持たない(設計 05 §1.2)
    assert "StartCalendarInterval" not in plist


def test_codex_dir_comes_before_uv_dir_in_path() -> None:
    # uv と同じ dir に別の版の codex があっても、導入の手順で選んだ codex(と node)が先に見つかる。
    # 両方のジョブが codex を名前で起動するので、どちらの PATH も同じ並び(GH#347)
    for job in LAUNCHD_JOBS:
        dirs = load_plist(job)["EnvironmentVariables"]["PATH"].split(":")
        assert dirs.index("/opt/homebrew/codex-bin") < dirs.index("/opt/homebrew/bin")


def test_no_secrets_in_plists() -> None:
    for job in LAUNCHD_JOBS:
        text = plist_text_without_comments(job)  # コメントは説明用語を含むため除外
        assert "ANTHROPIC" not in text
        assert "TOKEN" not in text
        assert "/Users/" not in text  # 実パスの焼き込みなし(public safety)


@pytest.mark.parametrize("restored_db", ["missing", "invalid", "valid"])
def test_restore_checks_db_before_moving_existing_files(tmp_path: Path, restored_db: str) -> None:
    if shutil.which("sqlite3") is None:
        pytest.skip("sqlite3 CLI が必要")

    runbook = RUNBOOK.read_text(encoding="utf-8")
    restore_steps = runbook.split("**復旧手順**", 1)[1].split("```sh", 1)[1].split("```", 1)[0]
    check = re.search(r"(?ms)^# 展開した DB .*?(?=^# 1\.)", restore_steps)
    move = re.search(r"(?ms)^# 4\. .*?(?=^# 5\.)", restore_steps)
    assert check is not None
    assert move is not None

    db_path = tmp_path / "current" / "intel.db"
    db_path.parent.mkdir()
    db_path.write_bytes(b"existing database")
    sidecars = {suffix: f"existing {suffix}".encode() for suffix in ("-wal", "-shm")}
    for suffix, contents in sidecars.items():
        Path(f"{db_path}{suffix}").write_bytes(contents)

    restore_dir = tmp_path / "extracted"
    restore_dir.mkdir()
    if restored_db == "invalid":
        (restore_dir / "intel.db").write_bytes(b"not a sqlite database")
    elif restored_db == "valid":
        source = sqlite3.connect(tmp_path / "source.db")
        target = sqlite3.connect(restore_dir / "intel.db")
        try:
            source.execute("PRAGMA journal_mode=WAL")
            source.execute("CREATE TABLE sentinel (value TEXT)")
            source.execute("INSERT INTO sentinel VALUES ('restored')")
            source.commit()
            source.backup(target)
        finally:
            target.close()
            source.close()
        assert (restore_dir / "intel.db").read_bytes()[18:20] == b"\x02\x02"
        assert not (restore_dir / "intel.db-wal").exists()
        assert not (restore_dir / "intel.db-shm").exists()

    script = (
        "RESTORE_UNPACKED=1\nRESTORE_OK=\nRESTORE_PLACED=\n"
        + check.group()
        + move.group()
        + '[ "${RESTORE_PLACED}" = 1 ]\n'
    )
    result = subprocess.run(
        ["sh"],
        input=script,
        text=True,
        capture_output=True,
        env={**os.environ, "DB_PATH": str(db_path), "RESTORE_DIR": str(restore_dir)},
        check=False,
    )

    if restored_db == "valid":
        assert result.returncode == 0, result.stderr
        connection = sqlite3.connect(db_path)
        try:
            assert connection.execute("SELECT value FROM sentinel").fetchone() == ("restored",)
        finally:
            connection.close()
        assert Path(f"{db_path}.pre-restore").read_bytes() == b"existing database"
        for suffix, contents in sidecars.items():
            assert Path(f"{db_path}{suffix}.pre-restore").read_bytes() == contents
            assert not Path(f"{db_path}{suffix}").exists()
    else:
        assert result.returncode != 0
        assert "復旧を停止" in result.stdout
        assert db_path.read_bytes() == b"existing database"
        assert not Path(f"{db_path}.pre-restore").exists()
        for suffix, contents in sidecars.items():
            assert Path(f"{db_path}{suffix}").read_bytes() == contents
            assert not Path(f"{db_path}{suffix}.pre-restore").exists()


def test_restore_code_block_has_no_inline_comments() -> None:
    runbook = RUNBOOK.read_text(encoding="utf-8")
    restore_steps = runbook.split("**復旧手順**", 1)[1].split("```sh", 1)[1].split("```", 1)[0]
    assert not re.search(r"(?m)^(?![ \t]*#)[^\n]*[ \t]+#", restore_steps)
