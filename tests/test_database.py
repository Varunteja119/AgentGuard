import pytest
from sqlalchemy import create_engine, text

from app.database import database_url, session_factory


def test_config(monkeypatch, tmp_path):
    config = tmp_path / ".env"
    monkeypatch.setattr("app.database.ENV_FILE", config)
    monkeypatch.delenv("AGENTGUARD_DB_PASSWORD", raising=False)
    with pytest.raises(ValueError, match="PASSWORD"):
        database_url()
    config.write_text("AGENTGUARD_DB_PASSWORD=example@:/\nAGENTGUARD_DB_PORT=5433")
    monkeypatch.setenv("AGENTGUARD_DB_PORT", "5544")
    url = database_url()
    assert url.drivername == "postgresql+psycopg"
    assert url.password == "example@:/" and "example" not in str(url)
    assert url.port == 5544


def test_transaction_scope():
    engine = create_engine("sqlite://")
    factory = session_factory(engine)
    with factory.begin() as session:
        session.execute(text("CREATE TABLE demo (value INTEGER)"))
        session.execute(text("INSERT INTO demo VALUES (1)"))
    with pytest.raises(RuntimeError), factory.begin() as session:
        session.execute(text("INSERT INTO demo VALUES (2)"))
        raise RuntimeError
    with factory.begin() as session:
        assert session.scalars(text("SELECT value FROM demo")).all() == [1]
    engine.dispose()
