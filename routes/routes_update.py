"""The update page: what is new, what to do on the server, and what happens then. It changes nothing on the server itself."""

from enum import StrEnum

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from functions.funcs_pages import page_by_key
from functions.funcs_ui import chosen_language, known, render_page
from functions.funcs_version import VERSION
from functions.funcs_writer import QueueClosed, QueueFull

PAGE = page_by_key("system")
PATH = "/admin/update"
WHAT_HAPPENS = ("backup", "files", "libraries", "database", "restart", "check")  # the steps of deploy/deploy.sh

router = APIRouter()


class UpdateDone(StrEnum):
    """What the page can report."""

    CHECKED = "update_checked"
    HIDDEN = "update_hidden"


def _update_page(request: Request, status_code: int = 200, done: UpdateDone | None = None, error: str = "", busy: bool = False) -> HTMLResponse:
    """Render the page."""
    state = request.app.state
    news = state.releases.news
    return render_page(
        request, PAGE, "update.html", status_code, news=news, version=f"v{VERSION}", happens=WHAT_HAPPENS,
        command=f"sudo {state.folder}/deploy/deploy.sh {news.latest}", changes_in=chosen_language(request).value,
        done=done, error=error, busy=busy, hides_bar=True,
    )  # fmt: skip


@router.get(PATH, include_in_schema=False)
async def show_update(request: Request, done: str = "") -> HTMLResponse:
    """Show whether there is a newer version and how to install it."""
    return _update_page(request, done=known(UpdateDone, done))


@router.post(f"{PATH}/check", include_in_schema=False)
async def check_now(request: Request) -> Response:
    """Ask GitHub now."""
    try:
        if not await request.app.state.releases.check():
            return _update_page(request, 502, error="update.unreachable")
    except (QueueFull, QueueClosed):
        return _update_page(request, 503, busy=True)
    return RedirectResponse(f"{PATH}?done={UpdateDone.CHECKED}", status_code=303)


@router.post(f"{PATH}/hide", include_in_schema=False)
async def hide_bar(request: Request) -> Response:
    """Show no bar for this version."""
    try:
        await request.app.state.releases.hide()
    except (QueueFull, QueueClosed):
        return _update_page(request, 503, busy=True)
    return RedirectResponse(f"{PATH}?done={UpdateDone.HIDDEN}", status_code=303)
