"""Secrets made on this computer for this install, kept in `.kiakia/.env` (gitignored).

    KIAKIA_API_TOKEN        the API's front-door token (review SEC-3, api/guard.py)
    KIAKIA_DB_APP_PASSWORD  the password of `kiakia_app`, the least-privilege database role
                            the app connects as (ADR 0014); scripts/start.sh creates the role

The folder is 0700 and the file 0600: only your user can read them. The file is in env format,
so the settings loader and Vite's loadEnv can both read it.

    uv run python -m kiakia.infrastructure.local_secrets   # make sure all exist (start.sh)
"""

import os
import secrets
from pathlib import Path

DEFAULT_FILE = Path(__file__).resolve().parents[2] / ".kiakia" / ".env"
NAMES = ("KIAKIA_API_TOKEN", "KIAKIA_DB_APP_PASSWORD")
_HEADER = "# Kiakia's local secrets (made on this computer). Never share or commit them.\n"


def _read(path: Path) -> dict[str, str]:
    try:
        lines = path.read_text().splitlines()
    except FileNotFoundError:
        return {}
    return {
        k: v.strip()
        for k, _, v in (ln.partition("=") for ln in lines if "=" in ln and not ln.startswith("#"))
    }


def local_secret(name: str, path: Path = DEFAULT_FILE) -> str:
    """The secret called `name`, made (32 random bytes) and saved the first time it's needed."""
    values = _read(path)
    if len(values.get(name, "")) >= 32:
        return values[name]
    values[name] = secrets.token_urlsafe(32)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(_HEADER + "".join(f"{k}={v}\n" for k, v in values.items()))
    os.chmod(path, 0o600)
    return values[name]


def main() -> None:
    for name in NAMES:
        local_secret(name)


if __name__ == "__main__":
    main()
