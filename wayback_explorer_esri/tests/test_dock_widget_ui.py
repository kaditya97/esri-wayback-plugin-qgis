"""Headless UI tests for the timeline dock.

These tests need the QGIS Python bindings and run the widgets offscreen, so they
work for both PyQt5/Qt5 (QGIS 3) and PyQt6/Qt6 (QGIS 4).  On a plain Python
interpreter the whole class is skipped.

Run with the QGIS Python environment::

    QT_QPA_PLATFORM=offscreen PYTHONPATH=/usr/share/qgis/python:. \
        python3 -m unittest discover -s wayback_explorer_esri/tests
"""

import os
import sys
import unittest
from datetime import date

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

try:
    from qgis.core import QgsApplication  # noqa: F401
    HAS_QGIS = True
except ImportError:  # plain interpreter without QGIS
    HAS_QGIS = False


@unittest.skipUnless(HAS_QGIS, "QGIS Python bindings not available")
class TimelineDockUiTests(unittest.TestCase):
    """Exercise the dock widgets against a real (offscreen) QGIS application."""

    @classmethod
    def setUpClass(cls):
        cls.app = QgsApplication.instance() or QgsApplication([], False)
        cls.app.initQgis()

    @classmethod
    def tearDownClass(cls):
        cls.app.exitQgis()

    def setUp(self):
        from qgis.gui import QgsMapCanvas, QgsMessageBar

        from wayback_explorer_esri.catalog import WaybackRelease
        from wayback_explorer_esri.dock_widget import TimelineDockWidget
        from wayback_explorer_esri.layers import WaybackLayerManager
        from wayback_explorer_esri.local_changes_service import LocalChangesService
        from wayback_explorer_esri.wmts_loader import WaybackCatalogService

        class FakeIface:
            def __init__(self, canvas, bar):
                self._canvas = canvas
                self._bar = bar

            def mapCanvas(self):
                return self._canvas

            def messageBar(self):
                return self._bar

        self.canvas = QgsMapCanvas()
        self.canvas.resize(800, 600)
        self.bar = QgsMessageBar()
        self.dock = TimelineDockWidget(
            FakeIface(self.canvas, self.bar), WaybackCatalogService(),
            WaybackLayerManager(), LocalChangesService())
        self.releases = [
            WaybackRelease(
                identifier=f"WB_{year}_R01",
                title=f"World Imagery (Wayback {year}-01-01)",
                release_date=date(year, 1, 1),
                image_format="image/jpeg",
                style="default",
                tile_matrix_set="GoogleMapsCompatible",
                release_number=year - 2013,
            )
            for year in (2022, 2023, 2024, 2025)
        ]

    def tearDown(self):
        self.dock.deleteLater()
        self.canvas.deleteLater()
        self.bar.deleteLater()
        self.app.processEvents()

    # ------------------------------------------------------------------ helpers
    def _load(self, releases=None):
        self.dock._set_releases(self.releases if releases is None else releases)

    # -------------------------------------------------------------------- tests
    def test_first_load_selects_newest_release(self):
        from qgis.PyQt.QtCore import Qt

        self._load()
        self.assertEqual(self.dock.slider.maximum(), len(self.releases) - 1)
        self.assertEqual(self.dock.slider.value(), len(self.releases) - 1)
        self.assertEqual(self.dock.date_label.text(), self.releases[-1].label)
        self.assertEqual(
            self.dock.list.currentItem().data(0, Qt.ItemDataRole.UserRole),
            self.releases[-1].identifier)

    def test_slider_selection_moves_list_selection(self):
        from qgis.PyQt.QtCore import Qt

        self._load()
        self.dock.slider.setValue(1)
        self.assertEqual(self.dock.date_label.text(), self.releases[1].label)
        self.assertEqual(
            self.dock.list.currentItem().data(0, Qt.ItemDataRole.UserRole),
            self.releases[1].identifier)

    def test_local_only_filter_round_trip(self):
        self._load()
        local = {self.releases[1].identifier, self.releases[2].identifier}
        self.dock._local_identifiers = local
        self.dock._rebuild_slider_and_list()

        self.dock.local_only_check.setChecked(True)
        self.assertEqual([r.identifier for r in self.dock.display_releases],
                         [self.releases[1].identifier, self.releases[2].identifier])
        self.assertEqual(self.dock.slider.maximum(), 1)

        self.dock.local_only_check.setChecked(False)
        self.assertEqual(len(self.dock.display_releases), len(self.releases))

    def test_local_only_unchecks_when_analysis_has_no_changes(self):
        from wayback_explorer_esri.local_changes import LocalChangeResult

        self._load()
        self.dock._local_identifiers = {self.releases[1].identifier}
        self.dock._rebuild_slider_and_list()
        self.dock.local_only_check.setChecked(True)
        self.assertTrue(self.dock.local_only_check.isChecked())

        result = LocalChangeResult(
            layer_identifiers=(), level=10, row=1, column=2,
            center_longitude=0.0, center_latitude=0.0, strict=False, partial=False)
        self.dock._on_local_loaded(result)
        self.assertFalse(self.dock.local_only_check.isChecked())
        self.assertFalse(self.dock._local_only)

    def test_ticks_reflect_releases_and_years(self):
        self._load()
        step = 1.0 / (len(self.releases) - 1)
        self.assertEqual(self.dock.slider._year_positions,
                         [0.0, step, 2 * step, 3 * step])
        self.dock._local_identifiers = {self.releases[2].identifier}
        self.dock._rebuild_slider_and_list()
        self.assertEqual(self.dock.slider._local_positions, [2 * step])

    def test_playback_advances_and_stops(self):
        self._load()
        self.dock.slider.setValue(self.dock.slider.maximum())
        self.dock._toggle_play()  # wraps around to the oldest release
        self.assertEqual(self.dock.slider.value(), 0)
        self.assertTrue(self.dock._play_timer.isActive())

        self.dock._advance_play()
        self.assertEqual(self.dock.slider.value(), 1)

        self.dock.slider.setValue(self.dock.slider.maximum())
        self.dock._advance_play()
        self.assertFalse(self.dock._play_timer.isActive())

    def test_analyzing_state_shows_progress(self):
        self._load()
        self.assertTrue(self.dock.progress.isHidden())
        self.dock._on_local_loading()
        self.assertFalse(self.dock.progress.isHidden())
        self.assertEqual(self.dock.analyze_button.text(), "Analyzing\u2026")
        self.assertFalse(self.dock.analyze_button.isEnabled())

        self.dock._on_local_failed("service unreachable")
        self.assertTrue(self.dock.progress.isHidden())
        self.assertTrue(self.dock.analyze_button.isEnabled())

    def test_placeholder_when_catalog_is_empty(self):
        self._load([])
        self.assertEqual(self.dock.list.topLevelItemCount(), 1)
        self.assertEqual(self.dock.list.topLevelItem(0).text(0), "No releases available")
        self.assertFalse(self.dock.slider.isEnabled())
        self.assertFalse(self.dock.add_fixed_button.isEnabled())

    def test_minimum_size_fits_a_small_dock(self):
        self._load()
        self.assertLessEqual(self.dock.minimumSizeHint().height(), 560)

    def test_theme_colors_follow_palette(self):
        from qgis.PyQt.QtGui import QColor, QPalette

        from wayback_explorer_esri.dock_widget import (
            accent_color, is_dark_theme, local_badge_style)

        light = QPalette()
        light.setColor(QPalette.ColorRole.Window, QColor("#f0f0f0"))
        dark = QPalette()
        dark.setColor(QPalette.ColorRole.Window, QColor("#282828"))
        self.assertFalse(is_dark_theme(light))
        self.assertTrue(is_dark_theme(dark))
        self.assertNotEqual(accent_color(light).name(), accent_color(dark).name())
        self.assertIn(accent_color(dark).name(), local_badge_style(accent_color(dark)))

    def test_icon_assets_are_valid(self):
        from qgis.PyQt.QtGui import QIcon, QImage

        base = os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "img")
        self.assertFalse(QIcon(os.path.join(base, "icon.svg")).isNull())
        for name, size in (("icon.png", 24), ("icon_64.png", 64)):
            image = QImage(os.path.join(base, name))
            self.assertFalse(image.isNull(), name)
            self.assertEqual((image.width(), image.height()), (size, size), name)

    def test_view_tile_context_from_canvas(self):
        from qgis.core import QgsCoordinateReferenceSystem, QgsRectangle

        from wayback_explorer_esri.dock_widget import view_tile_context

        self.canvas.setDestinationCrs(QgsCoordinateReferenceSystem("EPSG:3857"))
        self.canvas.setExtent(QgsRectangle(-1000000, 6000000, 1000000, 7600000))
        ctx = view_tile_context(self.canvas)
        self.assertIsNotNone(ctx)
        self.assertEqual(ctx["level"], 6)
        self.assertAlmostEqual(ctx["longitude"], 0.0, places=6)
        self.assertAlmostEqual(ctx["latitude"], 52.0, delta=1.0)
        self.assertEqual(ctx["column"], 32)
        self.assertGreaterEqual(ctx["row"], 0)

    def test_remote_titles_are_shown_as_plain_text(self):
        from qgis.PyQt.QtCore import Qt

        from wayback_explorer_esri.catalog import WaybackRelease

        hostile = WaybackRelease(
            identifier="WB_2020_R01", title="<b>boom</b>", release_date=None,
            image_format="image/jpeg", style="default",
            tile_matrix_set="GoogleMapsCompatible", release_number=1)
        self._load([hostile])
        self.assertEqual(self.dock.date_label.text(), "<b>boom</b>")
        self.assertEqual(self.dock.date_label.textFormat(), Qt.TextFormat.PlainText)
        self.assertIn("&lt;b&gt;", self.dock.slider.toolTip())

    def test_release_list_is_oldest_first(self):
        from qgis.PyQt.QtCore import Qt

        self._load()
        identifiers = []
        for i in range(self.dock.list.topLevelItemCount()):
            header = self.dock.list.topLevelItem(i)
            for j in range(header.childCount()):
                identifiers.append(header.child(j).data(0, Qt.ItemDataRole.UserRole))
        self.assertEqual(identifiers, [r.identifier for r in self.releases])

    def test_status_reports_pixel_comparison(self):
        from wayback_explorer_esri.local_changes import LocalChangeResult

        self._load()
        result = LocalChangeResult(
            layer_identifiers=(self.releases[2].identifier,), level=10, row=1,
            column=2, center_longitude=0.0, center_latitude=0.0,
            strict=True, partial=False)
        self.dock._on_local_loaded(result)
        self.assertIn("pixel compare", self.dock.local_status_label.text())


if __name__ == "__main__":
    unittest.main()
