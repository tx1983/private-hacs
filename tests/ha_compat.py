"""Run pytest-homeassistant-custom-component 0.13.375 on a newer Home Assistant.

Loaded with `-p tests.ha_compat` (see pytest.ini), before pytest's own plugins:

- importing homeassistant aliases httpx to httpx2, which has to happen before
  any plugin imports httpx;
- the plugin was built for 2026.10 and imports _clear_logger_overwrites from
  the place it lived in back then.
"""
import homeassistant  # noqa: F401
from homeassistant.components import logger
from homeassistant.components.logger import helpers

if not hasattr(logger, "_clear_logger_overwrites"):
    logger._clear_logger_overwrites = helpers._clear_logger_overwrites
