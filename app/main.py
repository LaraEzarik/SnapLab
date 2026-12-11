from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, AsyncIterator, Dict, Optional

from ariadne.asgi import GraphQL
from ariadne.asgi.handlers import GraphQLTransportWSHandler
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.middleware.cors import CORSMiddleware
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, Response
from starlette.routing import Mount, Route, WebSocketRoute
from starlette.staticfiles import StaticFiles

from app.auth import AdminAuthManager
from app.config import Settings
from app.resolvers import build_schema
from app.store import EphemeralPhotoStore

FRONTEND_DIR = Path(__file__).resolve().parent.parent / "frontend"


def create_app(settings: Optional[Settings] = None) -> Starlette:
    """Create and configure the Snaplab Starlette + Ariadne GraphQL ASGI app."""
    resolved_settings = settings or Settings.from_env()
    store = EphemeralPhotoStore(resolved_settings)
    auth_manager = AdminAuthManager(resolved_settings)
    schema = build_schema()

    def get_context_value(request: Any, _data: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "request": request,
            "store": store,
            "auth": auth_manager,
            "admin_user": auth_manager.authenticate_request(request),
        }

    graphql_app = GraphQL(
        schema,
        context_value=get_context_value,
        websocket_handler=GraphQLTransportWSHandler(),
        debug=resolved_settings.debug,
    )

    async def graphql_http_endpoint(request: Request) -> Response:
        response = await graphql_app.http_handler.handle_request(request)
        cookie_action = getattr(request.state, "admin_cookie_action", None)
        if cookie_action == "set":
            response.set_cookie(
                key=auth_manager.cookie_name,
                value=request.state.admin_cookie_token,
                max_age=resolved_settings.admin_session_ttl_seconds,
                httponly=True,
                samesite="lax",
                path="/",
            )
        elif cookie_action == "clear":
            response.delete_cookie(key=auth_manager.cookie_name, path="/")
        return response

    async def index_endpoint(_request: Request) -> FileResponse:
        return FileResponse(FRONTEND_DIR / "index.html")

    async def health_endpoint(_request: Request) -> JSONResponse:
        return JSONResponse({"status": "ok"})

    async def media_endpoint(request: Request) -> Response:
        photo_id = request.path_params["photo_id"]
        is_admin = auth_manager.authenticate_request(request) is not None
        media = await store.get_media_bytes(photo_id, include_archived=is_admin)
        if media is None:
            return JSONResponse(
                {"detail": "Photo not found or not publicly active."},
                status_code=404,
            )

        data, mime_type = media
        return Response(
            content=data,
            media_type=mime_type,
            headers={
                "Cache-Control": "public, max-age=31536000, immutable" if is_admin else "no-store",
                "X-Content-Type-Options": "nosniff",
            },
        )

    @asynccontextmanager
    async def lifespan(application: Starlette) -> AsyncIterator[None]:
        application.state.store = store
        application.state.auth = auth_manager
        await store.start()
        try:
            yield
        finally:
            await store.stop()

    routes = [
        Route("/", index_endpoint, methods=["GET"]),
        Route("/admin", index_endpoint, methods=["GET"]),
        Route("/admin/login", index_endpoint, methods=["GET"]),
        Route("/health", health_endpoint, methods=["GET"]),
        Route("/media/{photo_id}", media_endpoint, methods=["GET"]),
        Route("/graphql", graphql_http_endpoint, methods=["GET", "POST"]),
        WebSocketRoute("/graphql", graphql_app),
        Mount("/static", StaticFiles(directory=str(FRONTEND_DIR / "src")), name="static"),
        Mount("/vendor", StaticFiles(directory=str(FRONTEND_DIR / "vendor")), name="vendor"),
    ]

    middleware = [
        Middleware(
            CORSMiddleware,
            allow_origins=resolved_settings.cors_origins,
            allow_credentials=("*" not in resolved_settings.cors_origins),
            allow_methods=["GET", "POST", "OPTIONS"],
            allow_headers=["*"],
        )
    ]

    app = Starlette(
        debug=resolved_settings.debug,
        routes=routes,
        middleware=middleware,
        lifespan=lifespan,
    )
    app.state.store = store
    app.state.auth = auth_manager
    return app


app = create_app()
