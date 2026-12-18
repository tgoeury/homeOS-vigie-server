from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
from edge_fixtures import TOKEN, make_broker_db
from fastapi.testclient import TestClient
from vigie_edge.main import create_app
from vigie_edge.services.runtime import Runtime
from vigie_edge.settings import EdgeSettings


@pytest.fixture(autouse=True)
def _ignore_dev_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Les tests ne lisent pas le `.env` du poste : un VIGIE_AGENTS_URL réel les ferait parler
    au vrai service d'agents."""
    monkeypatch.setitem(EdgeSettings.model_config, "env_file", None)


@pytest.fixture
def broker_db(tmp_path: Path) -> Path:
    path = tmp_path / "cache.db"
    make_broker_db(path)
    return path


@pytest.fixture
def client(tmp_path: Path) -> Iterator[TestClient]:
    cfg = EdgeSettings(
        data_dir=tmp_path / "data", bootstrap_token=TOKEN, background=False, static_dir=tmp_path
    )
    with TestClient(create_app(cfg)) as test_client:
        yield test_client


@pytest.fixture
def runtime(client: TestClient) -> Runtime:
    rt: Runtime = client.app.state.runtime  # type: ignore[attr-defined]
    return rt
