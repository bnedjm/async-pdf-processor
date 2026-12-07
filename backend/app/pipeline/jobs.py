"""Job messages carried by the lane streams (docs/04 §3)."""

from __future__ import annotations

from dataclasses import dataclass

from app.domain.enums import Lane

SCHEMA_VERSION = "1"
# Workers accept the current and the previous message version (rolling deploys).
SUPPORTED_SCHEMA_VERSIONS = frozenset({"1"})


class UnsupportedSchemaError(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class JobMessage:
    message_id: str
    lane: Lane
    doc_id: str
    batch_id: str
    object_key: str | None
    enqueued_at: str | None
    schema_version: str

    @classmethod
    def parse(cls, message_id: str, lane: Lane, fields: dict[str, str]) -> JobMessage:
        version = fields.get("schema_version", "")
        if version not in SUPPORTED_SCHEMA_VERSIONS:
            raise UnsupportedSchemaError(f"unsupported job schema_version {version!r}")
        try:
            return cls(
                message_id=message_id,
                lane=lane,
                doc_id=fields["doc_id"],
                batch_id=fields["batch_id"],
                object_key=fields.get("object_key"),
                enqueued_at=fields.get("enqueued_at"),
                schema_version=version,
            )
        except KeyError as exc:
            raise UnsupportedSchemaError(f"job is missing field {exc}") from exc
