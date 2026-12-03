"""Stable caller identities for idempotent seed ingestion."""

from hashlib import sha256
from uuid import UUID


def seed_batch_uid(
    source_name: str, markdown: str, *, principal_id: str = "local", legacy: bool = False
) -> UUID:
    """Derive a scoped UUIDv8. The legacy salt locates batches already on disk."""

    source_digest = sha256(markdown.encode("utf-8")).hexdigest()
    scope = "" if principal_id == "local" else f"{principal_id}\0"
    prefix = "nocturne-seed-v1\0" if legacy else "osimos-seed-v1\0"
    digest = sha256(f"{prefix}{scope}{source_name}\0{source_digest}".encode()).digest()
    value = bytearray(digest[:16])
    value[6] = (value[6] & 0x0F) | 0x80
    value[8] = (value[8] & 0x3F) | 0x80
    return UUID(bytes=bytes(value))
