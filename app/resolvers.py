from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any, AsyncGenerator, Dict, List, Optional

from ariadne import (
    MutationType,
    QueryType,
    SubscriptionType,
    load_schema_from_path,
    make_executable_schema,
    upload_scalar,
)
from graphql import GraphQLError, GraphQLSchema

from app.config import SECONDS_PER_DAY
from app.image_utils import validate_image_bytes
from app.store import (
    EphemeralPhotoStore,
    FeedStateSnapshot,
    PhotoNotActiveError,
    PhotoRecord,
    QueueFullError,
    format_iso_utc,
    utc_now,
)

SCHEMA_PATH = Path(__file__).with_name("schema.graphql")


def serialize_photo(photo: PhotoRecord, at: datetime) -> Dict[str, Any]:
    """Serialize a PhotoRecord, exposing media URLs once active or archived."""
    return {
        "id": photo.id,
        "url": f"/media/{photo.id}" if photo.status in {"ACTIVE", "ARCHIVED"} else None,
        "filename": photo.filename,
        "mimeType": photo.mime_type,
        "sizeBytes": photo.size_bytes,
        "caption": photo.caption,
        "author": photo.author,
        "status": photo.status,
        "ttlSeconds": photo.ttl_seconds,
        "ttlDays": round(photo.ttl_seconds / SECONDS_PER_DAY, 3),
        "uploadedAt": format_iso_utc(photo.uploaded_at),
        "activatedAt": format_iso_utc(photo.activated_at),
        "expiresAt": format_iso_utc(photo.expires_at),
        "archivedAt": format_iso_utc(photo.archived_at),
        "remainingSeconds": round(photo.remaining_seconds(at), 3),
    }


def serialize_feed_state(snapshot: FeedStateSnapshot) -> Dict[str, Any]:
    """Serialize a FeedStateSnapshot consistently at a single server timestamp."""
    current = (
        serialize_photo(snapshot.current_photo, snapshot.server_time)
        if snapshot.current_photo is not None
        else None
    )
    return {
        "currentPhoto": current,
        "queueLength": snapshot.queue_length,
        "serverTime": format_iso_utc(snapshot.server_time),
    }


def _get_store(info: Any) -> EphemeralPhotoStore:
    return info.context["store"]


query = QueryType()
mutation = MutationType()
subscription = SubscriptionType()


@query.field("currentPhoto")
async def resolve_current_photo(_obj: Any, info: Any) -> Optional[Dict[str, Any]]:
    store = _get_store(info)
    snapshot = await store.get_feed_state()
    if snapshot.current_photo is None:
        return None
    return serialize_photo(snapshot.current_photo, snapshot.server_time)


@query.field("feedState")
async def resolve_feed_state(_obj: Any, info: Any) -> Dict[str, Any]:
    store = _get_store(info)
    snapshot = await store.get_feed_state()
    return serialize_feed_state(snapshot)


@query.field("photo")
async def resolve_photo(_obj: Any, info: Any, id: str) -> Optional[Dict[str, Any]]:
    store = _get_store(info)
    record = await store.get_photo(id)
    if record is None:
        return None
    return serialize_photo(record, utc_now())


@query.field("photos")
async def resolve_photos(
    _obj: Any,
    info: Any,
    status: Optional[str] = None,
    limit: int = 50,
    offset: int = 0,
) -> List[Dict[str, Any]]:
    store = _get_store(info)
    records = await store.list_photos(status=status, limit=limit, offset=offset)
    now = utc_now()
    return [serialize_photo(record, now) for record in records]


@mutation.field("uploadPhoto")
async def resolve_upload_photo(
    _obj: Any,
    info: Any,
    file: Any,
    caption: Optional[str] = None,
    author: Optional[str] = None,
    ttlDays: Optional[int] = None,
    ttlSeconds: Optional[int] = None,
) -> Dict[str, Any]:
    store = _get_store(info)

    if file is None or not hasattr(file, "read"):
        raise GraphQLError(
            "Invalid file upload payload.",
            extensions={"code": "INVALID_UPLOAD"},
        )

    if ttlDays is not None and ttlSeconds is not None:
        raise GraphQLError(
            "Specify either ttlDays or ttlSeconds, not both.",
            extensions={"code": "INVALID_TTL"},
        )

    effective_ttl_seconds = ttlDays * SECONDS_PER_DAY if ttlDays is not None else ttlSeconds

    raw_bytes = await file.read()
    filename = getattr(file, "filename", None)

    try:
        mime_type, ext, clean_name = validate_image_bytes(
            raw_bytes,
            filename,
            max_bytes=store.settings.max_upload_bytes,
        )
    except ValueError as exc:
        raise GraphQLError(str(exc), extensions={"code": "INVALID_IMAGE"}) from exc

    try:
        record, queue_position, snapshot = await store.upload_photo(
            data=raw_bytes,
            filename=clean_name,
            mime_type=mime_type,
            extension=ext,
            caption=caption,
            author=author,
            ttl_seconds=effective_ttl_seconds,
        )
    except QueueFullError as exc:
        raise GraphQLError(str(exc), extensions={"code": "QUEUE_FULL"}) from exc
    except ValueError as exc:
        raise GraphQLError(str(exc), extensions={"code": "INVALID_TTL"}) from exc

    return {
        "photo": serialize_photo(record, snapshot.server_time),
        "queuePosition": queue_position,
        "feed": serialize_feed_state(snapshot),
    }


@mutation.field("dismissPhoto")
async def resolve_dismiss_photo(_obj: Any, info: Any, id: str) -> Dict[str, Any]:
    store = _get_store(info)
    try:
        snapshot = await store.dismiss_photo(id)
    except PhotoNotActiveError as exc:
        raise GraphQLError(str(exc), extensions={"code": "PHOTO_NOT_ACTIVE"}) from exc

    return {
        "dismissedId": id,
        "feed": serialize_feed_state(snapshot),
    }


@subscription.source("feedUpdated")
async def feed_updated_source(_obj: Any, info: Any) -> AsyncGenerator[Dict[str, Any], None]:
    store = _get_store(info)
    async for snapshot in store.subscribe_feed():
        yield serialize_feed_state(snapshot)


@subscription.field("feedUpdated")
def resolve_feed_updated(payload: Dict[str, Any], _info: Any) -> Dict[str, Any]:
    return payload


def build_schema() -> GraphQLSchema:
    type_defs = load_schema_from_path(str(SCHEMA_PATH))
    return make_executable_schema(
        type_defs,
        [query, mutation, subscription, upload_scalar],
    )
