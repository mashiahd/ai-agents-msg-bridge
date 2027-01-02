"""Exports the API contract. Run: .venv/bin/python -m functions.funcs_openapi"""

from pathlib import Path

import yaml

from app import create_app
from functions.funcs_config import Mode, Settings

OUTPUT = Path(__file__).resolve().parents[1] / "openapi.yaml"


def render_openapi() -> str:
    """Return the OpenAPI spec of the current routes as YAML."""
    unused = Path("unused")
    settings = Settings(Mode.DEV, False, "", 0, "", unused, unused, 1, 1, True, None, None)
    return yaml.safe_dump(create_app(settings).openapi(), sort_keys=False, allow_unicode=True)


if __name__ == "__main__":
    OUTPUT.write_text(render_openapi(), encoding="utf-8")
    print(f"wrote {OUTPUT.name}")
