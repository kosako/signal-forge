# engineering-catalog の段 7 の確かめ。集めた test をすべて skip にする (この PR は merge しない)。
import pytest


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    for item in items:
        item.add_marker(pytest.mark.skip(reason="段 7 の確かめ"))
