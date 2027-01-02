"""The start page and the theme + language choice."""

from typing import Annotated

from fastapi import APIRouter, Form, Request
from fastapi.responses import RedirectResponse

from functions.funcs_i18n import Language, Theme
from functions.funcs_pages import PAGES, page_by_key
from functions.funcs_ui import known

COOKIE_SECONDS = 365 * 24 * 60 * 60
router = APIRouter()


@router.get("/", include_in_schema=False)
@router.get("/admin", include_in_schema=False)
async def start() -> RedirectResponse:
    """Send the visitor to the first page."""
    return RedirectResponse(PAGES[0].path, status_code=303)


@router.post("/admin/preferences", include_in_schema=False)
async def save_preferences(
    request: Request,
    theme: Annotated[str | None, Form()] = None,
    lang: Annotated[str | None, Form()] = None,
    page: Annotated[str | None, Form()] = None,
) -> RedirectResponse:
    """Remember the theme or language and go back to the page it was chosen on."""
    target = page_by_key(page or "") or PAGES[0]
    response = RedirectResponse(target.path, status_code=303)
    for name, choice in (("theme", known(Theme, theme)), ("lang", known(Language, lang))):
        if choice is not None:
            response.set_cookie(
                name,
                choice.value,
                max_age=COOKIE_SECONDS,
                path="/",
                samesite="lax",
                httponly=True,
                secure=request.app.state.settings.cookie_secure,
            )
    return response
