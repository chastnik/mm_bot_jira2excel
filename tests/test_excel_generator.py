from io import BytesIO

from openpyxl import load_workbook

from excel_generator import ExcelGenerator


def test_sheet_title_is_sanitized():
    data = ExcelGenerator().generate_timesheet_report(
        [],
        "Проект: внутренний/внешний [очень длинное название]",
        "2025-01-01",
        "2025-01-31",
    )
    title = load_workbook(BytesIO(data)).active.title

    assert len(title) <= 31
    assert not set(title) & set("\\/?*[]:")
