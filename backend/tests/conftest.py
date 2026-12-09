"""Shared test configuration.

Every existing test predates authentication. To keep those tests focused on the
feature they were written for, they run as a local bypass user with id 0, which
maps to the legacy in-process singletons and their monkeypatched replacements.

Tests that exercise real authentication mark themselves ``real_auth`` and get
the real dependency, isolated auth databases, and per-user service files.
"""

from __future__ import annotations

import pytest

from app.auth import AuthUser, get_current_user, reset_auth_state
from app.main import app
from app.services.user_services import clear_user_services


@pytest.fixture(autouse=True)
def _reset_process_state():
    reset_auth_state()
    clear_user_services()
    yield
    reset_auth_state()
    clear_user_services()


@pytest.fixture(autouse=True)
def _bypass_auth_for_existing_tests(request):
    if request.node.get_closest_marker("real_auth"):
        yield
        return

    def _bypass_user() -> AuthUser:
        return AuthUser(id=0, email="local-test@example.invalid")

    app.dependency_overrides[get_current_user] = _bypass_user
    try:
        yield
    finally:
        app.dependency_overrides.pop(get_current_user, None)
