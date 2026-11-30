# -*- coding: utf-8 -*-
"""A small stand-in for arcpy, enough to test prevention_sync's load logic
without ArcGIS. It enforces the rules the script relies on:
- update and insert cursors only inside an edit session;
- stopEditing(False) discards everything since startEditing.
It does not project geometry; it records the spatial reference and the
transformation each geometry was projected with."""
import copy
import re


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


def default_fields():
    fields = [FakeField("OBJECTID", "OID"), FakeField("Shape", "Geometry")]
    types = {
        "PROJECT_GUID": ("Guid", 38), "PROJECT_NUMBER": ("Integer", None),
        "PROJECT_TYPE_CODE": ("String", 10), "PROJECT_TYPE_DESC": ("String", 200),
        "PRIMARY_OBJECTIVE_TYPE_CODE": ("String", 10), "PRIMARY_OBJECTIVE_TYPE_DESC": ("String", 200),
        "SECONDARY_OBJECTIVE_TYPE_CODE": ("String", 10), "SECONDARY_OBJECTIVE_TYPE_DESC": ("String", 200),
        "RESULTS_PROJECT_CODE": ("String", 25), "PROJECT_PLAN_FISCAL_GUID": ("Guid", 38),
        "FISCAL_YEAR": ("SmallInteger", None), "PROJECT_FISCAL_NAME": ("String", 300),
        "ACTIVITY_GUID": ("Guid", 38), "ACTIVITY_NAME": ("String", 4000),
        "ACTIVITY_STATUS_CODE": ("String", 10), "ACTIVITY_STATUS_DESC": ("String", 200),
        "ACTIVITY_START_DATE": ("Date", None), "ACTIVITY_END_DATE": ("Date", None),
        "COMPLETED_AREA_HA": ("Double", None), "OUTSTANDING_OBLIGATIONS_IND": ("Integer", None),
    }
    for name, (type_, length) in types.items():
        fields.append(FakeField(name, type_, length))
    fields.append(FakeField("Shape.STArea()", "Double"))
    fields.append(FakeField("Shape.STLength()", "Double"))
    return fields


class FakeArcpy(object):
    WORKSPACE = "Database Connections\\TEST.sde"
    TARGET = WORKSPACE + "\\sde.FMLOADER.TEST_FC"

    def __init__(self, rows=None, fields=None, versioned=False, shape_type="Polygon", wkid=3005,
                 fail_on_insert=None):
        self.rows = rows if rows is not None else []
        self.fields = fields if fields is not None else default_fields()
        self.versioned = versioned
        self.shape_type = shape_type
        self.wkid = wkid
        self.fail_on_insert = fail_on_insert  # raise on the n-th insert (1-based)
        self.editing = False
        self.edit_calls = []
        self.inserts = 0
        self.da = _FakeDa(self)

    # arcpy functions -------------------------------------------------------
    def Exists(self, path):
        return path in (self.TARGET, self.WORKSPACE)

    def Describe(self, path):
        d = _Describe()
        if path == self.WORKSPACE:
            d.dataType = "Workspace"
        elif path == self.TARGET:
            d.dataType = "FeatureClass"
            d.shapeType = self.shape_type
            d.spatialReference = FakeSpatialReference(self.wkid)
            d.isVersioned = self.versioned
        else:
            d.dataType = "Folder"
        return d

    def ListFields(self, path):
        return list(self.fields)

    def SpatialReference(self, code):
        return FakeSpatialReference(code)

    def AsShape(self, obj, esri_json=False):
        assert esri_json, "prevention_sync must pass Esri JSON"
        return FakeGeometry(obj, FakeSpatialReference(obj["spatialReference"]["wkid"]))

    def AddFieldDelimiters(self, datasource, field):
        return field


class _FakeDa(object):
    def __init__(self, arcpy):
        self.arcpy = arcpy

    def Editor(self, workspace):
        assert workspace == FakeArcpy.WORKSPACE, workspace
        return _FakeEditor(self.arcpy)

    def SearchCursor(self, path, fields, where_clause=None):
        rows = self.arcpy.rows
        if where_clause:
            match = re.match(r"^(\w+) >= (\d+)$", where_clause)
            assert match, where_clause
            field, minimum = match.group(1), int(match.group(2))
            rows = [r for r in rows if r.get(field) is not None and r[field] >= minimum]
        return _ListCursor([[r.get(f) for f in fields] for r in rows])

    def UpdateCursor(self, path, fields, where_clause=None):
        assert self.arcpy.editing, "UpdateCursor outside an edit session"
        return _FakeUpdateCursor(self.arcpy)

    def InsertCursor(self, path, fields):
        assert self.arcpy.editing, "InsertCursor outside an edit session"
        return _FakeInsertCursor(self.arcpy, fields)


class _FakeEditor(object):
    def __init__(self, arcpy):
        self.arcpy = arcpy
        self.snapshot = None

    def startEditing(self, with_undo=True, multiuser_mode=True):
        self.arcpy.edit_calls.append(("startEditing", with_undo, multiuser_mode))
        self.snapshot = copy.deepcopy(self.arcpy.rows)
        self.arcpy.editing = True

    def startOperation(self):
        self.arcpy.edit_calls.append(("startOperation",))

    def stopOperation(self):
        self.arcpy.edit_calls.append(("stopOperation",))

    def abortOperation(self):
        self.arcpy.edit_calls.append(("abortOperation",))

    def stopEditing(self, save_changes):
        self.arcpy.edit_calls.append(("stopEditing", save_changes))
        if not save_changes:
            self.arcpy.rows[:] = self.snapshot
        self.arcpy.editing = False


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
    def __init__(self, arcpy):
        self.arcpy = arcpy
        self._current = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def __iter__(self):
        for row in list(self.arcpy.rows):
            self._current = row
            yield [id(row)]

    def deleteRow(self):
        self.arcpy.rows.remove(self._current)


class _FakeInsertCursor(object):
    def __init__(self, arcpy, fields):
        self.arcpy = arcpy
        self.fields = fields

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def insertRow(self, values):
        self.arcpy.inserts += 1
        if self.arcpy.fail_on_insert and self.arcpy.inserts == self.arcpy.fail_on_insert:
            raise RuntimeError("simulated insert failure")
        assert len(values) == len(self.fields)
        row = dict(zip(self.fields, values))
        self.arcpy.rows.append(row)
