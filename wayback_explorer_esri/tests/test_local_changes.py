"""Unit tests for the Qt-free local-change detection core. Run with ``python -m unittest``."""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from wayback_explorer_esri.local_changes import (  # noqa: E402
    DEDUPE_SKIP_LEVEL,
    LocalCandidate,
    LocalChangesError,
    WaybackConfigRelease,
    boundary_release_numbers,
    finalize_dedup,
    group_candidates,
    groups_needing_full_check,
    lat2tile,
    level_for_view,
    long2tile,
    parse_config,
    parse_tilemap,
    previous_release_number,
    tile_url_for,
)

CONFIG_SAMPLE = (
    b'{"27982": {"itemID": "a", "itemTitle": "World Imagery (Wayback 2026-11-01)",'
    b' "itemURL": "https://wayback.maptiles.arcgis.com/arcgis/rest/services/World_Imagery/'
    b'WMTS/1.0.0/default028mm/MapServer/tile/27982/{level}/{row}/{col}",'
    b' "metadataLayerUrl": "x", "metadataLayerItemID": "b", "layerIdentifier": "WB_2026_R12"},'
    b' "20000": {"itemID": "c", "itemTitle": "World Imagery (Wayback 2024-05-02)",'
    b' "itemURL": "https://wayback.maptiles.arcgis.com/arcgis/rest/services/World_Imagery/'
    b'WMTS/1.0.0/default028mm/MapServer/tile/20000/{level}/{row}/{col}",'
    b' "metadataLayerUrl": "x", "metadataLayerItemID": "d", "layerIdentifier": "WB_2024_R06"},'
    b' "10": {"itemID": "e", "itemTitle": "World Imagery (Wayback 2014-02-20)",'
    b' "itemURL": "", "metadataLayerUrl": "x", "metadataLayerItemID": "f",'
    b' "layerIdentifier": "WB_2014_R01"},'
    b' "not-a-number": {"itemTitle": "ignored"},'
    b' "5": {"itemTitle": "missing fields"} }'
)


class GeometryTests(unittest.TestCase):
    def test_long2tile_london(self):
        self.assertEqual(long2tile(-0.1278, 16), 32744)
        self.assertEqual(long2tile(0.0, 0), 0)
        self.assertEqual(long2tile(179.999, 1), 1)

    def test_lat2tile_london(self):
        row = lat2tile(51.5074, 16)
        self.assertTrue(21790 <= row <= 21796, f"row {row} out of expected range")
        self.assertEqual(lat2tile(0.0, 0), 0)

    def test_lat2tile_clamps_poles(self):
        self.assertEqual(lat2tile(89.9, 2), 0)
        self.assertEqual(lat2tile(-89.9, 2), 3)

    def test_level_for_view_whole_world(self):
        self.assertEqual(level_for_view(40075016.68557849, 1024), 2)
        self.assertEqual(level_for_view(40075016.68557849, 256), 0)

    def test_level_for_view_city_scale(self):
        # ~50 km wide view on a 1000 px canvas
        self.assertEqual(level_for_view(50000.0, 1000), 12)

    def test_level_for_view_invalid(self):
        self.assertIsNone(level_for_view(0, 100))
        self.assertIsNone(level_for_view(50000.0, 0))
        self.assertIsNone(level_for_view(None, 100))


class ConfigTests(unittest.TestCase):
    def test_parses_sorts_newest_first(self):
        releases = parse_config(CONFIG_SAMPLE)
        self.assertEqual([r.release_number for r in releases], [27982, 20000, 10, 5])
        self.assertEqual(releases[0].layer_identifier, "WB_2026_R12")

    def test_dates_parsed_from_title(self):
        releases = parse_config(CONFIG_SAMPLE)
        self.assertEqual(releases[0].release_date.isoformat(), "2026-11-01")

    def test_previous_release_number(self):
        releases = parse_config(CONFIG_SAMPLE)
        self.assertEqual(previous_release_number(releases, 27982), 20000)
        self.assertEqual(previous_release_number(releases, 10), 5)
        self.assertIsNone(previous_release_number(releases, 5))
        self.assertIsNone(previous_release_number(releases, 999))

    def test_tile_url_substitution(self):
        releases = parse_config(CONFIG_SAMPLE)
        url = tile_url_for(releases[1], 16, 21793, 32745)
        self.assertIn("/tile/20000/16/21793/32745", url)
        self.assertNotIn("{level}", url)
        self.assertNotIn("{col}", url)

    def test_errors(self):
        with self.assertRaises(LocalChangesError):
            parse_config(b"")
        with self.assertRaises(LocalChangesError):
            parse_config(b"[1, 2, 3]")
        with self.assertRaises(LocalChangesError):
            parse_config(b'{"nope": {"itemTitle": "x"}}')

    def test_tile_url_rejects_untrusted_hosts(self):
        untrusted = WaybackConfigRelease(
            1, "WB_2020_R01", "title",
            "https://evil.example/tile/{level}/{row}/{col}", None)
        self.assertEqual(tile_url_for(untrusted, 1, 2, 3), "")
        plain_http = WaybackConfigRelease(
            1, "WB_2020_R01", "title",
            "http://wayback.maptiles.arcgis.com/t/{level}/{row}/{col}", None)
        self.assertEqual(tile_url_for(plain_http, 1, 2, 3), "")


class TilemapTests(unittest.TestCase):
    def test_change_with_select(self):
        result = parse_tilemap(b'{"data": [1], "select": [45134], "size": [14193], "valid": true}')
        self.assertTrue(result.has_local_change)
        self.assertEqual(result.local_release_number, 45134)
        self.assertEqual(result.tile_size, 14193)

    def test_change_without_select(self):
        result = parse_tilemap(b'{"data": [1], "size": [14193]}')
        self.assertTrue(result.has_local_change)
        self.assertIsNone(result.local_release_number)

    def test_no_change(self):
        result = parse_tilemap(b'{"data": [0], "select": [], "size": [999]}')
        self.assertFalse(result.has_local_change)

    def test_errors(self):
        with self.assertRaises(LocalChangesError):
            parse_tilemap(b"")
        with self.assertRaises(LocalChangesError):
            parse_tilemap(b"not json")
        with self.assertRaises(LocalChangesError):
            parse_tilemap(b"[1]")


class DedupTests(unittest.TestCase):
    def candidates(self):
        # newest first: run (100,100) and run (200,200,200)
        return [
            LocalCandidate(5, 100),
            LocalCandidate(4, 100),
            LocalCandidate(3, 200),
            LocalCandidate(2, 200),
            LocalCandidate(1, 200),
        ]

    def test_grouping(self):
        groups = group_candidates(self.candidates(), level=16)
        self.assertEqual([len(g) for g in groups], [2, 3])

    def test_low_level_skips_grouping(self):
        groups = group_candidates(self.candidates(), level=DEDUPE_SKIP_LEVEL)
        self.assertEqual([len(g) for g in groups], [1, 1, 1, 1, 1])

    def test_boundary_release_numbers(self):
        groups = group_candidates(self.candidates(), level=16)
        self.assertEqual(sorted(boundary_release_numbers(groups)), [1, 3, 4, 5])

    def test_non_strict_keeps_oldest_per_run(self):
        groups = group_candidates(self.candidates(), level=16)
        self.assertEqual(finalize_dedup(groups, {}, strict=False), [4, 1])

    def test_strict_boundaries_equal(self):
        groups = group_candidates(self.candidates(), level=16)
        images = {5: b"abc", 4: b"abc", 3: b"def", 1: b"def"}
        self.assertEqual(finalize_dedup(groups, images, strict=True), [4, 1])

    def test_strict_slow_path(self):
        groups = group_candidates(self.candidates(), level=16)
        # run 1 (5,4): boundaries differ -> slow path, both kept
        images = {5: b"a", 4: b"b", 3: b"x", 2: b"y", 1: b"d"}
        self.assertEqual(sorted(finalize_dedup(groups, images, strict=True)), [1, 2, 3, 4, 5])

    def test_strict_slow_path_drops_newer_duplicate(self):
        groups = group_candidates(self.candidates(), level=16)
        # release 3 has the same image as older release 2 -> 3 is dropped
        images = {5: b"a", 4: b"b", 3: b"c", 2: b"c", 1: b"d"}
        self.assertEqual(sorted(finalize_dedup(groups, images, strict=True)), [1, 2, 4, 5])

    def test_strict_missing_images_keeps_all(self):
        groups = group_candidates(self.candidates(), level=16)
        self.assertEqual(sorted(finalize_dedup(groups, {}, strict=True)), [1, 2, 3, 4, 5])

    def test_groups_needing_full_check(self):
        groups = group_candidates(self.candidates(), level=16)
        # group 1 boundaries equal (no check needed), group 2 boundaries differ
        slow = groups_needing_full_check(groups, {5: b"abc", 4: b"abc", 3: b"def", 1: b"ghi"})
        self.assertEqual(len(slow), 1)
        self.assertEqual([c.release_number for c in slow[0]], [3, 2, 1])


if __name__ == "__main__":
    unittest.main()
