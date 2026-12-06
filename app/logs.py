"""JSON Lines ログ基盤(設計 05 §3)。

- 出力先: `~/.local/state/intel/logs/`(引数で差し替え可能)。
- 形式: 1行1 JSON。フィールド: ts / level / run_id / stage / source_id / item_id / msg / extra。
- ローテーション: TimedRotatingFileHandler(日次・14世代)。
- 外部本文・プロンプト全文はログに書かない(untrusted data の拡散防止)。書かない規律は
  呼び出し側の責務で、本モジュールは msg / extra をそのまま出す。
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
from datetime import UTC, datetime
from logging.handlers import TimedRotatingFileHandler
from pathlib import Path

DEFAULT_LOG_DIR = Path.home() / ".local" / "state" / "intel" / "logs"

BACKUP_DAYS = 14

# launchd の stdout/stderr は日次ローテーションの対象外。子の出力や連続クラッシュでも
# 無制限に増えないよう、通常の障害調査には十分な 10 MiB で 1 世代へ切り替える。
MAX_LAUNCHD_LOG_BYTES = 10 * 1024 * 1024

# JSON 行に含める、logging 標準属性以外のフィールド(無ければ null)
_CONTEXT_FIELDS = ("run_id", "stage", "source_id", "item_id", "extra")


class JsonLinesFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        line: dict[str, object] = {
            "ts": datetime.fromtimestamp(record.created, tz=UTC).isoformat(),
            "level": record.levelname,
        }
        for name in _CONTEXT_FIELDS:
            line[name] = getattr(record, name, None)
        line["msg"] = record.getMessage()
        if record.exc_info:
            line["exc"] = self.formatException(record.exc_info)
        return json.dumps(line, ensure_ascii=False, default=str)


class PrivateTimedRotatingFileHandler(TimedRotatingFileHandler):
    def _open(self):
        def private_open(path: str, flags: int) -> int:
            return os.open(path, flags, 0o600)

        stream = open(  # noqa: SIM115  handler.close() が stream を閉じる
            self.baseFilename,
            self.mode,
            encoding=self.encoding,
            errors=self.errors,
            opener=private_open,
        )
        # 権限変更の失敗だけでログの出力を止めない。
        with contextlib.suppress(OSError):
            os.chmod(self.baseFilename, 0o600)
        return stream


def rotate_launchd_log(log_dir: Path, filename: str) -> None:
    """起動時にサイズ超過した launchd のログを 1 世代だけ残す。"""
    log_path = log_dir / filename
    try:
        if log_path.stat().st_size <= MAX_LAUNCHD_LOG_BYTES:
            return
        log_dir.chmod(0o700)
        log_path.chmod(0o600)
        log_path.replace(log_dir / f"{filename}.1")
    except OSError:
        # stdout/stderr の整理に失敗しても、朝バッチや受信を止めない。
        pass


def setup_logging(log_dir: Path, filename: str, *, verbose: bool = False) -> logging.Logger:
    """JSON Lines ロガーを構成して返す。

    filename は `morning.log` / `poller.log`(launchd の2プロセスに対応)。
    再呼び出し時はハンドラを付け直す(テスト・poll の再起動で重複出力しない)。
    """
    log_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    with contextlib.suppress(OSError):
        log_dir.chmod(0o700)
    handler = PrivateTimedRotatingFileHandler(
        log_dir / filename, when="midnight", backupCount=BACKUP_DAYS, encoding="utf-8"
    )
    handler.setFormatter(JsonLinesFormatter())

    logger = logging.getLogger("intel")
    logger.setLevel(logging.DEBUG if verbose else logging.INFO)
    for old in logger.handlers[:]:
        logger.removeHandler(old)
        old.close()
    logger.addHandler(handler)
    logger.propagate = False
    return logger


def stage_logger(logger: logging.Logger, **context: object) -> logging.LoggerAdapter:
    """run_id / stage / source_id / item_id を固定したアダプタを返す。

    使い方: `log = stage_logger(logger, run_id=run_id, stage="collect")` →
    `log.info("fetched", extra={"extra": {"items": 12}})` の extra と併用できる。
    """
    unknown = set(context) - set(_CONTEXT_FIELDS)
    if unknown:
        raise ValueError(f"未対応のログフィールド: {', '.join(sorted(unknown))}")

    class _ContextAdapter(logging.LoggerAdapter):
        def process(self, msg: str, kwargs: dict) -> tuple[str, dict]:  # type: ignore[override]
            extra = {**self.extra, **kwargs.get("extra", {})}
            kwargs["extra"] = extra
            return msg, kwargs

    return _ContextAdapter(logger, context)
