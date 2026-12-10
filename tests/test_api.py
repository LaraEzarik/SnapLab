from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any, Dict, Optional

import pytest
from starlette.testclient import TestClient

from app.config import Settings
from app.main import create_app

PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
JPEG_BYTES = b"\xff\xd8\xff\xe0" + b"\x00" * 32
GIF_BYTES = b"GIF89a" + b"\x00" * 16
WEBP_BYTES = b"RIFF\x24\x00\x00\x00WEBP" + b"\x00" * 24

UPLOAD_MUTATION = """
mutation UploadPhoto($file: Upload!, $caption: String, $author: String, $ttlDays: Int, $ttlSeconds: Int) {
  uploadPhoto(file: $file, caption: $caption, author: $author, ttlDays: $ttlDays, ttlSeconds: $ttlSeconds) {
    queuePosition
    photo {
      id
      url
      filename
      mimeType
      sizeBytes
      caption
      author
      status
      ttlSeconds
      ttlDays
      remainingSeconds
    }
    feed {
      queueLength
      serverTime
      currentPhoto {
        id
        url
      }
    }
  }
}
"""

FEED_STATE_QUERY = """
query {
  feedState {
    queueLength
    serverTime
    currentPhoto {
      id
      url
      filename
      mimeType
      caption
      author
      status
      ttlSeconds
      remainingSeconds
    }
  }
}
"""

CURRENT_PHOTO_QUERY = """
query {
  currentPhoto {
    id
    url
    caption
  }
}
"""

PHOTO_BY_ID_QUERY = """
query Photo($id: ID!) {
  photo(id: $id) {
    id
    url
    status
    archivedAt
    remainingSeconds
  }
}
"""

LIST_PHOTOS_QUERY = """
query Photos($status: PhotoStatus) {
  photos(status: $status) {
    id
    url
    status
    caption
  }
}
"""

DISMISS_MUTATION = """
mutation DismissPhoto($id: ID!) {
  dismissPhoto(id: $id) {
    dismissedId
    feed {
      queueLength
      currentPhoto {
        id
        url
      }
    }
  }
}
"""


def graphql_multipart_upload(
    client: TestClient,
    *,
    content: bytes,
    filename: str = "snap.png",
    content_type: str = "image/png",
    caption: Optional[str] = None,
    author: Optional[str] = None,
    ttl_days: Optional[int] = None,
    ttl_seconds: Optional[int] = None,
) -> Dict[str, Any]:
    operations = {
        "query": UPLOAD_MUTATION,
        "variables": {
            "file": None,
            "caption": caption,
            "author": author,
            "ttlDays": ttl_days,
            "ttlSeconds": ttl_seconds,
        },
    }
    file_map = {"0": ["variables.file"]}
    response = client.post(
        "/graphql",
        data={
            "operations": json.dumps(operations),
            "map": json.dumps(file_map),
        },
        files={"0": (filename, content, content_type)},
    )
    assert response.status_code == 200
    return response.json()


@pytest.fixture()
def app_client(tmp_path: Path):
    settings = Settings(
        media_dir=tmp_path / "media",
        database_path=tmp_path / "snaplab.db",
        default_ttl_seconds=1,
        min_ttl_seconds=1,
        max_ttl_seconds=10,
        max_upload_bytes=1024,
        max_queue_size=2,
        cors_origins=["http://localhost:5173"],
        debug=True,
    )
    app = create_app(settings)
    with TestClient(app) as client:
        yield client, settings


def test_health_and_empty_initial_feed(app_client):
    client, _settings = app_client

    health = client.get("/health")
    assert health.status_code == 200
    assert health.json() == {"status": "ok"}

    resp = client.post("/graphql", json={"query": FEED_STATE_QUERY})
    assert resp.status_code == 200
    payload = resp.json()["data"]["feedState"]
    assert payload["currentPhoto"] is None
    assert payload["queueLength"] == 0
    assert payload["serverTime"].endswith("Z")

    current = client.post("/graphql", json={"query": CURRENT_PHOTO_QUERY})
    assert current.status_code == 200
    assert current.json()["data"]["currentPhoto"] is None


def test_ephemeral_frontend_display_preserves_backend_photos(app_client):
    client, settings = app_client

    first = graphql_multipart_upload(
        client,
        content=PNG_BYTES,
        filename="../sunset!.png",
        caption="Golden hour",
        author="lara",
        ttl_seconds=1,
    )
    assert "errors" not in first
    first_data = first["data"]["uploadPhoto"]
    assert first_data["queuePosition"] == 0
    first_photo = first_data["photo"]
    first_id = first_photo["id"]
    assert first_photo["status"] == "ACTIVE"
    assert first_photo["url"] == f"/media/{first_id}"
    assert first_photo["filename"] == "sunset_.png"
    assert first_photo["mimeType"] == "image/png"
    assert first_photo["caption"] == "Golden hour"
    assert first_photo["author"] == "lara"

    media_resp = client.get(first_photo["url"])
    assert media_resp.status_code == 200
    assert media_resp.content == PNG_BYTES
    assert media_resp.headers["content-type"] == "image/png"

    # Second upload enters display queue without exposing media URL early
    second = graphql_multipart_upload(
        client,
        content=JPEG_BYTES,
        filename="night.jpg",
        content_type="image/jpeg",
        caption="City lights",
        ttl_seconds=1,
    )
    assert "errors" not in second
    second_data = second["data"]["uploadPhoto"]
    assert second_data["queuePosition"] == 1
    second_photo = second_data["photo"]
    second_id = second_photo["id"]
    assert second_photo["status"] == "QUEUED"
    assert second_photo["url"] is None
    assert second_data["feed"]["currentPhoto"]["id"] == first_id
    assert second_data["feed"]["queueLength"] == 1

    # Queued photo is hidden until its display turn
    assert client.get(f"/media/{second_id}").status_code == 404

    # Wait for first photo's frontend display TTL to expire; second is promoted
    time.sleep(1.25)

    feed_after_first = client.post("/graphql", json={"query": FEED_STATE_QUERY}).json()["data"]["feedState"]
    assert feed_after_first["currentPhoto"] is not None
    assert feed_after_first["currentPhoto"]["id"] == second_id
    assert feed_after_first["currentPhoto"]["status"] == "ACTIVE"
    assert feed_after_first["queueLength"] == 0

    # First photo is archived on backend (still stored on disk & accessible via media/photo queries)
    assert len(list(settings.media_dir.glob(f"{first_id}*"))) == 1
    first_media_archived = client.get(f"/media/{first_id}")
    assert first_media_archived.status_code == 200
    assert first_media_archived.content == PNG_BYTES

    first_lookup = client.post(
        "/graphql",
        json={"query": PHOTO_BY_ID_QUERY, "variables": {"id": first_id}},
    ).json()["data"]["photo"]
    assert first_lookup["status"] == "ARCHIVED"
    assert first_lookup["archivedAt"] is not None
    assert first_lookup["remainingSeconds"] == 0.0

    # Second photo is now active and retrievable
    second_media = client.get(f"/media/{second_id}")
    assert second_media.status_code == 200
    assert second_media.content == JPEG_BYTES

    # Wait for second photo's frontend TTL to expire; frontend feed becomes empty, backend retains both
    time.sleep(1.25)

    final_feed = client.post("/graphql", json={"query": FEED_STATE_QUERY}).json()["data"]["feedState"]
    assert final_feed["currentPhoto"] is None
    assert final_feed["queueLength"] == 0

    assert len(list(settings.media_dir.iterdir())) == 2
    archived = client.post(
        "/graphql",
        json={"query": LIST_PHOTOS_QUERY, "variables": {"status": "ARCHIVED"}},
    ).json()["data"]["photos"]
    assert {item["id"] for item in archived} == {first_id, second_id}


def test_dismiss_photo_archives_and_promotes_next(app_client):
    client, settings = app_client

    first = graphql_multipart_upload(client, content=GIF_BYTES, filename="a.gif", ttl_seconds=10)
    first_id = first["data"]["uploadPhoto"]["photo"]["id"]

    second = graphql_multipart_upload(client, content=WEBP_BYTES, filename="b.webp", ttl_seconds=10)
    second_id = second["data"]["uploadPhoto"]["photo"]["id"]

    dismiss_resp = client.post(
        "/graphql",
        json={"query": DISMISS_MUTATION, "variables": {"id": first_id}},
    )
    assert dismiss_resp.status_code == 200
    dismiss_data = dismiss_resp.json()["data"]["dismissPhoto"]
    assert dismiss_data["dismissedId"] == first_id
    assert dismiss_data["feed"]["currentPhoto"]["id"] == second_id
    assert dismiss_data["feed"]["queueLength"] == 0

    # First photo remains stored on backend disk and marked ARCHIVED
    assert len(list(settings.media_dir.glob(f"{first_id}*"))) == 1
    first_record = client.post(
        "/graphql",
        json={"query": PHOTO_BY_ID_QUERY, "variables": {"id": first_id}},
    ).json()["data"]["photo"]
    assert first_record["status"] == "ARCHIVED"

    stale_dismiss = client.post(
        "/graphql",
        json={"query": DISMISS_MUTATION, "variables": {"id": first_id}},
    ).json()
    assert stale_dismiss["errors"][0]["extensions"]["code"] == "PHOTO_NOT_ACTIVE"


def test_upload_validation_and_queue_limit(app_client):
    client, settings = app_client

    svg_resp = graphql_multipart_upload(
        client,
        content=b"<svg><script>alert(1)</script></svg>",
        filename="xss.svg",
        content_type="image/svg+xml",
    )
    assert svg_resp["errors"][0]["extensions"]["code"] == "INVALID_IMAGE"

    empty_resp = graphql_multipart_upload(client, content=b"", filename="empty.png")
    assert empty_resp["errors"][0]["extensions"]["code"] == "INVALID_IMAGE"

    big_resp = graphql_multipart_upload(client, content=PNG_BYTES + b"\x00" * 1024)
    assert big_resp["errors"][0]["extensions"]["code"] == "INVALID_IMAGE"

    bad_ttl = graphql_multipart_upload(client, content=PNG_BYTES, ttl_seconds=999)
    assert bad_ttl["errors"][0]["extensions"]["code"] == "INVALID_TTL"

    graphql_multipart_upload(client, content=PNG_BYTES, ttl_seconds=10)
    graphql_multipart_upload(client, content=PNG_BYTES, ttl_seconds=10)
    graphql_multipart_upload(client, content=PNG_BYTES, ttl_seconds=10)

    overflow = graphql_multipart_upload(client, content=PNG_BYTES, ttl_seconds=10)
    assert overflow["errors"][0]["extensions"]["code"] == "QUEUE_FULL"
    assert len(list(settings.media_dir.iterdir())) == 3


def test_subscription_streams_feed_updates(app_client):
    client, _settings = app_client

    with client.websocket_connect("/graphql", subprotocols=["graphql-transport-ws"]) as ws:
        ws.send_json({"type": "connection_init", "payload": {}})
        ack = ws.receive_json()
        assert ack["type"] == "connection_ack"

        ws.send_json(
            {
                "id": "sub-1",
                "type": "subscribe",
                "payload": {
                    "query": """
                        subscription {
                          feedUpdated {
                            queueLength
                            currentPhoto {
                              id
                              url
                              caption
                            }
                          }
                        }
                    """
                },
            }
        )

        initial_msg = ws.receive_json()
        assert initial_msg["type"] == "next"
        assert initial_msg["id"] == "sub-1"
        assert initial_msg["payload"]["data"]["feedUpdated"]["currentPhoto"] is None

        uploaded = graphql_multipart_upload(
            client,
            content=PNG_BYTES,
            caption="Live shot",
            ttl_seconds=5,
        )
        uploaded_id = uploaded["data"]["uploadPhoto"]["photo"]["id"]

        update_msg = ws.receive_json()
        assert update_msg["type"] == "next"
        feed = update_msg["payload"]["data"]["feedUpdated"]
        assert feed["currentPhoto"]["id"] == uploaded_id
        assert feed["currentPhoto"]["caption"] == "Live shot"
        assert feed["queueLength"] == 0

        client.post(
            "/graphql",
            json={"query": DISMISS_MUTATION, "variables": {"id": uploaded_id}},
        )
        cleared_msg = ws.receive_json()
        assert cleared_msg["type"] == "next"
        assert cleared_msg["payload"]["data"]["feedUpdated"]["currentPhoto"] is None

        ws.send_json({"id": "sub-1", "type": "complete"})


def test_subscription_receives_automatic_ttl_expiry_push(app_client):
    client, settings = app_client

    with client.websocket_connect("/graphql", subprotocols=["graphql-transport-ws"]) as ws:
        ws.send_json({"type": "connection_init", "payload": {}})
        assert ws.receive_json()["type"] == "connection_ack"

        ws.send_json(
            {
                "id": "sub-expiry",
                "type": "subscribe",
                "payload": {
                    "query": """
                        subscription {
                          feedUpdated {
                            queueLength
                            currentPhoto {
                              id
                            }
                          }
                        }
                    """
                },
            }
        )

        assert ws.receive_json()["payload"]["data"]["feedUpdated"]["currentPhoto"] is None

        uploaded = graphql_multipart_upload(client, content=PNG_BYTES, ttl_seconds=1)
        photo_id = uploaded["data"]["uploadPhoto"]["photo"]["id"]

        active_msg = ws.receive_json()
        assert active_msg["payload"]["data"]["feedUpdated"]["currentPhoto"]["id"] == photo_id

        # Frontend feed clears automatically while backend retains the stored file
        expired_msg = ws.receive_json()
        assert expired_msg["payload"]["data"]["feedUpdated"]["currentPhoto"] is None
        assert len(list(settings.media_dir.glob(f"{photo_id}*"))) == 1

        ws.send_json({"id": "sub-expiry", "type": "complete"})


def test_cors_and_persistence_across_server_restarts(tmp_path: Path):
    settings = Settings(
        media_dir=tmp_path / "media",
        database_path=tmp_path / "snaplab.db",
        default_ttl_seconds=30,
        min_ttl_seconds=1,
        max_ttl_seconds=60,
        cors_origins=["http://localhost:5173"],
    )

    with TestClient(create_app(settings)) as client1:
        preflight = client1.options(
            "/graphql",
            headers={
                "Origin": "http://localhost:5173",
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "content-type",
            },
        )
        assert preflight.status_code == 200
        assert preflight.headers.get("access-control-allow-origin") == "http://localhost:5173"

        first = graphql_multipart_upload(client1, content=PNG_BYTES, caption="Persisted 1", ttl_seconds=30)
        second = graphql_multipart_upload(client1, content=JPEG_BYTES, caption="Persisted 2", ttl_seconds=30)
        first_id = first["data"]["uploadPhoto"]["photo"]["id"]
        second_id = second["data"]["uploadPhoto"]["photo"]["id"]

    # Restart app with same database & media directory; files and queue state survive
    assert len(list(settings.media_dir.iterdir())) == 2

    with TestClient(create_app(settings)) as client2:
        feed = client2.post("/graphql", json={"query": FEED_STATE_QUERY}).json()["data"]["feedState"]
        assert feed["currentPhoto"]["id"] == first_id
        assert feed["queueLength"] == 1

        all_photos = client2.post("/graphql", json={"query": LIST_PHOTOS_QUERY}).json()["data"]["photos"]
        assert {item["id"] for item in all_photos} == {first_id, second_id}
        assert client2.get(f"/media/{first_id}").status_code == 200


def test_vue_frontend_assets_are_served(app_client):
    client, _settings = app_client

    index = client.get("/")
    assert index.status_code == 200
    assert "text/html" in index.headers["content-type"]
    assert "/static/main.js" in index.text
    assert "/vendor/vue.esm-browser.prod.js" in index.text

    for path, expected_snippet in [
        ("/static/main.js", "createApp"),
        ("/static/App.js", "SnaplabApp"),
        ("/static/graphqlClient.js", "graphql-transport-ws"),
        ("/static/styles.css", ".app-shell"),
        ("/vendor/vue.esm-browser.prod.js", "vue"),
    ]:
        resp = client.get(path)
        assert resp.status_code == 200
        assert expected_snippet in resp.text


def test_default_settings_and_ttl_days_upload(tmp_path: Path, monkeypatch):
    defaults = Settings()
    assert defaults.default_ttl_seconds == 3 * 86_400
    assert defaults.min_ttl_seconds == 86_400
    assert defaults.max_ttl_seconds == 30 * 86_400

    monkeypatch.setenv("SNAPLAB_DEFAULT_TTL_DAYS", "7")
    monkeypatch.setenv("SNAPLAB_MIN_TTL_DAYS", "2")
    monkeypatch.setenv("SNAPLAB_MAX_TTL_DAYS", "14")
    from_env = Settings.from_env()
    assert from_env.default_ttl_seconds == 7 * 86_400
    assert from_env.min_ttl_seconds == 2 * 86_400
    assert from_env.max_ttl_seconds == 14 * 86_400

    day_settings = Settings(
        media_dir=tmp_path / "media",
        database_path=tmp_path / "snaplab.db",
    )
    with TestClient(create_app(day_settings)) as client:
        # Default TTL is 3 days when omitted
        default_up = graphql_multipart_upload(client, content=PNG_BYTES)
        assert default_up["data"]["uploadPhoto"]["photo"]["ttlSeconds"] == 3 * 86_400
        assert default_up["data"]["uploadPhoto"]["photo"]["ttlDays"] == 3.0

        # Explicit ttlDays=5
        five_day_up = graphql_multipart_upload(client, content=JPEG_BYTES, ttl_days=5)
        assert five_day_up["data"]["uploadPhoto"]["photo"]["ttlSeconds"] == 5 * 86_400
        assert five_day_up["data"]["uploadPhoto"]["photo"]["ttlDays"] == 5.0

        # Reject specifying both ttlDays and ttlSeconds
        both = graphql_multipart_upload(client, content=PNG_BYTES, ttl_days=2, ttl_seconds=86_400)
        assert both["errors"][0]["extensions"]["code"] == "INVALID_TTL"

        # Reject below 1 day minimum
        too_short = graphql_multipart_upload(client, content=PNG_BYTES, ttl_seconds=60)
        assert too_short["errors"][0]["extensions"]["code"] == "INVALID_TTL"
