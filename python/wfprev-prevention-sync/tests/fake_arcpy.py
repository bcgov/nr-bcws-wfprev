# -*- coding: utf-8 -*-
"""A small stand-in for arcpy, enough to test prevention_sync's load logic
without ArcGIS. It models the target feature class, staging file geodatabases
(as real folders, so the script's folder cleanup works), and the tools the
script calls. Every tool call is recorded in `calls`, so tests can check the
order. Failure switches simulate ArcGIS errors at each step. It does not
project geometry: it records the spatial reference and transformation used."""
import os
import re
import shutil


class FakeField(object):
    def __init__(self, name, type_, length=None):
        self.name = name
        self.type = type_
        self.length = length


class FakeSpatialReference(object):
    def __init__(self, code, name=None):
        self.factoryCode = code
        self.name = name or "WKID %s" % code


class FakePoint(object):
    def __init__(self, x, y):
        self.X = x
        self.Y = y


class FakeGeometry(object):
    def __init__(self, esri_json, spatial_reference, transformation=None):
        self.esri_json = esri_json
        self.spatialReference = spatial_reference
        self.transformation = transformation

    @property
    def firstPoint(self):
        x, y = self.esri_json["rings"][0][0]
        return FakePoint(x, y)

    def projectAs(self, spatial_reference, transformation=None):
        return FakeGeometry(self.esri_json, spatial_reference, transformation)


class _Describe(object):
    pass


class _Result(object):
    def __init__(self, value):
        self.value = value

    def getOutput(self, index):
        return str(self.value)


def default_fields():
    fields = [FakeField("OBJECTID", "OID"), FakeField("Shape", "Geometry")]
    types = [
        ("PROJECT_GUID", "Guid", 38), ("PROJECT_NUMBER", "Integer", None),
        ("PROJECT_TYPE_CODE", "String", 10), ("PROJECT_TYPE_DESC", "String", 200),
        ("PRIMARY_OBJECTIVE_TYPE_CODE", "String", 10), ("PRIMARY_OBJECTIVE_TYPE_DESC", "String", 200),
        ("SECONDARY_OBJECTIVE_TYPE_CODE", "String", 10), ("SECONDARY_OBJECTIVE_TYPE_DESC", "String", 200),
        ("RESULTS_PROJECT_CODE", "String", 25), ("PROJECT_PLAN_FISCAL_GUID", "Guid", 38),
        ("FISCAL_YEAR", "SmallInteger", None), ("PROJECT_FISCAL_NAME", "String", 300),
        ("ACTIVITY_GUID", "Guid", 38), ("ACTIVITY_NAME", "String", 4000),
        ("ACTIVITY_STATUS_CODE", "String", 10), ("ACTIVITY_STATUS_DESC", "String", 200),
        ("ACTIVITY_START_DATE", "Date", None), ("ACTIVITY_END_DATE", "Date", None),
        ("COMPLETED_AREA_HA", "Double", None), ("OUTSTANDING_OBLIGATIONS_IND", "Integer", None),
    ]
    for name, type_, length in types:
        fields.append(FakeField(name, type_, length))
    fields.append(FakeField("Shape.STArea()", "Double"))
    fields.append(FakeField("Shape.STLength()", "Double"))
    return fields


class _Table(object):
    def __init__(self, fields, spatial_reference, shape_type="Polygon", versioned=False, rows=None):
        self.fields = fields
        self.spatial_reference = spatial_reference
        self.shape_type = shape_type
        self.versioned = versioned
        self.rows = rows if rows is not None else []


class FakeArcpy(object):
    TARGET = "Database Connections\\TEST.sde\\sde.FMLOADER.TEST_FC"

    def __init__(self, rows=None, fields=None, versioned=False, shape_type="Polygon", wkid=3005,
                 fail_on_staging_insert=None, fail_truncate=False, fail_append=False, append_drops=0):
        self.tables = {self.TARGET: _Table(fields if fields is not None else default_fields(),
                                           FakeSpatialReference(wkid), shape_type, versioned,
                                           rows if rows is not None else [])}
        self.gdbs = set()
        self.calls = []
        self.fail_on_staging_insert = fail_on_staging_insert  # raise on the n-th staging insert (1-based)
        self.fail_truncate = fail_truncate
        self.fail_append = fail_append
        self.append_drops = append_drops  # rows Append silently loses
        self.staging_inserts = 0
        self.da = _FakeDa(self)

    @property
    def rows(self):
        return self.tables[self.TARGET].rows

    # describing --------------------------------------------------------------
    def Exists(self, path):
        return path in self.tables or path in self.gdbs

    def Describe(self, path):
        d = _Describe()
        table = self.tables.get(path)
        if table is None:
            d.dataType = "Workspace" if path in self.gdbs else "Folder"
            return d
        d.dataType = "FeatureClass"
        d.shapeType = table.shape_type
        d.spatialReference = table.spatial_reference
        d.isVersioned = table.versioned
        return d

    def ListFields(self, path):
        return list(self.tables[path].fields)

    def SpatialReference(self, code):
        return FakeSpatialReference(code)

    def AsShape(self, obj, esri_json=False):
        assert esri_json, "prevention_sync must pass Esri JSON"
        return FakeGeometry(obj, FakeSpatialReference(obj["spatialReference"]["wkid"]))

    def AddFieldDelimiters(self, datasource, field):
        return field

    def GetCount_management(self, path):
        return _Result(len(self.tables[path].rows))

    # tools -----------------------------------------------------------------
    def CreateFileGDB_management(self, folder, name):
        self.calls.append("CreateFileGDB")
        path = os.path.join(folder, name)
        os.makedirs(path)  # a real folder, so the script's cleanup can find it
        self.gdbs.add(path)

    def CreateFeatureclass_management(self, out_path, out_name, geometry_type, template, has_m, has_z,
                                      spatial_reference):
        self.calls.append("CreateFeatureclass")
        assert out_path in self.gdbs, out_path
        assert geometry_type == "POLYGON"
        source = self.tables[template]
        self.tables[os.path.join(out_path, out_name)] = _Table(list(source.fields), spatial_reference)

    def TruncateTable_management(self, path):
        self.calls.append("TruncateTable")
        if self.tables[path].versioned:
            raise RuntimeError("ERROR 000594: versioned data is not supported")
        if self.fail_truncate:
            raise RuntimeError("Cannot acquire a schema lock")
        del self.tables[path].rows[:]

    def Append_management(self, inputs, target, schema_type):
        self.calls.append("Append")
        assert schema_type == "NO_TEST"
        if self.fail_append:
            raise RuntimeError("ERROR 999999: simulated Append failure")
        for source in inputs:
            rows = self.tables[source].rows
            self.tables[target].rows.extend(dict(r) for r in rows[:len(rows) - self.append_drops])

    def Delete_management(self, path):
        self.calls.append("Delete")
        for table in [t for t in self.tables if t.startswith(path + os.sep)]:
            del self.tables[table]
        self.gdbs.discard(path)
        if os.path.isdir(path):
            shutil.rmtree(path)


class _FakeDa(object):
    def __init__(self, arcpy):
        self.arcpy = arcpy

    def SearchCursor(self, path, fields, where_clause=None):
        rows = self.arcpy.tables[path].rows
        if where_clause:
            match = re.match(r"^(\w+) >= (\d+)$", where_clause)
            assert match, where_clause
            field, minimum = match.group(1), int(match.group(2))
            rows = [r for r in rows if r.get(field) is not None and r[field] >= minimum]
        return _ListCursor([[r.get(f) for f in fields] for r in rows])

    def InsertCursor(self, path, fields):
        assert path != FakeArcpy.TARGET, "the target must only be loaded through Append"
        return _FakeInsertCursor(self.arcpy, self.arcpy.tables[path], fields)


class _ListCursor(object):
    def __init__(self, rows):
        self._rows = rows

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def __iter__(self):
        return iter(self._rows)


class _FakeInsertCursor(object):
    def __init__(self, arcpy, table, fields):
        self.arcpy = arcpy
        self.table = table
        self.fields = fields

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def insertRow(self, values):
        self.arcpy.staging_inserts += 1
        if self.arcpy.fail_on_staging_insert and self.arcpy.staging_inserts == self.arcpy.fail_on_staging_insert:
            raise RuntimeError("simulated insert failure")
        assert len(values) == len(self.fields)
        self.table.rows.append(dict(zip(self.fields, values)))
