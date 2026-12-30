import pytest
from idfpy import IDF
from idfpy.models import ScheduleCompact, ScheduleConstant

from src.converters._share import PERCENT_SCHEDULE_PREFIX
from src.converters.manager import LookupTable
from src.converters.schedule import (
    DAYS_PER_YEAR,
    SUMMER_DESIGN_DAY,
    WINTER_DESIGN_DAY,
    DayProfile,
    ScheduleConverter,
    _day_profiles,
    _exact_fields,
    encode_schedule,
    typical_design_days,
)
from src.database.models.schedule import ScheduleYear
from src.utils.pinyin import PinyinConverter

WORKDAY = [0.0] * 8 + [1.0] * 10 + [0.0] * 6
WEEKEND = [0.0] * 24
BOTH_DESIGN_DAYS = frozenset({SUMMER_DESIGN_DAY, WINTER_DESIGN_DAY})


@pytest.fixture
def profiles() -> list[DayProfile]:
    # Day index 0 is a Monday; days 5 and 6 of each week are the weekend.
    values = [
        value
        for day in range(DAYS_PER_YEAR)
        for value in (WEEKEND if day % 7 in (5, 6) else WORKDAY)
    ]
    return _day_profiles(values)


@pytest.fixture
def design_profiles(profiles: list[DayProfile]) -> dict[str, DayProfile]:
    design_days = typical_design_days([profiles])
    return {day_type: profiles[index] for day_type, index in design_days.items()}


def _block(fields: list[str], through: str) -> list[str]:
    start = fields.index(through)
    end = next(
        (i for i in range(start + 1, len(fields)) if fields[i].startswith('Through:')),
        len(fields),
    )
    return fields[start:end]


def test_shared_date_gets_both_design_day_overrides(
    profiles: list[DayProfile], design_profiles: dict[str, DayProfile]
) -> None:
    # 1/20 is day index 19, a Saturday in the DeST calendar.
    fields = _exact_fields(profiles, design_profiles, {(1, 20): BOTH_DESIGN_DAYS})

    block = _block(fields, 'Through: 01/20')
    assert f'For: {SUMMER_DESIGN_DAY}' in block
    assert f'For: {WINTER_DESIGN_DAY}' in block
    assert block[-3:] == ['For: AllOtherDays', 'Until: 24:00', '0']


def test_design_date_on_workday_needs_no_override(
    profiles: list[DayProfile], design_profiles: dict[str, DayProfile]
) -> None:
    # 1/22 is day index 21, a Monday that already has the typical profile.
    fields = _exact_fields(profiles, design_profiles, {(1, 22): BOTH_DESIGN_DAYS})

    assert f'For: {SUMMER_DESIGN_DAY}' not in fields
    assert f'For: {WINTER_DESIGN_DAY}' not in fields


def test_percent_copy_scales_fraction_schedule() -> None:
    converter = object.__new__(ScheduleConverter)
    converter.idf = IDF()
    converter.lookup_table = LookupTable()
    converter.pinyin = PinyinConverter()
    converter._design_dates = {}
    schedule = ScheduleYear(schedule_id=14, name='rh', type=4, data=[0.6] * 8760)

    converter._add_percent_schedule(schedule)

    name = converter.make_name(PERCENT_SCHEDULE_PREFIX, 14, 'rh')
    copy = converter.idf.all_of_type(ScheduleConstant)[name]
    assert copy.hourly_value == pytest.approx(60.0)


def _summer_setpoints(
    day_types: list[tuple[tuple[float, ...], int]],
) -> list[list[float]]:
    """Yearly schedules holding each constant setpoint combination for some days."""
    summer = [setpoints for setpoints, days in day_types for _ in range(days)]
    first_day = 151  # 1 June
    by_day = [day_types[0][0]] * DAYS_PER_YEAR
    by_day[first_day : first_day + len(summer)] = summer
    return [
        [value for value in column for _ in range(24)]
        for column in zip(*by_day, strict=True)
    ]


@pytest.mark.parametrize(
    ('pairs', 'day_types', 'expected'),
    [
        (
            {(1, 2)},
            [((24, 26), 40), ((24, 25), 21), ((18, 20), 41), ((16, 20), 20)],
            {1: 18, 2: 20},
        ),
        (
            {(1, 2), (1, 3)},
            [
                ((24, 26, 27), 40),
                ((24, 25, 28), 21),
                ((18, 20, 22), 41),
                ((16, 20, 22), 20),
            ],
            {1: 18, 2: 20, 3: 22},
        ),
    ],
)
def test_thermostat_design_day_setpoints_come_from_one_day(
    pairs: set[tuple[int, int]],
    day_types: list[tuple[tuple[float, ...], int]],
    expected: dict[int, float],
) -> None:
    schedules = [
        ScheduleYear(schedule_id=id_, name=f's{id_}', type=4, data=data)
        for id_, data in enumerate(_summer_setpoints(day_types), start=1)
    ]
    converter = object.__new__(ScheduleConverter)
    converter.idf = IDF()
    converter.lookup_table = LookupTable(THERMOSTAT_SCHEDULE_PAIRS=pairs)
    converter.pinyin = PinyinConverter()
    converter._design_dates = {(7, 21): frozenset({SUMMER_DESIGN_DAY})}
    converter._thermostat_design_days = converter._select_thermostat_design_days(
        schedules
    )

    for schedule in schedules:
        assert converter.convert_one(schedule)
        name = converter.lookup_table.SCHEDULE_TO_NAME[schedule.schedule_id]
        compact = converter.idf.all_of_type(ScheduleCompact)[name]
        assert compact.data is not None
        fields = [str(item.field) for item in compact.data]
        start = fields.index(f'For: {SUMMER_DESIGN_DAY}')
        assert fields[start + 1 : start + 3] == [
            'Until: 24:00',
            str(expected[schedule.schedule_id]),
        ]


def test_linked_schedules_share_date_exact_encoding() -> None:
    heating = [
        value
        for day in range(DAYS_PER_YEAR)
        for value in [16.0 if day % 7 in (5, 6) else 20.0] * 24
    ]
    cooling = [
        28.0 if day < 151 else 26.0 for day in range(DAYS_PER_YEAR) for _ in range(24)
    ]
    # 7/21 is a Saturday in the DeST calendar.
    design_dates = {(7, 21): frozenset({SUMMER_DESIGN_DAY})}
    design_days = typical_design_days([_day_profiles(heating), _day_profiles(cooling)])

    alone = encode_schedule(heating, design_dates)
    linked = [
        encode_schedule(values, design_dates, design_days)
        for values in (heating, cooling)
    ]

    assert isinstance(alone, list)
    assert any('Monday' in field for field in alone)
    for fields in linked:
        assert isinstance(fields, list)
        day_types = {field for field in fields if field.startswith('For: ')}
        assert day_types <= {
            'For: AllDays',
            'For: AllOtherDays',
            f'For: {SUMMER_DESIGN_DAY}',
        }
    assert isinstance(linked[0], list)
    block = _block(linked[0], 'Through: 07/21')
    assert block == [
        'Through: 07/21',
        f'For: {SUMMER_DESIGN_DAY}',
        'Until: 24:00',
        '20',
        'For: AllOtherDays',
        'Until: 24:00',
        '16',
    ]
