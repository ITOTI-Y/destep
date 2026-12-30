"""Sizing converter for DeST to EnergyPlus IDF conversion.

This module converts DeST DesignDay models to EnergyPlus SizingPeriod:DesignDay objects.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from idfpy.models import SizingPeriodDesignDay
from sqlalchemy import select

from src.converters.base import BaseConverter
from src.database.models.environment import Environment
from src.utils.ddy_downloader import DDY

if TYPE_CHECKING:
    from idfpy import IDF
    from sqlalchemy.orm import Session

    from src.utils.pinyin import PinyinConverter

    from .manager import LookupTable


@dataclass
class MappingItem:
    winter: str = 'Htg 99.6% Condns DB'
    summer: str = 'Clg .4% Condns DB=>MWB'
    monthly_summer: str = '.4% Condns DB=>MCWB'
    summer_dewpoint: str = 'Clg .4% Condns DP=>MDB'


DESIGN_DAY_NAME_PATTERNS: tuple[str, ...] = (
    MappingItem.winter,
    MappingItem.summer,
    MappingItem.monthly_summer,
)


def select_design_days(
    design_days: list[SizingPeriodDesignDay],
) -> list[SizingPeriodDesignDay]:
    selected = [
        day
        for day in design_days
        if any(pattern in day.name for pattern in DESIGN_DAY_NAME_PATTERNS)
    ]
    if any(MappingItem.summer in day.name for day in selected):
        return selected
    dewpoint_days = [
        day for day in design_days if MappingItem.summer_dewpoint in day.name
    ]
    if not dewpoint_days:
        raise ValueError(
            f'DDY has neither "{MappingItem.summer}" nor '
            f'"{MappingItem.summer_dewpoint}" cooling design day'
        )
    return selected + dewpoint_days


class SizingConverter(BaseConverter[Environment]):
    """Converter for DeST DesignDay to EnergyPlus SizingPeriod:DesignDay.

    Each DesignDay in DeST becomes a SizingPeriod:DesignDay in EnergyPlus.
    """

    def __init__(
        self,
        session: Session,
        idf: IDF,
        lookup_table: LookupTable,
        pinyin: PinyinConverter | None = None,
    ) -> None:
        """Initialize converter.

        Args:
            session: SQLAlchemy session for database queries.
            idf: IDF instance to add converted objects to.
            pinyin: PinyinConverter for Chinese name conversion.
        """
        super().__init__(session, idf, lookup_table, pinyin)
        self._ddy_path: Path | None = None
        self._created_design_days: set[int] = set()

    def convert_all(self) -> None:
        stmt = select(Environment)
        environments = self.session.execute(stmt).scalars().all()
        self.stats.total = len(environments)
        for environment in environments:
            self.convert_one(environment)
        self.log_stats()

    def convert_one(self, instance: Environment) -> bool:
        """Convert a single DeST Environment to IDF SizingPeriod:DesignDay.

        Args:
            instance: DeST Environment model instance.

        Returns:
            True if conversion succeeded, False otherwise.
        """
        environment = instance
        city_name = environment.city_name or 'unknown'
        if city_name == 'unknown' and self._ddy_path is None:
            self.stats.errors += 1
            self.stats.add_warning(
                'No city name found for environment and no DDY path provided.'
            )
            return False
        ddy_data = self._get_ddy_data(city_name)
        if not ddy_data:
            self.stats.errors += 1
            self.stats.add_warning(f'No DDY data found for city {city_name}')
            return False
        design_days = list(ddy_data.values())
        selected = select_design_days(design_days)
        if not any(MappingItem.summer in day.name for day in selected):
            self.stats.add_warning(
                f'{city_name}: no "{MappingItem.summer}" design day, '
                f'using "{MappingItem.summer_dewpoint}"'
            )
        for day in selected:
            self.idf.add(day)
        self.stats.converted += len(selected)
        self.stats.skipped += len(design_days) - len(selected)
        return True

    def set_ddy_path(self, ddy_path: Path) -> None:
        self._ddy_path = ddy_path

    def _get_ddy_data(self, city: str) -> dict:
        async def _load() -> IDF:
            async with DDY() as ddy:
                return await ddy.get_weather_locations(city, ddy_path=self._ddy_path)

        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return asyncio.run(_load()).all_of_type('SizingPeriod:DesignDay')

        raise RuntimeError(
            'SizingConverter.convert_one is currently a synchronous process, '
            'if called in an asynchronous environment, please use the async interface'
        )
