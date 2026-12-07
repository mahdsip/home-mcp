"""familIA home MCP server.

One process, several optional modules (Prometheus, Home Assistant, Plex,
PhotoPrism, Nextcloud,
location history, FHIR clinical records). A module is enabled only when its configuration is present, so
the same binary serves whatever the household has.
"""

__version__ = "0.6.0"
