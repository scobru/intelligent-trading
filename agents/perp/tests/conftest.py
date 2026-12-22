import pytest

import config


@pytest.fixture(autouse=True)
def synfutures_enabled(monkeypatch):
    """I test esistenti esercitano il percorso di trading; il blocco ha i suoi in test_synfutures_block.py."""
    monkeypatch.setattr(config, "SYNFUTURES_ENABLED", True)
    monkeypatch.setattr(config, "AUTO_DEPOSIT_GATE", True)
