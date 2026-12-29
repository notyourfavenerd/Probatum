from __future__ import annotations
import os
from probatum.storage.local import LocalObjectStore


def object_store_from_env(*, required: bool = False):
    backend = os.environ.get("PROBATUM_OBJECT_STORE", "").strip().lower()
    if not backend:
        if required:
            raise RuntimeError("PostgreSQL deployments require PROBATUM_OBJECT_STORE=local or s3")
        return None
    if backend == "local":
        from probatum.security.secrets import load_secret
        production = os.environ.get("PROBATUM_ENV", os.environ.get("ENVIRONMENT", "")).strip().lower() == "production"
        if production and os.environ.get("PROBATUM_LOCAL_OBJECT_STORE_ENCRYPTED") != "1":
            raise RuntimeError("production local object storage requires PROBATUM_LOCAL_OBJECT_STORE_ENCRYPTED=1 to attest an encrypted volume")
        signing_secret = load_secret("PROBATUM_OBJECT_SIGNING_SECRET", required=production,
                                     minimum_length=32 if production else 0)
        return LocalObjectStore(os.environ.get("PROBATUM_OBJECT_STORE_ROOT", "/data/probatum-objects"),
                                signing_secret=signing_secret or None)
    if backend == "s3":
        from probatum.storage.s3 import S3ObjectStore
        return S3ObjectStore.from_env()
    raise RuntimeError("PROBATUM_OBJECT_STORE must be 'local' or 's3'")
