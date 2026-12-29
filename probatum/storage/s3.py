"""S3-compatible content-addressed object storage (AWS S3/MinIO)."""
from __future__ import annotations
import hashlib, json, os, re
from datetime import datetime, timezone, timedelta
from urllib.parse import quote
from probatum.storage.base import ObjectRecord
from probatum.storage.local import ObjectAccessDenied, ObjectIntegrityError, ObjectNotFound, _scope, _object_id


class S3ObjectStore:
    def __init__(self, client, bucket: str, prefix: str = "probatum", *,
                 server_side_encryption: str = "AES256", kms_key_id: str = ""):
        if not bucket: raise ValueError("S3 bucket is required")
        if server_side_encryption not in {"AES256", "aws:kms", "none"}:
            raise ValueError("unsupported S3 server-side encryption mode")
        if server_side_encryption == "aws:kms" and not kms_key_id:
            raise ValueError("PROBATUM_S3_KMS_KEY_ID is required when using aws:kms encryption")
        self.client, self.bucket, self.prefix = client, bucket, prefix.strip("/")
        self.server_side_encryption, self.kms_key_id = server_side_encryption, kms_key_id

    def _encryption_args(self) -> dict:
        if self.server_side_encryption == "none":
            return {}
        args = {"ServerSideEncryption": self.server_side_encryption}
        if self.server_side_encryption == "aws:kms":
            args["SSEKMSKeyId"] = self.kms_key_id
        return args

    @classmethod
    def from_env(cls):
        try: import boto3
        except ImportError as exc: raise RuntimeError("S3 object storage requires boto3") from exc
        from probatum.security.secrets import load_secret
        endpoint = os.environ.get("PROBATUM_S3_ENDPOINT_URL")
        client = boto3.client("s3", endpoint_url=endpoint,
            region_name=os.environ.get("PROBATUM_S3_REGION", os.environ.get("AWS_REGION")),
            aws_access_key_id=load_secret("PROBATUM_S3_ACCESS_KEY") or None,
            aws_secret_access_key=load_secret("PROBATUM_S3_SECRET_KEY") or None)
        encryption = os.environ.get("PROBATUM_S3_SERVER_SIDE_ENCRYPTION", "AES256")
        if os.environ.get("PROBATUM_ENV", os.environ.get("ENVIRONMENT", "")).strip().lower() == "production" and encryption == "none":
            raise RuntimeError("production S3 object storage requires server-side encryption")
        endpoint = os.environ.get("PROBATUM_S3_ENDPOINT_URL", "")
        if endpoint and os.environ.get("PROBATUM_ENV", os.environ.get("ENVIRONMENT", "")).strip().lower() == "production":
            from urllib.parse import urlsplit
            if urlsplit(endpoint).scheme.lower() != "https":
                raise RuntimeError("production S3-compatible endpoints must use HTTPS")
        return cls(client, os.environ.get("PROBATUM_S3_BUCKET", ""), os.environ.get("PROBATUM_S3_PREFIX", "probatum"),
                   server_side_encryption=encryption,
                   kms_key_id=load_secret("PROBATUM_S3_KMS_KEY_ID"))

    def _key(self, tenant_id, owner_id, kind, digest):
        if (not tenant_id or not owner_id or not re.fullmatch(r"[A-Za-z0-9_.-]{1,80}", kind)
                or not re.fullmatch(r"[a-f0-9]{64}", digest)):
            raise ValueError("object scope, kind or digest is invalid")
        return f"{self.prefix}/{_scope(tenant_id)}/{_scope(owner_id)}/{kind}/{digest[:2]}/{digest}.blob"

    def _error_code(self, exc):
        return getattr(exc, "response", {}).get("Error", {}).get("Code")

    def put(self, tenant_id, owner_id, kind, data: bytes, *, content_type="application/octet-stream",
            metadata=None, retention_until=None) -> ObjectRecord:
        digest = hashlib.sha256(data).hexdigest(); key = self._key(tenant_id, owner_id, kind, digest)
        record = ObjectRecord(object_id=_object_id(tenant_id, owner_id, kind, digest), key=key,
            tenant_id=tenant_id, owner_id=owner_id, kind=kind, sha256=digest, size_bytes=len(data),
            content_type=content_type, created_at=datetime.now(timezone.utc).isoformat(),
            retention_until=retention_until, metadata=metadata or {})
        try:
            head = self.client.head_object(Bucket=self.bucket, Key=key)
        except Exception as exc:
            if str(self._error_code(exc)) not in {"404", "NoSuchKey", "NotFound"}:
                raise
        else:
            self._assert_scope(head, tenant_id, owner_id)
            existing = self.get(key, tenant_id, owner_id)
            if hashlib.sha256(existing).hexdigest() != digest:
                raise ObjectIntegrityError("existing S3 object hash mismatch")
            meta = head.get("Metadata", {})
            return ObjectRecord(object_id=_object_id(tenant_id, owner_id, kind, digest), key=key,
                tenant_id=tenant_id, owner_id=owner_id, kind=kind, sha256=digest,
                size_bytes=int(head.get("ContentLength", len(existing))),
                content_type=head.get("ContentType", "application/octet-stream"),
                created_at=meta.get("probatum-created-at", datetime.now(timezone.utc).isoformat()),
                retention_until=meta.get("probatum-retention-until") or None, metadata=metadata or {})
        self.client.put_object(Bucket=self.bucket, Key=key, Body=data, ContentType=content_type,
            Metadata={"probatum-tenant": tenant_id, "probatum-owner": owner_id, "probatum-kind": kind,
                      "probatum-sha256": digest, "probatum-created-at": record.created_at,
                      "probatum-retention-until": retention_until or ""}, **self._encryption_args())
        return record

    @staticmethod
    def _assert_scope(head, tenant_id, owner_id):
        metadata = head.get("Metadata", {})
        if metadata.get("probatum-tenant") != tenant_id or metadata.get("probatum-owner") != owner_id:
            raise ObjectAccessDenied("S3 object scope mismatch")

    def get(self, key, tenant_id, owner_id) -> bytes:
        try:
            head = self.client.head_object(Bucket=self.bucket, Key=key)
            self._assert_scope(head, tenant_id, owner_id)
            metadata = head.get("Metadata", {})
            expected_hash = metadata.get("probatum-sha256")
            expected_size = int(head.get("ContentLength", -1))
            retention_until = metadata.get("probatum-retention-until")
            if retention_until and datetime.fromisoformat(retention_until) <= datetime.now(timezone.utc):
                raise ObjectNotFound(key)
            response = self.client.get_object(Bucket=self.bucket, Key=key); data = response["Body"].read()
            if len(data) != expected_size or hashlib.sha256(data).hexdigest() != expected_hash:
                raise ObjectIntegrityError("S3 object failed hash/size verification")
            return data
        except ObjectAccessDenied:
            raise
        except ObjectNotFound:
            raise
        except Exception as exc:
            if str(self._error_code(exc)) in {"404", "NoSuchKey", "NotFound"}:
                raise ObjectNotFound(key) from exc
            raise

    def delete(self, key, tenant_id, owner_id) -> bool:
        # Deletion must remain possible after retention expires; get() correctly
        # denies reads after expiry, so authorize via metadata rather than get().
        try:
            head = self.client.head_object(Bucket=self.bucket, Key=key)
        except Exception as exc:
            if str(self._error_code(exc)) in {"404", "NoSuchKey", "NotFound"}:
                return False
            raise
        self._assert_scope(head, tenant_id, owner_id)
        self.client.delete_object(Bucket=self.bucket, Key=key)
        return True

    def signed_download(self, key, tenant_id, owner_id, expires_seconds=300) -> str:
        self.get(key, tenant_id, owner_id)  # authorize before signing
        return self.client.generate_presigned_url("get_object", Params={"Bucket": self.bucket, "Key": key},
            ExpiresIn=max(1, min(int(expires_seconds), 3600)))

    def health_check(self) -> bool:
        self.client.head_bucket(Bucket=self.bucket)
        return True

    def backup_to(self, destination_bucket: str, destination_prefix: str) -> dict:
        """Copy the namespace to a separately configured backup bucket/prefix."""
        if not destination_bucket or not destination_prefix.strip("/"):
            raise ValueError("backup bucket and prefix are required")
        destination_prefix = destination_prefix.strip("/")
        source_prefix = f"{self.prefix}/" if self.prefix else ""
        if destination_bucket == self.bucket and (destination_prefix == self.prefix or destination_prefix.startswith(source_prefix)):
            raise ValueError("backup prefix must not overlap the source namespace")
        self.client.head_bucket(Bucket=destination_bucket)
        paginator = self.client.get_paginator("list_objects_v2")
        copied, total_bytes = 0, 0
        manifest_items = []
        for page in paginator.paginate(Bucket=self.bucket, Prefix=source_prefix):
            for item in page.get("Contents", []):
                source_key = item["Key"]
                head = self.client.head_object(Bucket=self.bucket, Key=source_key)
                relative = source_key[len(source_prefix):] if source_prefix else source_key
                target_key = f"{destination_prefix}/{relative}"
                self.client.copy_object(Bucket=destination_bucket, Key=target_key,
                    CopySource={"Bucket": self.bucket, "Key": source_key}, MetadataDirective="COPY",
                    **self._encryption_args())
                target = self.client.head_object(Bucket=destination_bucket, Key=target_key)
                if int(target.get("ContentLength", -1)) != int(head.get("ContentLength", -2)):
                    raise ObjectIntegrityError(f"backup copy size mismatch for {source_key}")
                if target.get("Metadata", {}).get("probatum-sha256") != head.get("Metadata", {}).get("probatum-sha256"):
                    raise ObjectIntegrityError(f"backup copy hash metadata mismatch for {source_key}")
                manifest_items.append({"source_key": source_key, "backup_key": target_key,
                    "size_bytes": int(head.get("ContentLength", 0)),
                    "sha256": head.get("Metadata", {}).get("probatum-sha256")})
                copied += 1; total_bytes += int(head.get("ContentLength", 0))
        import json
        manifest = {"source_bucket": self.bucket, "source_prefix": source_prefix,
                    "backup_bucket": destination_bucket, "backup_prefix": destination_prefix,
                    "objects_copied": copied, "bytes_copied": total_bytes, "objects": manifest_items}
        manifest_bytes = json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode()
        self.client.put_object(Bucket=destination_bucket, Key=f"{destination_prefix}/_probatum-backup-manifest.json",
            Body=manifest_bytes, ContentType="application/json",
            Metadata={"probatum-backup-manifest-sha256": hashlib.sha256(manifest_bytes).hexdigest()},
            **self._encryption_args())
        return {"source_bucket": self.bucket, "source_prefix": source_prefix,
                "backup_bucket": destination_bucket, "backup_prefix": destination_prefix,
                "objects_copied": copied, "bytes_copied": total_bytes,
                "manifest_key": f"{destination_prefix}/_probatum-backup-manifest.json"}

    def restore_from(self, backup_bucket: str, backup_prefix: str) -> dict:
        """Restore a copied namespace into this store's active bucket/prefix."""
        if not backup_bucket or not backup_prefix.strip("/"):
            raise ValueError("backup bucket and prefix are required")
        backup_prefix = backup_prefix.strip("/") + "/"
        destination_prefix = f"{self.prefix}/" if self.prefix else ""
        paginator = self.client.get_paginator("list_objects_v2")
        manifest_key = backup_prefix + "_probatum-backup-manifest.json"
        try:
            manifest_response = self.client.get_object(Bucket=backup_bucket, Key=manifest_key)
            manifest_bytes = manifest_response["Body"].read()
            manifest_head = self.client.head_object(Bucket=backup_bucket, Key=manifest_key)
            if hashlib.sha256(manifest_bytes).hexdigest() != manifest_head.get("Metadata", {}).get("probatum-backup-manifest-sha256"):
                raise ObjectIntegrityError("S3 backup manifest hash mismatch")
            manifest = json.loads(manifest_bytes)
        except Exception as exc:
            if isinstance(exc, ObjectIntegrityError): raise
            raise ObjectNotFound(f"S3 backup manifest is missing: {manifest_key}") from exc
        restored, total_bytes = 0, 0
        expected_by_key = {obj["backup_key"]: obj for obj in manifest.get("objects", [])}
        for page in paginator.paginate(Bucket=backup_bucket, Prefix=backup_prefix):
            for item in page.get("Contents", []):
                source_key = item["Key"]
                if source_key == manifest_key:
                    continue
                expected = expected_by_key.get(source_key)
                if not expected:
                    raise ObjectIntegrityError(f"unlisted object in S3 backup: {source_key}")
                head = self.client.head_object(Bucket=backup_bucket, Key=source_key)
                if (int(head.get("ContentLength", -1)) != int(expected["size_bytes"]) or
                        head.get("Metadata", {}).get("probatum-sha256") != expected.get("sha256")):
                    raise ObjectIntegrityError(f"S3 backup source verification failed for {source_key}")
                relative = source_key[len(backup_prefix):]
                target_key = destination_prefix + relative
                # Existing content-addressed objects must match the backup digest.
                try:
                    existing = self.client.head_object(Bucket=self.bucket, Key=target_key)
                except Exception as exc:
                    if str(self._error_code(exc)) not in {"404", "NoSuchKey", "NotFound"}:
                        raise
                else:
                    if (existing.get("ContentLength") != head.get("ContentLength") or
                            existing.get("Metadata", {}).get("probatum-sha256") != head.get("Metadata", {}).get("probatum-sha256")):
                        raise ObjectIntegrityError(f"restore destination conflicts with backup object {target_key}")
                    restored += 1; total_bytes += int(head.get("ContentLength", 0)); continue
                self.client.copy_object(Bucket=self.bucket, Key=target_key,
                    CopySource={"Bucket": backup_bucket, "Key": source_key}, MetadataDirective="COPY",
                    **self._encryption_args())
                result = self.client.head_object(Bucket=self.bucket, Key=target_key)
                if (result.get("ContentLength") != head.get("ContentLength") or
                        result.get("Metadata", {}).get("probatum-sha256") != head.get("Metadata", {}).get("probatum-sha256")):
                    raise ObjectIntegrityError(f"restored object verification failed for {target_key}")
                restored += 1; total_bytes += int(head.get("ContentLength", 0))
        return {"backup_bucket": backup_bucket, "backup_prefix": backup_prefix,
                "restored_bucket": self.bucket, "restored_prefix": destination_prefix,
                "objects_restored": restored, "bytes_restored": total_bytes}
