from __future__ import annotations

import io
import json
import sqlite3

import pytest
from botocore.exceptions import ClientError

from probatum.ops.backup import backup_database, backup_local_objects
from probatum.ops.restore import restore_database, restore_local_objects
from probatum.storage.s3 import S3ObjectStore
from probatum.storage.local import ObjectNotFound


class FakeS3:
    def __init__(self): self.data = {}
    def _missing(self): return ClientError({"Error": {"Code": "404", "Message": "missing"}}, "HeadObject")
    def head_bucket(self, **kwargs): return {}
    def head_object(self, Bucket, Key):
        item = self.data.get((Bucket, Key))
        if not item: raise self._missing()
        return {"Metadata": item["Metadata"], "ContentLength": len(item["Body"]), "ContentType": item["ContentType"]}
    def put_object(self, Bucket, Key, Body, ContentType, Metadata, **extra):
        self.data[(Bucket, Key)] = {"Body": Body, "ContentType": ContentType, "Metadata": Metadata,
                                    "ExtraArgs": extra}
    def get_object(self, Bucket, Key): return {"Body": io.BytesIO(self.data[(Bucket, Key)]["Body"])}
    def delete_object(self, Bucket, Key): self.data.pop((Bucket, Key), None)
    def get_paginator(self, operation):
        assert operation == "list_objects_v2"
        owner = self
        class Paginator:
            def paginate(self, Bucket, Prefix):
                contents = [{"Key": key} for (bucket, key) in owner.data if bucket == Bucket and key.startswith(Prefix)]
                return [{"Contents": contents}]
        return Paginator()
    def copy_object(self, Bucket, Key, CopySource, MetadataDirective, **extra):
        source = self.data[(CopySource["Bucket"], CopySource["Key"])]
        self.data[(Bucket, Key)] = {**source, "CopyExtraArgs": extra}


def test_sqlite_online_backup_and_restore_is_integrity_checked(tmp_path):
    source = tmp_path / "source.db"
    db = sqlite3.connect(source)
    db.execute("CREATE TABLE records(id INTEGER PRIMARY KEY, value TEXT NOT NULL)")
    db.execute("INSERT INTO records(value) VALUES('durable')")
    db.commit(); db.close()
    report = backup_database(str(source), tmp_path / "backup.db")
    assert report["kind"] == "sqlite_online_backup"
    restored = tmp_path / "restored.db"
    result = restore_database(tmp_path / "backup.db", str(restored))
    assert result["status"] == "completed"
    db = sqlite3.connect(restored)
    assert db.execute("SELECT value FROM records").fetchone()[0] == "durable"
    db.close()


def test_local_object_store_backup_manifest_and_restore_verify_hashes(tmp_path):
    source = tmp_path / "objects"
    source.mkdir(); (source / "tenant" / "blob").parent.mkdir()
    (source / "tenant" / "blob").write_bytes(b"object data")
    report = backup_local_objects(source, tmp_path / "objects-backup")
    assert report["files"] == 1
    target = tmp_path / "restored-objects"
    restore_local_objects(tmp_path / "objects-backup", target)
    assert (target / "tenant" / "blob").read_bytes() == b"object data"
    assert not (target / "backup-manifest.json").exists()
    (tmp_path / "objects-backup" / "tenant" / "blob").write_bytes(b"tampered")
    with pytest.raises(RuntimeError, match="integrity mismatch"):
        restore_local_objects(tmp_path / "objects-backup", tmp_path / "other")


def test_s3_expired_objects_remain_deletable_and_metadata_is_bounded():
    from datetime import datetime, timedelta, timezone
    client = FakeS3()
    store = S3ObjectStore(client, "probatum-bucket", "probatum")
    expired = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
    record = store.put("tenant:a", "alice", "source", b"expired", retention_until=expired,
                       metadata={"extra": "z" * 5000})
    stored_meta = client.data[("probatum-bucket", record.key)]["Metadata"]
    assert "probatum-record" not in stored_meta
    assert len(json.dumps(stored_meta)) < 1000
    with pytest.raises(ObjectNotFound):
        store.get(record.key, "tenant:a", "alice")
    assert store.delete(record.key, "tenant:a", "alice") is True
    assert store.delete(record.key, "tenant:a", "alice") is False


def test_s3_backup_and_restore_copy_only_scoped_namespace():
    client = FakeS3()
    source = S3ObjectStore(client, "source-bucket", "probatum")
    record = source.put("tenant:a", "alice", "artifact", b"backup me")
    report = source.backup_to("backup-bucket", "snapshots/one")
    assert report["objects_copied"] == 1
    assert source.get(record.key, "tenant:a", "alice") == b"backup me"
    client.data.pop(("source-bucket", record.key))
    restored = source.restore_from("backup-bucket", "snapshots/one")
    assert restored["objects_restored"] == 1
    assert source.get(record.key, "tenant:a", "alice") == b"backup me"
