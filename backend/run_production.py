"""Fail-closed single-worker production launcher.

Run from the backend directory after configuring the required production
environment. A trusted HTTPS reverse proxy should be the only public ingress.
"""

from __future__ import annotations

import os

import uvicorn

from app.services.auth_storage import (
    configured_trusted_proxy_ips,
    is_production,
    is_shared_proxy_mode,
    validate_auth_configuration,
)


def main() -> None:
    if not is_production():
        raise RuntimeError("Set APP_ENV=production before using run_production.py.")
    validate_auth_configuration()
    shared_proxy = is_shared_proxy_mode()
    trusted_proxies = [] if shared_proxy else configured_trusted_proxy_ips()
    raw_port = (os.getenv("PORT") or os.getenv("BACKEND_PORT") or "8000").strip()
    try:
        port = int(raw_port)
    except ValueError as error:
        raise RuntimeError("PORT or BACKEND_PORT must be an integer.") from error
    if not 1 <= port <= 65535:
        raise RuntimeError("PORT or BACKEND_PORT must be between 1 and 65535.")

    uvicorn_kwargs: dict[str, object] = {
        "host": (os.getenv("BACKEND_HOST") or "0.0.0.0").strip(),
        "port": port,
        "workers": 1,
        "reload": False,
        "proxy_headers": not shared_proxy,
    }
    if not shared_proxy:
        uvicorn_kwargs["forwarded_allow_ips"] = ",".join(trusted_proxies)

    uvicorn.run("app.main:app", **uvicorn_kwargs)


if __name__ == "__main__":
    main()
