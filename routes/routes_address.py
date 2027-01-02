"""The Address screen: public name, trusted proxy, certificate and a ready Nginx configuration."""

import asyncio
import logging
from enum import StrEnum
from typing import Annotated

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from functions.funcs_address import (
    FIELDS, AddressFormError, ProxyForm, check_proxy_form, public_url, read_proxy_form, read_ranges, save_address,
    save_proxy_form, save_ranges, service_name, url_host,
)  # fmt: skip
from functions.funcs_nginx import NginxChoices, nginx_config
from functions.funcs_pages import page_by_key
from functions.funcs_proxy import trusted_proxies
from functions.funcs_settings import SettingName, read_settings
from functions.funcs_tls import create_certificate, days_left
from functions.funcs_ui import known, read_database, render_page
from functions.funcs_writer import QueueClosed, QueueFull
from integrations.integration_cloudflare import HTTPS_PORTS, fetch_ranges
from routes.routes_confirm import ask_password

PAGE = page_by_key("address")
logger = logging.getLogger(__name__)
router = APIRouter()


class AddressDone(StrEnum):
    """What the page can report after a change."""

    SAVED = "saved"
    CERTIFICATE = "certificate_made"
    NGINX = "nginx_ready"
    RANGES_NEW = "ranges_new"
    RANGES_SAME = "ranges_same"
    RANGES_FAILED = "ranges_failed"


async def _address_page(
    request: Request,
    status_code: int = 200,
    values: dict[str, str] | None = None,
    refused: set[str] | None = None,
    done: AddressDone | None = None,
    busy: bool = False,
    typed: ProxyForm | None = None,
    problem: str | None = None,
) -> HTMLResponse:
    """Render the page. Without `values`, the fields show what is stored."""
    state = request.app.state
    stored = await read_database(request, read_settings)
    shown = values or {name: stored.get(setting, "") for name, setting in FIELDS.items()}
    file = state.settings.tls_cert_file
    has_certificate = file is not None and file.is_file()
    unknown = getattr(state, "unknown_proxy", None)
    answers, (ranges, ranges_date) = read_proxy_form(stored), read_ranges(stored)
    config = None
    if answers and not problem:
        config = nginx_config(
            NginxChoices(
                stored.get(SettingName.PUBLIC_HOST, ""), int(answers.port), answers.verify, answers.cloudflare, ranges, ranges_date
            ),
            state.settings,
        )
    return render_page(
        request, PAGE, "address.html", status_code, values=shown, refused=refused or set(),
        direct=f"https://{url_host(state.settings.host)}:{state.settings.port}", public=public_url(stored),
        in_force={name: stored.get(setting, "") for name, setting in FIELDS.items()},
        nginx=config, proxy=typed or answers or ProxyForm(), problem=problem, ports=", ".join(map(str, HTTPS_PORTS)),
        ranges=len(ranges), ranges_date=ranges_date,
        certificate=await asyncio.to_thread(file.read_text) if has_certificate else None,
        days_left=days_left(file) if has_certificate else None,
        unknown_proxy=unknown if unknown and unknown not in state.proxies else None,
        service=service_name(state.folder), done=done, busy=busy,
    )  # fmt: skip


@router.get(PAGE.path, include_in_schema=False)
async def show_address(request: Request, done: str = "") -> HTMLResponse:
    """Show the address and how to put a proxy in front."""
    return await _address_page(request, done=known(AddressDone, done))


@router.post(PAGE.path, include_in_schema=False)
async def change_address(
    request: Request, public_host: Annotated[str, Form()] = "", proxy_addresses: Annotated[str, Form()] = ""
) -> Response:
    """Save the public name and the proxy. Works at once, without a restart.

    The password first: a listed proxy is believed about who is calling, and the login limits rest on that.
    """
    if ask := await ask_password(request):
        return ask
    values = {"public_host": public_host, "proxy_addresses": proxy_addresses}
    try:
        await request.app.state.write_queue.execute(
            "save address", lambda connection: save_address(connection, values)
        )
    except AddressFormError as error:
        return await _address_page(request, 422, values, error.fields)
    except (QueueFull, QueueClosed):
        return await _address_page(request, 503, values, busy=True)
    stored = await read_database(request, read_settings)
    request.app.state.proxies = trusted_proxies(
        stored.get(SettingName.PROXY_ADDRESSES, ""), request.app.state.settings.host
    )
    logger.info("address and proxy changed, from %s", request.client.host if request.client else "unknown")
    return RedirectResponse(f"{PAGE.path}?done={AddressDone.SAVED}", status_code=303)


@router.post(f"{PAGE.path}/certificate", include_in_schema=False)
async def renew_certificate(request: Request) -> Response:
    """Make a new certificate. It is used after a restart, and the proxy must get it too."""
    if ask := await ask_password(request):
        return ask
    settings = request.app.state.settings
    if settings.tls_cert_file is None or settings.tls_key_file is None:
        return RedirectResponse(PAGE.path, status_code=303)
    await asyncio.to_thread(create_certificate, settings.tls_cert_file, settings.tls_key_file, settings.host)
    logger.info("new certificate made, from %s", request.client.host if request.client else "unknown")
    return RedirectResponse(f"{PAGE.path}?done={AddressDone.CERTIFICATE}", status_code=303)


@router.post(f"{PAGE.path}/nginx", include_in_schema=False)
async def write_nginx(
    request: Request,
    port: Annotated[str, Form()] = "443",
    verify: Annotated[str, Form()] = "on",
    cloudflare: Annotated[str, Form()] = "off",
) -> Response:
    """Keep the answers about the proxy. The page then shows the text that fits them."""
    form = ProxyForm(port.strip(), verify != "off", cloudflare == "on")
    if problem := check_proxy_form(form):
        return await _address_page(request, 422, typed=form, problem=problem)
    try:
        await request.app.state.write_queue.execute("save proxy answers", lambda db: save_proxy_form(db, form))
    except (QueueFull, QueueClosed):
        return await _address_page(request, 503, typed=form, busy=True)
    return RedirectResponse(f"{PAGE.path}?done={AddressDone.NGINX}#nginx-title", status_code=303)


@router.post(f"{PAGE.path}/cloudflare", include_in_schema=False)
async def refresh_ranges(request: Request) -> Response:
    """Fetch the list of addresses of Cloudflare. Only when the admin asks."""
    done = AddressDone.RANGES_FAILED
    ranges = await fetch_ranges(request.app.state.http_client)
    if ranges is not None:
        try:
            changed = await request.app.state.write_queue.execute("save ranges", lambda db: save_ranges(db, ranges))
        except (QueueFull, QueueClosed):
            return await _address_page(request, 503, busy=True)
        done = AddressDone.RANGES_NEW if changed else AddressDone.RANGES_SAME
    return RedirectResponse(f"{PAGE.path}?done={done}#nginx-title", status_code=303)
