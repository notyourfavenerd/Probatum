"""Content-addressed local object storage with tenant/owner scope checks."""
from __future__ import annotations
import hashlib, hmac, json, os, secrets, tempfile, re
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import quote
from probatum.storage.base import ObjectRecord


class ObjectNotFound(KeyError): pass
class ObjectAccessDenied(PermissionError): pass
class ObjectIntegrityError(RuntimeError): pass


def _scope(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:24]


def _object_id(tenant_id: str, owner_id: str, kind: str, digest: str) -> str:
    material = f"{tenant_id}\0{owner_id}\0{kind}\0{digest}"
    return "obj_" + hashlib.sha256(material.encode("utf-8")).hexdigest()[:24]


class LocalObjectStore:
    def __init__(self, root: str | Path, signing_secret: str | bytes | None = None):
        self.root = Path(root).expanduser().resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        if signing_secret is None:
            from probatum.security.secrets import load_secret
            configured = load_secret("PROBATUM_OBJECT_SIGNING_SECRET")
            secret = configured or secrets.token_bytes(32)
        else:
            secret = signing_secret
        self.secret = secret.encode() if isinstance(secret, str) else secret
        if len(self.secret) < 32:
            raise ValueError("object signing secret must contain at least 32 bytes")

    def _paths(self, key: str) -> tuple[Path, Path]:
        if not key or key.startswith("/") or ".." in Path(key).parts or "\\" in key:
            raise ObjectAccessDenied("invalid object key")
        blob = (self.root / key).resolve()
        meta = blob.with_suffix(blob.suffix + ".json")
        if self.root not in blob.parents or self.root not in meta.parents:
            raise ObjectAccessDenied("object key escaped storage root")
        return blob, meta

    def put(self, tenant_id: str, owner_id: str, kind: str, data: bytes, *,
            content_type: str = "application/octet-stream", metadata: dict[str, Any] | None = None,
            retention_until: str | None = None) -> ObjectRecord:
        if (not tenant_id or not owner_id or not re.fullmatch(r"[A-Za-z0-9_.-]{1,80}", kind)
                or len(data) > int(os.environ.get("PROBATUM_OBJECT_MAX_BYTES", str(250 * 1024 * 1024)))):
            raise ValueError("object scope or size is invalid")
        digest = hashlib.sha256(data).hexdigest()
        key = f"{_scope(tenant_id)}/{_scope(owner_id)}/{kind}/{digest[:2]}/{digest}.blob"
        blob, meta = self._paths(key)
        blob.parent.mkdir(parents=True, exist_ok=True)
        created = datetime.now(timezone.utc).isoformat()
        record = ObjectRecord(object_id=_object_id(tenant_id, owner_id, kind, digest), key=key, tenant_id=tenant_id,
            owner_id=owner_id, kind=kind, sha256=digest, size_bytes=len(data),
            content_type=content_type[:160], created_at=created, retention_until=retention_until,
            metadata=metadata or {})
        # Immutable content-addressed writes. A repeated put validates the old object.
        if blob.exists():
            existing = self.get(key, tenant_id, owner_id)
            if hashlib.sha256(existing).hexdigest() != digest:
                raise ObjectIntegrityError("existing content-addressed object failed verification")
            return ObjectRecord.model_validate(json.loads(meta.read_text("utf-8")))
        with tempfile.NamedTemporaryFile(dir=blob.parent, prefix=".probatum-", delete=False) as tmp:
            os.chmod(tmp.name, 0o600)
            tmp.write(data); tmp.flush(); os.fsync(tmp.fileno()); temp_name = tmp.name
        os.replace(temp_name, blob)
        meta_tmp = meta.with_name(meta.name + ".tmp-" + secrets.token_hex(6))
        meta_tmp.write_text(record.model_dump_json(), encoding="utf-8")
        os.chmod(meta_tmp, 0o600)
        # Windows only flushes handles opened for writing.
        with meta_tmp.open("r+b") as fh: os.fsync(fh.fileno())
        os.replace(meta_tmp, meta)
        return record

    def _record(self, key: str) -> tuple[ObjectRecord, Path, Path]:
        blob, meta = self._paths(key)
        if not blob.is_file() or not meta.is_file():
            raise ObjectNotFound(key)
        try: record = ObjectRecord.model_validate_json(meta.read_text("utf-8"))
        except Exception as exc: raise ObjectIntegrityError("object metadata is invalid") from exc
        return record, blob, meta

    def get(self, key: str, tenant_id: str, owner_id: str) -> bytes:
        record, blob, _ = self._record(key)
        if not hmac.compare_digest(record.tenant_id, tenant_id) or not hmac.compare_digest(record.owner_id, owner_id):
            raise ObjectAccessDenied("object belongs to a different owner or tenant")
        if record.retention_until and datetime.fromisoformat(record.retention_until) <= datetime.now(timezone.utc):
            raise ObjectNotFound("object retention period has expired")
        data = blob.read_bytes()
        if len(data) != record.size_bytes or hashlib.sha256(data).hexdigest() != record.sha256:
            raise ObjectIntegrityError("object payload failed size/hash verification")
        return data

    def delete(self, key: str, tenant_id: str, owner_id: str) -> bool:
        try:
            record, blob, meta = self._record(key)
        except ObjectNotFound:
            return False
        if record.tenant_id != tenant_id or record.owner_id != owner_id:
            raise ObjectAccessDenied("object belongs to a different owner or tenant")
        blob.unlink(missing_ok=True); meta.unlink(missing_ok=True)
        return True

    def signed_download(self, key: str, tenant_id: str, owner_id: str, expires_seconds: int = 300) -> str:
        record, _, _ = self._record(key)
        if record.tenant_id != tenant_id or record.owner_id != owner_id:
            raise ObjectAccessDenied("object belongs to a different owner or tenant")
        expires = int((datetime.now(timezone.utc) + timedelta(seconds=max(1, min(expires_seconds, 3600)))).timestamp())
        payload = f"{key}\n{tenant_id}\n{owner_id}\n{expires}"
        signature = hmac.new(self.secret, payload.encode(), hashlib.sha256).hexdigest()
        return f"probatum-object://download/{quote(key, safe='/')}?expires={expires}&sig={signature}"

    def verify_download_signature(self, key: str, tenant_id: str, owner_id: str, expires: int, signature: str) -> bool:
        if expires < int(datetime.now(timezone.utc).timestamp()):
            return False
        payload = f"{key}\n{tenant_id}\n{owner_id}\n{expires}"
        expected = hmac.new(self.secret, payload.encode(), hashlib.sha256).hexdigest()
        return hmac.compare_digest(expected, signature)

    def health_check(self) -> bool:
        # A create/remove probe verifies the configured volume is writable without
        # leaving a durable object or exposing user content.
        probe = self.root / (".probatum-health-" + secrets.token_hex(8))
        try:
            with probe.open("xb") as handle:
                handle.write(b"probatum-storage-health")
                handle.flush(); os.fsync(handle.fileno())
            probe.unlink()
            return True
        except OSError:
            probe.unlink(missing_ok=True)
            return False
