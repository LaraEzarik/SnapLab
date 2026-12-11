# Snaplab — Photo Blog Backend (Ariadne GraphQL)

Python GraphQL backend + Vue 3 frontend built with **Ariadne**, **Starlette**, **SQLite**, **Uvicorn**, and **Vue 3** for a photo blog where uploaded images are **persisted on the backend** while being displayed **one at a time in an ephemeral way on the frontend**.

## Features

- **Vue 3 Ephemeral Viewer** (`/`): Displays the single currently active photo with a live server-synced countdown badge, WebSocket subscription updates (`graphql-transport-ws`), and admin-only controls (`+ Upload Photo`, `Next / Dismiss`) hidden behind single-admin authentication (accessed via `/admin` or `/admin/login`).
- **Single Admin Auth**: `Mutation.login` / `Mutation.logout` and `Query.adminSession` issue signed HMAC-SHA256 `HttpOnly` session cookies (and Bearer tokens) protecting `uploadPhoto`, `dismissPhoto`, `photo`, `photos`, and archived `/media/{photo_id}` access.
- **Schema-first Ariadne GraphQL API** (`/graphql`) with GraphiQL explorer (`GET /graphql`), queries, multipart `Upload` mutations, and WebSocket subscriptions (`graphql-transport-ws`).
- **Ephemeral one-at-a-time frontend display**: `currentPhoto`, `feedState`, and `feedUpdated` expose only a single `ACTIVE` photo at a time for its display TTL (or until `dismissPhoto` is called), then rotate to the next `QUEUED` photo.
- **Persistent backend storage**: Uploaded image files and metadata are stored permanently on disk (`data/media`) and in SQLite (`data/snaplab.db`). When a photo finishes displaying on the frontend, it transitions to `ARCHIVED` rather than being deleted, and survives server restarts.
- **Backend archive queries**: `photo(id)` and `photos(status, limit, offset)` allow querying stored photos on the backend (`ACTIVE`, `QUEUED`, `ARCHIVED`).
- **Image validation**: Sniffs magic bytes (JPEG, PNG, GIF, WebP), enforces file size limits, and sanitizes filenames.

## Running Locally

```bash
.venv/bin/uvicorn app.main:app --reload --host 127.0.0.1 --port 8000
```

Endpoints:
- `GET /` — Vue 3 Ephemeral Photo Stream Frontend
- `GET /admin`, `GET /admin/login` — Admin Sign-In URL for the Frontend
- `GET /health` — Health check (`{"status": "ok"}`)
- `GET /graphql` — GraphiQL Explorer
- `POST /graphql` — GraphQL queries & multipart file upload mutations
- `WS /graphql` — GraphQL subscriptions (`graphql-transport-ws`)
- `GET /media/{photo_id}` — Serves stored `ACTIVE` or `ARCHIVED` photo bytes (`404` while `QUEUED` or missing)

## Configuration (Environment Variables)

| Variable | Default | Description |
| --- | --- | --- |
| `SNAPLAB_MEDIA_DIR` | `data/media` | Persistent directory for uploaded image files |
| `SNAPLAB_DB_PATH` | `data/snaplab.db` | SQLite database file path |
| `SNAPLAB_DEFAULT_TTL_DAYS` | `3` | Default frontend display duration per photo in days |
| `SNAPLAB_MIN_TTL_DAYS` | `1` | Minimum allowed display duration in days |
| `SNAPLAB_MAX_TTL_DAYS` | `30` | Maximum allowed display duration in days |
| `SNAPLAB_DEFAULT_TTL_SECONDS` | `259200` | Optional override in seconds (takes precedence over `*_DAYS`) |
| `SNAPLAB_MIN_TTL_SECONDS` | `86400` | Optional minimum override in seconds |
| `SNAPLAB_MAX_TTL_SECONDS` | `2592000` | Optional maximum override in seconds |
| `SNAPLAB_MAX_UPLOAD_BYTES` | `10485760` | Max upload size in bytes (10 MiB) |
| `SNAPLAB_MAX_QUEUE_SIZE` | `50` | Max waiting photos in the display queue |
| `SNAPLAB_ADMIN_USERNAME` | `admin` | Single admin account username |
| `SNAPLAB_ADMIN_PASSWORD` | `changeme` | Single admin account password (override in production) |
| `SNAPLAB_AUTH_SECRET` | random per process | HMAC signing secret for persistent admin sessions |
| `SNAPLAB_ADMIN_SESSION_TTL_SECONDS` | `604800` | Admin session lifetime in seconds (7 days) |
| `SNAPLAB_CORS_ORIGINS` | `*` | Comma-separated allowed CORS origins |
| `SNAPLAB_DEBUG` | `false` | Enable Starlette/Ariadne debug mode |

## GraphQL Operations for React

### Upload an image (GraphQL Multipart Request Spec)

```ts
export async function uploadPhoto(
  file: File,
  options?: { caption?: string; author?: string; ttlDays?: number }
) {
  const operations = JSON.stringify({
    query: `
      mutation UploadPhoto($file: Upload!, $caption: String, $author: String, $ttlDays: Int) {
        uploadPhoto(file: $file, caption: $caption, author: $author, ttlDays: $ttlDays) {
          queuePosition
          photo { id status ttlSeconds ttlDays }
          feed { queueLength currentPhoto { id url } }
        }
      }
    `,
    variables: {
      file: null,
      caption: options?.caption ?? null,
      author: options?.author ?? null,
      ttlDays: options?.ttlDays ?? null,
    },
  });

  const map = JSON.stringify({ "0": ["variables.file"] });
  const formData = new FormData();
  formData.append("operations", operations);
  formData.append("map", map);
  formData.append("0", file);

  const res = await fetch("http://127.0.0.1:8000/graphql", {
    method: "POST",
    body: formData,
  });
  return res.json();
}
```

### Subscribe to the one-at-a-time frontend feed (`graphql-ws`)

```graphql
subscription FeedUpdated {
  feedUpdated {
    queueLength
    serverTime
    currentPhoto {
      id
      url
      caption
      author
      expiresAt
      remainingSeconds
    }
  }
}
```

Render the active image in React using `http://127.0.0.1:8000${currentPhoto.url}`.

## Running Tests

```bash
.venv/bin/pytest -v
```
