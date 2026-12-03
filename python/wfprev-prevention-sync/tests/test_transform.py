# -*- coding: utf-8 -*-
import datetime
import unittest

import helpers
from helpers import ps


class ConverterTest(unittest.TestCase):
    def test_guid_gets_braces_and_upper_case(self):
        self.assertEqual(ps.to_esri_guid("0b1e6c1e-6a2e-4c47-9a1f-2f1a3b4c5d6e"),
                         "{0B1E6C1E-6A2E-4C47-9A1F-2F1A3B4C5D6E}")
        self.assertEqual(ps.to_esri_guid("{0b1e6c1e-6a2e-4c47-9a1f-2f1a3b4c5d6e}"),
                         "{0B1E6C1E-6A2E-4C47-9A1F-2F1A3B4C5D6E}")
        self.assertIsNone(ps.to_esri_guid(None))
        self.assertRaises(ValueError, ps.to_esri_guid, "not-a-guid")

    def test_date_is_the_utc_date_at_midnight(self):
        self.assertEqual(ps.to_date("2026-04-01T00:00:00.000Z"), datetime.datetime(2026, 4, 1))
        self.assertEqual(ps.to_date("2027-03-31T00:00:00.000Z"), datetime.datetime(2027, 3, 31))
        self.assertIsNone(ps.to_date(None))
        self.assertRaises(ValueError, ps.to_date, "31/03/2027")

    def test_indicator(self):
        self.assertEqual(ps.to_indicator(True), 1)
        self.assertEqual(ps.to_indicator(False), 0)
        self.assertIsNone(ps.to_indicator(None))
        self.assertRaises(ValueError, ps.to_indicator, "Y")

    def test_numbers(self):
        self.assertEqual(ps.to_int(2026), 2026)
        self.assertEqual(ps.to_int(2026.0), 2026)
        self.assertRaises(ValueError, ps.to_int, 2026.5)
        self.assertRaises(ValueError, ps.to_int, True)
        self.assertEqual(ps.to_float(12), 12.0)
        self.assertIsNone(ps.to_float(None))


class GeometryTest(unittest.TestCase):
    def test_exterior_clockwise_and_hole_counter_clockwise(self):
        esri = ps.geojson_to_esri_json(helpers.SQUARE_WITH_HOLE)
        self.assertEqual(esri["spatialReference"], {"wkid": 4326})
        exterior, hole = esri["rings"]
        self.assertLess(ps._signed_area(exterior), 0)
        self.assertGreater(ps._signed_area(hole), 0)

    def test_already_esri_oriented_input_is_kept(self):
        clockwise = [[[0, 0], [0, 1], [1, 1], [1, 0], [0, 0]]]
        esri = ps.geojson_to_esri_json({"type": "Polygon", "coordinates": clockwise})
        self.assertEqual(esri["rings"][0], [[0.0, 0.0], [0.0, 1.0], [1.0, 1.0], [1.0, 0.0], [0.0, 0.0]])

    def test_unclosed_ring_is_closed_and_z_dropped(self):
        esri = ps.geojson_to_esri_json({"type": "Polygon", "coordinates": [[[0, 0, 5], [0, 1, 5], [1, 1, 5]]]})
        ring = esri["rings"][0]
        self.assertEqual(ring[0], ring[-1])
        self.assertEqual(len(ring[0]), 2)

    def test_multipolygon_keeps_every_part(self):
        geometry = {"type": "MultiPolygon", "coordinates": [
            [[[0, 0], [1, 0], [1, 1], [0, 1], [0, 0]]],
            [[[5, 5], [6, 5], [6, 6], [5, 6], [5, 5]]],
        ]}
        self.assertEqual(len(ps.geojson_to_esri_json(geometry)["rings"]), 2)

    def test_crs_member_is_ignored(self):
        geometry = dict(helpers.SQUARE_WITH_HOLE, crs={"type": "name", "properties": {"name": "EPSG:4326"}})
        self.assertEqual(len(ps.geojson_to_esri_json(geometry)["rings"]), 2)

    def test_bad_geometry(self):
        self.assertRaises(ValueError, ps.geojson_to_esri_json, None)
        self.assertRaises(ValueError, ps.geojson_to_esri_json, {"type": "Point", "coordinates": [0, 0]})
        self.assertRaises(ValueError, ps.geojson_to_esri_json, {"type": "MultiPolygon", "coordinates": []})
        self.assertRaises(ValueError, ps.geojson_to_esri_json,
                          {"type": "Polygon", "coordinates": [[[0, 0], [1, 1]]]})


class BuildRowsTest(unittest.TestCase):
    def test_maps_every_field(self):
        act = helpers.activity()
        proj = helpers.project([act])
        rows, skipped = ps.build_rows([proj])
        self.assertEqual(skipped, 0)
        row = rows[0]
        self.assertEqual(list(row.keys())[:len(ps.FIELD_NAMES)], list(ps.FIELD_NAMES))
        self.assertEqual(row["PROJECT_GUID"], "{%s}" % proj["projectGuid"].upper())
        self.assertEqual(row["ACTIVITY_GUID"], "{%s}" % act["activityGuid"].upper())
        self.assertEqual(row["PROJECT_NUMBER"], 1234)
        self.assertEqual(row["FISCAL_YEAR"], 2026)
        self.assertEqual(row["ACTIVITY_NAME"], u"Brûlage dirigé – Unit 3")
        self.assertEqual(row["ACTIVITY_START_DATE"], datetime.datetime(2026, 4, 1))
        self.assertEqual(row["OUTSTANDING_OBLIGATIONS_IND"], 0)
        self.assertEqual(row["COMPLETED_AREA_HA"], 12.5)
        self.assertIsNone(row["SECONDARY_OBJECTIVE_TYPE_CODE"])  # left out of the JSON when null
        self.assertIn(ps.GEOMETRY_KEY, row)

    def test_project_without_activities_gives_no_rows(self):
        rows, skipped = ps.build_rows([helpers.project([])])
        self.assertEqual((rows, skipped), ([], 0))

    def test_bad_activity_is_skipped_not_fatal(self):
        good = helpers.activity()
        no_geometry = helpers.activity(geometry=None)
        bad_guid = helpers.activity(activityGuid="nope")
        rows, skipped = ps.build_rows([helpers.project([good, no_geometry, bad_guid])])
        self.assertEqual(len(rows), 1)
        self.assertEqual(skipped, 2)


class TextLengthTest(unittest.TestCase):
    def test_truncates_only_too_long_text(self):
        rows = [{"ACTIVITY_NAME": u"x" * 60, "PROJECT_TYPE_DESC": u"short"}]
        truncated = ps.apply_text_lengths(rows, {"ACTIVITY_NAME": 50, "PROJECT_TYPE_DESC": 50})
        self.assertEqual(truncated, {"ACTIVITY_NAME": 1})
        self.assertEqual(len(rows[0]["ACTIVITY_NAME"]), 50)
        self.assertEqual(rows[0]["PROJECT_TYPE_DESC"], u"short")


class FiscalYearTest(unittest.TestCase):
    def test_switches_at_april_first_utc(self):
        self.assertEqual(ps.current_fiscal_year(datetime.datetime(2027, 3, 31, 23, 59)), 2026)
        self.assertEqual(ps.current_fiscal_year(datetime.datetime(2027, 4, 1, 0, 0)), 2027)
        self.assertEqual(ps.current_fiscal_year(datetime.datetime(2026, 11, 30)), 2026)
        self.assertEqual(ps.current_fiscal_year(datetime.datetime(2027, 1, 15)), 2026)


class GuardTest(unittest.TestCase):
    def rows(self, count, fiscal_year=2026):
        return [{"FISCAL_YEAR": fiscal_year} for _ in range(count)]

    def test_empty_result_is_refused(self):
        self.assertRaises(ps.GuardError, ps.check_guards, [], 10, 2026, 0.5, False)

    def test_empty_result_with_force(self):
        self.assertEqual(len(ps.check_guards([], 10, 2026, 0.5, True)), 2)

    def test_large_drop_is_refused(self):
        self.assertRaises(ps.GuardError, ps.check_guards, self.rows(4), 10, 2026, 0.5, False)

    def test_drop_within_ratio_is_fine(self):
        self.assertEqual(ps.check_guards(self.rows(5), 10, 2026, 0.5, False), [])

    def test_first_load_into_empty_target(self):
        self.assertEqual(ps.check_guards(self.rows(3), 0, 2026, 0.5, False), [])

    def test_rows_before_the_current_fiscal_year_do_not_count(self):
        self.assertRaises(ps.GuardError, ps.check_guards, self.rows(10, fiscal_year=2025), 10, 2026, 0.5, False)

    def test_drop_is_not_checked_below_the_minimum_count(self):
        # 3 features for this fiscal year, one cancelled: a third gone, but only one feature.
        self.assertEqual(ps.check_guards(self.rows(1), 3, 2026, 0.5, False, min_guard_count=10), [])
        self.assertEqual(ps.check_guards(self.rows(1), 9, 2026, 0.5, False, min_guard_count=10), [])

    def test_drop_is_checked_from_the_minimum_count(self):
        self.assertRaises(ps.GuardError, ps.check_guards, self.rows(4), 10, 2026, 0.5, False, 10)
        self.assertRaises(ps.GuardError, ps.check_guards, self.rows(1), 3, 2026, 0.5, False, 0)

    def test_empty_result_is_refused_even_below_the_minimum_count(self):
        self.assertRaises(ps.GuardError, ps.check_guards, [], 3, 2026, 0.5, False, 10)


if __name__ == "__main__":
    unittest.main()
