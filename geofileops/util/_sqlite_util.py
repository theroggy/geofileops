"""Module containing utilities regarding sqlite/spatialite files."""

import enum
import logging
import pprint
import shutil
import sqlite3
import warnings
from collections.abc import Iterable
from datetime import date, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, Union, get_args

import shapely
from pygeoops import GeometryType
from pyproj import CRS, Transformer
from shapely.geometry import box

import geofileops as gfo
from geofileops.helpers._options import ConfigOptions
from geofileops.util import _sqlite_userdefined
from geofileops.util._general_util import MissingRuntimeDependencyError

if TYPE_CHECKING:  # pragma: no cover
    import os

logger = logging.getLogger(__name__)


class EmptyResultError(Exception):
    """Exception raised when the SQL statement disn't return any rows.

    Attributes:
        message (str): Exception message
    """

    def __init__(self, message: str) -> None:
        self.message = message
        super().__init__(self.message)


def spatialite_version_info() -> dict[str, str]:
    """Returns the versions of the spatialite modules.

    Versions returned: spatialite_version, geos_version.

    Raises:
        RuntimeError: if a runtime dependency is not available.

    Returns:
        Dict[str, str]: a dict with the version of the runtime dependencies.
    """
    test_path = Path(__file__).resolve().parent / "test.gpkg"
    conn = sqlite3.connect(test_path)
    try:
        load_spatialite(conn, enable_gpkg_mode=False)

        sql = "SELECT spatialite_version(), geos_version()"
        spatialite_version, geos_version = conn.execute(sql).fetchone()

    except MissingRuntimeDependencyError:  # pragma: no cover
        conn.rollback()
        raise
    except Exception as ex:  # pragma: no cover
        conn.rollback()
        raise RuntimeError(f"Error {ex} executing {sql}") from ex
    finally:
        conn.close()
        conn = None

    if not spatialite_version:  # pragma: no cover
        warnings.warn(
            "empty sqlite3 spatialite version: probably a geofileops dependency was "
            "not installed correctly: check the installation instructions in the "
            "geofileops docs.",
            stacklevel=1,
        )
    if not geos_version:  # pragma: no cover
        warnings.warn(
            "empty sqlite3 spatialite GEOS version: probably a geofileops dependency "
            "was not installed correctly: check the installation instructions in the "
            "geofileops docs.",
            stacklevel=1,
        )

    versions = {
        "spatialite_version": spatialite_version,
        "geos_version": geos_version,
    }

    return versions


class SqliteProfile(enum.Enum):
    DEFAULT = 0
    SPEED = 1


def add_gpkg_ogr_contents(
    database: Union[str, "os.PathLike[Any]", sqlite3.Connection],
    layer: str | None,
    force_update: bool = False,
) -> None:
    """Add a layer to the gpkg_ogr_contents table in a geopackage.

    If the table doesn't exist yet, it will be created.

    Args:
        database (Any): the database to add the gpkg_ogr_contents to. This can be a path
            to a file or an sqlite3.Connection object. If it is a connection, it does
            not need to have spatialite loaded and it won't be closed when returning.
        layer (str): the name of the layer to add to the gpkg_ogr_contents table.
            If None, only the table will be created.
        force_update (bool, optional): True to update the data if the layer already
            exists. Defaults to False.

    Raises:
        RuntimeError: an error occured while creating the table.
    """
    if isinstance(database, sqlite3.Connection):
        # If a connection is passed, use it
        conn = database
    else:
        conn = sqlite3.connect(database)

    sql = None
    try:
        # Create gpkg_ogr_contents table if it doesn't exist yet
        sql = """
            CREATE TABLE IF NOT EXISTS gpkg_ogr_contents(
                table_name TEXT NOT NULL PRIMARY KEY,
                feature_count INTEGER DEFAULT 0
            );
        """
        conn.execute(sql)

        if layer is None:
            conn.commit()
            return

        # Create triggers to keep the feature count up to date
        sql = f"""
            CREATE TRIGGER IF NOT EXISTS "trigger_insert_feature_count_{layer}"
                AFTER INSERT ON "{layer}"
            BEGIN
                UPDATE gpkg_ogr_contents
                    SET feature_count = feature_count + 1
                WHERE lower(table_name) = lower('{layer}');
            END;
        """
        conn.execute(sql)
        sql = f"""
            CREATE TRIGGER IF NOT EXISTS "trigger_delete_feature_count_{layer}"
                AFTER DELETE ON "{layer}"
            BEGIN
                UPDATE gpkg_ogr_contents
                    SET feature_count = feature_count - 1
                WHERE lower(table_name) = lower('{layer}');
            END;
        """
        conn.execute(sql)

        # Check if the layer already exists in the gpkg_ogr_contents table
        sql = f"""
            SELECT * FROM gpkg_ogr_contents
             WHERE lower(table_name) = '{layer.lower()}';
        """
        conn.row_factory = sqlite3.Row
        cursor = conn.execute(sql)
        contents = cursor.fetchall()
        if len(contents) > 0:
            # Layer already exists, check if we need to update it
            if force_update:
                sql = f"""
                    UPDATE gpkg_ogr_contents
                       SET feature_count = (SELECT COUNT(*) FROM "{layer}")
                     WHERE lower(table_name) = '{layer.lower()}';
                """
                conn.execute(sql)
            else:
                # Layer already exists and we don't want to update it, so skip it
                return
        else:
            # Layer doesn't exist yet, so add it to the gpkg_ogr_contents table
            sql = f"""
                INSERT INTO gpkg_ogr_contents (table_name, feature_count)
                  VALUES ('{layer}', (SELECT COUNT(*) FROM "{layer}"));
            """
            conn.execute(sql)

        conn.commit()

    except Exception as ex:  # pragma: no cover
        conn.rollback()
        raise RuntimeError(f"Error executing {sql}") from ex
    finally:
        # If no existing connection was passed, close the connection
        if not isinstance(database, sqlite3.Connection):
            conn.close()
            conn = None


def connect(
    path: Union[Path, "os.PathLike[Any]"], use_spatialite: bool = True
) -> sqlite3.Connection:
    """Connect to an existing spatialite database file.

    Spatialite is loaded by default, and if the file is a geopackage, geopackage mode
    is enabled.

    Args:
        path (PathLike): the path to the database file.
        use_spatialite (bool, optional): True to load spatialite extension.
            Defaults to True.

    Raises:
        FileNotFoundError: if the database file doesn't exist.
        RuntimeError: an error occured while connecting to the database.

    Returns:
        sqlite3.Connection: the connection to the database.
    """
    if not Path(path).exists():
        raise FileNotFoundError(f"Database file not found: {path}")

    conn = sqlite3.connect(path, detect_types=sqlite3.PARSE_DECLTYPES, uri=True)

    try:
        if use_spatialite:
            load_spatialite(conn, enable_gpkg_mode=Path(path).suffix.lower() == ".gpkg")

    except Exception:  # pragma: no cover
        conn.close()
        conn = None
        raise

    return conn


def get_journal_mode(path: Union[Path, "os.PathLike[Any]"]) -> str:
    """Return the journal mode of an existing SQLite database file.

    Args:
        path (PathLike): the path to the database file.

    Returns:
        str: the journal mode (always uppercase).
    """
    conn = connect(path, use_spatialite=False)
    try:
        result = conn.execute("PRAGMA journal_mode;").fetchone()
        assert result is not None
        return str(result[0]).upper()
    finally:
        conn.close()


def set_journal_mode(
    path: Union[Path, "os.PathLike[Any]"],
    journal_mode: Literal["DELETE", "TRUNCATE", "PERSIST", "MEMORY", "WAL", "OFF"],
) -> str:
    """Set an existing SQLite database's journal mode and return the effective mode.

    SQLite may keep the existing mode if it cannot apply the requested one.

    Args:
        path (PathLike): the path to the database file.
        journal_mode (str): the requested journal mode (case insensitive).

    Returns:
        str: the effective journal mode after setting it (always uppercase).
    """
    valid_modes = get_args(set_journal_mode.__annotations__["journal_mode"])
    if journal_mode.upper() not in valid_modes:
        raise ValueError(
            f"Invalid journal mode: {journal_mode}. "
            f"Expected one of {', '.join(valid_modes)}."
        )

    conn = connect(path, use_spatialite=False)
    try:
        result = conn.execute(f"PRAGMA journal_mode={journal_mode};").fetchone()
        assert result is not None
        return str(result[0]).upper()
    finally:
        conn.close()


def create_new_spatialdb(
    path: Union[str, "os.PathLike[Any]"],
    crs_epsg: int | None = None,
    filetype: str | None = None,
) -> sqlite3.Connection:
    """Create a new spatialite database file and returns an open connection to it.

    Notes:
        - the bounds filled out in the gpkg_contents table will be the bounds of the crs

    Args:
        path (PathLike): the path the create the database file.
        crs_epsg (int, optional): crs to add to the crs reference layer.
            Defaults to None.
        filetype (str, optional): filetype of the spatial database to create. If
            specified, takes precendence over the suffix of the path. Possible values
            are "gpkg" and "sqlite". Defaults to None.

    Raises:
        ValueError: an invalid parameter value is passed.
        RuntimeError: an error occured while creating the database.

    Returns:
        sqlite3.Connection: the connection to the created database. Spatialite will be
            loaded on the connection.
    """
    # Check input parameters
    if filetype is not None:
        filetype = filetype.lower()
    else:
        suffix = Path(path).suffix.lower()
        if suffix == ".gpkg":
            filetype = "gpkg"
        elif suffix == ".sqlite":
            filetype = "sqlite"
        else:
            raise ValueError(
                f"Unsupported {suffix=} for {path=}, change suffix or specify filetype"
            )

    if crs_epsg is not None and not isinstance(crs_epsg, int):
        raise ValueError(f"Invalid {crs_epsg=}")

    # Connecting to non existing database file will create it...
    conn = sqlite3.connect(path)
    sql = None
    try:
        # Load spatialite extension. Enabling geopackage mode is only possible after the
        # typical GPKG metadata tables are created.
        load_spatialite(conn, enable_gpkg_mode=False)

        # Starting transaction manually for good performance, mainly needed on Windows.
        sql = "BEGIN TRANSACTION;"
        conn.execute(sql)

        if filetype == "gpkg":
            # Remark: this only works on the main database!
            sql = "SELECT gpkgCreateBaseTables();"
            conn.execute(sql)

            if crs_epsg is not None and crs_epsg not in [0, -1, 4326]:
                sql = f"SELECT gpkgInsertEpsgSRID({crs_epsg});"
                conn.execute(sql)

            # The GPKG created till now is of version 1.0. Apply some upgrades to
            # make it 1.4.

            # Upgrade GPKG from version 1.0 to 1.4.
            # Most changes are related to rtree index triggers, but they
            # are not applicable here as this is an empty database at this point.
            # The 1.3 changes are needed: remove following metadata triggers as they
            # gave issues in some circumstances.
            # https://github.com/opengeospatial/geopackage/pull/240
            triggers_to_remove = [
                "gpkg_metadata_md_scope_insert",
                "gpkg_metadata_md_scope_update",
                "gpkg_metadata_reference_reference_scope_insert",
                "gpkg_metadata_reference_reference_scope_update",
                "gpkg_metadata_reference_column_name_insert",
                "gpkg_metadata_reference_column_name_update",
                "gpkg_metadata_reference_row_id_value_insert",
                "gpkg_metadata_reference_row_id_value_update",
                "gpkg_metadata_reference_timestamp_insert",
                "gpkg_metadata_reference_timestamp_update",
            ]
            for trigger in triggers_to_remove:
                sql = f"DROP TRIGGER IF EXISTS {trigger};"
                conn.execute(sql)

            # Set GPKG version to 1.4
            sql = "PRAGMA application_id=1196444487;"
            conn.execute(sql)
            sql = "PRAGMA user_version=10400;"
            conn.execute(sql)

            # Now we can enable geopackage mode
            sql = "SELECT EnableGpkgMode();"
            conn.execute(sql)

        elif filetype == "sqlite":
            sql = "SELECT InitSpatialMetaData(1);"
            conn.execute(sql)
            if crs_epsg is not None and crs_epsg not in [0, -1, 4326]:
                sql = f"SELECT InsertEpsgSrid({crs_epsg});"
                conn.execute(sql)

        else:
            raise ValueError(f"Unsupported {filetype=}")

        conn.commit()

    except ValueError:
        conn.close()
        conn = None
        raise
    except Exception as ex:  # pragma: no cover
        conn.close()
        conn = None
        raise RuntimeError(f"Error creating spatial db {path} executing {sql}") from ex

    return conn


def get_column_types(database: Path, table: str) -> dict[str, str]:
    """Get the column types of a table in a sqlite database.

    Args:
        database (Path): the path to the sqlite database.
        table (str): the name of the table to get the column types from.

    Raises:
        RuntimeError: an error occured while fetching the column types.

    Returns:
        dict[str, str]: a dict with the column names as keys and the column types as
            values.
    """
    column_types = {}

    # Connect to the input database and fetch the column types
    conn = sqlite3.connect(database)
    try:
        # Get column types
        sql = f"PRAGMA table_info('{table}');"
        cur = conn.execute(sql)
        for row in cur.fetchall():
            column_types[row[1]] = row[2]
        cur.close()

    except Exception as ex:  # pragma: no cover
        raise RuntimeError(f"Error {ex} executing {sql}") from ex

    finally:
        conn.close()
        conn = None

    return column_types


def get_columns(
    sql_stmt: str,
    input_databases: dict[str, Path],
    empty_output_ok: bool = True,
    use_spatialite: bool = True,
    output_geometrytype: GeometryType | None = None,
) -> dict[str, str]:
    # Init
    start = datetime.now()
    tmp_dir = None

    def get_filetype(path: Path) -> str:
        if path.suffix.lower() == ".gpkg":
            return "gpkg"
        return path.suffix.lstrip(".")

    # Connect to/create sqlite main database
    conn = None
    if "main" in input_databases:
        # If an input database is main, use it as the main database
        main_db_path = input_databases["main"]
        filetype = get_filetype(main_db_path)
        conn = connect(main_db_path, use_spatialite=use_spatialite)
    else:
        # Create temp output db to be sure the output DB is writable, even though we
        # only create a temporary table.
        filetype = get_filetype(next(iter(input_databases.values())))
        conn = create_new_spatialdb(":memory:", filetype=filetype)

    sql = None
    try:
        # Attach to all input databases
        for dbname, path in input_databases.items():
            # main is already opened, so skip it
            if dbname == "main":
                continue

            sql = f"ATTACH DATABASE ? AS {dbname}"
            dbSpec = (str(path),)
            conn.execute(sql, dbSpec)

        # Set some default performance options
        database_names = ["main", *list(input_databases.keys())]
        set_performance_options(conn, SqliteProfile.SPEED, database_names)

        # Start transaction manually needed for performance
        sql = "BEGIN TRANSACTION;"
        conn.execute(sql)

        # Prepare sql statement for execute
        sql_stmt_prepared = sql_stmt.format(batch_filter="")

        # Log explain plan if debug logging enabled.
        if logger.isEnabledFor(logging.DEBUG):
            sql = f"""
                EXPLAIN QUERY PLAN
                 SELECT * FROM (
                   {sql_stmt_prepared}
                );
            """
            cur = conn.execute(sql)
            plan = cur.fetchall()
            cur.close()
            logger.debug(pprint.pformat(plan))

        # Create temp table to get the column names + general data types
        # + fetch one row to use it to determine geometrytype.
        # Remark: specify redundant OFFSET 0 to keep sqlite from flattings the subquery.
        sql = f"""
            CREATE TEMPORARY TABLE tmp AS
            SELECT *
              FROM (
                {sql_stmt_prepared}
              )
             LIMIT 1 OFFSET 0;
        """
        conn.execute(sql)
        conn.commit()

        sql = "PRAGMA TABLE_INFO(tmp)"
        cur = conn.execute(sql)
        tmpcolumns = cur.fetchall()
        cur.close()

        # Fetch one row to try to get more detailed data types if needed
        sql = "SELECT * FROM tmp"
        tmpdata = conn.execute(sql).fetchone()
        if tmpdata is not None and len(tmpdata) == 0:
            tmpdata = None
        if not empty_output_ok and tmpdata is None:
            # If no row was returned, stop
            raise EmptyResultError(f"Query didn't return any rows: {sql_stmt}")

        # Loop over all columns to determine the data type
        columns = {}
        for column_index, column in enumerate(tmpcolumns):
            columnname = column[1]
            columntype = column[2]

            if columnname == "geom":
                # PRAGMA TABLE_INFO gives None as column type for a
                # geometry column. So if output_geometrytype not specified,
                # Use ST_GeometryType to get the type
                # based on the data + apply to_multitype to be sure
                if output_geometrytype is None:
                    sql = f'SELECT ST_GeometryType("{columnname}") FROM tmp;'
                    result = conn.execute(sql).fetchall()
                    if len(result) > 0 and result[0][0] is not None:
                        # Some geometry types returned contain spaces, e.g. "POLYGON Z".
                        geometrytype = result[0][0].replace(" ", "")
                        output_geometrytype = GeometryType[geometrytype].to_multitype
                    else:
                        output_geometrytype = GeometryType["GEOMETRY"]
                columns[columnname] = output_geometrytype.name
            elif columntype == "INT":
                columns[columnname] = "INTEGER"
            elif columntype is None or columntype == "":
                sql = f'SELECT typeof("{columnname}") FROM tmp;'
                result = conn.execute(sql).fetchall()
                if len(result) > 0 and result[0][0] is not None:
                    columns[columnname] = result[0][0]
                else:
                    # If unknown, take the most general types
                    columns[columnname] = "NUMERIC"
            elif columntype == "NUM":
                # PRAGMA TABLE_INFO sometimes returns 'NUM', but apparently this
                # cannot be used in "CREATE TABLE".
                if tmpdata is None:
                    columns[columnname] = "NUMERIC"
                elif isinstance(tmpdata[column_index], date):
                    columns[columnname] = "DATE"
                elif isinstance(tmpdata[column_index], datetime):
                    columns[columnname] = "DATETIME"
                elif isinstance(tmpdata[column_index], str):
                    sql = f'SELECT datetime("{columnname}") FROM tmp;'
                    result = conn.execute(sql).fetchall()
                    if len(result) > 0 and result[0][0] is not None:
                        columns[columnname] = "DATETIME"
                    else:
                        columns[columnname] = "NUMERIC"
                else:
                    columns[columnname] = "NUMERIC"
            else:
                columns[columnname] = columntype

    except Exception as ex:  # pragma: no cover
        conn.rollback()
        raise RuntimeError(f"Error {ex} executing {sql}") from ex
    finally:
        conn.close()
        conn = None
        if ConfigOptions.get_remove_temp_files and tmp_dir is not None:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    took = datetime.now() - start
    if took.total_seconds() > 5:  # pragma: no cover
        logger.info(f"get_columns ready, took {took}")

    return columns


def copy_table(
    input_path: Union[str, "os.PathLike[Any]"],
    output_path: Union[str, "os.PathLike[Any]"],
    input_table: str,
    output_table: str,
    *,
    columns: Iterable[str] | None = None,
    where: str | None = None,
    preserve_fid: bool = False,
    profile: SqliteProfile = SqliteProfile.DEFAULT,
) -> None:
    """Copy data from one to another table.

    Notes:
        - At the moment only appending to an existing table is supported.
        - At the moment only copying from one sqlite file to another is supported.

    Args:
        input_path (PathLike): The path to the input SQLite database.
        output_path (PathLike): The path to the output SQLite database.
        input_table (str): The name of the input table.
        output_table (str): The name of the output table.
        columns (Iterable[str] | None, optional): The list of columns to copy. If None,
            all columns will be copied.
        where (str | None, optional): An optional SQL WHERE clause to filter the rows
            to copy. Defaults to None.
        preserve_fid (bool, optional): Whether to preserve values in the input FID
            column. Defaults to False.
        profile (SqliteProfile, optional): The SQLite profile to use.
            Defaults to SqliteProfile.DEFAULT.
    """
    # copy_table only supports local paths... so we can just use Path
    input_path = Path(input_path)
    output_path = Path(output_path)
    if not input_path.exists():
        raise FileNotFoundError(f"Input file not found: {input_path}")
    if not output_path.exists():
        raise FileNotFoundError(f"Output file not found: {output_path}")
    if input_path.resolve() == output_path.resolve():
        raise ValueError(f"Input and output paths cannot be the same: {input_path}")

    # Connect with spatialite loaded, as get_total_bounds needs spatialite
    conn = connect(output_path, use_spatialite=True)

    # Execute the insert statement
    is_gpkg = Path(output_path).suffix.lower() == ".gpkg"
    sql = None
    try:
        # Attach the input database
        sql = "ATTACH DATABASE ? AS input_db"
        dbSpec = (str(input_path),)
        conn.execute(sql, dbSpec)

        # Set some default performance options
        database_names = ["main", "input_db"]
        set_performance_options(conn, profile, database_names)

        # First determine the total_bounds of the result based on the total_bounds of
        # the input and output tables.
        if is_gpkg:
            # Determine total bounds of input and output tables
            input_info = get_gpkg_content(conn, input_table, db_name="input_db")
            input_bounds = input_info["total_bounds"]
            if input_bounds is None:
                input_bounds = get_gpkg_total_bounds(
                    conn, input_table, db_name="input_db"
                )
            output_info = get_gpkg_content(conn, output_table, db_name="main")
            output_bounds = output_info["total_bounds"]
            if output_bounds is None:
                output_bounds = get_gpkg_total_bounds(
                    conn, output_table, db_name="main"
                )

            # Determine the resulting bounds
            bounds_list = [
                box(*b) for b in [input_bounds, output_bounds] if b is not None
            ]
            result_bounds = (
                shapely.MultiPolygon(bounds_list).bounds
                if len(bounds_list) > 0
                else None
            )

        # Start transaction manually needed for performance
        sql = "BEGIN TRANSACTION;"
        conn.execute(sql)

        if columns is None:
            # If the columns are not specified, determine them from the input table.
            # If the input layer has fewer columns than the output, those columns will
            # simply get the default values...
            # If the fid should not be preserved, don't include it in the column list
            column_filter = "" if preserve_fid else "WHERE lower(name) <> 'fid'"
            sql = f"""
                SELECT name
                  FROM pragma_table_info('{input_table}', 'input_db')
                 {column_filter};
            """
            columns = [value[0] for value in conn.execute(sql).fetchall()]

        elif preserve_fid and "fid" not in [col.lower() for col in columns]:
            # If preserve_fid is asked, the fid should be in the list of columns.
            columns = list(columns)
            columns.append("fid")

        columns_str = ", ".join([f'"{col}"' for col in columns])
        where_clause = f"WHERE {where}" if where else ""
        sql = f"""
            INSERT INTO main."{output_table}"
                ({columns_str})
            SELECT {columns_str}
              FROM input_db."{input_table}"
             {where_clause};
        """
        conn.execute(sql)

        # Make sure the bounds in gpkg_contents are up to date for a ".gpkg" file
        if is_gpkg:
            # Update the gpkg_contents table if the bounds have changed
            if result_bounds and result_bounds != input_info["total_bounds"]:
                sql = f"""
                    UPDATE gpkg_contents
                       SET min_x = {result_bounds[0]}
                          ,min_y = {result_bounds[1]}
                          ,max_x = {result_bounds[2]}
                          ,max_y = {result_bounds[3]}
                     WHERE lower(table_name) = '{output_table.lower()}';
                """
                conn.execute(sql)

        conn.commit()
    except Exception as ex:  # pragma: no cover
        conn.rollback()

        raise RuntimeError(f"Error {ex} executing {sql}") from ex
    finally:
        conn.close()
        conn = None


def create_table_as_sql(
    input_databases: dict[str, Path],
    output_path: Path,
    sql_stmt: str,
    *,
    output_layer: str,
    output_geometrytype: GeometryType | None,
    output_crs: int,
    append: bool = False,
    update: bool = False,
    create_spatial_index: bool = False,
    create_ogr_contents: bool = False,
    empty_output_ok: bool = True,
    column_datatypes: dict | None = None,
    profile: SqliteProfile = SqliteProfile.DEFAULT,
) -> None:
    """Execute sql statement and save the result in the output file.

    Args:
        input_databases (dict): dict with the database name(s) and path(s) to the input
            database(s).
        output_path (Path): the path where the output file needs to be created/appended.
        sql_stmt (str): SELECT statement to run on the input files.
        output_layer (str): layer/table name to use.
        output_geometrytype (Optional[GeometryType]): geometry type of the output.
        output_crs (int): epsg code of crs of the output file.
        append (bool, optional): True to append to an existing file. Defaults to False.
        update (bool, optional): True to append to an existing layer. Defaults to False.
        create_spatial_index (bool, optional): True to create a spatial index on the
            output layer. Defaults to False.
        create_ogr_contents (bool, optional): True to create the gpkg_ogr_contents table
            in the output file and fill it up. Defaults to False.
        empty_output_ok (bool, optional): If the sql_stmt doesn't return any rows and
            True, create an empty output file. If False, throw EmptyResultError.
            Defaults to True.
        column_datatypes (dict, optional): Can be used to specify the data types of
            columns in the form of {"columnname": "datatype"}. If the data type of
            (some) columns is not specified, it it automatically determined as good as
            possible. Defaults to None.
        profile (SqliteProfile, optional): the set of PRAGMA's to use when creating the
            table. SqliteProfile.DEFAULT will use default setting. SqliteProfile.SPEED
            uses settings optimized for speed, but will be less save regarding
            transaction safety,...
            Defaults to SqliteProfile.DEFAULT.

    Raises:
        ValueError: invalid (combinations of) parameters passed.
        EmptyResultError: the sql_stmt didn't return any rows.
    """
    # Check input parameters
    if append is True or update is True:
        raise ValueError("append=True nor update=True are implemented.")

    # All input files and the output file must have the same suffix.
    output_suffix_lower = output_path.suffix.lower()
    for path in input_databases.values():
        if output_suffix_lower != path.suffix.lower():
            raise ValueError(
                "output_path and all input paths must have the same suffix!"
            )

    # Determine columns/datatypes to create the table if not specified
    column_types = column_datatypes
    if column_types is None:
        column_types = get_columns(
            sql_stmt=sql_stmt,
            input_databases=input_databases,
            empty_output_ok=empty_output_ok,
            use_spatialite=True,
            output_geometrytype=output_geometrytype,
        )

    # Create or open output database
    conn = None
    if not output_path.exists():
        # Output file doesn't exist yet: create and init it
        conn = create_new_spatialdb(path=output_path, crs_epsg=output_crs)
    else:
        # Output file exists: open it with spatialite loaded
        conn = connect(output_path, use_spatialite=True)

    sql = None
    try:

        def to_string_for_sql(value: object) -> str:
            if value is None:
                return "NULL"
            else:
                return str(value)

        # Connect to output database file so it is main, otherwise the
        # gpkg... functions don't work
        # Remark: sql statements using knn only work if they are main, so they
        # are executed with ogr, as the output needs to be main as well :-(.
        output_databasename = "main"

        # Attach to all input databases
        for dbname, path in input_databases.items():
            sql = f"ATTACH DATABASE ? AS {dbname}"
            dbSpec = (str(path),)
            conn.execute(sql, dbSpec)

        # Set some default performance options
        database_names = [output_databasename, *list(input_databases.keys())]
        set_performance_options(conn, profile, database_names)

        # Start transaction manually needed for performance
        sql = "BEGIN TRANSACTION;"
        conn.execute(sql)

        # If geometry type was not specified, look for it in column_types
        if output_geometrytype is None and "geom" in column_types:
            output_geometrytype = GeometryType(column_types["geom"])

        # Now we can create the table
        # Create output table using the gpkgAddGeometryColumn() function
        # Problem: the spatialite function gpkgAddGeometryColumn() doesn't support
        # layer names with special characters (eg. '-')...
        # Solution: mimic the behaviour of gpkgAddGeometryColumn manually.
        # Create table without geom column
        """
        columns_for_create = [
            f'"{columnname}" {column_types[columnname]}\n' for columnname
            in column_types if columnname != 'geom'
        ]
        sql = (
            f'CREATE TABLE {output_databasename}."{output_layer}" '
            f'({", ".join(columns_for_create)})'
        )
        conn.execute(sql)
        # Add geom column with gpkgAddGeometryColumn()
        # Remark: output_geometrytype.name should be detemined from data if needed,
        # see above...
        sql = (
            f"SELECT gpkgAddGeometryColumn("
            f"    '{output_layer}', 'geom', '{output_geometrytype.name}', 0, 0, "
            f"    {to_string_for_sql(crs_epsg)});"
        conn.execute(sql)
        """
        columns_for_create = [
            f'"{columnname}" {column_types[columnname]}\n'
            for columnname in column_types
            if columnname.lower() != "fid"
        ]
        sql = f"""
            CREATE TABLE {output_databasename}."{output_layer}" (
                fid INTEGER PRIMARY KEY AUTOINCREMENT NOT NULL,
                {", ".join(columns_for_create)}
            )
        """
        conn.execute(sql)

        # Add metadata
        if output_suffix_lower == ".gpkg":
            data_type = "features" if "geom" in column_types else "attributes"

            # Fill out the bounds of the layer using the bounds of the crs if possible
            try:
                crs = CRS.from_user_input(output_crs)
                if crs is not None and crs.area_of_use is not None:
                    transformer = Transformer.from_crs(
                        crs.geodetic_crs, crs, always_xy=True
                    )
                    bounds = transformer.transform_bounds(*crs.area_of_use.bounds)
                    min_x, min_y, max_x, max_y = (
                        to_string_for_sql(coord) for coord in bounds
                    )
                else:
                    min_x = min_y = max_x = max_y = "NULL"

            except Exception:
                min_x = min_y = max_x = max_y = "NULL"

            # ~ mimic behaviour of gpkgAddGeometryColumn()
            sql = f"""
                INSERT INTO {output_databasename}.gpkg_contents (
                  table_name, data_type, identifier, description, last_change,
                  min_x, min_y, max_x, max_y, srs_id)
                VALUES ('{output_layer}', '{data_type}', NULL, '', DATETIME(),
                  {min_x}, {min_y}, {max_x}, {max_y}, {to_string_for_sql(output_crs)});
            """
            conn.execute(sql)

            # If there is a geometry column, register it
            if "geom" in column_types:
                assert output_geometrytype is not None
                sql = f"""
                    INSERT INTO {output_databasename}.gpkg_geometry_columns (
                        table_name, column_name, geometry_type_name, srs_id, z, m)
                    VALUES ('{output_layer}', 'geom', '{output_geometrytype.name}',
                        {to_string_for_sql(output_crs)}, 0, 0);
                """
                conn.execute(sql)

                # Geometry triggers were removed from the GPKG specs in 1.2!
                # Remark: this only works on the main database!
                # sql = f"SELECT gpkgAddGeometryTriggers('{output_layer}', 'geom');"
                # conn.execute(sql)

        elif output_suffix_lower == ".sqlite":
            # Create geom metadata if there is one
            if "geom" in column_types:
                assert output_geometrytype is not None
                sql = f"""
                    SELECT RecoverGeometryColumn(
                        '{output_layer}', 'geom',
                        {to_string_for_sql(output_crs)}, '{output_geometrytype.name}');
                """
                conn.execute(sql)

        # Insert data using the sql statement specified
        try:
            columns_for_insert = [f'"{column}"' for column in column_types]
            sql = (
                f'INSERT INTO {output_databasename}."{output_layer}" '
                f"({', '.join(columns_for_insert)})\n{sql_stmt}"
            )
            conn.execute(sql)

        except Exception as ex:
            ex_message = str(ex).lower()
            if ex_message.startswith(
                "unique constraint failed:"
            ) and ex_message.endswith(".fid"):
                ex.args = (
                    (
                        f"{ex}: avoid this by not selecting or aliasing fid "
                        '("select * will select fid!)'
                    ),
                )
            raise

        # Fill out the feature count in the gpkg_ogr_contents table + create triggers
        if create_ogr_contents and output_suffix_lower == ".gpkg":
            add_gpkg_ogr_contents(database=conn, layer=output_layer, force_update=True)

        # Create spatial index if needed
        if create_spatial_index and "geom" in column_types:
            sql = f"SELECT UpdateLayerStatistics('{output_layer}', 'geom');"
            conn.execute(sql)
            if output_suffix_lower == ".gpkg":
                warnings.warn(
                    "Using create_spatial_index=True for a GPKG file is not "
                    "recommended as it is slow and creates outdated triggers; "
                    "better use gfo.create_spatial_index() afterwards.",
                    stacklevel=2,
                )
                # Create the necessary empty index, triggers,...
                sql = f"SELECT gpkgAddSpatialIndex('{output_layer}', 'geom');"
                conn.execute(sql)
                # Now fill the index
                sql = f"""
                    INSERT INTO "rtree_{output_layer}_geom"
                      SELECT fid
                            ,ST_MinX(geom), ST_MaxX(geom), ST_MinY(geom), ST_MaxY(geom)
                        FROM "{output_layer}"
                       WHERE geom IS NOT NULL
                         AND ST_IsEmpty(geom) = 0
                """
                conn.execute(sql)
            elif output_suffix_lower == ".sqlite":
                sql = f"SELECT CreateSpatialIndex('{output_layer}', 'geom');"
                conn.execute(sql)

        conn.commit()

    except EmptyResultError:
        logger.info(f"Query didn't return any rows: {sql_stmt}")
        conn.close()
        conn = None
        if output_path.exists():
            output_path.unlink()
    except Exception as ex:  # pragma: no cover
        raise RuntimeError(f"Error {ex} executing {sql}") from ex
    finally:
        if conn is not None:
            conn.close()
            conn = None


def execute_sql(
    path: Path, sql_stmt: str | list[str], use_spatialite: bool = True
) -> None:
    # Connect to database file
    conn = connect(path, use_spatialite=use_spatialite)
    sql = None

    try:
        """
        # Set nb KB of cache
        sql = "PRAGMA cache_size=-50000;"
        conn.execute(sql)
        sql = "PRAGMA temp_store=MEMORY;"
        conn.execute(sql)
        """
        if isinstance(sql_stmt, str):
            sql = sql_stmt
            conn.execute(sql)
        else:
            for sql in sql_stmt:
                conn.execute(sql)
        conn.commit()

    except Exception as ex:
        conn.rollback()
        raise RuntimeError(f"Error executing {sql}") from ex
    finally:
        conn.close()


def get_gpkg_content(
    database: Union[Path, "os.PathLike[Any]", sqlite3.Connection],
    table_name: str,
    db_name: str = "main",
) -> dict[str, Any]:
    """Get the content info of a specific table of a geopackage.

    This function retrieves the following metadata from the `gpkg_contents` table for
    the specified table:

        - table_name: Name of the table/layer.
        - data_type: Type of data (e.g., features, tiles, etc.).
        - identifier: Unique identifier for the layer.
        - description: Description of the layer.
        - last_change: Timestamp of the last change to the layer.
        - min_x: Minimum X coordinate of the layer's total bounding box.
        - min_y: Minimum Y coordinate of the layer's total bounding box.
        - max_x: Maximum X coordinate of the layer's total bounding box.
        - max_y: Maximum Y coordinate of the layer's total bounding box.
        - total_bounds: The total bounds of the layer. If the layer does not contain any
          non-empty geometries, the value is None. Otherwise, this is a list [min_x,
          min_y, max_x, max_y].
        - srs_id: Spatial Reference System Identifier.

    Args:
        database (PathLike or Connection): file path or connection to the geopackage.
            If a connection is passed, it is not closed by this function.
        table_name (str): name of the table to get the contents for.
        db_name (str, optional): name of the database to use in case of
            an attached database. Defaults to "main".

    Returns:
        dict[str, Any]: the information for the specified table.

    """
    if isinstance(database, sqlite3.Connection):
        # If a connection is passed, use it
        conn = database
    else:
        # Otherwise create a new connection, but we don't need spatialite here
        conn = sqlite3.connect(database)

    sql = None
    try:
        sql = f"""
            SELECT table_name, data_type, identifier, description, last_change,
                   min_x, min_y, max_x, max_y, srs_id
              FROM {db_name}.gpkg_contents
             WHERE lower(table_name) = '{table_name.lower()}';
        """
        conn.row_factory = sqlite3.Row
        cursor = conn.execute(sql)
        contents = cursor.fetchall()[0]
        info: dict[str, object | None] = dict(contents)
        bounds = [info["min_x"], info["min_y"], info["max_x"], info["max_y"]]
        info["total_bounds"] = bounds if all(b is not None for b in bounds) else None

    except Exception as ex:  # pragma: no cover
        raise RuntimeError(f"Error executing {sql}") from ex

    finally:
        # If no existing connection was passed, close the connection
        if not isinstance(database, sqlite3.Connection):
            conn.close()
            conn = None

    return info


def get_gpkg_contents(
    database: Union[Path, "os.PathLike[Any]", sqlite3.Connection],
    database_name: str = "main",
) -> dict[str, dict]:
    """Get the contents of the gpkg_contents table of a geopackage.

    Args:
        database (PathLike or Connection): file path or connection to the geopackage.
        database_name (str, optional): name of the database to use in case of
            an attached database. Defaults to "main".

    Returns:
        dict[str, Any]: the contents of the geopackage.

    """
    if isinstance(database, sqlite3.Connection):
        # If a connection is passed, use it
        conn = database
    else:
        # Otherwise create a new connection, but we don't need spatialite here
        conn = sqlite3.connect(database)

    sql = None
    try:
        sql = f"""
            SELECT table_name, data_type, identifier, description, last_change,
                   min_x, min_y, max_x, max_y, srs_id
              FROM {database_name}.gpkg_contents;
        """
        conn.row_factory = sqlite3.Row
        cursor = conn.execute(sql)
        contents = cursor.fetchall()
        contents_dict = {row["table_name"]: dict(row) for row in contents}

    except Exception as ex:  # pragma: no cover
        raise RuntimeError(f"Error executing {sql}") from ex

    finally:
        # If no existing connection was passed, close the connection
        if not isinstance(database, sqlite3.Connection):
            conn.close()
            conn = None

    return contents_dict


def get_gpkg_geometry_column_info(
    database: Union[Path, "os.PathLike[Any]", sqlite3.Connection],
    table_name: str,
    db_name: str = "main",
) -> dict[str, Any]:
    """Get information about the geometry column of a specific table in a geopackage.

    This function retrieves the following metadata from the `gpkg_geometry_columns`
    table for the specified table:
        - column_name: Name of the geometry column.
        - geometry_type_name: Type of geometry (e.g., POINT, LINESTRING, POLYGON).
        - srs_id: Spatial Reference System Identifier.
        - z: Whether the geometry has Z (elevation) values.
        - m: Whether the geometry has M (measure) values.

    Args:
        database (PathLike or Connection): file path or connection to the geopackage.
        table_name (str): name of the table to get the geometry columns for.
        db_name (str, optional): name of the database to use in case of
            an attached database. Defaults to "main".

    Returns:
        dict[str, Any]: the geometry columns for the specified table.

    """
    if isinstance(database, sqlite3.Connection):
        # If a connection is passed, use it
        conn = database
    else:
        # Otherwise create a new connection, but we don't need spatialite here
        conn = sqlite3.connect(database)

    sql = None
    try:
        sql = f"""
            SELECT column_name, geometry_type_name, srs_id, z, m
              FROM {db_name}.gpkg_geometry_columns
             WHERE lower(table_name) = '{table_name.lower()}';
        """
        conn.row_factory = sqlite3.Row
        cursor = conn.execute(sql)
        column_info = dict(cursor.fetchone())

    except Exception as ex:  # pragma: no cover
        raise RuntimeError(f"Error executing {sql}") from ex

    finally:
        # If no existing connection was passed, close the connection
        if not isinstance(database, sqlite3.Connection):
            conn.close()
            conn = None

    return column_info


def get_gpkg_ogr_contents(path: Path) -> dict[str, dict]:
    """Get the contents of the gpkg_ogr_contents table of a geopackage.

    Args:
        path (Path): file path to the geopackage.

    Returns:
        dict[str, Any]: the contents of the geopackage.
    """
    # Connect to database file, we don't need spatialite here
    conn = sqlite3.connect(path)

    sql = None
    try:
        sql = "SELECT * FROM gpkg_ogr_contents;"
        conn.row_factory = sqlite3.Row
        cursor = conn.execute(sql)
        contents = cursor.fetchall()
        contents_dict = {row["table_name"]: dict(row) for row in contents}
    except Exception as ex:  # pragma: no cover
        raise RuntimeError(f"Error executing {sql}") from ex
    finally:
        conn.close()
        conn = None

    return contents_dict


def get_tables(path: Path) -> list[str]:
    """List all tables in the database.

    Args:
        path (Path): file path to the database.

    Returns:
        list[str]: the list of all tables in the database.
    """
    # Connect to database file, we don't need spatialite here
    conn = sqlite3.connect(path)

    sql = None
    try:
        sql = "SELECT name FROM sqlite_master WHERE type='table';"
        cursor = conn.execute(sql)
        tables = [row[0] for row in cursor.fetchall()]
    except Exception as ex:  # pragma: no cover
        raise RuntimeError(f"Error executing {sql}") from ex
    finally:
        conn.close()
        conn = None

    return tables


def get_gpkg_total_bounds(
    database: Union[Path, "os.PathLike[Any]", sqlite3.Connection],
    table_name: str,
    geometry_column: str | None = None,
    db_name: str = "main",
) -> tuple[float, float, float, float] | None:
    """Get the total bounds of all layers in the geopackage.

    Args:
        database (PathLike): file path to the geopackage.
        table_name (str | None, optional): the table to get the total bounds of.
        geometry_column (str, optional): name of the geometry column.
            Defaults to "geom".
        db_name (str, optional): name of the database to use in case of
            an attached database. Defaults to "main".

    Returns:
        tuple[float, float, float, float]: the total bounds as (minx, miny, maxx, maxy)
            or None if the table does not contain any non-empty geometries.
    """
    sql = None
    try:
        if isinstance(database, sqlite3.Connection):
            # If a connection is passed, use it
            conn = database
        else:
            # Connect with spatialite loaded
            conn = connect(database, use_spatialite=True)

        if geometry_column is None:
            # If geometry column is not specified, get it from gpkg_geometry_columns
            geometry_column_info = get_gpkg_geometry_column_info(
                conn, table_name, db_name
            )
            geometry_column = geometry_column_info["column_name"]

        sql = f"""
            SELECT ST_AsBinary(Extent({geometry_column})) AS bounds
              FROM "{db_name}"."{table_name}";
        """
        cursor = conn.execute(sql)
        bounds_wkb = cursor.fetchone()[0]
        bounds = shapely.from_wkb(bounds_wkb)
        if bounds is not None and not bounds.is_empty:
            total_bounds = bounds.bounds
        else:
            total_bounds = None

    except Exception as ex:  # pragma: no cover
        raise RuntimeError(f"Error executing {sql}") from ex

    finally:
        # If no existing connection was passed, close the connection
        if not isinstance(database, sqlite3.Connection):
            conn.close()
            conn = None

    return total_bounds


def test_data_integrity(path: Path, use_spatialite: bool = True) -> None:
    # Get list of layers in database
    layers = gfo.listlayers(path=path)

    # Connect to database file, with spatialite if needed
    conn = connect(path, use_spatialite=use_spatialite)
    sql = None

    try:
        # Set some basic default performance options
        set_performance_options(conn)

        # Loop over all layers to check if all data is readable
        for layer in layers:
            sql = f'SELECT * FROM "{layer}"'
            cursor = conn.execute(sql)

            # Fetch the data in chunks to avoid excessive memory usage
            while True:
                result = cursor.fetchmany(10000)
                if not result:
                    # All data was fetched from layer
                    break

    except Exception as ex:  # pragma: no cover
        raise RuntimeError(f"Error executing {sql}") from ex
    finally:
        conn.close()
        conn = None


def set_performance_options(
    conn: sqlite3.Connection,
    profile: SqliteProfile | None = None,
    database_names: list[str] | None = None,
) -> None:
    """Set some performance related PRAGMA's on the sqlite connection."""
    database_names = database_names or []
    try:
        # Set cache size to 128 MB (in kibibytes)
        sql = "PRAGMA cache_size=-128000;"
        conn.execute(sql)
        # Set temp storage to MEMORY
        sql = "PRAGMA temp_store=2;"
        conn.execute(sql)
        # Set soft heap limit to 1 GB (in bytes)
        sql = f"PRAGMA soft_heap_limit={1024 * 1024 * 1024};"
        conn.execute(sql)

        # Use the sqlite profile specified
        if profile is not None and profile == SqliteProfile.SPEED:
            # Use memory mapped IO: much faster for calculations
            # (max 30GB)
            sql = "PRAGMA mmap_size=30000000000;"
            conn.execute(sql)

            # These options don't really make a difference on windows, but
            # it doesn't hurt and maybe on other platforms...
            for databasename in database_names:
                sql = f"PRAGMA {databasename}.journal_mode=OFF;"
                conn.execute(sql)

                # These pragma's increase speed
                sql = f"PRAGMA {databasename}.locking_mode=EXCLUSIVE;"
                conn.execute(sql)
                sql = f"PRAGMA {databasename}.synchronous=OFF;"
                conn.execute(sql)

    except Exception as ex:  # pragma: no cover
        raise RuntimeError(f"Error executing {sql}: {ex}") from ex


def load_spatialite(conn: sqlite3.Connection, enable_gpkg_mode: bool) -> None:
    """Load mod_spatialite for an existing sqlite connection.

    Args:
        conn (sqlite3.Connection): Sqlite connection
        enable_gpkg_mode (bool): True if the database is a GeoPackage and GeoPackage
            mode should be activated.
    """
    conn.enable_load_extension(True)
    try:
        conn.load_extension("mod_spatialite")
    except Exception as ex:  # pragma: no cover
        raise MissingRuntimeDependencyError(
            "Error trying to load mod_spatialite."
        ) from ex

    if enable_gpkg_mode:
        gpkg_mode_failed = False
        try:
            sql = "SELECT EnableGpkgMode();"
            conn.execute(sql)

            # Verify if GeoPackage mode was enabled successfully
            sql = "SELECT GetGpkgMode();"
            result = conn.execute(sql).fetchone()
            gpkg_mode_failed = result is None or result[0] != 1
            if gpkg_mode_failed:
                raise RuntimeError("Failed to enable GPKG mode in mod_spatialite.")

        except Exception as ex:  # pragma: no cover
            if gpkg_mode_failed:
                raise
            raise RuntimeError(
                "Error trying to enable GPKG mode in mod_spatialite."
            ) from ex

    # Register custom functions
    # conn.create_function(
    #     "GFO_Difference_Collection",
    #     -1,
    #     sqlite_userdefined.gfo_difference_collection,
    #     deterministic=True,
    # )

    conn.create_function(
        "GFO_ReducePrecision",
        -1,
        _sqlite_userdefined.gfo_reduceprecision,
        deterministic=True,
    )

    # conn.create_function(
    #     "GFO_Split", -1, sqlite_userdefined.gfo_split, deterministic=True
    # )

    # conn.create_function(
    #     "GFO_Subdivide", -1, sqlite_userdefined.gfo_subdivide, deterministic=True
    # )

    # Register custom aggregate function
    # conn.create_aggregate("GFO_Difference_Agg", 3, userdefined.DifferenceAgg)
