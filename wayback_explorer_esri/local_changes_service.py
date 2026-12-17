"""Asynchronous local-change detection for the Wayback archive (Qt based).

Wraps the Qt-free algorithm in :mod:`local_changes` with ``QgsNetworkAccessManager``
so nothing blocks the UI thread and QGIS proxy / SSL settings apply:

* fetches (and caches) the public ``waybackconfig.json`` once;
* walks the ``tilemap`` endpoint backwards from the newest release;
* optionally downloads a handful of boundary tiles for strict duplicate
  removal (size-only mode by default, which downloads no imagery at all).

Signals
-------
local_loading
    An analysis has started.
local_loaded(object)
    The analysis finished; the payload is a :class:`LocalChangeResult`.
local_failed(str)
    The analysis failed; the payload is a user-facing message.
"""

from __future__ import annotations

import secrets
from typing import Callable, Dict, List, Optional, Tuple

from qgis.PyQt.QtCore import QObject, QUrl, pyqtSignal
from qgis.PyQt.QtNetwork import QNetworkReply, QNetworkRequest
from qgis.core import Qgis, QgsMessageLog, QgsNetworkAccessManager

from .local_changes import (
    WAYBACK_CONFIG_URL,
    WAYBACK_MAPSERVER_TEMPLATE,
    WAYBACK_SUBDOMAINS,
    LocalCandidate,
    LocalChangeResult,
    LocalChangesError,
    WaybackConfigRelease,
    boundary_release_numbers,
    finalize_dedup,
    group_candidates,
    groups_needing_full_check,
    lat2tile,
    long2tile,
    parse_config,
    parse_tilemap,
    previous_release_number,
    tile_url_for,
)

LOG_TAG = "wayback_explorer_esri"

#: How many tile-image downloads may run at once (strict mode only).
MAX_CONCURRENT_TILES = 4


def _log(message: str, level=Qgis.MessageLevel.Info) -> None:
    QgsMessageLog.logMessage(message, LOG_TAG, level)


def _configure_request(request: QNetworkRequest) -> None:
    """Enable redirect following and prefer the network over stale caches."""
    try:
        request.setAttribute(
            QNetworkRequest.Attribute.RedirectPolicyAttribute,
            QNetworkRequest.RedirectPolicy.NoLessSafeRedirectPolicy,
        )
    except AttributeError:  # very old Qt
        pass
    request.setAttribute(
        QNetworkRequest.Attribute.CacheLoadControlAttribute,
        QNetworkRequest.CacheLoadControl.PreferNetwork,
    )
    request.setRawHeader(b"User-Agent", b"QGIS wayback_explorer_esri plugin")


class LocalChangesService(QObject):
    """Owns the local-change analysis for the current map view."""

    local_loading = pyqtSignal()
    local_loaded = pyqtSignal(object)
    local_failed = pyqtSignal(str)

    def __init__(self, config_url: str = WAYBACK_CONFIG_URL,
                 parent: Optional[QObject] = None):
        super().__init__(parent)
        self.config_url = config_url
        self._config: Optional[List[WaybackConfigRelease]] = None
        self._config_by_number: Dict[int, WaybackConfigRelease] = {}
        self._busy = False
        self._cancelled = False
        self._strict = False
        self._partial = False
        self._candidates: List[LocalCandidate] = []
        self._groups: List[List[LocalCandidate]] = []
        self._images: Dict[int, bytes] = {}
        self._context: Dict[str, float] = {}
        self._active_replies: List[QNetworkReply] = []
        self._fetch_state: Optional[dict] = None
        self._last_error = ""

    # ------------------------------------------------------------------ state
    @property
    def is_loaded(self) -> bool:
        return self._config is not None

    @property
    def is_analyzing(self) -> bool:
        return self._busy

    @property
    def last_error(self) -> str:
        return self._last_error

    def release_number_for(self, layer_identifier: str) -> Optional[int]:
        """Release number (config key) for a WMTS layer identifier, if known."""
        for release in self._config_by_number.values():
            if release.layer_identifier == layer_identifier:
                return release.release_number
        return None

    # --------------------------------------------------------------- actions
    def analyze_view(self, center_longitude: float, center_latitude: float,
                     level: int, strict: bool = False) -> None:
        """Start an analysis for the tile covering *center* at *level*."""
        if self._busy:
            return
        self._busy = True
        self._cancelled = False
        self._strict = bool(strict)
        self._partial = False
        self._candidates = []
        self._images = {}
        self._last_error = ""
        level = max(0, int(level))
        longitude = float(center_longitude)
        latitude = float(center_latitude)
        self._context = {
            "longitude": longitude,
            "latitude": latitude,
            "level": level,
            "column": long2tile(longitude, level),
            "row": lat2tile(latitude, level),
        }
        self.local_loading.emit()
        self._ensure_config(self._start_walk)

    def cancel(self) -> None:
        """Abort an in-flight analysis without emitting ``local_failed``."""
        self._cancelled = True
        self._busy = False
        for reply in list(self._active_replies):
            try:
                reply.abort()
            except RuntimeError:  # pragma: no cover - object may be gone
                _log("A pending Wayback request was already released.",
                     Qgis.MessageLevel.Info)
        self._active_replies.clear()

    # --------------------------------------------------------------- internal
    def _issue_get(self, url: str) -> QNetworkReply:
        request = QNetworkRequest(QUrl(url))
        _configure_request(request)
        reply = QgsNetworkAccessManager.instance().get(request)
        self._active_replies.append(reply)
        return reply

    def _drop_reply(self, reply: QNetworkReply) -> None:
        try:
            self._active_replies.remove(reply)
        except ValueError:
            pass

    def _finish_failed(self, message: str) -> None:
        self._busy = False
        self._last_error = message
        _log(message, Qgis.MessageLevel.Warning)
        self.local_failed.emit(message)

    def _ensure_config(self, on_ready: Callable[[], None]) -> None:
        if self._config is not None:
            on_ready()
            return
        if self._cancelled:
            return
        reply = self._issue_get(self.config_url)

        def on_finished():
            self._drop_reply(reply)
            if self._cancelled:
                return
            if reply.error() != QNetworkReply.NetworkError.NoError:
                self._finish_failed(
                    f"Could not download the Wayback configuration: {reply.errorString()}")
                return
            data = bytes(reply.readAll())
            reply.deleteLater()
            try:
                config = parse_config(data)
            except LocalChangesError as exc:
                self._finish_failed(str(exc))
                return
            self._config = config
            self._config_by_number = {r.release_number: r for r in config}
            _log(f"Wayback configuration loaded: {len(config)} releases "
                 f"({config[0].release_number} .. {config[-1].release_number})")
            on_ready()

        reply.finished.connect(on_finished)

    # ------------------------------------------------------------- tilemap walk
    def _start_walk(self) -> None:
        if not self._config:
            self._finish_failed("No Wayback configuration available.")
            return
        latest = self._config[0].release_number
        self._walk_step(latest)

    def _walk_step(self, release_number: int) -> None:
        if self._cancelled:
            return
        ctx = self._context
        subdomain = secrets.choice(WAYBACK_SUBDOMAINS)
        base = WAYBACK_MAPSERVER_TEMPLATE.format(subdomain=subdomain)
        url = (f"{base}/tilemap/{release_number}/{ctx['level']}"
               f"/{ctx['row']}/{ctx['column']}")
        reply = self._issue_get(url)

        def on_finished():
            self._drop_reply(reply)
            if self._cancelled:
                return
            result = None
            if reply.error() == QNetworkReply.NetworkError.NoError:
                try:
                    result = parse_tilemap(bytes(reply.readAll()))
                except LocalChangesError as exc:
                    _log(str(exc))
            reply.deleteLater()
            if result is None:
                self._on_walk_error()
                return
            if not result.has_local_change:
                self._walk_done()
                return
            recorded = result.local_release_number or release_number
            self._candidates.append(LocalCandidate(recorded, result.tile_size))
            previous = previous_release_number(self._config, recorded)
            if previous is None:
                self._walk_done()
            else:
                self._walk_step(previous)

        reply.finished.connect(on_finished)

    def _on_walk_error(self) -> None:
        if self._candidates:
            # Keep what we have; the result is flagged as partial.
            self._partial = True
            self._walk_done()
        else:
            self._finish_failed(
                "The Wayback tilemap service could not be reached.")

    def _walk_done(self) -> None:
        if self._cancelled:
            return
        candidates = self._candidates
        if not candidates:
            # No local changes for this tile: a valid empty answer.
            self._emit_result(frozenset())
            return
        self._groups = group_candidates(candidates, int(self._context["level"]))
        if self._strict:
            needed = boundary_release_numbers(self._groups)
            if needed:
                self._fetch_tiles(needed, self._after_boundary_images)
                return
        self._finalize({})

    # ------------------------------------------------------- strict-mode tiles
    def _tile_urls_for(self, release_numbers: List[int]) -> List[Tuple[int, str]]:
        urls: List[Tuple[int, str]] = []
        ctx = self._context
        for number in release_numbers:
            if number in self._images:
                continue
            release = self._config_by_number.get(number)
            if release is None:
                continue
            url = tile_url_for(release, int(ctx["level"]),
                               int(ctx["row"]), int(ctx["column"]))
            if url:
                urls.append((number, url))
        return urls

    def _fetch_tiles(self, release_numbers: List[int],
                     on_done: Callable[[Dict[int, bytes]], None]) -> None:
        items = self._tile_urls_for(release_numbers)
        if not items:
            on_done({})
            return
        state = {
            "queue": list(items),
            "active": 0,
            "remaining": len(items),
            "results": {},
            "done": on_done,
            "completed": False,
        }
        self._fetch_state = state
        for _ in range(min(MAX_CONCURRENT_TILES, len(items))):
            self._pump_fetch(state)

    def _pump_fetch(self, state: dict) -> None:
        while state["active"] < MAX_CONCURRENT_TILES and state["queue"]:
            number, url = state["queue"].pop(0)
            state["active"] += 1
            try:
                reply = self._issue_get(url)
            except Exception:
                state["active"] -= 1
                state["remaining"] -= 1
                self._maybe_complete_fetch(state)
                continue

            def on_finished(reply=reply, number=number, state=state):
                self._drop_reply(reply)
                data = b""
                if not self._cancelled and \
                        reply.error() == QNetworkReply.NetworkError.NoError:
                    try:
                        data = bytes(reply.readAll())
                    except Exception:  # pragma: no cover - defensive
                        data = b""
                reply.deleteLater()
                state["active"] -= 1
                state["remaining"] -= 1
                if data:
                    state["results"][number] = data
                if self._cancelled:
                    return
                if state["remaining"] == 0:
                    self._maybe_complete_fetch(state)
                    return
                self._pump_fetch(state)

            reply.finished.connect(on_finished)

    def _maybe_complete_fetch(self, state: dict) -> None:
        if state["completed"] or state["remaining"] > 0:
            return
        state["completed"] = True
        if self._fetch_state is state:
            self._fetch_state = None
        results = state["results"]
        try:
            state["done"](results)
        except Exception:
            _log("Error while finishing tile comparison.", Qgis.MessageLevel.Critical)

    def _after_boundary_images(self, images: Dict[int, bytes]) -> None:
        self._images.update(images)
        slow_groups = groups_needing_full_check(self._groups, self._images)
        if not slow_groups:
            self._finalize(self._images)
            return
        needed: List[int] = []
        for group in slow_groups:
            for candidate in group:
                if candidate.release_number not in self._images:
                    needed.append(candidate.release_number)
        if not needed:
            self._finalize(self._images)
            return
        self._fetch_tiles(needed, self._after_full_images)

    def _after_full_images(self, images: Dict[int, bytes]) -> None:
        self._images.update(images)
        self._finalize(self._images)

    # --------------------------------------------------------------- finalize
    def _finalize(self, images: Dict[int, bytes]) -> None:
        numbers = finalize_dedup(self._groups, images, strict=self._strict)
        identifiers = {
            self._config_by_number[number].layer_identifier
            for number in numbers
            if number in self._config_by_number
            and self._config_by_number[number].layer_identifier
        }
        self._emit_result(frozenset(identifiers))

    def _emit_result(self, identifiers: frozenset) -> None:
        ctx = self._context
        result = LocalChangeResult(
            layer_identifiers=tuple(sorted(identifiers)),
            level=int(ctx["level"]),
            row=int(ctx["row"]),
            column=int(ctx["column"]),
            center_longitude=float(ctx["longitude"]),
            center_latitude=float(ctx["latitude"]),
            strict=self._strict,
            partial=self._partial,
        )
        self._busy = False
        _log(f"Local changes for tile {result.column}/{result.row}/L{result.level}: "
             f"{len(result.layer_identifiers)} release(s)"
             + (" (partial result)" if result.partial else ""))
        self.local_loaded.emit(result)
