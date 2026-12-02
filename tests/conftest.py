"""pytest 公共夹具：每个测试使用独立临时 SQLite，并启动 FastAPI 生命周期。"""

import pytest
from fastapi.testclient import TestClient

from app import db
from app.main import app


@pytest.fixture()
def client(tmp_path):
    db.configure(tmp_path / "wind_test.db")
    db.init_db()
    with TestClient(app) as test_client:
        yield test_client
