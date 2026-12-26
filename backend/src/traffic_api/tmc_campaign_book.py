"""A filterable Excel companion to the campaign's machine-readable tables."""

from collections import Counter
from datetime import timedelta
from io import BytesIO
from itertools import chain

from openpyxl import Workbook
from openpyxl.cell import WriteOnlyCell
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from .tmc_itc import class_map


def _overview(project, report):
    yield ["TMC campaign", "Draft for technical review"]
    yield ["Project", f"{project.name}  /  {project.project_id}"]
    yield ["Campaign package", report["status"].upper()]
    yield ["Count review", report["count_status"].upper()]
    yield [
        "Survey coverage",
        f"{report['covered_quarters']} of {report['expected_quarters']} scheduled site quarters",
    ]
    yield ["Original videos", f"{report['included_clips']} of {report['source_clips']} recordings included"]
    yield [
        "Survey dates",
        f"{project.tmc_tuesday.isoformat()} and {(project.tmc_tuesday + timedelta(days=1)).isoformat()}",
    ]
    yield ["Extra ADR dates", ", ".join(d.isoformat() for d in project.adr_weekend) or "None scheduled"]
    yield ["Time convention", "Dubai exit time. Each quarter includes its start and excludes its end."]
    yield ["Daily periods", "06:00–09:00, 12:00–15:00 and 17:00–20:00"]
    yield [
        "15-minute returns",
        "Use Coverage for every required interval. Only reconciled intervals contribute movement rows. A numeric zero is an observation.",
    ]
    yield [
        "Hourly returns",
        "Each peak uses four consecutive quarters in a complete three-hour period. Ties use the earliest start. Keep peak and clock hours separate.",
    ]
    yield [
        "Weaving",
        "Shares use all departures from the same approach in the same quarter. A zero approach has no percentage. See the individual shift workbooks for discrepancies.",
    ]
    yield ["Vehicle classes", project.mapping.approval_reference or "No class mapping reference supplied"]
    yield [
        "Independent field samples",
        "Missing for " + ", ".join(report["field_evidence_gaps"])
        if report["field_evidence_gaps"]
        else "Check sample records and their signed references for each assigned site.",
    ]
    yield [
        "Field evidence",
        "Keep the HSR field return, source recordings and supporting records together. This workbook does not certify authority acceptance.",
    ]
    for issue in report["blockers"]:
        yield ["Hold", issue]


def _sites(report):
    yield [
        "TTM reference",
        "HSR site",
        "Survey",
        "Camera",
        "Complete",
        "Missing",
        "Held",
        "Duplicate",
        "Required",
        "Vehicles in complete quarters",
        "First unresolved quarter (Dubai)",
    ]
    for s in report["sites"]:
        slots = s["quarters"]
        states = Counter(q["coverage"] for q in slots)
        yield [
            s["site"]["reference"],
            s["site"]["id"],
            s["site"]["kind"],
            s["camera_id"],
            states["complete"],
            states["missing"],
            states["held"],
            states["duplicate"],
            len(slots),
            sum(q["total"] for q in slots if q["coverage"] == "complete") if states["complete"] else None,
            next((q["start"] for q in slots if q["coverage"] != "complete"), None),
        ]


def _movements(report, classes):
    yield [
        "Site",
        "TTM reference",
        "Dubai quarter",
        "Route",
        "Entry gate",
        "Exit gate",
        "Approach",
        "Departure",
        "Movement",
        "Vehicles",
        *classes,
        "Frozen draft",
    ]
    for s in report["sites"]:
        for q in s["quarters"]:
            for m in q["movements"]:
                yield [
                    s["site"]["id"],
                    s["site"]["reference"],
                    q["start"],
                    m["route_id"],
                    m["origin"],
                    m["destination"],
                    m["approach"],
                    m["departure"],
                    m["turn"],
                    m["total"],
                    *(m["classes"][c] for c in classes),
                    q["job_id"],
                ]


def _hourly(report, classes, hours):
    yield [
        "Site",
        "TTM reference",
        "Dubai day",
        "Period",
        "Window",
        "Dubai start",
        "Route",
        "Entry gate",
        "Exit gate",
        "Approach",
        "Departure",
        "Movement",
        "Vehicles",
        *classes,
    ]
    for key, span in hours(report):
        for rows in zip(*(q["movements"] for q in span), strict=True):
            m = rows[0]
            yield [
                *key,
                m["route_id"],
                m["origin"],
                m["destination"],
                m["approach"],
                m["departure"],
                m["turn"],
                sum(r["total"] for r in rows),
                *(sum(r["classes"][c] for r in rows) for c in classes),
            ]


def workbook(project, report):
    # Reuse the exact CSV definitions, including the same site-wide peak choices.
    from .tmc_export import register, quarters, site_hours, weaving, _hours

    book = Workbook(write_only=True)
    book.properties.title = "TMC campaign | Draft for technical review"
    book.properties.creator = "Review Studio"
    header = PatternFill("solid", fgColor="143354")
    stripe = PatternFill("solid", fgColor="F0F5F9")
    alert = PatternFill("solid", fgColor="FDE6CD")
    good = PatternFill("solid", fgColor="D7F1E8")
    bold = Font(name="Calibri", size=11, color="FFFFFF", bold=True)
    wrap = Alignment(wrap_text=True, vertical="center")
    widths = {
        "Area": 44,
        "Location issue": 48,
        "Location evidence": 44,
        "Approach": 24,
        "Departure": 24,
        "Entry gate": 20,
        "Exit gate": 20,
        "Dubai quarter": 30,
        "Dubai start": 30,
        "Frozen draft": 70,
        "Frozen drafts": 70,
        "Competing drafts": 70,
        "Draft for technical review": 100,
        "TMC campaign": 34,
        "First unresolved quarter (Dubai)": 34,
    }
    classes = sorted(set(class_map(project).values()))
    for name, rows in (
        ("Read me", _overview(project, report)),
        ("Site totals", _sites(report)),
        ("Site register", register(report)),
        ("Coverage", quarters(report)),
        ("15-min movements", _movements(report, classes)),
        ("Weaving OD", weaving(report)),
        ("Site hours", site_hours(report)),
        ("Hourly movements", _hourly(report, classes, _hours)),
    ):
        sheet = book.create_sheet(name)
        heads = next(rows)
        sheet.freeze_panes = "A2" if name == "Read me" else "C2"
        sheet.sheet_view.showGridLines = False
        sheet.sheet_properties.pageSetUpPr.fitToPage = True
        sheet.page_setup.orientation = "landscape"
        sheet.page_setup.paperSize = "8"
        sheet.page_setup.fitToWidth, sheet.page_setup.fitToHeight = 1, 0
        sheet.print_title_rows = "1:1"
        sheet.oddFooter.left.text = "TMC   /   Draft for review   /   &A"
        sheet.oddFooter.right.text = "&P of &N"
        for i, h in enumerate(heads, 1):
            sheet.column_dimensions[get_column_letter(i)].width = widths.get(h, max(14, min(34, len(h) + 5)))
        for n, row in enumerate(chain((heads,), rows), 1):
            cells = []
            if n == 1:
                sheet.row_dimensions[n].height = 32
            elif name in ("Read me", "Site register"):
                sheet.row_dimensions[n].height = 56 if name == "Site register" else 42
            for i, value in enumerate(row):
                if isinstance(value, str):
                    value = ILLEGAL_CHARACTERS_RE.sub(" ", value)
                cell = WriteOnlyCell(sheet, value=value)
                if isinstance(value, str):
                    cell.data_type = "s"
                if n == 1:
                    cell.fill, cell.font, cell.alignment = header, bold, wrap
                else:
                    if name in ("Read me", "Site register"):
                        cell.alignment = wrap
                    if n % 2 == 0:
                        cell.fill = stripe
                    if heads[i] in ("Coverage", "Share status", "Independent classified sample") or (
                        name == "Read me" and i == 1 and row[0] in ("Campaign package", "Count review")
                    ):
                        cell.fill = good if value in ("complete", "recorded", "REVIEW") else alert
                    if name == "Weaving OD" and heads[i] == "Share of approach (%)" and value is not None:
                        cell.value = value / 100
                        cell.number_format = "0.00%"
                cells.append(cell)
            sheet.append(cells)
        if n > 1 and name != "Read me":
            sheet.auto_filter.ref = f"A1:{get_column_letter(len(heads))}{n}"
    result = BytesIO()
    book.save(result)
    return result.getvalue()
