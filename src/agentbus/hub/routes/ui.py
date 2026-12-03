"""The review UI: static files served from the package (no build step)."""

from importlib import resources

from fastapi import APIRouter
from fastapi.responses import RedirectResponse, Response

from agentbus.hub.errors import ApiError

router = APIRouter()

ASSETS = {
    "index.html": "text/html; charset=utf-8",
    "app.js": "text/javascript; charset=utf-8",
    "app.css": "text/css; charset=utf-8",
    # the logo and favicon, black for light backgrounds and white for dark ones
    "logo-black.png": "image/png",
    "logo-white.png": "image/png",
    "favicon-black.png": "image/png",
    "favicon-white.png": "image/png",
}
SECURITY_HEADERS = {
    # Everything comes from the hub itself; no inline script, no framing, no third parties.
    "Content-Security-Policy": (
        "default-src 'self'; script-src 'self'; style-src 'self'; connect-src 'self'; "
        "img-src 'self' data: blob:; object-src 'none'; base-uri 'none'; "
        "frame-ancestors 'none'; form-action 'none'"
    ),
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-cache",
}


def _asset(name: str) -> Response:
    if name not in ASSETS:
        raise ApiError(404, "not_found", name)
    body = resources.files("agentbus.hub.ui").joinpath(name).read_bytes()
    return Response(body, media_type=ASSETS[name], headers=SECURITY_HEADERS)


@router.get("/", include_in_schema=False)
def root() -> RedirectResponse:
    return RedirectResponse("/ui/")


@router.get("/ui", include_in_schema=False)
def ui_redirect() -> RedirectResponse:
    return RedirectResponse("/ui/")


@router.get("/ui/", include_in_schema=False)
def ui_index() -> Response:
    return _asset("index.html")


@router.get("/ui/{name}", include_in_schema=False)
def ui_asset(name: str) -> Response:
    return _asset(name)
