"""Pytest fixtures for Svitgrid tests."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

# pytest-homeassistant-custom-component auto-provides the `hass` fixture.
pytest_plugins = ["pytest_homeassistant_custom_component"]


@pytest.fixture(autouse=True)
def _own_signed_requests(tmp_path):
    """The tests share one configuration folder, and many sign the same nonce."""
    with patch(
        "custom_components.svitgrid.signed_requests.db_path",
        return_value=str(tmp_path / "signed_requests.db"),
    ):
        yield


@pytest.fixture(autouse=True)
def _no_ocpp_listener():
    """A cloud entry's setup starts the OCPP host, which opens port 8887.

    The test plugin fails any test that opens a socket, so setup gets a
    host that listens nowhere. The host's own tests build an `OcppHost`
    directly and are not affected; a test that checks the wiring patches
    the same name again.
    """
    host = MagicMock()
    host.start = AsyncMock()
    host.stop = AsyncMock()
    host.apply_config = AsyncMock()
    host.handle_command = AsyncMock()
    with patch("custom_components.svitgrid.ocpp.setup.OcppHost", return_value=host):
        yield host
