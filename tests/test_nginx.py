"""The Nginx configuration: every mix of the choices, and a real Nginx reads it where there is one."""

import dataclasses
import itertools
import os
import re
import shutil
import subprocess

import pytest

from functions.funcs_nginx import NginxChoices, nginx_config
from functions.funcs_tls import TLS_NAME, create_certificate
from integrations.integration_cloudflare import SHIPPED_DATE, SHIPPED_RANGES

HOST = "hub.example"
NGINX = os.environ.get("TEST_NGINX") or shutil.which("nginx")

MIXES = [
    NginxChoices(public_host=host, port=port, verify=verify, cloudflare=cloudflare)
    for host, port, verify, cloudflare in itertools.product((HOST, ""), (443, 8443), (True, False), (True, False))
]


def mix_name(choices: NginxChoices) -> str:
    """Name a mix of the choices for the test report."""
    parts = (
        "host" if choices.public_host else "nohost",
        str(choices.port),
        "verify" if choices.verify else "noverify",
        "cf" if choices.cloudflare else "direct",
    )
    return "-".join(parts)


IDS = [mix_name(choices) for choices in MIXES]
VERIFY_LINES = ("proxy_ssl_verify", "proxy_ssl_trusted_certificate", "proxy_ssl_name", "proxy_ssl_server_name")


def code_lines(text: str) -> list[str]:
    """Return the lines Nginx acts on, with single spaces."""
    return [" ".join(line.split()) for line in text.splitlines() if line.strip() and not line.strip().startswith("#")]


@pytest.mark.parametrize("choices", MIXES, ids=IDS)
def test_the_file_is_whole(choices, settings):
    text = nginx_config(choices, settings)
    code = "\n".join(code_lines(text))
    depth = 0
    for character in code:
        depth += {"{": 1, "}": -1}.get(character, 0)
        assert depth >= 0
    assert depth == 0
    assert all(line.count('"') % 2 == 0 for line in code_lines(text))
    allowed = {"<path to the public certificate>", "<path to the public certificate key>"}
    if choices.verify:
        allowed.add("<path to the app certificate, app.crt>")
    assert set(re.findall(r"<[^>]*>", text)) == allowed
    assert "{{" not in text and "{%" not in text
    assert text.endswith("}\n")


@pytest.mark.parametrize("choices", MIXES, ids=IDS)
def test_one_server_for_https_only(choices, settings):
    lines = code_lines(nginx_config(choices, settings))
    assert lines.count("server {") == 1
    assert [line for line in lines if line.startswith("listen")] == [f"listen {choices.port} ssl;"]
    assert not [line for line in lines if line.startswith(("return 301", "include"))]
    assert 'add_header Strict-Transport-Security "max-age=31536000" always;' in lines
    assert "location = /health {" in lines and "location = /admin/backups/restore {" in lines
    assert "proxy_set_header X-Forwarded-For $remote_addr;" in lines
    assert "proxy_ssl_protocols TLSv1.2 TLSv1.3;" in lines
    assert lines.count("proxy_pass https://127.0.0.1:8000;") == 3


@pytest.mark.parametrize("choices", MIXES, ids=IDS)
def test_the_host_name(choices, settings):
    text = nginx_config(choices, settings)
    lines = code_lines(text)
    if not choices.public_host:
        assert "server_name _;" in lines and "proxy_set_header Host $http_host;" in lines
        assert "421" not in text and "public host" not in text
        return
    name = HOST if choices.port == 443 else f"{HOST}:{choices.port}"
    assert f"server_name {HOST};" in lines
    assert f'if ($http_host != "{name}") {{' in lines and f'proxy_set_header Host "{name}";' in lines
    assert "return 421;" in lines
    assert text.index("return 421;") < text.index("location")


@pytest.mark.parametrize("choices", MIXES, ids=IDS)
def test_the_certificate_of_the_app(choices, settings):
    text = nginx_config(choices, settings)
    lines = code_lines(text)
    assert not re.search(r"proxy_ssl_verify\s+off", text)
    if choices.verify:
        assert "proxy_ssl_verify on;" in lines and "proxy_ssl_server_name on;" in lines
        assert f"proxy_ssl_name {TLS_NAME};" in lines
        assert "proxy_ssl_trusted_certificate <path to the app certificate, app.crt>;" in lines
        assert "does not check who answers" not in text
    else:
        assert not [line for line in lines if line.split()[0] in VERIFY_LINES]
        assert "does not check who answers" in text


@pytest.mark.parametrize("choices", MIXES, ids=IDS)
def test_cloudflare(choices, settings):
    text = nginx_config(choices, settings)
    lines = code_lines(text)
    restore = text.split("location = /admin/backups/restore {")[1].split("}")[0]
    if not choices.cloudflare:
        assert not re.search(r"cloudflare|real_ip|CF-Connecting", text, re.I)
        assert "client_max_body_size 101m;" in restore
        return
    wanted = [f"set_real_ip_from {item};" for item in SHIPPED_RANGES]
    assert [line for line in lines if line.startswith("set_real_ip_from")] == wanted
    assert "real_ip_header CF-Connecting-IP;" in lines
    assert SHIPPED_DATE in text and "https://www.cloudflare.com/ips-v4/" in text
    assert "client_max_body_size 100m;" in restore
    assert lines.index("server {") < lines.index(f"set_real_ip_from {SHIPPED_RANGES[0]};")
    assert text.index("real_ip_header") < text.index("location")


def test_a_newer_list_replaces_the_shipped_one(settings):
    choices = NginxChoices(cloudflare=True, ranges=("8.8.8.0/24",), ranges_date="2030-02-03")
    text = nginx_config(choices, settings)
    assert [line for line in code_lines(text) if line.startswith("set_real_ip_from")] == ["set_real_ip_from 8.8.8.0/24;"]
    assert "2030-02-03" in text


def test_odd_addresses_and_one_limit_name_each(settings):
    text = nginx_config(NginxChoices("a-b.example"), dataclasses.replace(settings, host="fd00:8000::5", port=8443))
    assert "proxy_pass https://[fd00:8000::5]:8443;" in text
    zones = set()
    for host, port in (("a-b.example", 1), ("a.b.example", 1), ("", 1), ("", 2)):
        text = nginx_config(NginxChoices(host), dataclasses.replace(settings, port=port))
        zone = re.search(r"zone=(\w+):1m", text)[1]
        assert f"limit_req zone={zone} " in text
        zones.add(zone)
    assert len(zones) == 4  # Nginx refuses the same name twice


@pytest.mark.skipif(not NGINX, reason="nginx is not installed")
@pytest.mark.parametrize("choices", MIXES, ids=IDS)
def test_nginx_accepts_the_file(choices, settings, tmp_path):
    cert, key = tmp_path / "cert.pem", tmp_path / "key.pem"
    create_certificate(cert, key, "127.0.0.1")
    site = nginx_config(choices, settings)
    for placeholder, value in {
        "<path to the public certificate>": cert,
        "<path to the public certificate key>": key,
        "<path to the app certificate, app.crt>": cert,
    }.items():
        site = site.replace(placeholder, str(value))
    site = site.replace(f"listen {choices.port} ssl;", "listen 127.0.0.1:18443 ssl;")  # no root here
    temporary = "".join(
        f"{name}_temp_path {tmp_path}/{name};\n" for name in ("client_body", "proxy", "fastcgi", "uwsgi", "scgi")
    )
    config = tmp_path / "nginx.conf"
    config.write_text(f"pid {tmp_path}/nginx.pid;\nevents {{}}\nhttp {{\naccess_log off;\n{temporary}{site}}}\n")
    done = subprocess.run(
        [NGINX, "-t", "-p", str(tmp_path), "-e", "stderr", "-c", str(config)], capture_output=True, text=True, timeout=60
    )
    assert done.returncode == 0, done.stderr
    assert "[warn]" not in done.stderr, done.stderr
