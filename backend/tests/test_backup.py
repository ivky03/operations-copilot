"""Backup, restore and verify (M9d), on the real test database and file store.

The restored copy goes to a new database and bucket, so the test database is never touched.
"""

import json

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

from app import backup
from app.aws import get_client
from tests.test_ingestion_jobs import setup, upload_stores  # noqa: F401 - fixture

pytestmark = pytest.mark.integration

COPY, BUCKET = "copilot_test_restored", "opscopilot-test-restored"


@pytest.fixture
def restored(test_database):
    backup.drop(COPY, BUCKET)
    yield make_url(test_database).set(database=COPY)
    backup.drop(COPY, BUCKET)


def test_a_restored_backup_is_identical_and_tampering_is_caught(setup, tmp_path, restored):  # noqa: F811
    upload_stores(setup)  # an uploaded file in storage, referred to by a job
    folder = backup.create(tmp_path)
    manifest = json.loads((folder / "manifest.json").read_text())
    assert (folder / "db.dump").stat().st_size > 0
    assert len(manifest["files"]) == 2  # the manifest and the CSV of that upload
    published = [t for t in manifest["tables"] if t.startswith("datasets.")]
    assert len(published) >= 4  # each published dataset version is its own table

    backup.restore(folder, COPY, BUCKET)
    assert backup.verify(folder, COPY, BUCKET) == []

    # The read-only role used to run answers' SQL can read the restored datasets.
    engine = create_engine(restored)
    with engine.begin() as conn:
        conn.execute(text("SET LOCAL ROLE copilot_reader"))  # this transaction only
        table = published[0]  # from the manifest: a name the catalog generated
        assert conn.scalar(text(f"SELECT count(*) FROM {table}")) >= 0  # noqa: S608
    with engine.begin() as conn:
        conn.execute(text("DELETE FROM answer_runs"))
        conn.execute(
            text("INSERT INTO groups (id, slug, name) VALUES (gen_random_uuid(), 'x', 'X')")
        )
    engine.dispose()
    key = next(iter(manifest["files"])).split("/", 1)[1]
    get_client("s3").put_object(Bucket=BUCKET, Key=key, Body=b"tampered")
    problems = backup.verify(folder, COPY, BUCKET)
    assert any(p.startswith("public.groups:") for p in problems)
    assert any("contents differ" in p for p in problems)


def test_restore_never_overwrites_and_drop_refuses_the_live_database(tmp_path, test_database):
    folder = tmp_path / "unused"
    with pytest.raises(backup.BackupError, match="already exists"):
        backup.restore(folder, make_url(test_database).database)
    with pytest.raises(backup.BackupError, match="Refusing"):
        backup.drop(make_url(test_database).database)
