from datetime import datetime

import pytest

from date_parser import DateParser


class FixedDateParser(DateParser):
    @property
    def today(self):
        return datetime(2026, 10, 5)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("с мая по июнь", ("2026-05-01", "2026-06-30")),
        ("с мая до июля 2025", ("2025-05-01", "2025-07-31")),
        ("с 15 мая по 20 июня", ("2026-05-15", "2026-06-20")),
        ("с 15 мая 2024 по 20 июня", ("2024-05-15", "2024-06-20")),
        ("позавчера", ("2026-10-03", "2026-10-03")),
        ("вчера", ("2026-10-04", "2026-10-04")),
        ("в этом месяце", ("2026-10-01", "2026-10-31")),
        ("в прошлом году", ("2025-01-01", "2025-12-31")),
        ("за прошлый месяц", ("2026-09-01", "2026-09-30")),
        ("май", ("2026-05-01", "2026-05-31")),
        ("с 2024-01-01 по 2024-01-31", ("2024-01-01", "2024-01-31")),
    ],
)
def test_parse_period(text, expected):
    start, end, _ = FixedDateParser().parse_period(text)
    assert (start, end) == expected


def test_invalid_concrete_date_is_reported():
    start, end, explanation = FixedDateParser().parse_period("с 31 февраля по 3 марта")
    assert start is None
    assert end is None
    assert "Некорректные даты" in explanation
