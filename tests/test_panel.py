import hashlib
import re
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from custom_components.svitgrid import panel
from custom_components.svitgrid.const import DOMAIN
from custom_components.svitgrid.panel import register_panel, remove_panel


@pytest.mark.asyncio
async def test_register_panel_serves_module_and_registers(hass):
    hass.http = MagicMock()
    hass.http.async_register_static_paths = AsyncMock()
    with patch(
        "custom_components.svitgrid.panel.panel_custom.async_register_panel", new_callable=AsyncMock
    ) as reg:
        await register_panel(hass)
    # both static paths registered in one call: the panel module + the helper
    sp_calls = hass.http.async_register_static_paths.await_args.args[0]
    urls = {c.url_path for c in sp_calls}
    assert "/svitgrid_panel/svitgrid-panel.js" in urls
    assert "/svitgrid_panel/history_periods.js" in urls
    panel_cfg = next(c for c in sp_calls if c.url_path.endswith("svitgrid-panel.js"))
    assert panel_cfg.path.endswith("panel_assets/svitgrid-panel.js")
    helper_cfg = next(c for c in sp_calls if c.url_path.endswith("history_periods.js"))
    assert helper_cfg.path.endswith("panel_assets/history_periods.js")
    # cache_headers: panel module is content-hash-busted (True), helper must be fresh (False)
    assert panel_cfg.cache_headers is True
    assert helper_cfg.cache_headers is False
    # panel registered with the right identity
    kw = reg.await_args.kwargs
    assert kw["frontend_url_path"] == "svitgrid"
    assert kw["webcomponent_name"] == "svitgrid-panel"
    # module_url is the static path plus a content-hash cache-buster so browsers
    # re-fetch the module after each add-on update (static path stays bare).
    assert kw["module_url"].startswith("/svitgrid_panel/svitgrid-panel.js?h=")


@pytest.mark.asyncio
async def test_register_panel_is_idempotent(hass):
    hass.http = MagicMock()
    hass.http.async_register_static_paths = AsyncMock()
    with patch(
        "custom_components.svitgrid.panel.panel_custom.async_register_panel", new_callable=AsyncMock
    ) as reg:
        await register_panel(hass)
        await register_panel(hass)
    assert reg.await_count == 1
    assert hass.http.async_register_static_paths.await_count == 1


@pytest.mark.asyncio
async def test_remove_panel_calls_frontend(hass):
    hass.data.setdefault(DOMAIN, {})["_panel_registered"] = True
    with patch("custom_components.svitgrid.panel.frontend.async_remove_panel") as rm:
        remove_panel(hass)
    rm.assert_called_once_with(hass, "svitgrid")


def test_the_panel_asks_for_the_helper_by_its_content():
    """A browser may keep an old helper after an update, and a panel that imports
    a name which the old one lacks does not start. If this fails, you changed
    history_periods.js: put the hash below into its import in svitgrid-panel.js."""
    digest = hashlib.sha256(Path(panel._helper_path()).read_bytes()).hexdigest()[:12]
    source = Path(panel._module_path()).read_text()
    assert re.findall(r'from "\./history_periods\.js(.*)";', source) == [f"?h={digest}"]
