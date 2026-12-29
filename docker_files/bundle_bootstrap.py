"""Copy the Bootstrap stylesheets used by the web UI into its assets folder (run at docker build).

The web UI loads them from a CDN by default; a strict Content-Security-Policy (e.g. `style-src 'self'`
set by a reverse proxy in front of Home Assistant) blocks that and the pages show without style.
When web/assets/00_bootstrap.min.css exists, web/app.py does not use the CDN and Dash serves the
files below itself. The URLs come from dash-bootstrap-components, so the versions stay the same.
"""
import importlib.util
import os
import re
import sys
import urllib.parse
import urllib.request

import dash_bootstrap_components as dbc


def download(url: str) -> bytes:
    with urllib.request.urlopen(url, timeout=60) as response:  # nosec B310: fixed https CDN URLs
        return response.read()


def main():
    spec = importlib.util.find_spec("psa_car_controller")
    assets = os.path.join(list(spec.submodule_search_locations)[0], "web", "assets")
    fonts = os.path.join(assets, "fonts")
    os.makedirs(fonts, exist_ok=True)

    with open(os.path.join(assets, "00_bootstrap.min.css"), "wb") as f:
        f.write(download(dbc.themes.BOOTSTRAP))

    icons_css = download(dbc.icons.BOOTSTRAP).decode("utf-8")
    for font in sorted(set(re.findall(r'url\(["\']?(?:\./)?(fonts/[^"\')?#]+)', icons_css))):
        with open(os.path.join(assets, font), "wb") as f:
            f.write(download(urllib.parse.urljoin(dbc.icons.BOOTSTRAP, font)))
    with open(os.path.join(assets, "01_bootstrap-icons.css"), "w", encoding="utf-8") as f:
        f.write(icons_css)
    print(f"Bootstrap bundled in {assets}", file=sys.stderr)


if __name__ == "__main__":
    main()
