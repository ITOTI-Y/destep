"""Daylighting converter for DeST to EnergyPlus IDF conversion.

Adds Daylighting:Controls to every zone that has lighting, an exterior window
and a DeST room-type illuminance setpoint (RoomTypeData.set_min_luminance), so
that the zone lights dim with the daylight admitted by the window visible
transmittance.

One reference point per zone sits in front of the largest exterior window, at
the middle of the floor section crossed by the window's inward normal and at
work-plane height. It controls all zone lighting with continuous dimming.
"""

from __future__ import annotations

from typing import Final

import numpy as np
from idfpy.models import (
    BuildingSurfaceDetailed,
    DaylightingControls,
    DaylightingControlsControlDataItem,
    DaylightingReferencePoint,
    FenestrationSurfaceDetailed,
    Lights,
    Zone,
)
from loguru import logger
from sqlalchemy import select
from sqlalchemy.orm import selectinload

from src.converters.base import BaseConverter
from src.database.models.building import Room

WORK_PLANE_HEIGHT_M: Final[float] = 0.8
MIN_SECTION_LENGTH_M: Final[float] = 0.3
FLOOR_GAP_TOLERANCE_M: Final[float] = 0.01
SKYLIGHT_HORIZONTAL_NORMAL: Final[float] = 0.1
DAYLIT_FENESTRATION_TYPES: Final[tuple[str, ...]] = ('Window', 'GlassDoor')


def _inside(point: np.ndarray, polygon: np.ndarray) -> bool:
    x, y = point
    xs, ys = polygon[:, 0], polygon[:, 1]
    xs_next, ys_next = np.roll(xs, -1), np.roll(ys, -1)
    crosses = (ys > y) != (ys_next > y)
    with np.errstate(divide='ignore', invalid='ignore'):
        x_cross = xs + (y - ys) * (xs_next - xs) / (ys_next - ys)
    return bool(np.count_nonzero(crosses & (x < x_cross)) % 2)


def _height_at(point: np.ndarray, polygon: np.ndarray) -> float:
    """Height of the polygon plane at a plan-view point."""
    relative = polygon - polygon[0]
    normal = np.cross(relative, np.roll(relative, -1, axis=0)).sum(axis=0)
    offset = (point - polygon[0, :2]) @ normal[:2]
    return float(polygon[0, 2] - offset / normal[2])


def _ray_spans(
    origin: np.ndarray, direction: np.ndarray, polygon: np.ndarray
) -> list[tuple[float, float]]:
    """Distance intervals over which a plan-view ray lies inside the polygon."""
    relative = polygon[:, :2] - origin
    along = relative @ direction
    # Rounding assigns a ray along the shared edge of two floors to one of them.
    side = np.round(relative @ np.array([-direction[1], direction[0]]), 6)
    along_next, side_next = np.roll(along, -1), np.roll(side, -1)
    crosses = (side > 0) != (side_next > 0)
    slope = (along_next - along)[crosses] / (side_next - side)[crosses]
    distances = np.sort(along[crosses] - side[crosses] * slope)
    return [
        (max(float(start), 0.0), float(end))
        for start, end in distances.reshape(-1, 2)
        if end > 0
    ]


def _first_section(spans: list[tuple[float, float]]) -> tuple[float, float] | None:
    """Nearest continuous floor section, joining the spans of adjacent floors."""
    sections: list[tuple[float, float]] = []
    for start, end in sorted(spans):
        if sections and start - sections[-1][1] <= FLOOR_GAP_TOLERANCE_M:
            sections[-1] = (sections[-1][0], max(sections[-1][1], end))
        else:
            sections.append((start, end))
    return next((s for s in sections if s[1] - s[0] >= MIN_SECTION_LENGTH_M), None)


def reference_point(
    window: FenestrationSurfaceDetailed,
    floors: list[BuildingSurfaceDetailed],
) -> np.ndarray | None:
    """World coordinates of the reference point, or None if none fits the floor.

    The point is the middle of the first continuous floor section crossed by
    the window's inward normal, which keeps it inside L-shaped and other
    non-convex zones. Below a skylight it is the window centroid. Its height is
    measured from the floor it lies on, or from the highest one where floors
    overlap in plan view.
    """
    polygons = [np.asarray(floor.vertices_as_tuples) for floor in floors]
    point = np.asarray(window.centroid)[:2]
    outward = np.asarray(window.normal)[:2]

    if np.linalg.norm(outward) < SKYLIGHT_HORIZONTAL_NORMAL:
        hit = [polygon for polygon in polygons if _inside(point, polygon[:, :2])]
    else:
        inward = -outward / np.linalg.norm(outward)
        spans = [_ray_spans(point, inward, polygon) for polygon in polygons]
        section = _first_section([span for group in spans for span in group])
        if section is None:
            return None
        distance = sum(section) / 2
        point = point + inward * distance
        hit = [
            polygon
            for polygon, group in zip(polygons, spans, strict=True)
            if any(
                start - FLOOR_GAP_TOLERANCE_M <= distance <= end + FLOOR_GAP_TOLERANCE_M
                for start, end in group
            )
        ]

    if not hit:
        return None
    height = max(_height_at(point, polygon) for polygon in hit)
    return np.array([*point, height + WORK_PLANE_HEIGHT_M])


class DaylightingConverter(BaseConverter[Room]):
    """Converter for DeST room-type illuminance setpoints to EnergyPlus daylighting."""

    def convert_all(self) -> None:
        stmt = select(Room).options(selectinload(Room.room_type))
        rooms = list(self.session.execute(stmt).scalars().all())
        self.stats.total = len(rooms)

        for room in rooms:
            if self.convert_one(room):
                self.stats.converted += 1
            else:
                self.stats.skipped += 1

        self.log_stats()

    def convert_one(self, instance: Room) -> bool:
        room = instance
        zone_name = self.lookup_table.ROOM_TO_ZONE.get(room.id)
        if zone_name is None or room.room_type is None:
            return False
        setpoint = room.room_type.set_min_luminance
        if setpoint is None or setpoint <= 0:
            return False

        zone = self.idf.get(Zone, zone_name)
        if zone is None or not zone.referencing(Lights):
            return False

        surfaces = zone.referencing(BuildingSurfaceDetailed)
        windows = [
            window
            for surface in surfaces
            if surface.outside_boundary_condition == 'Outdoors'
            for window in surface.referencing(FenestrationSurfaceDetailed)
            if window.surface_type in DAYLIT_FENESTRATION_TYPES
        ]
        if not windows:
            return False
        floors = [surface for surface in surfaces if surface.surface_type == 'Floor']
        if not floors:
            raise ValueError(f'Zone {zone_name} has exterior windows but no floor')

        point = reference_point(max(windows, key=lambda w: w.area), floors)
        if point is None:
            message = f'No daylighting reference point fits the floor of {zone_name}'
            logger.warning(message)
            self.stats.add_warning(message)
            return False

        x, y, z = point
        point_name = self.make_name('DaylightingPoint', room.id, room.name)
        self.idf.add(
            DaylightingReferencePoint(
                name=point_name,
                zone_or_space_name=zone_name,
                x_coordinate_of_reference_point=round(float(x), 3),
                y_coordinate_of_reference_point=round(float(y), 3),
                z_coordinate_of_reference_point=round(float(z), 3),
            )
        )
        self.idf.add(
            DaylightingControls(
                name=self.make_name('Daylighting', room.id, room.name),
                zone_or_space_name=zone_name,
                daylighting_method='SplitFlux',
                lighting_control_type='Continuous',
                minimum_input_power_fraction_for_continuous_or_continuousoff_dimming_control=0.3,
                minimum_light_output_fraction_for_continuous_or_continuousoff_dimming_control=0.2,
                control_data=[
                    DaylightingControlsControlDataItem(
                        daylighting_reference_point_name=point_name,
                        fraction_of_lights_controlled_by_reference_point=1.0,
                        illuminance_setpoint_at_reference_point=setpoint,
                    )
                ],
            )
        )
        logger.debug(
            f'Added daylighting to {zone_name} ({room.room_type.name}, {setpoint:g} lx)'
        )
        return True
