# -*- coding: utf-8 -*-
import datetime
import io
import json
import os
import shutil
import tempfile
import unittest

import helpers
from fake_arcpy import FakeArcpy, FakeField, default_fields
from helpers import FakeResponse, http_client, ps

NOW = datetime.datetime(2026, 11, 30, 12, 0)


def api_results(projects):
    return [FakeResponse({"access_token": "tok"}), FakeResponse(helpers.page(projects))]


def existing_rows(count, fiscal_year=2026):
    return [{"FISCAL_YEAR": fiscal_year, "ACTIVITY_NAME": "old %d" % i} for i in range(count)]


class TempDirTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def config(self, **overrides):
        overrides.setdefault("temp_dir", self.tmp)
        return helpers.config(**overrides)

    def staging_folders(self):
        return [n for n in os.listdir(self.tmp) if n.startswith(ps.STAGING_PREFIX) and n.endswith(".gdb")]


class DescribeTargetTest(unittest.TestCase):
    def test_matching_target(self):
        info = ps.describe_target(FakeArcpy(), FakeArcpy.TARGET)
        self.assertEqual(info.field_lengths["ACTIVITY_NAME"], 4000)
        self.assertNotIn("PROJECT_GUID", info.field_lengths)
        self.assertEqual(info.spatial_reference.factoryCode, 3005)

    def test_lists_every_problem(self):
        fields = [f for f in default_fields() if f.name not in ("ACTIVITY_NAME", "FISCAL_YEAR")]
        fields.append(FakeField("FISCAL_YEAR", "String", 4))
        try:
            ps.describe_target(FakeArcpy(fields=fields, shape_type="Point"), FakeArcpy.TARGET)
            self.fail("expected ConfigError")
        except ps.ConfigError as e:
            message = str(e)
            self.assertIn("missing field ACTIVITY_NAME", message)
            self.assertIn("field FISCAL_YEAR is String", message)
            self.assertIn("shape type is Point", message)

    def test_versioned_target_is_refused(self):
        try:
            ps.describe_target(FakeArcpy(versioned=True), FakeArcpy.TARGET)
            self.fail("expected ConfigError")
        except ps.ConfigError as e:
            self.assertIn("versioned", str(e))

    def test_field_names_match_case_insensitively(self):
        fields = [FakeField(f.name.lower(), f.type, f.length) for f in default_fields()]
        info = ps.describe_target(FakeArcpy(fields=fields), FakeArcpy.TARGET)
        self.assertEqual(info.actual_names["PROJECT_GUID"], "project_guid")

    def test_guid_stored_as_text_is_not_truncated(self):
        fields = [f for f in default_fields() if f.name != "ACTIVITY_GUID"] + [FakeField("ACTIVITY_GUID", "String", 36)]
        info = ps.describe_target(FakeArcpy(fields=fields), FakeArcpy.TARGET)
        self.assertNotIn("ACTIVITY_GUID", info.field_lengths)

    def test_missing_target(self):
        self.assertRaises(ps.ConfigError, ps.describe_target, FakeArcpy(), "Database Connections\\TEST.sde\\nope")


class RunLoadTest(TempDirTestCase):
    def run_load(self, arcpy, projects, force=False, cfg=None):
        client, _, _ = http_client(api_results(projects))
        summary = ps.RunSummary("load", "TEST")
        ps.run_load(cfg or self.config(), summary, force=force, http=client, arcpy=arcpy, now_utc=NOW)
        return summary

    def test_stages_then_truncates_and_appends(self):
        arcpy = FakeArcpy(rows=existing_rows(3))
        projects = [helpers.project([helpers.activity(), helpers.activity()]),
                    helpers.project([helpers.activity(status="COMPLETED")])]
        summary = self.run_load(arcpy, projects)
        self.assertEqual(arcpy.calls, ["CreateFileGDB", "CreateFeatureclass", "TruncateTable", "Append", "Delete"])
        self.assertEqual(len(arcpy.rows), 3)
        self.assertTrue(all(not r["ACTIVITY_NAME"].startswith("old") for r in arcpy.rows))
        self.assertEqual(summary.values["deleted"], 3)
        self.assertEqual(summary.values["inserted"], 3)
        self.assertEqual(self.staging_folders(), [], "staging is deleted after a successful run")

    def test_rows_carry_converted_values_and_projected_geometry(self):
        arcpy = FakeArcpy()
        act = helpers.activity(outstandingObligationsInd=True)
        self.run_load(arcpy, [helpers.project([act])])
        row = arcpy.rows[0]
        self.assertEqual(row["ACTIVITY_GUID"], "{%s}" % act["activityGuid"].upper())
        self.assertEqual(row["OUTSTANDING_OBLIGATIONS_IND"], 1)
        self.assertEqual(row["ACTIVITY_END_DATE"], datetime.datetime(2027, 3, 31))
        geometry = row["SHAPE@"]
        self.assertEqual(geometry.spatialReference.factoryCode, 3005)
        self.assertEqual(geometry.transformation, ps.GEOGRAPHIC_TRANSFORMATION)

    def test_no_transformation_configured(self):
        arcpy = FakeArcpy()
        self.run_load(arcpy, [helpers.project([helpers.activity()])], cfg=self.config(transformation=None))
        self.assertIsNone(arcpy.rows[0]["SHAPE@"].transformation)

    def test_bad_feature_in_staging_leaves_the_target_untouched(self):
        before = existing_rows(3)
        arcpy = FakeArcpy(rows=list(before), fail_on_staging_insert=2)
        projects = [helpers.project([helpers.activity(), helpers.activity(), helpers.activity()])]
        self.assertRaises(RuntimeError, self.run_load, arcpy, projects)
        self.assertEqual(arcpy.rows, before)
        self.assertNotIn("TruncateTable", arcpy.calls)

    def test_truncate_failure_leaves_the_target_untouched(self):
        before = existing_rows(3)
        arcpy = FakeArcpy(rows=list(before), fail_truncate=True)
        try:
            self.run_load(arcpy, [helpers.project([helpers.activity()] * 2)])
            self.fail("expected SyncError")
        except ps.LoadError:
            self.fail("a truncate failure must not be reported as an empty layer")
        except ps.SyncError as e:
            self.assertIn("target is unchanged", str(e))
        self.assertEqual(arcpy.rows, before)

    def test_append_failure_reports_a_possibly_empty_layer_and_keeps_staging(self):
        arcpy = FakeArcpy(rows=existing_rows(3), fail_append=True)
        try:
            self.run_load(arcpy, [helpers.project([helpers.activity()] * 2)])
            self.fail("expected LoadError")
        except ps.LoadError as e:
            message = str(e)
            self.assertIn("EMPTY", message)
            self.assertIn(os.path.join(self.tmp, ps.STAGING_PREFIX), message)
        self.assertEqual(arcpy.rows, [])
        self.assertEqual(len(self.staging_folders()), 1, "staging is kept so the layer can be restored")

    def test_append_that_loses_rows_is_an_error(self):
        arcpy = FakeArcpy(append_drops=1)
        self.assertRaises(ps.LoadError, self.run_load, arcpy, [helpers.project([helpers.activity()] * 3)])

    def test_staging_left_by_an_earlier_run_is_deleted_first(self):
        old = os.path.join(self.tmp, ps.STAGING_PREFIX + "20260101_000000.gdb")
        os.makedirs(old)
        unrelated = os.path.join(self.tmp, "keep_me.gdb")
        os.makedirs(unrelated)
        self.run_load(FakeArcpy(), [helpers.project([helpers.activity()])])
        self.assertFalse(os.path.exists(old))
        self.assertTrue(os.path.exists(unrelated))

    def test_empty_api_result_does_not_touch_the_target(self):
        arcpy = FakeArcpy(rows=existing_rows(5))
        self.assertRaises(ps.GuardError, self.run_load, arcpy, [])
        self.assertEqual(len(arcpy.rows), 5)
        self.assertEqual(arcpy.calls, [])

    def test_large_drop_does_not_touch_the_target(self):
        arcpy = FakeArcpy(rows=existing_rows(10))
        self.assertRaises(ps.GuardError, self.run_load, arcpy, [helpers.project([helpers.activity()])])
        self.assertEqual(len(arcpy.rows), 10)
        self.assertNotIn("TruncateTable", arcpy.calls)

    def test_april_first_drop_of_the_previous_year_is_allowed(self):
        arcpy = FakeArcpy(rows=existing_rows(10, fiscal_year=2025) + existing_rows(2, fiscal_year=2026))
        self.run_load(arcpy, [helpers.project([helpers.activity(), helpers.activity()])])
        self.assertEqual(len(arcpy.rows), 2)

    def test_force_overrides_the_guards(self):
        arcpy = FakeArcpy(rows=existing_rows(10))
        self.run_load(arcpy, [helpers.project([helpers.activity()])], force=True)
        self.assertEqual(len(arcpy.rows), 1)

    def test_long_text_is_truncated_to_the_target_length(self):
        fields = [f for f in default_fields() if f.name != "ACTIVITY_NAME"] + [FakeField("ACTIVITY_NAME", "String", 10)]
        arcpy = FakeArcpy(fields=fields)
        summary = self.run_load(arcpy, [helpers.project([helpers.activity(activityName=u"x" * 25)])])
        self.assertEqual(arcpy.rows[0]["ACTIVITY_NAME"], u"x" * 10)
        self.assertEqual(summary.values["truncated"], 1)

    def test_schema_mismatch_stops_before_calling_the_api(self):
        fields = [f for f in default_fields() if f.name != "FISCAL_YEAR"]
        client, opener, _ = http_client([])
        self.assertRaises(ps.ConfigError, ps.run_load, self.config(), ps.RunSummary("load", "T"),
                          http=client, arcpy=FakeArcpy(fields=fields), now_utc=NOW)
        self.assertEqual(opener.requests, [])


class RunCheckTest(TempDirTestCase):
    def test_reports_without_writing(self):
        arcpy = FakeArcpy(rows=existing_rows(4) + existing_rows(3, fiscal_year=2024))
        summary = ps.RunSummary("check", "TEST")
        ps.run_check(self.config(), summary, arcpy=arcpy, now_utc=NOW)
        self.assertEqual(summary.values["features"], 7)
        self.assertEqual(arcpy.calls, [])
        self.assertEqual(os.listdir(self.tmp), [], "the writability probe cleans up after itself")


class DryRunTest(TempDirTestCase):
    def test_writes_geojson_without_arcpy(self):
        output = os.path.join(self.tmp, "out.geojson")
        client, _, _ = http_client(api_results([helpers.project([helpers.activity()])]))
        summary = ps.RunSummary("dry-run", "TEST")
        ps.run_dry_run(self.config(), summary, output, http=client)
        with io.open(output, encoding="utf-8") as handle:
            collection = json.load(handle)
        feature = collection["features"][0]
        self.assertEqual(feature["properties"]["ACTIVITY_START_DATE"], "2026-04-01")
        self.assertEqual(feature["properties"]["ACTIVITY_NAME"], u"Brûlage dirigé – Unit 3")
        self.assertEqual(feature["geometry"]["type"], "MultiPolygon")
        self.assertEqual(len(feature["geometry"]["coordinates"][0]), 2)  # exterior + hole
        self.assertEqual(summary.values["features"], 1)


if __name__ == "__main__":
    unittest.main()
