package ca.bc.gov.nrs.wfprev.db;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertNull;
import static org.junit.jupiter.api.Assertions.assertTrue;

import java.nio.file.Files;
import java.nio.file.Path;
import java.sql.Connection;
import java.sql.DriverManager;
import java.sql.ResultSet;
import java.sql.Statement;
import java.util.HashSet;
import java.util.Set;
import java.util.UUID;

import org.junit.jupiter.api.BeforeAll;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;
import org.testcontainers.containers.PostgreSQLContainer;
import org.testcontainers.junit.jupiter.Container;
import org.testcontainers.junit.jupiter.Testcontainers;
import org.testcontainers.utility.DockerImageName;

/**
 * The prevention layer view, wfprev.project_activity_svw (changeset 01_05_00_00), publishes:
 * - ACTIVE (In Progress) activities in the current or a future fiscal year;
 * - COMPLETED activities from any fiscal year;
 * each with its latest boundary. Activities without a boundary, and every other status
 * (PLANNED, CANCELLED, DEFERRED), are left out.
 *
 * Runs the shipped scripts in changelog order (01_05_00_00 view, 01_05_00_01 change log
 * table, 01_05_00_02 change view) against PostGIS.
 */
@Testcontainers
class ProjectActivitySvwFilterTest {

    private static final Path VIEW_SQL = Path.of(
            "../../db/scripts/01_05_00/00/ddl/WFPREV.ddl.create.project_activity_svw.sql");
    private static final Path CHANGE_LOG_TABLE_SQL = Path.of(
            "../../db/scripts/01_05_00/01/ddl/WFPREV.ddl.prevention_layer_change_log.sql");
    private static final Path CHANGE_VIEW_SQL = Path.of(
            "../../db/scripts/01_05_00/02/ddl/WFPREV.ddl.create.project_activity_change_svw.sql");

    private static final String SQUARE =
            "ST_GeomFromText('MULTIPOLYGON(((-123.37 48.42,-123.36 48.42,-123.36 48.43,-123.37 48.43,-123.37 48.42)))', 4326)";

    @Container
    static final PostgreSQLContainer<?> POSTGRES = new PostgreSQLContainer<>(
            DockerImageName.parse("postgis/postgis:17-3.6").asCompatibleSubstituteFor("postgres"))
            .withDatabaseName("wfprev")
            .withUsername("wfprev")
            .withPassword("password");

    private static Connection connection;
    private static int currentFiscalYear;

    @BeforeAll
    static void setUp() throws Exception {
        connection = DriverManager.getConnection(
                POSTGRES.getJdbcUrl(), POSTGRES.getUsername(), POSTGRES.getPassword());

        try (Statement st = connection.createStatement()) {
            st.execute("""
                    CREATE SCHEMA IF NOT EXISTS wfprev;

                    CREATE TABLE wfprev.project_type_code (
                      project_type_code VARCHAR(10) PRIMARY KEY,
                      description       VARCHAR(200)
                    );
                    CREATE TABLE wfprev.objective_type_code (
                      objective_type_code VARCHAR(10) PRIMARY KEY,
                      description         VARCHAR(200)
                    );
                    CREATE TABLE wfprev.activity_status_code (
                      activity_status_code VARCHAR(10) PRIMARY KEY,
                      description          VARCHAR(200)
                    );
                    CREATE TABLE wfprev.project (
                      project_guid                  UUID PRIMARY KEY,
                      project_number                NUMERIC(10,0),
                      project_type_code             VARCHAR(10) REFERENCES wfprev.project_type_code,
                      primary_objective_type_code   VARCHAR(10),
                      secondary_objective_type_code VARCHAR(10),
                      results_project_code          VARCHAR(25)
                    );
                    CREATE TABLE wfprev.project_plan_fiscal (
                      project_plan_fiscal_guid UUID PRIMARY KEY,
                      project_guid             UUID NOT NULL REFERENCES wfprev.project,
                      fiscal_year              NUMERIC(4,0),
                      project_fiscal_name      VARCHAR(300)
                    );
                    CREATE TABLE wfprev.activity (
                      activity_guid               UUID PRIMARY KEY,
                      project_plan_fiscal_guid    UUID NOT NULL REFERENCES wfprev.project_plan_fiscal,
                      activity_name               VARCHAR(4000),
                      activity_status_code        VARCHAR(10) REFERENCES wfprev.activity_status_code,
                      activity_start_date         DATE,
                      activity_end_date           DATE,
                      completed_area_ha           NUMERIC(15,4),
                      outstanding_obligations_ind BOOLEAN
                    );
                    CREATE TABLE wfprev.activity_boundary (
                      activity_boundary_guid UUID PRIMARY KEY,
                      activity_guid          UUID NOT NULL REFERENCES wfprev.activity,
                      system_start_timestamp TIMESTAMP,
                      geometry               geometry(MultiPolygon, 4326)
                    );

                    INSERT INTO wfprev.project_type_code VALUES ('FUEL_MGMT', 'Fuel Management');
                    INSERT INTO wfprev.activity_status_code VALUES
                      ('PLANNED', 'Planned'), ('ACTIVE', 'In Progress'), ('COMPLETED', 'Completed'),
                      ('CANCELLED', 'Cancelled'), ('DEFERRED', 'Deferred');
                    """);

            st.execute(Files.readString(VIEW_SQL));
            st.execute(Files.readString(CHANGE_LOG_TABLE_SQL));
            st.execute(Files.readString(CHANGE_VIEW_SQL));

            try (ResultSet rs = st.executeQuery(
                    "SELECT EXTRACT(YEAR FROM CURRENT_DATE - INTERVAL '3 months')::int")) {
                rs.next();
                currentFiscalYear = rs.getInt(1);
            }
        }
    }

    @BeforeEach
    void reset() throws Exception {
        execute("""
                DELETE FROM wfprev.prevention_layer_change_log;
                DELETE FROM wfprev.activity_boundary;
                DELETE FROM wfprev.activity;
                DELETE FROM wfprev.project_plan_fiscal;
                DELETE FROM wfprev.project;
                """);
    }

    @Test
    void activeIsPublishedForTheCurrentAndFutureFiscalYearsOnly() throws Exception {
        UUID project = insertProject();
        UUID activeNow = insertActivity(project, currentFiscalYear, "ACTIVE", 1);
        UUID activeNext = insertActivity(project, currentFiscalYear + 1, "ACTIVE", 1);
        insertActivity(project, currentFiscalYear - 1, "ACTIVE", 1);

        assertEquals(Set.of(activeNow, activeNext), publishedActivities());
    }

    @Test
    void completedIsPublishedForEveryFiscalYear() throws Exception {
        UUID project = insertProject();
        UUID completedLongAgo = insertActivity(project, currentFiscalYear - 5, "COMPLETED", 1);
        UUID completedLastYear = insertActivity(project, currentFiscalYear - 1, "COMPLETED", 1);
        UUID completedNow = insertActivity(project, currentFiscalYear, "COMPLETED", 1);

        assertEquals(Set.of(completedLongAgo, completedLastYear, completedNow), publishedActivities());
    }

    @Test
    void otherStatusesAreNotPublished() throws Exception {
        UUID project = insertProject();
        insertActivity(project, currentFiscalYear, "PLANNED", 1);
        insertActivity(project, currentFiscalYear, "CANCELLED", 1);
        insertActivity(project, currentFiscalYear, "DEFERRED", 1);

        assertTrue(publishedActivities().isEmpty(), "only ACTIVE and COMPLETED are published");
    }

    @Test
    void activitiesWithoutABoundaryAreNotPublished() throws Exception {
        UUID project = insertProject();
        insertActivity(project, currentFiscalYear, "ACTIVE", 0);
        insertActivity(project, currentFiscalYear - 3, "COMPLETED", 0);

        assertTrue(publishedActivities().isEmpty(), "an activity needs a boundary to be published");
    }

    @Test
    void onlyTheLatestBoundaryIsPublished() throws Exception {
        UUID project = insertProject();
        insertActivity(project, currentFiscalYear, "ACTIVE", 3);

        assertEquals(1, count("SELECT count(*) FROM wfprev.project_activity_svw"));
    }

    @Test
    void changeViewReturnsADeleteMarkerForAProjectWithNothingPublished() throws Exception {
        UUID published = insertProject();
        UUID activity = insertActivity(published, currentFiscalYear - 4, "COMPLETED", 1);
        UUID nothingPublished = insertProject();
        insertActivity(nothingPublished, currentFiscalYear - 1, "ACTIVE", 1);
        execute("INSERT INTO wfprev.prevention_layer_change_log (project_guid, last_updated) VALUES "
                + "('" + published + "', now()), ('" + nothingPublished + "', now())");

        try (Statement st = connection.createStatement();
             ResultSet rs = st.executeQuery(
                     "SELECT project_guid, activity_guid FROM wfprev.project_activity_change_svw")) {
            int rows = 0;
            while (rs.next()) {
                rows++;
                UUID projectGuid = rs.getObject("project_guid", UUID.class);
                UUID activityGuid = rs.getObject("activity_guid", UUID.class);
                if (projectGuid.equals(published)) {
                    assertEquals(activity, activityGuid);
                } else {
                    assertEquals(nothingPublished, projectGuid);
                    assertNull(activityGuid, "a project with nothing published comes back as a delete marker");
                }
            }
            assertEquals(2, rows);
        }
    }

    private UUID insertProject() throws Exception {
        UUID project = UUID.randomUUID();
        execute("INSERT INTO wfprev.project (project_guid, project_number, project_type_code) VALUES ('"
                + project + "', 1, 'FUEL_MGMT')");
        return project;
    }

    private UUID insertActivity(UUID project, int fiscalYear, String status, int boundaries) throws Exception {
        UUID fiscal = UUID.randomUUID();
        UUID activity = UUID.randomUUID();
        execute("INSERT INTO wfprev.project_plan_fiscal (project_plan_fiscal_guid, project_guid, fiscal_year) VALUES ('"
                + fiscal + "', '" + project + "', " + fiscalYear + ")");
        execute("INSERT INTO wfprev.activity (activity_guid, project_plan_fiscal_guid, activity_status_code) VALUES ('"
                + activity + "', '" + fiscal + "', '" + status + "')");
        for (int i = 0; i < boundaries; i++) {
            execute("INSERT INTO wfprev.activity_boundary (activity_boundary_guid, activity_guid, system_start_timestamp, geometry) "
                    + "VALUES ('" + UUID.randomUUID() + "', '" + activity + "', now() - interval '" + i + " day', " + SQUARE + ")");
        }
        return activity;
    }

    private Set<UUID> publishedActivities() throws Exception {
        Set<UUID> activities = new HashSet<>();
        try (Statement st = connection.createStatement();
             ResultSet rs = st.executeQuery("SELECT activity_guid FROM wfprev.project_activity_svw")) {
            while (rs.next()) {
                activities.add(rs.getObject(1, UUID.class));
            }
        }
        return activities;
    }

    private int count(String sql) throws Exception {
        try (Statement st = connection.createStatement(); ResultSet rs = st.executeQuery(sql)) {
            rs.next();
            return rs.getInt(1);
        }
    }

    private void execute(String sql) throws Exception {
        try (Statement st = connection.createStatement()) {
            st.execute(sql);
        }
    }
}
