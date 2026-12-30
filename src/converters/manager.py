from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np
from idfpy import IDF
from idfpy.models import (
    OutputControlTableStyle,
    OutputDiagnostics,
    OutputDiagnosticsDiagnosticsItem,
    OutputTableSummaryReports,
    OutputTableSummaryReportsReportsItem,
    RunPeriod,
    SimulationControl,
    Timestep,
    Version,
)
from loguru import logger
from sqlalchemy.orm import Session

from src.utils.pinyin import PinyinConverter

from ._share import BUILDING_HVAC_MAP, HVACStrategyType
from .base import BaseConverter
from .building import BuildingConverter
from .construction import ConstructionConverter
from .daylighting import DaylightingConverter
from .fenestration import FenestrationConverter
from .hvac import HVACConverter
from .hvac_data import (
    METERED_IDEAL_LOADS_CONFIGS,
    load_central_plant_config,
)
from .hvac_strategy import (
    FanCoilCentralPlantStrategy,
    HVACStrategy,
    IdealLoadsStrategy,
    MeteredIdealLoadsStrategy,
)
from .infiltration import InfiltrationConverter
from .internal_gains import InternalGainsConverter
from .schedule import ScheduleConverter
from .sizing import SizingConverter
from .surface import SurfaceConverter
from .zone import ZoneConverter


@dataclass
class LookupTable:
    # ROOM_TO_ZONE: Room ID -> Zone Name
    ROOM_TO_ZONE: dict[int, str] = field(default_factory=dict)

    # CONSTRUCTION_TO_NAME: Enclosure Kind, Enclosure Construction ID -> Construction Name
    CONSTRUCTION_TO_NAME: dict[tuple[int, int], str] = field(default_factory=dict)

    # SCHEDULE_TO_NAME: Schedule ID -> Schedule Name
    SCHEDULE_TO_NAME: dict[int, str] = field(default_factory=dict)

    # REQUIRED_SCHEDULE_IDS: Set of required schedule IDs
    REQUIRED_SCHEDULE_IDS: set[int] = field(default_factory=set)

    # PERCENT_SCHEDULE_IDS: Fraction schedules written as percent copies
    PERCENT_SCHEDULE_IDS: set[int] = field(default_factory=set)

    # THERMOSTAT_SCHEDULE_PAIRS: (heating, cooling) setpoint schedule IDs
    THERMOSTAT_SCHEDULE_PAIRS: set[tuple[int, int]] = field(default_factory=set)

    # SURFACE_TO_NAME: Surface ID -> Surface Name
    SURFACE_TO_NAME: dict[int, str] = field(default_factory=dict)

    # SURFACE_PART_NAMES: Surface ID -> names of split surface parts
    SURFACE_PART_NAMES: dict[int, list[str]] = field(default_factory=dict)

    # SURFACE_PART_VERTICES: Surface ID -> vertices of split surface parts
    SURFACE_PART_VERTICES: dict[int, list[np.ndarray]] = field(default_factory=dict)

    # PLANE_TO_NORMAL: Plane ID -> Normal
    PLANE_TO_NORMAL: dict[int, np.ndarray] = field(default_factory=dict)


class ConverterManager:
    CONVERTER_ORDER: dict[str, type[BaseConverter]] = {
        'sizing': SizingConverter,
        'building': BuildingConverter,
        'construction': ConstructionConverter,
        'zone': ZoneConverter,
        'surface': SurfaceConverter,
        'fenestration': FenestrationConverter,
        'internal_gains': InternalGainsConverter,
        'daylighting': DaylightingConverter,
        'hvac': HVACConverter,
        'schedule': ScheduleConverter,
        'infiltration': InfiltrationConverter,
    }

    def __init__(self, session: Session, building_type: str = 'default') -> None:
        self.session = session
        self.building_type = building_type
        self.idf = IDF()
        self.pinyin = PinyinConverter()
        self.lookup_table = LookupTable()
        self._idf_init()

    def _idf_init(self) -> None:
        self.idf.add(Version())
        self.idf.add(
            SimulationControl(
                do_zone_sizing_calculation='Yes',
                do_system_sizing_calculation='Yes',
            )
        )
        self.idf.add(Timestep())

        run_period = RunPeriod(
            name='Annual Run Period',
            begin_month=1,
            begin_day_of_month=1,
            end_month=12,
            end_day_of_month=31,
        )
        self.idf.add(run_period)

        output_table_style = OutputControlTableStyle(
            column_separator='Comma',
            unit_conversion='JtoKWH',
        )
        self.idf.add(output_table_style)

        output_table_summary = OutputTableSummaryReports(
            reports=[OutputTableSummaryReportsReportsItem(report_name='AllSummary')]
        )
        self.idf.add(output_table_summary)

        output_diagnostics = OutputDiagnostics(
            diagnostics=[OutputDiagnosticsDiagnosticsItem(key='DisplayExtraWarnings')]
        )
        self.idf.add(output_diagnostics)

    def convert(
        self, output_path: Path | None = None, save: bool = True, **kwargs: Any
    ) -> IDF:
        if save and output_path is None:
            raise ValueError('Output path is required when saving')
        for converter_type, converter_class in self.CONVERTER_ORDER.items():
            logger.info(f'Converting {converter_type}...')
            converter = converter_class(
                session=self.session,
                idf=self.idf,
                lookup_table=self.lookup_table,
                pinyin=self.pinyin,
            )
            if isinstance(converter, SizingConverter):
                ddy_path = kwargs.get('ddy_path')
                if ddy_path is not None:
                    converter.set_ddy_path(Path(ddy_path))
            if isinstance(converter, HVACConverter):
                converter.set_strategy(self._resolve_hvac_strategy())
            if isinstance(converter, InternalGainsConverter):
                converter.set_building_type(self.building_type)
            converter.convert_all()
        if save:
            self.idf.save(output_path if output_path else Path('.'))
        return self.idf

    def _resolve_hvac_strategy(
        self,
    ) -> HVACStrategy:
        building_type = self.building_type.lower()
        strategy_type = BUILDING_HVAC_MAP.get(
            building_type,
            BUILDING_HVAC_MAP['default'],
        )
        logger.info(
            f"Building type '{self.building_type}' -> HVAC strategy '{strategy_type}'"
        )

        match strategy_type:
            case HVACStrategyType.IDEAL_LOADS:
                return IdealLoadsStrategy()
            case HVACStrategyType.METERED_IDEAL_LOADS:
                config = METERED_IDEAL_LOADS_CONFIGS.get(building_type)
                if config is None:
                    raise ValueError(
                        'Missing metered Ideal Loads profile for '
                        f'building type: {building_type}'
                    )
                return MeteredIdealLoadsStrategy(config)
            case HVACStrategyType.FAN_COIL:
                config = load_central_plant_config(self.session)
                return FanCoilCentralPlantStrategy(config)
            case _:
                raise ValueError(f'Unsupported HVAC strategy: {strategy_type}')
