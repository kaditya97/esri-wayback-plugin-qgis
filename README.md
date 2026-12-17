# wayback_explorer_esri (QGIS plugin)

Source code and issue tracker: [github.com/kaditya97/esri-wayback-plugin-qgis](https://github.com/kaditya97/esri-wayback-plugin-qgis).

Browse the [Esri World Imagery Wayback](https://livingatlas.arcgis.com/wayback/) archive inside QGIS:

- A **timeline slider** and a **release list** across every published release (2014 to today).
- **Add layer** adds the selected release to the project as a streamed WMTS layer.
- An optional **live scrub layer** that updates in place as you move the slider.
- **Local change analysis** (Esri Wayback core algorithm): one click finds every release that
  changed imagery in your current map view, with an optional strict pixel-comparison mode.

All imagery is streamed on demand through the native QGIS WMTS provider from the official
capabilities endpoint. The plugin never bulk-downloads tiles and never caches imagery to disk,
in line with the Esri Terms of Use. All loaded layers are grouped under **Esri Wayback** in the
layer tree.

## Credits and terms of use

Imagery: **Esri World Imagery (Wayback)**. Source: Esri, Vantor, Earthstar Geographics, and the
GIS User Community. Wayback is part of the [Esri Living Atlas](https://livingatlas.arcgis.com/wayback/)
and its use is governed by the
[Esri Terms of Use](https://www.esri.com/en-us/legal/terms/full-master-agreement) and the
[Esri data attribution requirements](https://www.esri.com/en-us/legal/terms/data-attributions).

The plugin honours these terms by:

- streaming tiles on demand only (no bulk download, no export, no disk cache);
- writing the attribution into every layer's server properties and metadata
  (*Layer Properties > QGIS Server / Metadata*);
- drawing an attribution badge in the bottom-right corner of the map canvas whenever a Wayback
  layer is displayed;
- showing the credit and links in the timeline dock.

This plugin is an independent open-source project and is not affiliated with or endorsed by Esri.

## Requirements

- QGIS 3.22 or newer, including the QGIS 4.x series (Qt 6). The plugin only uses the
  shared PyQGIS API and version-agnostic Qt imports, so the same package runs on
  QGIS 3.x / PyQt5 and QGIS 4.x / PyQt6.
- No third-party Python packages.

## Installation

Copy (or symlink) the `wayback_explorer_esri` folder into your QGIS profile plugin directory and
enable *wayback_explorer_esri* in *Plugins > Manage and Install Plugins*.

| Platform | Plugin directory |
| --- | --- |
| Windows | `%APPDATA%\QGIS\QGIS3\profiles\default\python\plugins\` |
| Linux | `~/.local/share/QGIS/QGIS3/profiles/default/python/plugins/` |
| macOS | `~/Library/Application Support/QGIS/QGIS3/profiles/default/python/plugins/` |

## Usage

1. Open the **wayback_explorer_esri** dock (toolbar or *Web > wayback_explorer_esri*). The catalog is
   fetched asynchronously on first show.
2. Scrub the slider (or press the play button) and pick a release in the list.
3. Press **Add layer** to add the release to the project, or tick **Live scrub layer** to keep one
   layer that follows the slider.

## The dock at a glance

- **Release card** - the selected release date, a LOCAL pill when the release changed imagery in
  the current view, and a shortcut that opens it in the Esri web app.
- **Timeline** - slider with faint year marks and accent ticks over releases with local changes;
  the play button walks through the releases automatically.
- **Chips** - releases changed in view vs. the full catalog; **Local only** filters the slider and
  the list to the changed releases.
- **Analyze view** - runs local-change detection for the current view; *Follow my view*
  re-runs it when you pan to a new tile.
- **Release list** - grouped by year, oldest first, with LOCAL markers on changed releases.
- **Actions** - **Live scrub layer** plus the primary **Add layer** button.

The dock follows the active QGIS theme (light or dark) and stays usable when resized to a
narrow column; every control has a tooltip and keyboard access.

### Finding local changes

1. Zoom the map canvas to the area you care about (the current view is the filter).
2. Press **Analyze view**. The dock lists the releases that changed imagery in that area,
   newest first, with their release dates.

## Why some releases rendered blank (and the built-in fix)

Most Wayback releases do not store every tile themselves. The service answers a tile request
with an HTTP 301 to the release that actually holds that tile, using a relative `Location`
header. With the QGIS network disk cache active (the default), QGIS fails to follow that
redirect and draws nothing, so only releases that own their tiles outright (typically the
oldest and the newest) appear to work.

The plugin installs a network request preprocessor (QGIS 3.22+) for `*.maptiles.arcgis.com`
that bypasses the disk cache and lets Qt resolve the redirect. This also guarantees that no
imagery is cached to disk. The preprocessor is removed when the plugin is unloaded.

## Data handling and security

- Every request goes through `QgsNetworkAccessManager`, so QGIS proxy and SSL settings apply;
  TLS verification is never disabled.
- Only HTTPS endpoints are used, and tile URLs are restricted to `*.arcgis.com`.
- Nothing is written to disk: imagery is streamed on demand, the Wayback hosts bypass the
  QGIS disk cache, and no credentials are stored.
- The WMTS capabilities document is size-limited and DTD / entity declarations are rejected
  before parsing; release titles from the service are always displayed as plain text.

## Module overview

| File | Responsibility |
| --- | --- |
| `catalog.py` | Qt-free release model, WMTS capabilities parser, QGIS URI builder |
| `wmts_loader.py` | Asynchronous download via `QgsNetworkAccessManager` |
| `layers.py` | Layer-tree group management, fixed and live layers |
| `network.py` | Request preprocessor that makes redirected Wayback tiles load |
| `attribution.py` | On-canvas Esri attribution badge |
| `local_changes.py` | Qt-free Wayback core: tile math, tilemap parsing, dedup logic |
| `local_changes_service.py` | Background QThread that runs the local-change analysis |
| `dock_widget.py` | Timeline dock: theme-aware UI, slider/list sync, playback |
| `plugin.py` | QGIS lifecycle: toolbar, menu, dock, unload |

Run the pure-logic tests (no QGIS/Qt required) with a plain Python interpreter:

```
python -m unittest discover -s wayback_explorer_esri/tests -v
```

The dock UI tests in the same folder need QGIS. They run offscreen and are skipped
automatically on a plain interpreter:

```
QT_QPA_PLATFORM=offscreen PYTHONPATH=/usr/share/qgis/python:. \
    python -m unittest discover -s wayback_explorer_esri/tests -v
```

## Repository layout and packaging

The plugin lives in the `wayback_explorer_esri/` folder. To build the zip that is uploaded to
[plugins.qgis.org](https://plugins.qgis.org), run this from the repository root:

```
python package.py
```

`package.py` creates `wayback_explorer_esri.zip` with a single top-level `wayback_explorer_esri/`
folder and skips `__pycache__` / compiled files, as the plugin repository requires.

### Release checklist

1. Update `version` and `changelog` in `wayback_explorer_esri/metadata.txt`.
2. Run the tests (see above) and make sure they pass.
3. Build the package with `python package.py`.
4. Upload `wayback_explorer_esri.zip` at [plugins.qgis.org](https://plugins.qgis.org/) (an OSGeo ID is required).

## License

GPL-2.0-or-later, see `wayback_explorer_esri/LICENSE`.
