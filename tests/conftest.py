import pytest
from sqlalchemy import create_engine


@pytest.fixture
def sqlite_engine(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'test.db'}")
    yield engine
    engine.dispose()


@pytest.fixture
def memory_engine():
    engine = create_engine("sqlite:///:memory:")
    yield engine
    engine.dispose()
