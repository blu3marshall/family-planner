# This base image ships the Chromium build under /ms-playwright
# (PLAYWRIGHT_BROWSERS_PATH already points at it) but not the playwright Python
# package. The package pin below MUST match the image tag. Playwright finds
# browsers by an internal revision number, so a mismatch fails with
# "Executable doesn't exist at /ms-playwright/...". Bump both together.
FROM mcr.microsoft.com/playwright/python:v1.62.0-noble

USER root
WORKDIR /app

# mcp is capped below 2.x because 2.x renames FastMCP. It is only needed for
# the optional MCP server; the CLI the home app uses does not import it.
#
# --ignore-installed typing_extensions: the base image carries a Debian-packaged
# copy with no RECORD file, so pip cannot uninstall it and the build aborts.
RUN pip install --no-cache-dir --ignore-installed typing_extensions \
        "mcp>=1.27,<2" \
        "playwright==1.62.0"

COPY powerschool_scraper ./powerschool_scraper

# Nothing secret is baked in. The portal password arrives on a read-only mount:
#   -v /path/to/credentials.json:/app/credentials.json:ro
# Portal settings can also be passed with -e, for example:
#   -e POWERSCHOOL_BASE_URL=https://yourdistrict.powerschool.com
ENV POWERSCHOOL_CREDENTIALS=/app/credentials.json \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app

ENTRYPOINT ["python3", "-m", "powerschool_scraper.server"]
