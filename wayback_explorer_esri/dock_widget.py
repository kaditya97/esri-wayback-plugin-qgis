"""Timeline dock: release slider, local-change filter and grouped release list.

The layout follows the Esri Living Atlas Wayback panel:

* a header with the plugin identity and a catalog refresh button;
* a current-release card (big date + LOCAL badge);
* a slider with tick marks under every release that changed in the current view;
* a stats row (total / local counts) with a *Local only* filter toggle;
* an *Analyze view* button plus a *Follow my view* option;
* a release list grouped by year, with LOCAL badges;
* *Live scrub* / *Add Layer* actions and an attribution footer.
"""

from __future__ import annotations

import html
import math
import os
from typing import Dict, List, Optional, Set, Tuple

from qgis.PyQt.QtCore import QEvent, QRect, Qt, QTimer
from qgis.PyQt.QtGui import QColor, QFont, QIcon, QPainter, QPalette, QPen
from qgis.PyQt.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QProgressBar,
    QPushButton,
    QSizePolicy,
    QSlider,
    QToolButton,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)
from qgis.core import (
    Qgis,
    QgsApplication,
    QgsCoordinateReferenceSystem,
    QgsCoordinateTransform,
    QgsPointXY,
    QgsProject,
)
from qgis.gui import QgsDockWidget

try:  # Qt5 (QGIS 3.x): QDesktopServices in QtGui
    from qgis.PyQt.QtGui import QDesktopServices
except ImportError:
    try:  # Qt6 (QGIS 4.x): QDesktopServices moved to QtCore
        from qgis.PyQt.QtCore import QDesktopServices
    except ImportError:  # pragma: no cover
        QDesktopServices = None
from qgis.PyQt.QtCore import QUrl

from .catalog import (
    ESRI_ATTRIBUTION,
    ESRI_TERMS_URL,
    ESRI_WAYBACK_CREDIT,
    ESRI_WAYBACK_URL,
    WaybackRelease,
)
from .layers import LayerError, WaybackLayerManager
from .local_changes import LocalChangeResult, lat2tile, level_for_view, long2tile
from .local_changes_service import LocalChangesService
from .wmts_loader import WaybackCatalogService

MESSAGE_TITLE = "wayback_explorer_esri"
LIVE_DEBOUNCE_MS = 300
EXTENT_DEBOUNCE_MS = 1500
PLAY_INTERVAL_MS = 1400
#: Accent colours tuned per theme so highlights stay readable on light and dark palettes.
ACCENT_LIGHT = QColor("#0369a1")
ACCENT_DARK = QColor("#38bdf8")


def is_dark_theme(palette: QPalette) -> bool:
    """True for dark themes (QGIS Night Mapping, dark system palettes)."""
    return palette.color(QPalette.ColorRole.Window).lightness() < 128


def accent_color(palette: QPalette) -> QColor:
    """Accent colour with enough contrast for *palette*."""
    return QColor(ACCENT_DARK if is_dark_theme(palette) else ACCENT_LIGHT)


def _rgba(color: QColor, alpha: float) -> str:
    """CSS ``rgba()`` string for *color* with *alpha* between 0 and 1."""
    return f"rgba({color.red()}, {color.green()}, {color.blue()}, {alpha:g})"


def local_badge_style(accent: QColor) -> str:
    """Stylesheet for the small LOCAL pill next to the release date."""
    return (
        "QLabel {{ background-color: {bg}; color: {fg};"
        " border: 1px solid {border}; border-radius: 7px;"
        " padding: 1px 7px; font-size: 8pt; font-weight: bold; }}"
    ).format(bg=_rgba(accent, 0.16), fg=accent.name(), border=_rgba(accent, 0.5))


def _reproject(src_crs: QgsCoordinateReferenceSystem,
               dst_crs: QgsCoordinateReferenceSystem,
               point: QgsPointXY) -> Optional[QgsPointXY]:
    """Reproject *point* into *dst_crs*, returning ``None`` when not possible."""
    if src_crs.authid() == dst_crs.authid():
        return point
    try:
        transform = QgsCoordinateTransform(
            src_crs, dst_crs, QgsProject.instance().transformContext())
        if not transform.isValid():
            return None
        result = transform.transform(point)
    except Exception:  # pragma: no cover - defensive
        return None
    if result is None:
        return None
    x, y = result.x(), result.y()
    if x is None or y is None or not (math.isfinite(x) and math.isfinite(y)):
        return None
    return result


def view_tile_context(canvas) -> Optional[Dict[str, float]]:
    """Compute the Web-Mercator tile (col/row/level) under the current view centre.

    Returns a dict with ``longitude``, ``latitude``, ``level``, ``column`` and
    ``row``, or ``None`` when the view cannot be interpreted.
    """
    extent = canvas.extent()
    if extent is None or extent.width() <= 0:
        return None
    canvas_px = max(int(canvas.width()), 1)
    src_crs = canvas.mapSettings().destinationCrs()
    center = extent.center()
    half = extent.width() / 2.0

    to_3857 = QgsCoordinateReferenceSystem("EPSG:3857")
    to_4326 = QgsCoordinateReferenceSystem("EPSG:4326")

    left = _reproject(src_crs, to_3857, QgsPointXY(center.x() - half, center.y()))
    right = _reproject(src_crs, to_3857, QgsPointXY(center.x() + half, center.y()))
    centre_4326 = _reproject(src_crs, to_4326, center)
    if left is None or right is None or centre_4326 is None:
        return None

    width_m = abs(right.x() - left.x())
    level = level_for_view(width_m, canvas_px)
    if level is None:
        return None
    longitude = float(centre_4326.x())
    latitude = float(centre_4326.y())
    if abs(latitude) > 85.0:  # Web Mercator latitude limit
        latitude = math.copysign(85.0, latitude)
    return {
        "longitude": longitude,
        "latitude": latitude,
        "level": float(level),
        "column": float(long2tile(longitude, level)),
        "row": float(lat2tile(latitude, level)),
    }


class ReleaseSlider(QSlider):
    """Horizontal slider that draws year marks and accent ticks for local changes."""

    def __init__(self, parent: Optional[QWidget] = None):
        super().__init__(Qt.Orientation.Horizontal, parent)
        self._local_positions: List[float] = []
        self._year_positions: List[float] = []
        self._accent = QColor(ACCENT_LIGHT)
        self.setMinimumHeight(28)

    def set_local_ticks(self, positions) -> None:
        """Tick positions as fractions (0..1) of the usable slider range."""
        self._local_positions = [p for p in positions if 0.0 <= p <= 1.0]
        self.update()

    def set_year_ticks(self, positions) -> None:
        """Faint ruler marks at the first release of every year."""
        self._year_positions = [p for p in positions if 0.0 <= p <= 1.0]
        self.update()

    def set_accent(self, color: QColor) -> None:
        self._accent = QColor(color)
        self.update()

    def _groove_rect(self) -> QRect:
        try:
            groove = self.grooveRect()
            if groove is not None and groove.width() > 0:
                return groove
        except (AttributeError, RuntimeError):
            pass
        # PyQt5 does not expose QSlider.grooveRect(): approximate the styled
        # groove (4 px high, inset by half of the 16 px handle) so the ticks
        # stay inside the widget.
        inset = 8
        top = max((self.height() - 4) // 2, 0)
        return QRect(inset, top, max(self.width() - 2 * inset, 0), 4)

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt override
        super().paintEvent(event)
        if not self._local_positions and not self._year_positions:
            return
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        groove = self._groove_rect()
        bottom = groove.bottom()
        if self._year_positions:
            painter.setPen(QPen(self.palette().mid().color(), 1))
            for position in self._year_positions:
                x = int(groove.left() + position * groove.width())
                painter.drawLine(x, bottom + 1, x, bottom + 4)
        if self._local_positions:
            painter.setPen(QPen(self._accent, 1.8))
            for position in self._local_positions:
                x = int(groove.left() + position * groove.width())
                painter.drawLine(x, bottom + 1, x, bottom + 6)
        painter.end()


class TimelineDockWidget(QgsDockWidget):
    """Scrub through every Wayback release, filter to local changes, push to the project."""

    def __init__(self, iface, catalog: WaybackCatalogService,
                 layer_manager: WaybackLayerManager,
                 local_service: LocalChangesService,
                 parent: Optional[QWidget] = None):
        super().__init__("wayback_explorer_esri", parent)
        self.setObjectName("WaybackExplorerTimelineDock")
        self.iface = iface
        self.catalog = catalog
        self.layer_manager = layer_manager
        self.local_service = local_service

        self._releases: List[WaybackRelease] = []
        self._local_identifiers: Set[str] = set()
        self._local_result: Optional[LocalChangeResult] = None
        self._local_failed_message = ""
        self._last_tile_key: Optional[Tuple[int, int, int]] = None
        self._manual_analyze = False
        self._updating = False
        self._local_only = False
        self._current_identifier: Optional[str] = None
        self._built = False
        self._accent = QColor(ACCENT_LIGHT)

        self._play_timer = QTimer(self)
        self._play_timer.setInterval(PLAY_INTERVAL_MS)
        self._play_timer.timeout.connect(self._advance_play)

        self._live_timer = QTimer(self)
        self._live_timer.setSingleShot(True)
        self._live_timer.setInterval(LIVE_DEBOUNCE_MS)
        self._live_timer.timeout.connect(self._apply_live)

        self._extent_timer = QTimer(self)
        self._extent_timer.setSingleShot(True)
        self._extent_timer.setInterval(EXTENT_DEBOUNCE_MS)
        self._extent_timer.timeout.connect(self._maybe_auto_analyze)

        self._build_ui()
        self._connect_signals()
        self._built = True
        self._apply_theme()
        self.slider.setRange(0, 0)
        self._set_controls_enabled(False)
        if catalog.is_loaded:
            self._set_releases(catalog.releases)

    # ------------------------------------------------------------------- UI
    @staticmethod
    def _separator() -> QFrame:
        line = QFrame()
        line.setFrameShape(QFrame.Shape.HLine)
        line.setFrameShadow(QFrame.Shadow.Sunken)
        return line

    def _padded(self, widget: QWidget, top: int = 6, bottom: int = 6) -> QWidget:
        holder = QWidget()
        layout = QVBoxLayout(holder)
        layout.setContentsMargins(10, top, 10, bottom)
        layout.addWidget(widget)
        return holder

    def _build_ui(self) -> None:
        container = QWidget(self)
        container.setMinimumWidth(270)
        outer = QVBoxLayout(container)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        # ── header ─────────────────────────────────────────────────────────
        header = QWidget()
        hl = QHBoxLayout(header)
        hl.setContentsMargins(10, 8, 8, 6)
        hl.setSpacing(8)
        icon_path = os.path.join(
            os.path.dirname(os.path.abspath(__file__)), "img", "icon.svg")
        self.header_icon = QLabel()
        self.header_icon.setPixmap(QIcon(icon_path).pixmap(24, 24))
        self.header_icon.setFixedSize(26, 26)
        titles = QVBoxLayout()
        titles.setSpacing(0)
        title = QLabel("wayback_explorer_esri")
        title_font = QFont(title.font())
        title_font.setBold(True)
        title_font.setPointSizeF(title_font.pointSizeF() + 1)
        title.setFont(title_font)
        subtitle = QLabel("Esri World Imagery timeline")
        subtitle.setStyleSheet("color: palette(mid); font-size: 8pt;")
        titles.addWidget(title)
        titles.addWidget(subtitle)
        hl.addWidget(self.header_icon)
        hl.addLayout(titles)
        hl.addStretch(1)
        outer.addWidget(header)
        outer.addWidget(self._separator())

        # ── catalog status ─────────────────────────────────────────────────
        status_row = QHBoxLayout()
        status_row.setContentsMargins(10, 2, 10, 2)
        self.status_label = QLabel("Catalog not loaded")
        self.status_label.setStyleSheet("color: palette(mid); font-size: 8.5pt;")
        self.status_label.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        self.status_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.retry_button = QPushButton("Retry")
        self.retry_button.setFlat(True)
        self.retry_button.setStyleSheet("font-size: 8.5pt;")
        self.retry_button.hide()
        status_row.addWidget(self.status_label)
        status_row.addWidget(self.retry_button)
        outer.addLayout(status_row)

        # ── current release card ───────────────────────────────────────────
        self.release_card = QFrame()
        self.release_card.setObjectName("releaseCard")
        card_layout = QVBoxLayout(self.release_card)
        card_layout.setContentsMargins(10, 8, 8, 8)
        card_layout.setSpacing(2)
        card_top = QHBoxLayout()
        card_top.setSpacing(8)
        self.date_label = QLabel("\u2014")
        date_font = QFont(self.date_label.font())
        date_font.setPointSizeF(date_font.pointSizeF() + 4)
        date_font.setBold(True)
        self.date_label.setFont(date_font)
        self.local_badge = QLabel("LOCAL")
        self.local_badge.hide()
        self.open_app_button = QToolButton()
        self.open_app_button.setIcon(QgsApplication.getThemeIcon("/mActionHistory.svg"))
        self.open_app_button.setToolTip("Open this release in the Esri Wayback web app")
        self.open_app_button.setAutoRaise(True)
        card_top.addWidget(self.date_label)
        card_top.addWidget(self.local_badge, 0, Qt.AlignmentFlag.AlignVCenter)
        card_top.addStretch(1)
        card_top.addWidget(self.open_app_button)
        self.release_meta_label = QLabel("")
        self.release_meta_label.setStyleSheet("color: palette(mid); font-size: 8pt;")
        card_layout.addLayout(card_top)
        card_layout.addWidget(self.release_meta_label)
        outer.addWidget(self._padded(self.release_card, 6, 8))

        # ── timeline ───────────────────────────────────────────────────────
        slider_row = QHBoxLayout()
        slider_row.setContentsMargins(10, 2, 10, 0)
        slider_row.setSpacing(6)
        self.play_button = QToolButton()
        self.play_button.setIcon(QgsApplication.getThemeIcon("/mActionPlay.svg"))
        self.play_button.setToolTip("Play through the releases")
        self.play_button.setAutoRaise(True)
        self.play_button.setFixedSize(22, 22)
        self.slider = ReleaseSlider()
        self.slider.setTracking(True)
        self.slider.setSingleStep(1)
        self.slider.setPageStep(5)
        self.slider.setToolTip(
            "Drag, use the arrow keys or the mouse wheel to move through releases")
        self.slider.setAccessibleName("Wayback release timeline")
        slider_row.addWidget(self.play_button)
        slider_row.addWidget(self.slider, 1)
        outer.addLayout(slider_row)

        bounds = QHBoxLayout()
        bounds.setContentsMargins(38, 0, 10, 2)
        self.first_label = QLabel("")
        self.first_label.setStyleSheet("color: palette(mid); font-size: 8pt;")
        self.last_label = QLabel("")
        self.last_label.setStyleSheet("color: palette(mid); font-size: 8pt;")
        self.last_label.setAlignment(Qt.AlignmentFlag.AlignRight)
        bounds.addWidget(self.first_label)
        bounds.addStretch(1)
        bounds.addWidget(self.last_label)
        outer.addLayout(bounds)

        # ── stats + local-only toggle ──────────────────────────────────────
        stats = QHBoxLayout()
        stats.setContentsMargins(10, 2, 10, 2)
        stats.setSpacing(6)
        self.local_count_label = QLabel("0 changed")
        self.total_count_label = QLabel("0 releases")
        self.local_only_check = QCheckBox("Local only")
        self.local_only_check.setToolTip(
            "Show only the releases that changed in the analysed area")
        stats.addWidget(self.local_count_label)
        stats.addWidget(self.total_count_label)
        stats.addStretch(1)
        stats.addWidget(self.local_only_check)
        outer.addLayout(stats)

        # ── local-change analysis ──────────────────────────────────────────
        analyze_box = QVBoxLayout()
        analyze_box.setContentsMargins(10, 2, 10, 0)
        analyze_box.setSpacing(4)
        self.analyze_button = QPushButton("Analyze view")
        self.analyze_button.setIcon(QgsApplication.getThemeIcon("/mActionSelectRectangle.svg"))
        self.analyze_button.setToolTip(
            "Find the releases that changed imagery in the centre of the current view")
        self.analyze_button.setAccessibleName("Analyze local changes in the current view")
        self.progress = QProgressBar()
        self.progress.setRange(0, 0)
        self.progress.setTextVisible(False)
        self.progress.setFixedHeight(3)
        self.progress.hide()
        analyze_box.addWidget(self.analyze_button)
        analyze_box.addWidget(self.progress)
        outer.addLayout(analyze_box)

        options = QHBoxLayout()
        options.setContentsMargins(10, 0, 10, 0)
        options.setSpacing(10)
        self.auto_check = QCheckBox("Follow my view")
        self.auto_check.setChecked(True)
        self.auto_check.setToolTip(
            "Re-analyse local changes automatically when the centre of your view "
            "moves to a new map tile")
        options.addWidget(self.auto_check)
        options.addStretch(1)
        outer.addLayout(options)

        self.local_status_label = QLabel(
            "Press \u201cAnalyze view\u201d to find releases that changed here.")
        self.local_status_label.setWordWrap(True)
        self.local_status_label.setStyleSheet("color: palette(mid); font-size: 8pt;")
        outer.addWidget(self._padded(self.local_status_label, 2, 6))
        outer.addWidget(self._separator())

        # ── release list ───────────────────────────────────────────────────
        self.list = QTreeWidget()
        self.list.setColumnCount(2)
        self.list.setHeaderHidden(True)
        self.list.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.list.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.list.setUniformRowHeights(True)
        self.list.setIndentation(10)
        self.list.setMinimumHeight(100)
        self.list.setAccessibleName("Wayback releases by year")
        # Column 0 keeps its content width; column 1 takes the remaining space.
        # (setColumnStretch is a QHeaderView method, not available on QTreeWidget.)
        self.list.header().setSectionResizeMode(
            0, QHeaderView.ResizeMode.ResizeToContents)
        self.list.header().setStretchLastSection(True)
        outer.addWidget(self.list, 1)
        outer.addWidget(self._separator())

        # ── actions ────────────────────────────────────────────────────────
        actions = QHBoxLayout()
        actions.setContentsMargins(10, 6, 10, 6)
        self.live_check = QCheckBox("Live scrub layer")
        self.live_check.setToolTip(
            "Keep one layer in the project that follows the slider as you scrub")
        self.add_fixed_button = QPushButton("Add layer")
        self.add_fixed_button.setIcon(QgsApplication.getThemeIcon("/mActionAddWmsLayer.svg"))
        self.add_fixed_button.setToolTip(
            "Add the selected release to the project as a WMTS layer")
        self.add_fixed_button.setMinimumHeight(26)
        self.add_fixed_button.setCursor(Qt.CursorShape.PointingHandCursor)
        actions.addWidget(self.live_check)
        actions.addStretch(1)
        actions.addWidget(self.add_fixed_button)
        outer.addLayout(actions)
        outer.addWidget(self._separator())

        # ── footer ─────────────────────────────────────────────────────────
        footer = QHBoxLayout()
        footer.setContentsMargins(10, 4, 10, 6)
        self.attribution_label = QLabel(
            f'<a href="{ESRI_WAYBACK_URL}">{ESRI_WAYBACK_CREDIT}</a> \u00b7 '
            f"{ESRI_ATTRIBUTION} \u00b7 "
            f'<a href="{ESRI_TERMS_URL}">Terms of use</a>')
        self.attribution_label.setWordWrap(True)
        self.attribution_label.setOpenExternalLinks(True)
        self.attribution_label.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextBrowserInteraction)
        self.attribution_label.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        self.attribution_label.setStyleSheet("color: palette(mid); font-size: 7.5pt;")
        self.attribution_label.setToolTip(
            "Imagery is streamed on demand: nothing is bulk-downloaded or cached to disk.")
        footer.addWidget(self.attribution_label)
        outer.addLayout(footer)

        # Release titles come from the remote WMTS document: never rich text.
        for label in (self.status_label, self.date_label, self.release_meta_label,
                      self.first_label, self.last_label, self.local_status_label):
            label.setTextFormat(Qt.TextFormat.PlainText)

        self.setWidget(container)

    # ---------------------------------------------------------------- signals
    def _connect_signals(self) -> None:
        self.catalog.loading_started.connect(self._on_loading_started)
        self.catalog.loaded.connect(self._on_catalog_loaded)
        self.catalog.failed.connect(self._on_catalog_failed)
        self.visibilityChanged.connect(self._on_visibility_changed)

        self.local_service.local_loading.connect(self._on_local_loading)
        self.local_service.local_loaded.connect(self._on_local_loaded)
        self.local_service.local_failed.connect(self._on_local_failed)

        self.retry_button.clicked.connect(self.catalog.fetch)
        self.play_button.clicked.connect(self._toggle_play)
        self.slider.sliderPressed.connect(self._stop_play)
        self.slider.valueChanged.connect(self._on_slider_changed)
        self.slider.sliderReleased.connect(self._flush_live)
        self.list.itemSelectionChanged.connect(self._on_list_selection_changed)
        self.local_only_check.toggled.connect(self._on_local_only_toggled)
        self.auto_check.toggled.connect(self._on_auto_toggled)
        self.analyze_button.clicked.connect(self._on_analyze_clicked)
        self.live_check.toggled.connect(self._on_live_toggled)
        self.add_fixed_button.clicked.connect(self._on_add_fixed)
        self.open_app_button.clicked.connect(self._on_open_app)

        project = QgsProject.instance()
        project.layersRemoved.connect(self._on_layers_removed)
        project.cleared.connect(self._on_layers_removed)

        self.iface.mapCanvas().extentsChanged.connect(self._on_extents_changed)

    # ------------------------------------------------------------------ theme
    def changeEvent(self, event) -> None:  # noqa: N802 - Qt override
        if event.type() == QEvent.Type.PaletteChange and self._built:
            self._apply_theme()
            if self._releases:
                self._rebuild_list()
        super().changeEvent(event)

    def _apply_theme(self) -> None:
        """(Re)colour the custom widgets for the current light or dark palette."""
        if not self._built:
            return
        palette = self.palette()
        accent = accent_color(palette)
        self._accent = accent
        window = palette.color(QPalette.ColorRole.Window)
        on_accent = "#ffffff" if accent.lightness() < 140 else "#0b1220"

        self.local_badge.setStyleSheet(local_badge_style(accent))
        self.local_count_label.setStyleSheet(
            f"background-color: {_rgba(accent, 0.16)}; color: {accent.name()};"
            " border-radius: 8px; padding: 2px 8px; font-size: 8pt; font-weight: 600;")
        neutral = ("rgba(255, 255, 255, 0.08)" if is_dark_theme(palette)
                   else "rgba(0, 0, 0, 0.05)")
        self.total_count_label.setStyleSheet(
            f"background-color: {neutral}; color: palette(mid);"
            " border-radius: 8px; padding: 2px 8px; font-size: 8pt;")

        # Rich-text links ignore the widget palette, so bake the accent into the HTML.
        self.attribution_label.setText(
            f'<a href="{ESRI_WAYBACK_URL}" style="color:{accent.name()};">'
            f"{ESRI_WAYBACK_CREDIT}</a> \u00b7 {ESRI_ATTRIBUTION} \u00b7 "
            f'<a href="{ESRI_TERMS_URL}" style="color:{accent.name()};">Terms of use</a>')
        self.release_card.setStyleSheet(
            f"QFrame#releaseCard {{ background: {_rgba(accent, 0.08)};"
            f" border: 1px solid {_rgba(accent, 0.25)}; border-radius: 8px; }}")

        self.slider.setStyleSheet(
            "QSlider::groove:horizontal {{ height: 4px; background: {groove};"
            " border-radius: 2px; }}"
            "QSlider::sub-page:horizontal {{ background: {accent};"
            " border-radius: 2px; }}"
            "QSlider::handle:horizontal {{ background: {accent}; width: 12px;"
            " height: 12px; margin: -5px 0; border-radius: 7px;"
            " border: 2px solid {window}; }}"
            "QSlider::handle:horizontal:hover {{ background: {hover}; }}".format(
                groove=_rgba(accent, 0.25), accent=accent.name(),
                window=window.name(), hover=accent.lighter(115).name()))
        self.slider.set_accent(accent)

        self.add_fixed_button.setStyleSheet(
            "QPushButton {{ background-color: {accent}; color: {on_accent};"
            " border: none; border-radius: 5px; padding: 5px 14px;"
            " font-weight: 600; }}"
            "QPushButton:hover {{ background-color: {hover}; }}"
            "QPushButton:pressed {{ background-color: {pressed}; }}"
            "QPushButton:disabled {{ background-color: {disabled}; }}".format(
                accent=accent.name(), on_accent=on_accent,
                hover=accent.lighter(110).name(),
                pressed=accent.darker(110).name(),
                disabled=_rgba(accent, 0.4)))

    # -------------------------------------------------------------- playback
    def _toggle_play(self) -> None:
        if self._play_timer.isActive():
            self._stop_play()
            return
        if self.slider.maximum() <= 0:
            return
        if self.slider.value() >= self.slider.maximum():
            self.slider.setValue(0)
        self._play_timer.start()
        self.play_button.setIcon(QgsApplication.getThemeIcon("/mActionStop.svg"))
        self.play_button.setToolTip("Stop playback")

    def _stop_play(self) -> None:
        self._play_timer.stop()
        self.play_button.setIcon(QgsApplication.getThemeIcon("/mActionPlay.svg"))
        self.play_button.setToolTip("Play through the releases")

    def _advance_play(self) -> None:
        if self.slider.value() >= self.slider.maximum():
            self._stop_play()
            return
        self.slider.setValue(self.slider.value() + 1)

    # -------------------------------------------------------------- catalog
    @property
    def display_releases(self) -> List[WaybackRelease]:
        """Releases currently shown (all, or only local changes when filtered)."""
        if self._local_only and self._local_identifiers:
            shown = [r for r in self._releases if r.identifier in self._local_identifiers]
            if shown:
                return shown
        return list(self._releases)

    def current_release(self) -> Optional[WaybackRelease]:
        releases = self.display_releases
        if not releases:
            return None
        index = self.slider.value()
        if 0 <= index < len(releases):
            return releases[index]
        return None

    def select_release(self, release: WaybackRelease) -> None:
        for index, candidate in enumerate(self.display_releases):
            if candidate.identifier == release.identifier:
                self._select_display_index(index)
                return

    def _set_releases(self, releases: List[WaybackRelease]) -> None:
        self._releases = list(releases)
        self._local_identifiers = set()
        self._local_result = None
        self._local_failed_message = ""
        self._local_only = False
        self._last_tile_key = None
        if self.local_only_check.isChecked():
            self.local_only_check.blockSignals(True)
            self.local_only_check.setChecked(False)
            self.local_only_check.blockSignals(False)
        self._rebuild_slider_and_list()
        self._update_local_status()
        if self._releases:
            self.status_label.setText(
                f"{len(self._releases)} releases \u00b7 "
                f"{self._releases[0].label} \u2192 {self._releases[-1].label}")
        self._set_controls_enabled(bool(self._releases))

    def _set_controls_enabled(self, enabled: bool) -> None:
        for widget in (self.slider, self.play_button, self.local_only_check,
                       self.analyze_button, self.live_check, self.add_fixed_button,
                       self.open_app_button):
            widget.setEnabled(enabled)

    # --------------------------------------------------------- rebuild / sync
    def _rebuild_slider_and_list(self) -> None:
        releases = self.display_releases
        previous_identifier = self._current_identifier

        self._updating = True
        try:
            self.slider.setRange(0, max(len(releases) - 1, 0))
            if releases:
                count = len(releases)
                step = 1.0 / (count - 1) if count > 1 else 0.0
                self.slider.set_local_ticks(
                    [i * step for i, r in enumerate(releases)
                     if r.identifier in self._local_identifiers])
                years: List[float] = []
                seen_years: Set[int] = set()
                for i, release in enumerate(releases):
                    year = release.release_date.year if release.release_date else None
                    if year is not None and year not in seen_years:
                        seen_years.add(year)
                        years.append(i * step)
                self.slider.set_year_ticks(years)
                index = len(releases) - 1
                if previous_identifier is not None:
                    for i, r in enumerate(releases):
                        if r.identifier == previous_identifier:
                            index = i
                            break
                self.slider.setValue(index)
                self._current_identifier = releases[index].identifier
            else:
                self._current_identifier = None
        finally:
            self._updating = False

        if releases:
            self.first_label.setText(releases[0].label)
            self.last_label.setText(releases[-1].label)
        else:
            self.first_label.setText("")
            self.last_label.setText("")
        self._rebuild_list()
        self._update_card()
        self._update_counts()

    def _rebuild_list(self) -> None:
        releases = self.display_releases
        self.list.blockSignals(True)
        self.list.clear()
        muted = self.palette().mid()
        if not releases:
            text = "Loading releases\u2026" if self.catalog.is_loading else "No releases available"
            placeholder = QTreeWidgetItem([text, ""])
            placeholder.setForeground(0, muted)
            placeholder.setFlags(Qt.ItemFlag.NoItemFlags)
            self.list.addTopLevelItem(placeholder)
            self.list.blockSignals(False)
            return

        by_year: Dict[str, List[WaybackRelease]] = {}
        order: List[str] = []
        for release in releases:  # oldest first, matching the slider direction
            key = str(release.release_date.year) if release.release_date else "Undated"
            if key not in by_year:
                by_year[key] = []
                order.append(key)
            by_year[key].append(release)

        for key in order:
            group = by_year[key]
            local_count = sum(1 for r in group if r.identifier in self._local_identifiers)
            header = QTreeWidgetItem([key, ""])
            header_font = QFont(self.list.font())
            header_font.setBold(True)
            header.setFont(0, header_font)
            header.setForeground(0, muted)
            header.setToolTip(0, f"{len(group)} release(s) in {key}")
            if local_count:
                header.setText(1, f"{local_count} local")
                header.setForeground(1, self._accent)
            self.list.addTopLevelItem(header)
            for release in group:
                is_local = release.identifier in self._local_identifiers
                item = QTreeWidgetItem([self._short_date(release), ""])
                item.setData(0, Qt.ItemDataRole.UserRole, release.identifier)
                suffix = " \u00b7 changed in this area" if is_local else ""
                item.setToolTip(0, html.escape(f"{release.long_label}{suffix}"))
                if is_local:
                    item.setText(1, "LOCAL")
                    item.setForeground(1, self._accent)
                header.addChild(item)
            header.setExpanded(True)

        current = self.current_release()
        if current is not None:
            self._highlight_list_item(current.identifier)
        self.list.blockSignals(False)

    @staticmethod
    def _short_date(release: WaybackRelease) -> str:
        if release.release_date is None:
            return release.label
        month = release.release_date.strftime("%b")
        return f"{month} {release.release_date.day}, {release.release_date.year}"

    def _select_display_index(self, index: int) -> None:
        self._updating = True
        try:
            self.slider.setValue(index)
            current = self.current_release()
            if current is not None:
                self._highlight_list_item(current.identifier)
        finally:
            self._updating = False
        self._update_card()

    def _highlight_list_item(self, identifier: str) -> None:
        for i in range(self.list.topLevelItemCount()):
            year_item = self.list.topLevelItem(i)
            for j in range(year_item.childCount()):
                child = year_item.child(j)
                if child.data(0, Qt.ItemDataRole.UserRole) == identifier:
                    self.list.setCurrentItem(child)
                    return

    def _update_card(self) -> None:
        release = self.current_release()
        self._current_identifier = release.identifier if release is not None else None
        if release is None:
            self.date_label.setText("\u2014")
            self.local_badge.hide()
            self.release_meta_label.setText("")
            self.open_app_button.setEnabled(False)
            return
        self.date_label.setText(release.label)
        self.local_badge.setVisible(release.identifier in self._local_identifiers)
        self.release_meta_label.setText(
            f"Release {self.slider.value() + 1} of {len(self.display_releases)}"
            f"  \u00b7  {release.identifier}")
        self.slider.setToolTip(html.escape(release.long_label))
        self.open_app_button.setEnabled(True)

    def _update_counts(self) -> None:
        count = len(self._releases)
        self.total_count_label.setText(f"{count} release{'s' if count != 1 else ''}")
        if self.local_service.is_analyzing:
            self.local_count_label.setText("detecting\u2026")
        else:
            changed = len(self._local_identifiers)
            self.local_count_label.setText(f"{changed} changed")

    def _update_local_status(self) -> None:
        self.local_status_label.setStyleSheet("color: palette(mid); font-size: 8pt;")
        if self.local_service.is_analyzing:
            self.local_status_label.setText("Detecting local changes for the current view\u2026")
            return
        if self._local_failed_message:
            self.local_status_label.setText(
                "Local detection failed \u2014 showing all releases. "
                f"({self._local_failed_message})")
            return
        result = self._local_result
        if result is not None:
            count = len(result.layer_identifiers)
            where = (f"{result.center_latitude:.4f}\u00b0, "
                     f"{result.center_longitude:.4f}\u00b0 \u00b7 level {result.level}")
            mode = " \u00b7 pixel compare" if result.strict else ""
            if count == 0:
                self.local_status_label.setText(f"No local changes here ({where}){mode}.")
            else:
                text = (f"{count} local change{'s' if count != 1 else ''} "
                        f"around {where}{mode}")
                if result.partial:
                    text += " \u00b7 partial result"
                self.local_status_label.setText(text)
                self.local_status_label.setStyleSheet(
                    f"color: {self._accent.name()}; font-size: 8pt;")
            return
        self.local_status_label.setText(
            "Press \u201cAnalyze view\u201d to find releases that changed here.")

    # ----------------------------------------------------- catalog signals
    def _on_loading_started(self) -> None:
        self.status_label.setText("Loading Wayback catalog\u2026")
        self._rebuild_list()

    def _on_catalog_loaded(self, releases: list) -> None:
        self.retry_button.hide()
        self._set_releases(releases)
        if self.auto_check.isChecked():
            self._maybe_auto_analyze()

    def _on_catalog_failed(self, message: str) -> None:
        self.status_label.setText("Catalog unavailable")
        self.status_label.setToolTip(html.escape(message))
        self.retry_button.show()
        self._rebuild_list()

    def _on_visibility_changed(self, visible: bool) -> None:
        if visible and not self.catalog.is_loaded and not self.catalog.is_loading:
            self.catalog.fetch()

    # --------------------------------------------------- local-change signals
    def _set_analyzing(self, analyzing: bool) -> None:
        self.progress.setVisible(analyzing)
        self.analyze_button.setText("Analyzing\u2026" if analyzing else "Analyze view")
        self.analyze_button.setEnabled(not analyzing and bool(self._releases))

    def _on_local_loading(self) -> None:
        self._set_analyzing(True)
        self._update_counts()
        self._update_local_status()

    def _on_local_loaded(self, result: LocalChangeResult) -> None:
        self._set_analyzing(False)
        self._local_result = result
        self._local_failed_message = ""
        self._local_identifiers = set(result.layer_identifiers)
        self._last_tile_key = (result.column, result.row, result.level)
        manual = self._manual_analyze
        self._manual_analyze = False
        if self._local_only and not self._local_identifiers:
            self._set_local_only(False)
        self._rebuild_slider_and_list()
        self._update_local_status()
        if self.live_check.isChecked():
            self._apply_live()
        if result.layer_identifiers and manual:
            self._info(f"Found {len(result.layer_identifiers)} local change(s) "
                       "for the current view.", Qgis.MessageLevel.Success)

    def _on_local_failed(self, message: str) -> None:
        self._set_analyzing(False)
        self._local_failed_message = message
        manual = self._manual_analyze
        self._manual_analyze = False
        self._update_counts()
        self._update_local_status()
        if manual:
            self._warn(f"Local change detection failed: {message}")

    # ------------------------------------------------------ slider / list / filters
    def _on_slider_changed(self, value: int) -> None:
        if self._updating:
            return
        self._updating = True
        try:
            release = self.current_release()
            self._highlight_list_item(release.identifier if release else "")
        finally:
            self._updating = False
        self._update_card()
        if self.live_check.isChecked():
            self._live_timer.start()

    def _on_list_selection_changed(self) -> None:
        if self._updating:
            return
        current = self.list.currentItem()
        if current is None:
            return
        identifier = current.data(0, Qt.ItemDataRole.UserRole)
        if not identifier:
            return  # a year header was clicked; keep the current release
        for index, release in enumerate(self.display_releases):
            if release.identifier == identifier:
                self._select_display_index(index)
                if self.live_check.isChecked():
                    self._live_timer.start()
                break

    def _set_local_only(self, checked: bool) -> None:
        """Set the *Local only* filter without re-entering its signal handler."""
        self.local_only_check.blockSignals(True)
        self.local_only_check.setChecked(checked)
        self.local_only_check.blockSignals(False)
        self._local_only = checked

    def _on_local_only_toggled(self, checked: bool) -> None:
        if checked and not self._local_identifiers:
            self._set_local_only(False)
            self._warn("No local changes detected yet \u2014 press \u201cAnalyze view\u201d first.")
            return
        self._local_only = checked
        self._rebuild_slider_and_list()
        if self.live_check.isChecked():
            self._apply_live()

    def _on_auto_toggled(self, checked: bool) -> None:
        if checked:
            self._extent_timer.stop()
            self._maybe_auto_analyze()
        else:
            self._extent_timer.stop()

    # -------------------------------------------------------- analyze / auto
    def _on_extents_changed(self, *_args) -> None:
        if (self.isVisible() and self.auto_check.isChecked()
                and not self.local_service.is_analyzing):
            self._extent_timer.start()

    def _maybe_auto_analyze(self) -> None:
        if not self.auto_check.isChecked() or self.local_service.is_analyzing:
            return
        if not self.catalog.is_loaded or not self._releases:
            return
        ctx = view_tile_context(self.iface.mapCanvas())
        if ctx is None:
            return
        key = (int(ctx["column"]), int(ctx["row"]), int(ctx["level"]))
        if key == self._last_tile_key:
            return
        self._start_local_analysis(ctx)

    def _on_analyze_clicked(self) -> None:
        ctx = view_tile_context(self.iface.mapCanvas())
        if ctx is None:
            self._warn("Set a valid map view first (a map CRS is required).")
            return
        if not self.catalog.is_loaded or not self._releases:
            self._info("The catalog is still loading \u2014 try again in a moment.")
            return
        self._last_tile_key = None  # force even when the tile is unchanged
        self._start_local_analysis(ctx, manual=True)

    def _start_local_analysis(self, ctx: Dict[str, float], manual: bool = False) -> None:
        self._manual_analyze = manual
        self.local_service.analyze_view(
            ctx["longitude"], ctx["latitude"], int(ctx["level"]))

    # ------------------------------------------------------------ live layer
    def _on_live_toggled(self, checked: bool) -> None:
        if checked:
            self._apply_live()
        else:
            self._live_timer.stop()
            self.layer_manager.remove_live_layer()

    def _flush_live(self) -> None:
        if self._live_timer.isActive():
            self._live_timer.stop()
            self._apply_live()

    def _apply_live(self) -> None:
        if not self.live_check.isChecked():
            return
        release = self.current_release()
        if release is None:
            return
        QgsApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        try:
            self.layer_manager.set_live_release(release)
        except LayerError as exc:
            self._warn(str(exc))
            self._set_live_checked_silently(False)
        finally:
            QgsApplication.restoreOverrideCursor()

    def _set_live_checked_silently(self, checked: bool) -> None:
        self.live_check.blockSignals(True)
        self.live_check.setChecked(checked)
        self.live_check.blockSignals(False)

    def _on_layers_removed(self, *_args) -> None:
        # Live layer removed from the layer tree by the user: reflect it in the UI.
        if self.live_check.isChecked() and self.layer_manager.live_layer() is None:
            self._live_timer.stop()
            self._set_live_checked_silently(False)

    # ------------------------------------------------------------- buttons
    def _on_add_fixed(self) -> None:
        release = self.current_release()
        if release is None:
            return
        QgsApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        try:
            layer = self.layer_manager.add_fixed_layer(release)
        except LayerError as exc:
            self._warn(str(exc))
            return
        finally:
            QgsApplication.restoreOverrideCursor()
        self._info(f"Added layer '{layer.name()}' to the {MESSAGE_TITLE} group.",
                   Qgis.MessageLevel.Success)

    def _on_open_app(self) -> None:
        if QDesktopServices is None:
            return
        release = self.current_release()
        if release is None:
            return
        release_number = (self.local_service.release_number_for(release.identifier)
                          or release.release_number)
        ctx = view_tile_context(self.iface.mapCanvas())
        if ctx is not None:
            centre = f"{ctx['longitude']:.5f},{ctx['latitude']:.5f},{int(ctx['level'])}"
        else:
            centre = ""
        url = (f"https://livingatlas.arcgis.com/wayback/#active={release_number}"
               + (f"&mapCenter={centre}" if centre else ""))
        QDesktopServices.openUrl(QUrl(url))

    # ------------------------------------------------------------ messages
    def _warn(self, message: str) -> None:
        self.iface.messageBar().pushMessage(MESSAGE_TITLE, message, Qgis.MessageLevel.Warning, 8)

    def _info(self, message: str, level=Qgis.MessageLevel.Info) -> None:
        self.iface.messageBar().pushMessage(MESSAGE_TITLE, message, level, 4)
