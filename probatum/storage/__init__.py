"""Immutable object storage backends used for large Probatum payloads."""
from probatum.storage.local import LocalObjectStore
from probatum.storage.base import ObjectRecord, ObjectStore

__all__ = ["ObjectRecord", "ObjectStore", "LocalObjectStore"]
