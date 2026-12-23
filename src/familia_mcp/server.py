"""Builds the familia-mcp server from configuration.

Each module registers its tools only when configured, so a household without
(say) PhotoPrism simply does not expose photo tools to the model.
"""

from __future__ import annotations

import logging
import sqlite3
from pathlib import Path
from typing import Any

import httpx
from mcp.server.mcpserver import MCPServer

from . import __version__, conversations, day, fhir, homeassistant, nextcloud, phonetrack, photos, plex, prometheus
from .config import (ConversationsConfig, FhirConfig, HomeAssistantConfig, LocationsConfig, NextcloudConfig, PhotosConfig,
                     PlexConfig, PrometheusConfig, resolve_env)
from .locphotos import PhotoEvidence

logger = logging.getLogger("familia_mcp")

INSTRUCTIONS = (
    "Home data tools for the familIA assistant. Results reflect live state of the household's "
    "devices and services. Never guess values that a tool did not return."
)


def build_server(
    environ: dict[str, str] | None = None,
    *,
    prometheus_transport: httpx.AsyncBaseTransport | None = None,
    homeassistant_transport: httpx.AsyncBaseTransport | None = None,
    plex_transport: httpx.AsyncBaseTransport | None = None,
    photos_target: Any = None,
    nextcloud_transport: httpx.AsyncBaseTransport | None = None,
    nextcloud_now: Any = None,
    locations_transport: httpx.AsyncBaseTransport | None = None,
    nominatim_transport: httpx.AsyncBaseTransport | None = None,
    fhir_transport: httpx.AsyncBaseTransport | None = None,
) -> MCPServer:
    """Create the server. `environ`, the transports and `photos_target` (an
    MCP server standing in for PhotoPrism's) are injectable for tests."""
    server, _ = build(environ, prometheus_transport=prometheus_transport,
                      homeassistant_transport=homeassistant_transport, plex_transport=plex_transport,
                      photos_target=photos_target, nextcloud_transport=nextcloud_transport,
                      nextcloud_now=nextcloud_now, locations_transport=locations_transport,
                      nominatim_transport=nominatim_transport, fhir_transport=fhir_transport)
    return server


def build(
    environ: dict[str, str] | None = None,
    *,
    prometheus_transport: httpx.AsyncBaseTransport | None = None,
    homeassistant_transport: httpx.AsyncBaseTransport | None = None,
    plex_transport: httpx.AsyncBaseTransport | None = None,
    photos_target: Any = None,
    nextcloud_transport: httpx.AsyncBaseTransport | None = None,
    nextcloud_now: Any = None,
    locations_transport: httpx.AsyncBaseTransport | None = None,
    nominatim_transport: httpx.AsyncBaseTransport | None = None,
    fhir_transport: httpx.AsyncBaseTransport | None = None,
) -> tuple[MCPServer, "day.DayOverview | None"]:
    """The server plus the day overview built from the same modules (None if no dated source)."""
    env = resolve_env(environ)
    server = MCPServer(name="familia-mcp", version=__version__, instructions=INSTRUCTIONS)
    enabled = []
    src = day.Sources(config=day.DayConfig.from_env(env))

    prom_cfg = PrometheusConfig.from_env(env)
    if prom_cfg:
        client = prometheus.PrometheusClient(prom_cfg, transport=prometheus_transport)
        prometheus.register(server, prometheus.Prometheus(client, prom_cfg.device_label))
        enabled.append("prometheus")

    ha_cfg = HomeAssistantConfig.from_env(env)
    if ha_cfg:
        ha = homeassistant.HomeAssistant(
            homeassistant.HomeAssistantClient(ha_cfg, transport=homeassistant_transport),
            homeassistant.AllowlistStore(ha_cfg.allowlist_file),
            confirm_ttl_s=ha_cfg.confirm_ttl_s,
        )
        homeassistant.register(server, ha)
        enabled.append("homeassistant")
    elif env.get("HA_URL") or env.get("HA_TOKEN"):
        logger.warning("Home Assistant disabled: set both HA_URL and HA_TOKEN")

    plex_cfg = PlexConfig.from_env(env)
    if plex_cfg:
        src.plex = plex.Plex(plex.PlexClient(plex_cfg, transport=plex_transport), plex_cfg.user_tokens)
        plex.register(server, src.plex)
        enabled.append("plex")
    elif env.get("PLEX_URL") or env.get("PLEX_TOKEN"):
        logger.warning("Plex disabled: set both PLEX_URL and PLEX_TOKEN")

    photos_cfg = PhotosConfig.from_env(env)
    photos_connect = None  # shared with the locations module (photo evidence)
    if photos_cfg:
        connect = photos.server_connect(photos_target) if photos_target is not None else photos.http_connect(photos_cfg)
        photos_connect = connect
        src.photos = photos.Photos(connect)
        photos.register(server, src.photos)
        enabled.append("photos")
    elif env.get("PHOTOPRISM_URL") or env.get("PHOTOPRISM_TOKEN"):
        logger.warning("Photos disabled: set both PHOTOPRISM_URL and PHOTOPRISM_TOKEN")

    nc_cfg = NextcloudConfig.from_env(env)
    if nc_cfg:
        src.nextcloud = nextcloud.Nextcloud(nextcloud.DavClient(nc_cfg, transport=nextcloud_transport), nc_cfg,
                                            now=nextcloud_now)
        src.files = day.NextcloudFiles(nc_cfg, transport=nextcloud_transport)
        nextcloud.register(server, src.nextcloud)
        enabled.append("nextcloud")
    elif env.get("NEXTCLOUD_URL") or env.get("NEXTCLOUD_APP_PASSWORD"):
        logger.warning("Nextcloud disabled: set NEXTCLOUD_URL, NEXTCLOUD_USER and NEXTCLOUD_APP_PASSWORD")

    loc_cfg = LocationsConfig.from_env(env)
    if loc_cfg:
        try:
            loc = build_locations(loc_cfg, locations_transport, nominatim_transport, photos_connect=photos_connect)
        except (OSError, ValueError, sqlite3.Error) as exc:
            # A broken index must not take the other modules down.
            logger.error("Locations disabled: cannot open %s (%s)", loc_cfg.db_path, exc)
        else:
            src.locations = loc
            phonetrack.register(server, loc)
            enabled.append("locations")
    elif env.get("PHONETRACK_ROOT"):
        logger.warning("Locations disabled: PHONETRACK_ROOT needs the NEXTCLOUD_* settings too")

    fhir_cfg = FhirConfig.from_env(env)
    if fhir_cfg:
        src.fhir = fhir.Fhir(fhir.FhirClient(fhir_cfg, transport=fhir_transport))
        fhir.register(server, src.fhir)
        enabled.append("fhir")
    elif env.get("FHIR_URL") or env.get("FHIR_TOKEN"):
        logger.warning("FHIR disabled: set both FHIR_URL and FHIR_TOKEN")

    conv_cfg = ConversationsConfig.from_env(env)
    if conv_cfg:
        conv = src.conversations = conversations.Conversations(Path(conv_cfg.root))
        conversations.register_omi(server, conv)
        conversations.register_conv(server, conv)
        conversations.register_activity(server, conv)
        conversations.register_food(server, conv)
        enabled += ["omi", "conversations", "activity", "food"]
        if not conv.root.is_dir():
            logger.warning("Conversations: %s is not reachable yet (tools will say so)", conv.root)

    overview = None
    if src.any():
        overview = day.DayOverview(src)
        day.register(server, overview)
        enabled.append("day")

    if enabled:
        logger.info("familia-mcp modules enabled: %s", ", ".join(enabled))
    else:
        logger.warning("familia-mcp started with no modules configured (check the env file)")
    return server, overview


def build_locations(cfg: LocationsConfig, files_transport: httpx.AsyncBaseTransport | None = None,
                    nominatim_transport: httpx.AsyncBaseTransport | None = None,
                    nominatim_interval_s: float = 1.05, photos_connect: Any = None) -> phonetrack.Locations:
    index = phonetrack.Index(cfg.db_path)
    return phonetrack.Locations(
        cfg,
        phonetrack.FilesClient(cfg, transport=files_transport),
        index,
        phonetrack.Nominatim(cfg, index, transport=nominatim_transport, min_interval_s=nominatim_interval_s),
        photos=PhotoEvidence(photos_connect) if photos_connect is not None else None,
    )
