# -*- coding: utf-8 -*-
import datetime
import io
import json
import logging
import os
import shutil
import tempfile
import unittest

import fake_arcpy
import helpers
from fake_arcpy import FakeArcpy, FakeField, bc_albers, default_fields
from helpers import FakeResponse, http_client, ps

NOW = datetime.datetime(2026, 11, 30, 12, 0)


def api_results(projects):
    return [FakeResponse({"access_token": "tok"}), FakeResponse(helpers.page(projects))]


def existing_rows(count, fiscal_year=2026):
    return [{"FISCAL_YEAR": fiscal_year, "ACTIVITY_NAME": "old %d" % i} for i in range(count)]


class CapturedLog(logging.Handler):
    """Collects prevention_sync's log messages (Python 2.7's unittest has no assertLogs)."""

    def __init__(self):
        logging.Handler.__init__(self)
        self.messages = []

    def emit(self, record):
        self.messages.append(record.getMessage())

    def __enter__(self):
        ps.LOG.addHandler(self)
        ps.LOG.setLevel(logging.INFO)
        return self

    def __exit__(self, *exc):
        ps.LOG.removeHandler(self)
        return False


class DisableLogHistoryTest(unittest.TestCase):
    def test_falls_back_to_gp_log_history(self):
        class OldArcpy(object):
            class gp(object):
                logHistory = True
        ps.disable_log_history(OldArcpy)
        self.assertFalse(OldArcpy.gp.logHistory)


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
    def run_load(self, arcpy, projects, force=False, cfg=None, now_utc=NOW):
        client, _, _ = http_client(api_results(projects))
        summary = ps.RunSummary("load", "TEST")
        ps.run_load(cfg or self.config(), summary, force=force, http=client, arcpy=arcpy, now_utc=now_utc)
        return summary

    def test_stages_then_truncates_and_appends(self):
        arcpy = FakeArcpy(rows=existing_rows(3))
        projects = [helpers.project([helpers.activity(), helpers.activity()]),
                    helpers.project([helpers.activity(status="COMPLETED")])]
        summary = self.run_load(arcpy, projects)
        self.assertEqual(arcpy.calls, ["CreateFileGDB", "CreateFeatureclass", "CheckGeometry", "TruncateTable", "Append",
                                       "Delete"])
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

    def test_staging_left_by_an_earlier_run_is_deleted_after_a_successful_load(self):
        old = os.path.join(self.tmp, ps.STAGING_PREFIX + "20260101_000000_abcdef.gdb")
        os.makedirs(old)
        unrelated = os.path.join(self.tmp, "keep_me.gdb")
        os.makedirs(unrelated)
        arcpy = FakeArcpy()
        self.run_load(arcpy, [helpers.project([helpers.activity()])])
        self.assertFalse(os.path.exists(old))
        self.assertTrue(os.path.exists(unrelated))
        self.assertEqual(arcpy.calls[:2], ["CreateFileGDB", "CreateFeatureclass"], "nothing is deleted before the load")

    def test_restore_copy_survives_runs_that_fail_before_the_truncate(self):
        projects = [helpers.project([helpers.activity()] * 2)]
        self.assertRaises(ps.LoadError, self.run_load, FakeArcpy(fail_append=True), projects)
        kept = self.staging_folders()
        self.assertEqual(len(kept), 1)
        # The next runs fail before the truncate: an empty API result, then a bad feature in staging.
        self.assertRaises(ps.GuardError, self.run_load, FakeArcpy(rows=existing_rows(2)), [])
        self.assertRaises(RuntimeError, self.run_load, FakeArcpy(fail_on_staging_insert=1), projects)
        self.assertEqual(self.staging_folders(), kept, "the restore copy is still there, and only it")
        self.run_load(FakeArcpy(), projects)
        self.assertEqual(self.staging_folders(), [], "a successful load deletes all staging")

    def test_geometry_without_its_spatial_reference_stops_before_the_target(self):
        before = existing_rows(3)
        arcpy = FakeArcpy(rows=list(before), drops_spatial_reference=True)
        try:
            self.run_load(arcpy, [helpers.project([helpers.activity()] * 3)])
            self.fail("expected SyncError")
        except ps.SyncError as e:
            self.assertIn("AsShape", str(e))
        self.assertEqual(arcpy.rows, before)
        self.assertNotIn("TruncateTable", arcpy.calls)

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

    def fiscal_year_cutoff_target(self):
        # The table as the last March load left it: 100 active FY2025 activities, 20 for FY2026.
        return FakeArcpy(rows=existing_rows(100, fiscal_year=2025) + existing_rows(20, fiscal_year=2026))

    def test_first_run_after_the_fiscal_year_cutoff_drops_the_previous_year(self):
        # From April 1 the view stops returning last year's active activities. Both guard
        # counts start at the new fiscal year, so losing 100 of 120 features is not a drop.
        arcpy = self.fiscal_year_cutoff_target()
        with CapturedLog() as log:
            self.run_load(arcpy, [helpers.project([helpers.activity(fiscal_year=2026)] * 20)],
                          now_utc=datetime.datetime(2026, 4, 1, 0, 30))
        self.assertEqual(len(arcpy.rows), 20)
        self.assertEqual([m for m in log.messages if "would drop" in m], [])

    def test_same_drop_before_the_fiscal_year_cutoff_is_refused(self):
        # The same load on March 31 still counts FY2025 as current, so it is a real drop.
        arcpy = self.fiscal_year_cutoff_target()
        try:
            self.run_load(arcpy, [helpers.project([helpers.activity(fiscal_year=2026)] * 20)],
                          now_utc=datetime.datetime(2026, 3, 31, 23, 30))
            self.fail("expected GuardError")
        except ps.GuardError as e:
            self.assertIn("fiscal year 2025 onward would drop from 120 to 20", str(e))
        self.assertEqual(len(arcpy.rows), 120)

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

    def test_log_history_is_turned_off(self):
        arcpy = FakeArcpy()
        self.run_load(arcpy, [helpers.project([helpers.activity()])])
        self.assertFalse(arcpy.log_history)

    def test_bad_feature_in_staging_leaves_no_staging_behind(self):
        arcpy = FakeArcpy(rows=existing_rows(3), fail_on_staging_insert=2)
        self.assertRaises(RuntimeError, self.run_load, arcpy, [helpers.project([helpers.activity()] * 3)])
        self.assertEqual(self.staging_folders(), [], "a fault that lasts must not leave one geodatabase per run")

    def test_truncate_failure_leaves_no_staging_behind(self):
        arcpy = FakeArcpy(rows=existing_rows(3), fail_truncate=True)
        self.assertRaises(ps.SyncError, self.run_load, arcpy, [helpers.project([helpers.activity()] * 2)])
        self.assertEqual(self.staging_folders(), [])

    def test_invalid_geometry_is_skipped_and_logged_before_the_truncate(self):
        arcpy = FakeArcpy(rows=existing_rows(3), bad_geometries=1)
        bad, good = helpers.activity(), helpers.activity()
        with CapturedLog() as log:
            summary = self.run_load(arcpy, [helpers.project([bad, good])])
        self.assertEqual(arcpy.calls[2:4], ["CheckGeometry", "TruncateTable"])
        self.assertEqual([r["ACTIVITY_GUID"] for r in arcpy.rows], ["{%s}" % good["activityGuid"].upper()])
        self.assertEqual(summary.values["invalid_geometry"], 1)
        self.assertEqual(summary.values["inserted"], 1)
        warnings = [m for m in log.messages if "Skipping activity" in m]
        self.assertEqual(len(warnings), 1)
        self.assertIn("{%s}" % bad["activityGuid"].upper(), warnings[0])
        self.assertIn("project 1234", warnings[0])
        self.assertIn("self intersections", warnings[0])

    def test_valid_geometry_is_not_skipped(self):
        arcpy = FakeArcpy()
        summary = self.run_load(arcpy, [helpers.project([helpers.activity()])])
        self.assertEqual(len(arcpy.rows), 1)
        self.assertEqual(summary.values["invalid_geometry"], 0)

    def test_invalid_geometry_matches_even_if_cursor_returns_lowercase_guid(self):
        arcpy = FakeArcpy(bad_geometries=1)
        original_update = arcpy.da.UpdateCursor

        def lower_guid_cursor(path, fields):
            cursor = original_update(path, fields)
            for row in cursor.table.rows:
                row["ACTIVITY_GUID"] = row["ACTIVITY_GUID"].strip("{}").lower()
            return cursor

        arcpy.da.UpdateCursor = lower_guid_cursor
        bad, good = helpers.activity(), helpers.activity()
        summary = self.run_load(arcpy, [helpers.project([bad, good])])
        self.assertEqual(summary.values["invalid_geometry"], 1)
        self.assertEqual(summary.values["inserted"], 1)

    def test_locked_staging_gdb_is_only_tried_once_on_success(self):
        arcpy = FakeArcpy(fail_delete=True)
        self.run_load(arcpy, [helpers.project([helpers.activity()])])
        self.assertEqual(arcpy.calls.count("Delete"), 1)
        self.assertEqual(len(self.staging_folders()), 1)

    def test_mostly_invalid_geometry_does_not_empty_the_layer(self):
        before = existing_rows(10)
        arcpy = FakeArcpy(rows=list(before), bad_geometries=8)
        self.assertRaises(ps.GuardError, self.run_load, arcpy, [helpers.project([helpers.activity()] * 10)])
        self.assertEqual(arcpy.rows, before)
        self.assertNotIn("TruncateTable", arcpy.calls)
        self.assertEqual(self.staging_folders(), [])

    def test_only_invalid_geometry_does_not_empty_the_layer(self):
        before = existing_rows(2)
        arcpy = FakeArcpy(rows=list(before), bad_geometries=2)
        self.assertRaises(ps.GuardError, self.run_load, arcpy, [helpers.project([helpers.activity()] * 2)])
        self.assertEqual(arcpy.rows, before)

    def test_geometry_check_failure_leaves_the_target_untouched(self):
        before = existing_rows(3)
        arcpy = FakeArcpy(rows=list(before), fail_check_geometry=True)
        self.assertRaises(RuntimeError, self.run_load, arcpy, [helpers.project([helpers.activity()] * 3)])
        self.assertEqual(arcpy.rows, before)
        self.assertNotIn("TruncateTable", arcpy.calls)
        self.assertEqual(self.staging_folders(), [])

    def test_non_ascii_append_error_still_reports_a_possibly_empty_layer(self):
        arcpy = FakeArcpy(rows=existing_rows(3), fail_append=u"ERROR 999999: Brûlage dirigé – Unit 3")
        try:
            self.run_load(arcpy, [helpers.project([helpers.activity()] * 2)])
            self.fail("expected LoadError")
        except ps.LoadError as e:
            message = str(e)  # raised UnicodeEncodeError on Python 2 before
            self.assertIn("EMPTY", message)
            self.assertIn("Br?lage", message)

    def test_a_second_run_is_refused_while_one_is_running(self):
        before = existing_rows(3)
        arcpy = FakeArcpy(rows=list(before))
        projects = [helpers.project([helpers.activity()] * 3)]
        with ps.RunLock(self.tmp):
            try:
                self.run_load(arcpy, projects)
                self.fail("expected LockError")
            except ps.LockError as e:
                self.assertIn(ps.LOCK_FILE, str(e))
        self.assertEqual(arcpy.rows, before)
        self.assertEqual(arcpy.calls, [])
        self.run_load(arcpy, projects)  # the lock is released with the first run
        self.assertEqual(len(arcpy.rows), 3)

    def test_the_lock_is_released_when_a_run_fails(self):
        projects = [helpers.project([helpers.activity()] * 2)]
        self.assertRaises(ps.SyncError, self.run_load, FakeArcpy(rows=existing_rows(2), fail_truncate=True), projects)
        self.run_load(FakeArcpy(), projects)

    def test_schema_mismatch_stops_before_calling_the_api(self):
        fields = [f for f in default_fields() if f.name != "FISCAL_YEAR"]
        client, opener, _ = http_client([])
        self.assertRaises(ps.ConfigError, ps.run_load, self.config(), ps.RunSummary("load", "T"),
                          http=client, arcpy=FakeArcpy(fields=fields), now_utc=NOW)
        self.assertEqual(opener.requests, [])


class RunCheckTest(TempDirTestCase):
    def run_check(self, arcpy, **overrides):
        summary = ps.RunSummary("check", "TEST")
        ps.run_check(self.config(**overrides), summary, arcpy=arcpy, now_utc=NOW)
        return summary

    def test_tests_staging_without_touching_the_target(self):
        before = existing_rows(4) + existing_rows(3, fiscal_year=2024)
        arcpy = FakeArcpy(rows=list(before))
        summary = self.run_check(arcpy)
        self.assertEqual(summary.values["features"], 7)
        self.assertEqual(arcpy.calls, ["CreateFileGDB", "CreateFeatureclass", "CheckGeometry", "Delete"])
        self.assertEqual(arcpy.staging_inserts, 1)
        self.assertEqual(arcpy.rows, before)
        self.assertEqual(self.staging_folders(), [], "the check deletes its staging geodatabase")

    def test_keeps_a_restore_copy_left_by_a_failed_load(self):
        kept = os.path.join(self.tmp, ps.STAGING_PREFIX + "20260101_000000_abcdef.gdb")
        os.makedirs(kept)
        self.run_check(FakeArcpy())
        self.assertEqual(self.staging_folders(), [os.path.basename(kept)])

    def test_turns_log_history_off(self):
        arcpy = FakeArcpy()
        self.run_check(arcpy)
        self.assertFalse(arcpy.log_history)

    def test_refused_while_a_load_is_running(self):
        with ps.RunLock(self.tmp):
            self.assertRaises(ps.LockError, self.run_check, FakeArcpy())

    def test_geometry_check_failure_fails_the_check_and_deletes_its_staging(self):
        self.assertRaises(RuntimeError, self.run_check, FakeArcpy(fail_check_geometry=True))
        self.assertEqual(self.staging_folders(), [])

    def test_invalid_sample_geometry_fails_the_check_and_deletes_its_staging(self):
        self.assertRaises(ps.SyncError, self.run_check, FakeArcpy(bad_geometries=1))
        self.assertEqual(self.staging_folders(), [])

    def test_staging_failure_fails_the_check(self):
        arcpy = FakeArcpy(rows=existing_rows(2), fail_create_gdb=True)
        self.assertRaises(RuntimeError, self.run_check, arcpy)
        self.assertEqual(len(arcpy.rows), 2)

    def test_expected_sample_position_matches_independent_albers_maths(self):
        x, y = bc_albers(*ps.SAMPLE_LON_LAT)
        self.assertAlmostEqual(x, ps.SAMPLE_EXPECTED_3005[0], delta=1.0)
        self.assertAlmostEqual(y, ps.SAMPLE_EXPECTED_3005[1], delta=1.0)

    def test_dropped_spatial_reference_fails_the_check(self):
        arcpy = FakeArcpy(drops_spatial_reference=True)
        try:
            self.run_check(arcpy)
            self.fail("expected SyncError")
        except ps.SyncError as e:
            self.assertIn("AsShape", str(e))
        self.assertNotIn("CreateFileGDB", arcpy.calls)

    def test_misplaced_sample_point_fails_the_check(self):
        original = fake_arcpy.bc_albers
        fake_arcpy.bc_albers = lambda lon, lat: tuple(v + 500.0 for v in original(lon, lat))
        try:
            try:
                self.run_check(FakeArcpy())
                self.fail("expected SyncError")
            except ps.SyncError as e:
                self.assertIn("707 m from where it belongs", str(e))
        finally:
            fake_arcpy.bc_albers = original

    def test_position_is_not_checked_for_a_target_in_another_projection(self):
        self.run_check(FakeArcpy(wkid=3157))  # the fake leaves coordinates unprojected; no error

    def test_sample_feature_has_every_field_and_starts_at_the_sample_point(self):
        rows = ps.sample_rows(2026)
        self.assertEqual(len(rows), 1)
        self.assertEqual([name for name in ps.FIELD_NAMES if rows[0][name] is None], [])
        self.assertEqual(tuple(rows[0][ps.GEOMETRY_KEY]["rings"][0][0]), ps.SAMPLE_LON_LAT)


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
