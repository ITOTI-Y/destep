"""Infiltration converter for DeST to EnergyPlus IDF conversion.

Converts each room-to-outdoor RoomRelation to a ZoneInfiltration:DesignFlowRate.
Both DeST ventilation types, 0 (air change rate) and 1 (additional air change
range), are modelled as fixed infiltration following the hourly ventilation
schedule. The design rate is the schedule peak in air changes per hour and the
schedule is written as a fraction of that peak, so overriding
air_changes_per_hour keeps the hourly profile.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Final

from idfpy.models import (
    ScheduleCompact,
    ScheduleConstant,
    ScheduleTypeLimits,
    ZoneInfiltrationDesignFlowRate,
)
from idfpy.models.schedules import ScheduleCompactDataItem
from loguru import logger
from sqlalchemy import select
from sqlalchemy.orm import selectinload

from src.converters.base import BaseConverter
from src.converters.schedule import (
    SCHEDULE_TYPE_LIMITS_DEFS,
    DesignDates,
    encode_schedule,
    hourly_values,
    read_design_dates,
)
from src.database.models.building import RoomRelation

if TYPE_CHECKING:
    from idfpy import IDF
    from sqlalchemy.orm import Session

    from src.database.models.schedule import ScheduleYear
    from src.utils.pinyin import PinyinConverter

    from .manager import LookupTable

FRACTION_LIMITS: Final = 'Fraction'


class InfiltrationConverter(BaseConverter[RoomRelation]):
    """Converter for DeST room-to-outdoor ventilation to zone infiltration."""

    def __init__(
        self,
        session: Session,
        idf: IDF,
        lookup_table: LookupTable,
        pinyin: PinyinConverter | None = None,
    ) -> None:
        super().__init__(session, idf, lookup_table, pinyin)
        self._schedules: dict[int, tuple[str, float]] = {}
        self._design_dates: DesignDates = {}

    def convert_all(self) -> None:
        """Convert the highest-rate room-to-outdoor relation of each room."""
        stmt = (
            select(RoomRelation)
            .where(RoomRelation.rela_room_id.is_(None))
            .options(selectinload(RoomRelation.vent_schedule))
            .order_by(RoomRelation.id)
        )
        relations = list(self.session.execute(stmt).scalars().all())
        self.stats.total = len(relations)
        self._design_dates = read_design_dates(self.idf)

        selected: dict[int, tuple[float, RoomRelation]] = {}
        for relation in relations:
            if (
                relation.room_id is None
                or relation.room_id not in self.lookup_table.ROOM_TO_ZONE
                or relation.vent_schedule is None
            ):
                self.convert_one(relation)
                continue
            _, peak_ach = self._fraction_schedule(relation.vent_schedule)
            current = selected.get(relation.room_id)
            if current is None or peak_ach > current[0]:
                if current is not None:
                    self.stats.skipped += 1
                selected[relation.room_id] = (peak_ach, relation)
            else:
                self.stats.skipped += 1

        for _, relation in selected.values():
            self.convert_one(relation)

        self.log_stats()

    def convert_one(self, instance: RoomRelation) -> bool:
        """Convert one room-to-outdoor relation.

        Args:
            instance: RoomRelation whose related room is the outdoors.

        Returns:
            True if an infiltration object was created.
        """
        relation = instance
        if relation.room_id is None or relation.vent_schedule is None:
            logger.debug(
                f'RoomRelation {relation.id} has no room or ventilation schedule, '
                'skipping'
            )
            self.stats.skipped += 1
            return False

        zone_name = self.lookup_table.ROOM_TO_ZONE.get(relation.room_id)
        if zone_name is None:
            logger.debug(
                f'RoomRelation {relation.id}: room {relation.room_id} has no zone, '
                'skipping'
            )
            self.stats.skipped += 1
            return False

        schedule_name, peak_ach = self._fraction_schedule(relation.vent_schedule)
        if peak_ach == 0:
            logger.debug(f'RoomRelation {relation.id} has a zero schedule, skipping')
            self.stats.skipped += 1
            return False

        self.idf.add(
            ZoneInfiltrationDesignFlowRate(
                name=self.make_name('Infiltration', relation.id),
                zone_or_zonelist_or_space_or_spacelist_name=zone_name,
                schedule_name=schedule_name,
                design_flow_rate_calculation_method='AirChanges/Hour',
                air_changes_per_hour=peak_ach,
                constant_term_coefficient=1.0,
                temperature_term_coefficient=0.0,
                velocity_term_coefficient=0.0,
                velocity_squared_term_coefficient=0.0,
            )
        )
        self.stats.converted += 1
        logger.debug(
            f'Converted RoomRelation {relation.id} (vent_type={relation.vent_type}) '
            f'-> {zone_name}: {peak_ach} ACH, schedule {schedule_name}'
        )
        return True

    def _fraction_schedule(self, schedule: ScheduleYear) -> tuple[str, float]:
        """Write the schedule as a fraction of its peak; return name and peak ACH."""
        cached = self._schedules.get(schedule.schedule_id)
        if cached is not None:
            return cached

        values = hourly_values(schedule.data)
        if min(values) < 0:
            raise ValueError(
                f'Ventilation schedule {schedule.schedule_id} ({schedule.name}) '
                'has negative air change rates'
            )
        peak = max(values)
        name = self.make_name(
            'InfiltrationFraction', schedule.schedule_id, schedule.name
        )
        if peak > 0:
            self._ensure_fraction_limits()
            encoded = encode_schedule(
                [value / peak for value in values], self._design_dates
            )
            if isinstance(encoded, list):
                self.idf.add(
                    ScheduleCompact(
                        name=name,
                        schedule_type_limits_name=FRACTION_LIMITS,
                        data=[
                            ScheduleCompactDataItem(field=field) for field in encoded
                        ],
                    )
                )
            else:
                self.idf.add(
                    ScheduleConstant(
                        name=name,
                        schedule_type_limits_name=FRACTION_LIMITS,
                        hourly_value=encoded,
                    )
                )

        self._schedules[schedule.schedule_id] = (name, peak)
        return name, peak

    def _ensure_fraction_limits(self) -> None:
        if self.idf.has(ScheduleTypeLimits, FRACTION_LIMITS):
            return
        self.idf.add(
            ScheduleTypeLimits(
                name=FRACTION_LIMITS, **SCHEDULE_TYPE_LIMITS_DEFS[FRACTION_LIMITS]
            )
        )
