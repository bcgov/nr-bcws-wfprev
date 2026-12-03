# -*- coding: utf-8 -*-
"""A small stand-in for arcpy, enough to test prevention_sync's load logic
without ArcGIS. It models the target feature class, staging file geodatabases
(as real folders, so the script's folder cleanup works), and the tools the
script calls. Every tool call is recorded in `calls`, so tests can check the
order. Failure switches simulate ArcGIS errors at each step, and CheckGeometry
can be told to report bad shapes. projectAs from
WGS 84 to BC Albers uses the real Albers formula (no datum shift), so --check's
position test is checked against independent maths; a geometry without a
spatial reference comes back unprojected, the failure the script guards against."""
import math
import os
import re
import shutil


def bc_albers(lon, lat):
    """EPSG:3005 NAD83 / BC Albers on GRS80 (Snyder, Map Projections, 14-3 to 14-12)."""
    a, f = 6378137.0, 1 / 298.257222101
    e2 = 2 * f - f * f
    e = math.sqrt(e2)
    lat0, lat1, lat2, lon0 = [math.radians(v) for v in (45.0, 50.0, 58.5, -126.0)]

    def q(p):
        s = math.sin(p)
        return (1 - e2) * (s / (1 - e2 * s * s) - math.log((1 - e * s) / (1 + e * s)) / (2 * e))

    def m(p):
        s = math.sin(p)
        return math.cos(p) / math.sqrt(1 - e2 * s * s)

    n = (m(lat1) ** 2 - m(lat2) ** 2) / (q(lat2) - q(lat1))
    c = m(lat1) ** 2 + n * q(lat1)
    rho0 = a * math.sqrt(c - n * q(lat0)) / n
    rho = a * math.sqrt(c - n * q(math.radians(lat))) / n
    theta = n * (math.radians(lon) - lon0)
    return 1000000.0 + rho * math.sin(theta), rho0 - rho * math.cos(theta)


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
        source = getattr(self.spatialReference, "factoryCode", None)
        esri_json = self.esri_json
        if source == 4326 and spatial_reference.factoryCode == 3005:
            esri_json = dict(esri_json, rings=[[list(bc_albers(x, y)) for x, y in ring]
                                               for ring in esri_json["rings"]])
        return FakeGeometry(esri_json, spatial_reference, transformation)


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
                 fail_on_staging_insert=None, fail_truncate=False, fail_append=False, append_drops=0,
                 drops_spatial_reference=False, fail_create_gdb=False, bad_geometries=0,
                 fail_check_geometry=False, fail_delete=False):
        self.tables = {self.TARGET: _Table(fields if fields is not None else default_fields(),
                                           FakeSpatialReference(wkid), shape_type, versioned,
                                           rows if rows is not None else [])}
        self.gdbs = set()
        self.calls = []
        self.fail_on_staging_insert = fail_on_staging_insert  # raise on the n-th staging insert (1-based)
        self.fail_truncate = fail_truncate
        self.fail_append = fail_append  # True, or the error message to raise
        self.append_drops = append_drops  # rows Append silently loses
        self.drops_spatial_reference = drops_spatial_reference  # AsShape ignores the JSON's spatialReference
        self.fail_create_gdb = fail_create_gdb
        self.bad_geometries = bad_geometries  # CheckGeometry reports the first n staged features
        self.fail_check_geometry = fail_check_geometry
        self.fail_delete = fail_delete  # Delete_management raises (simulates a locked GDB)
        self.log_history = True
        self.staging_inserts = 0
        self.da = _FakeDa(self)

    def SetLogHistory(self, enabled):
        self.log_history = enabled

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
        if self.drops_spatial_reference:
            return FakeGeometry(obj, None)
        return FakeGeometry(obj, FakeSpatialReference(obj["spatialReference"]["wkid"]))

    def AddFieldDelimiters(self, datasource, field):
        return field

    def GetCount_management(self, path):
        return _Result(len(self.tables[path].rows))

    # tools -----------------------------------------------------------------
    def CreateFileGDB_management(self, folder, name):
        self.calls.append("CreateFileGDB")
        if self.fail_create_gdb:
            raise RuntimeError("ERROR 000732: simulated CreateFileGDB failure")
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
            raise RuntimeError("ERROR 999999: simulated Append failure" if self.fail_append is True
                               else self.fail_append)
        for source in inputs:
            rows = self.tables[source].rows
            self.tables[target].rows.extend(dict(r) for r in rows[:len(rows) - self.append_drops])

    def CheckGeometry_management(self, in_features, out_table):
        """Writes one problem row per bad feature, like the real tool's output table
        (CLASS, FEATURE_ID = the feature's ObjectID, PROBLEM)."""
        self.calls.append("CheckGeometry")
        if self.fail_check_geometry:
            raise RuntimeError("ERROR 000229: simulated CheckGeometry failure")
        rows = self.tables[in_features].rows
        problems = [{"CLASS": in_features, "FEATURE_ID": oid, "PROBLEM": u"self intersections"}
                    for oid in range(1, min(self.bad_geometries, len(rows)) + 1)]
        self.tables[out_table] = _Table([], None, rows=problems)

    def Delete_management(self, path):
        self.calls.append("Delete")
        if self.fail_delete:
            raise RuntimeError("ERROR 000601: Cannot delete %s. May be locked by another application." % path)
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
        # ObjectIDs are 1-based positions; a where clause isn't combined with OID@ here.
        return _ListCursor([[(i + 1) if f == "OID@" else r.get(f) for f in fields] for i, r in enumerate(rows)])

    def InsertCursor(self, path, fields):
        assert path != FakeArcpy.TARGET, "the target must only be loaded through Append"
        return _FakeInsertCursor(self.arcpy, self.arcpy.tables[path], fields)

    def UpdateCursor(self, path, fields):
        assert path != FakeArcpy.TARGET, "the target must only be loaded through Append"
        return _FakeUpdateCursor(self.arcpy.tables[path], fields)


class _ListCursor(object):
    def __init__(self, rows):
        self._rows = rows

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def __iter__(self):
        return iter(self._rows)


class _FakeUpdateCursor(object):
    """Iterates rows (OID@ = 1-based position when the cursor opened); deleteRow
    removes the row last returned."""

    def __init__(self, table, fields):
        self.table = table
        self.fields = fields
        self._current = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def __iter__(self):
        for i, row in enumerate(list(self.table.rows)):
            self._current = row
            yield [(i + 1) if f == "OID@" else row.get(f) for f in self.fields]

    def deleteRow(self):
        self.table.rows.remove(self._current)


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
