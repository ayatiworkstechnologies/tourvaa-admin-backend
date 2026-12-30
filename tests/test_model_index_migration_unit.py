"""Exercise the payment safety checks without touching the configured database."""
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations


@pytest.fixture
def migration():
    path = Path(__file__).resolve().parents[1] / "alembic/versions/20261230_0063_missing_model_indexes.py"
    spec = spec_from_file_location("model_indexes", path)
    revision = module_from_spec(spec)
    spec.loader.exec_module(revision)
    metadata = sa.MetaData()
    for table, columns in revision._INDEXES.items():
        sa.Table(table, metadata, *(sa.Column(name, sa.String) for name in columns))
    with sa.create_engine("sqlite://").begin() as connection:
        metadata.create_all(connection)
        revision.op = Operations(MigrationContext.configure(connection))
        yield revision, connection


def test_duplicate_keys_stop_upgrade_before_ddl(migration):
    revision, connection = migration
    connection.execute(sa.text("INSERT INTO payments (idempotency_key) VALUES ('same'), ('same')"))
    with pytest.raises(RuntimeError, match="duplicate payment idempotency keys"):
        revision.upgrade()
    assert connection.scalar(sa.text("SELECT COUNT(*) FROM payments")) == 2
    inspector = sa.inspect(connection)
    assert all(not inspector.get_indexes(table) for table in revision._INDEXES)


def test_retry_upgrade_and_rollback_preserve_payments(migration):
    revision, connection = migration
    connection.execute(sa.text("INSERT INTO payments (idempotency_key) VALUES (NULL), (NULL), ('used')"))
    revision.upgrade()
    revision.upgrade()
    with pytest.raises(sa.exc.IntegrityError):
        connection.execute(sa.text("INSERT INTO payments (idempotency_key) VALUES ('used')"))
    revision.downgrade()
    assert not sa.inspect(connection).get_indexes("payments")
    assert connection.scalar(sa.text("SELECT COUNT(*) FROM payments")) == 3
