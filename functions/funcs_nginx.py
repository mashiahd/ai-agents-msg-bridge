"""The Nginx configuration for the machine in front of the app, written from the admin's choices."""

import hashlib
import re
from dataclasses import dataclass
from pathlib import Path

from jinja2 import Environment, FileSystemLoader, StrictUndefined

from functions.funcs_address import url_host
from functions.funcs_config import Settings
from functions.funcs_tls import TLS_NAME
from integrations.integration_cloudflare import SHIPPED_DATE, SHIPPED_RANGES

# a configuration file, not a web page: nothing is escaped, so only checked values may go in
_TEMPLATES = Environment(
    loader=FileSystemLoader(Path(__file__).resolve().parents[1] / "templates"),
    autoescape=False,  # noqa: S701
    undefined=StrictUndefined,
    trim_blocks=True,
    lstrip_blocks=True,
    keep_trailing_newline=True,
)


@dataclass(frozen=True)
class NginxChoices:
    """What the admin chose for the proxy."""

    public_host: str = ""
    port: int = 443
    verify: bool = True  # Nginx checks the certificate of the app
    cloudflare: bool = False
    ranges: tuple[str, ...] = SHIPPED_RANGES
    ranges_date: str = SHIPPED_DATE  # YYYY-MM-DD


def nginx_config(choices: NginxChoices, settings: Settings) -> str:
    """Return the whole site file. Without a public name every name is answered."""
    host = choices.public_host
    # two sites on one Nginx must not share the name of their limit
    mark = hashlib.sha256(f"{host} {settings.host} {settings.port}".encode()).hexdigest()[:6]
    return _TEMPLATES.get_template("nginx.conf.j2").render(
        public_host=host,
        visitor_host=host if choices.port == 443 else f"{host}:{choices.port}",  # as a browser sends it
        port=choices.port,
        verify=choices.verify,
        cloudflare=choices.cloudflare,
        ranges=choices.ranges,
        ranges_date=choices.ranges_date,
        app=f"{url_host(settings.host)}:{settings.port}",
        zone=f"{re.sub(r'[^a-z0-9]', '_', host) or 'msg_bridge'}_{mark}",
        tls_name=TLS_NAME,
    )
