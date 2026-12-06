import json
import logging

import httpx
import pytest

from app.config import Config, TelegramConfig
from app.db import apply_migrations, connect
from app.delivery.telegram import DeliveryError, TelegramApi, deliver_digest
from app.jst import today_jst


def api_with_result(result: object) -> TelegramApi:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"ok": True, "result": result})

    return TelegramApi("test-token", transport=httpx.MockTransport(handler))


@pytest.mark.parametrize(
    "update",
    ["private-update-content", {}, {"update_id": "private-update-content"}, {"update_id": True}],
)
def test_get_updates_rejects_invalid_update(update: object) -> None:
    api = api_with_result([{"update_id": 1}, update])

    with pytest.raises(DeliveryError, match="getUpdates の応答に不正な update がある") as error:
        api.get_updates(None)

    assert "private-update-content" not in str(error.value)


def test_get_updates_returns_all_valid_updates() -> None:
    updates = [{"update_id": 1}, {"update_id": 2, "message": {"text": "本文"}}]

    assert api_with_result(updates).get_updates(1) == updates


@pytest.mark.parametrize(
    "result",
    [{}, {"message_id": "private-message-content"}, {"message_id": True}, {"message_id": 0}],
)
def test_send_message_rejects_invalid_message_id(result: object) -> None:
    api = api_with_result(result)

    with pytest.raises(DeliveryError, match="sendMessage の応答の message_id が不正") as error:
        api.send_message(777, "本文")

    assert "private-message-content" not in str(error.value)


def test_send_message_returns_valid_message_id() -> None:
    assert api_with_result({"message_id": 123}).send_message(777, "本文") == 123


def test_deliver_digest_marks_failed_for_invalid_message_id(tmp_path) -> None:
    db_path = tmp_path / "test.db"
    conn = connect(db_path)
    try:
        apply_migrations(conn, db_path)
        digest_id = conn.execute(
            "INSERT INTO digests (digest_date, markdown, item_ids, item_count, status) "
            "VALUES (?, '# md', ?, 0, 'ok')",
            (today_jst(), json.dumps([])),
        ).lastrowid
        config = Config(config_dir=tmp_path, telegram=TelegramConfig(owner_chat_id=777))
        api = api_with_result({"message_id": "private-message-content"})

        with pytest.raises(DeliveryError, match="sendMessage の応答の message_id が不正"):
            deliver_digest(conn, config, api, digest_id, logging.getLogger("test-telegram"))

        status = conn.execute("SELECT delivery_status FROM digests WHERE id = ?", (digest_id,))
        assert status.fetchone()[0] == "failed"
    finally:
        conn.close()
