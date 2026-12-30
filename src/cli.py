from pathlib import Path
from typing import Annotated

from joblib import Parallel, cpu_count, delayed
from typer import Option, Typer

from src.config import PathConfig
from src.utils import setup_logging

setup_logging()
app = Typer()


@app.command()
def extract(
    accdb_path: Annotated[
        Path, Option('--accdb', '-a', help='Path to the Access database')
    ],
    output_path: Annotated[
        Path | None, Option('--output', '-o', help='Path to the output SQLite database')
    ] = None,
    driver_dir: Annotated[
        Path | None, Path, Option('--driver', '-d', help='Path to the driver directory')
    ] = None,
):
    from shutil import move
    from tempfile import TemporaryDirectory

    from src.database import DataExtractor

    path_config = PathConfig()
    output_path = (
        output_path or path_config.output_database_dir / f'{accdb_path.stem}.sqlite'
    )
    driver_dir = driver_dir or path_config.ucanaccess_path

    with TemporaryDirectory() as temp_dir:
        temp_output_path = Path(temp_dir) / f'{accdb_path.stem}.sqlite'
        extractor = DataExtractor(
            accdb_path=accdb_path,
            sqlite_path=temp_output_path,
            ucanaccess_path=driver_dir,
        )
        extractor.extract_all()
        output_path.parent.mkdir(parents=True, exist_ok=True)
        move(temp_output_path, output_path)


@app.command()
def extract_all(
    accdb_dir: Annotated[
        Path | None,
        Option('--accdb-dir', '-d', help='Path to the Access database directory'),
    ] = None,
):
    path_config = PathConfig()
    accdb_dir = accdb_dir or path_config.database_dir
    accdb_paths = list(accdb_dir.glob('*.accdb'))
    existing_sqlite_names = [
        path.stem for path in path_config.output_database_dir.glob('*.sqlite')
    ]
    accdb_paths = [
        path for path in accdb_paths if path.stem not in existing_sqlite_names
    ]
    Parallel(n_jobs=max(1, cpu_count() - 1) if len(accdb_paths) > 1 else 1)(
        delayed(extract)(accdb_path, output_path=None, driver_dir=None)
        for accdb_path in accdb_paths
    )


@app.command()
def check_schema(
    accdb_path: Annotated[
        Path, Option('--accdb-path', '-a', help='Path to the Access database')
    ] = Path('examples/LH_Guangzhou_2015.accdb'),
    output_dir: Annotated[
        Path, Option('--output-dir', '-o', help='Path to the output directory')
    ] = Path('output'),
    driver_path: Annotated[
        Path, Option('--driver', '-d', help='Path to the driver directory')
    ] = Path('driver'),
):
    """Check database schema against SQLAlchemy models."""
    from src.database.schema_checker import SchemaChecker

    path_config = PathConfig()
    output_dir = output_dir or path_config.output_dir
    driver_path = driver_path or path_config.ucanaccess_path

    checker = SchemaChecker(
        accdb_path=accdb_path,
        ucanaccess_path=driver_path,
    )
    diff = checker.check()
    checker.generate_report(diff, output_dir / 'schema_diff_report.md')


@app.command()
def convert(
    sqlite_path: Annotated[
        Path, Option('--sqlite-path', '-s', help='Path to the SQLite database')
    ],
    output_path: Annotated[
        Path | None, Option('--output-path', '-o', help='Path to the output IDF file')
    ] = None,
    ddy_path: Annotated[
        Path | None, Option('--ddy-path', '-d', help='Path to the DDY file')
    ] = None,
):
    from loguru import logger

    from src.converters import BUILDING_HVAC_MAP, ConverterManager
    from src.database import SQLiteManager

    path_config = PathConfig()
    output_path = (
        output_path
        or path_config.idf_dir / f'{sqlite_path.stem}/{sqlite_path.stem}.idf'
    )
    output_path.parent.mkdir(parents=True, exist_ok=True)

    tokens = sqlite_path.stem.lower().split('_')
    building_type = next((t for t in tokens if t in BUILDING_HVAC_MAP), 'default')
    if building_type == 'default':
        logger.warning(
            f'No building type in BUILDING_HVAC_MAP matches "{sqlite_path.stem}", '
            'falling back to default HVAC strategy'
        )

    with SQLiteManager(sqlite_path) as db:
        session = db.session
        converter_manager = ConverterManager(session, building_type=building_type)
        _idf = converter_manager.convert(
            output_path=output_path, save=True, ddy_path=ddy_path
        )


@app.command()
def convert_all(
    sqlite_dir: Annotated[
        Path | None,
        Option('--sqlite-dir', '-s', help='Path to the SQLite database directory'),
    ] = None,
):
    path_config = PathConfig()
    sqlite_dir = sqlite_dir or path_config.output_database_dir
    for sqlite_path in sqlite_dir.glob('*.sqlite'):
        convert(sqlite_path, output_path=None)


@app.command()
def run(
    idf_path: Annotated[Path, Option('--idf', '-i', help='Path to the IDF file')],
    weather_path: Annotated[
        Path, Option('--weather', '-w', help='Path to the EPW weather file')
    ],
    output_dir: Annotated[
        Path,
        Option('--output-dir', '-o', help='Output directory for simulation results'),
    ],
):
    from idfpy import IDF
    from idfpy.sim import simulate

    path_config = PathConfig()
    output_dir = output_dir or path_config.output_dir / 'simulation'

    idf = IDF.load(idf_path)
    result = simulate(idf, weather_path, output_dir=output_dir)
    raise SystemExit(0 if result.success else result.return_code)


if __name__ == '__main__':
    app()
