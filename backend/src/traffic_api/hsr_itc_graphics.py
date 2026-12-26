"""Printable chart panels and directed, non-geographic movement schematics."""

from collections import defaultdict
from io import BytesIO
from math import ceil
from pathlib import Path


def _plans(grid):
    routes = defaultdict(set)
    dates = defaultdict(set)
    for (kind, site, stamp, movement), route in grid.items():
        if kind in ("TMC", "OD"):
            dates[site, kind].add(stamp[:10])
            routes[site, kind].add((route[0], movement, route[1]))
    for (site, kind), paths in sorted(routes.items()):
        origins = sorted({a for a, _, _ in paths})
        exits = sorted({b for _, _, b in paths})
        if len(origins) > 12 or len(exits) > 12:
            raise ValueError("A movement schematic supports at most 12 gates per site.")
        yield site, kind, sorted(dates[site, kind]), sorted(paths), origins, exits


def movement_rows(grid):
    for site, kind, dates, paths, origins, exits in _plans(grid):
        for source, label, target in paths:
            yield [
                site, kind, ", ".join(dates), f"A{origins.index(source)+1}", source, label,
                f"X{exits.index(target)+1}", target,
            ]


def _links(grid, maps):
    groups = sorted({(site, direction) for kind, site, _, direction in grid if kind == "ATC"})
    height = 24 + len(set(maps["tube_classes"].values()) | {"UNKNOWN"})
    for i, (site, direction) in enumerate(groups):
        yield site, direction, 2 + i * height, height


def _panels(sheet, grid, maps):
    if sheet.title == "Movement plan":
        offset = 2
        for _, _, _, paths, _, _ in _plans(grid):
            count = len(paths)
            yield offset, count, max(40, ceil(340 / count))
            offset += count
    else:
        for _, _, start, count in _links(grid, maps):
            yield start, count, 18


def configure_sheet(sheet, head, plan, grid, maps):
    """Call before writing the header. Each graph stays beside its source block."""
    from openpyxl.utils import get_column_letter
    from openpyxl.worksheet.pagebreak import Break
    from openpyxl.worksheet.worksheet import Worksheet

    if sheet.title not in ("Movement plan", "ATC charts") and not sheet.title.startswith("TMC "):
        return
    sheet.page_setup.orientation = "landscape"
    sheet.page_setup.paperSize = Worksheet.PAPERSIZE_A3
    sheet.print_title_rows = "1:1"
    sheet.page_margins.left = sheet.page_margins.right = 0.35
    sheet.page_margins.top = sheet.page_margins.bottom = 0.45
    sheet.oddFooter.left.text = "Draft    /    Dubai local time"
    sheet.oddFooter.right.text = "Page &P of &N"
    if sheet.title.startswith("TMC "):
        sheet.sheet_properties.pageSetUpPr.fitToPage = True
        sheet.page_setup.fitToWidth = 1
        sheet.page_setup.fitToHeight = 0
        for i, name in enumerate(head, 1):
            width = 26 if name in ("location_id", "origin", "destination", "movement") else 15
            sheet.column_dimensions[get_column_letter(i)].width = max(width, len(name) + 4)
        return
    # Eight data columns plus a wide, otherwise empty column dedicated to artwork.
    movement = sheet.title == "Movement plan"
    widths = (17, 9, 26, 12, 23, 24, 10, 23, 107) if movement else (17, 17, 16, 18, 21, 14, 19, 15, 107)
    for i, width in enumerate(widths, 1):
        sheet.column_dimensions[get_column_letter(i)].width = width
    # Manual site breaks are otherwise ignored by Excel's fit-to-page mode.
    sheet.sheet_properties.pageSetUpPr.fitToPage = False
    sheet.page_setup.fitToWidth = sheet.page_setup.fitToHeight = None
    sheet.page_setup.scale = 74
    sheet.sheet_view.zoomScale = 80
    last = 1
    for start, count, height in _panels(sheet, grid, maps):
        last = start + count - 1
        per_page = max(1, int(750 / height))
        for i in range(count):
            if not i % per_page and start + i > 2:
                sheet.row_breaks.append(Break(id=start + i - 1))
            sheet.row_dimensions[start + i].height = height
    sheet.print_area = f"A1:I{last}"


def _anchor(row, width, height):
    from openpyxl.drawing.spreadsheet_drawing import AnchorMarker, OneCellAnchor
    from openpyxl.drawing.xdr import XDRPositiveSize2D
    from openpyxl.utils.units import pixels_to_EMU

    # Keep strokes off the manual page break between adjacent survey panels.
    return OneCellAnchor(
        _from=AnchorMarker(col=8, row=row - 1, colOff=pixels_to_EMU(5), rowOff=pixels_to_EMU(4)),
        ext=XDRPositiveSize2D(pixels_to_EMU(width), pixels_to_EMU(height)),
    )


def style_chart(chart, title, x_label, y_label):
    """Explicit axes prevent Excel from overlaying titles or hiding tick labels."""
    from openpyxl.chart.axis import ChartLines
    from openpyxl.chart.shapes import GraphicalProperties
    from openpyxl.drawing.line import LineProperties

    chart.display_blanks = "gap"
    chart.title = title
    chart.title.overlay = False
    chart.varyColors = False
    chart.y_axis.scaling.min = 0
    chart.y_axis.majorGridlines = ChartLines(
        spPr=GraphicalProperties(ln=LineProperties(solidFill="D9E5E8", w=9000))
    )
    for axis, name in ((chart.x_axis, x_label), (chart.y_axis, y_label)):
        axis.delete = False
        axis.tickLblPos = "low"
        axis.title = name
        axis.title.overlay = False


def _atc_charts(sheet, grid, maps):
    from openpyxl.chart import BarChart, LineChart, Reference
    from openpyxl.chart.data_source import AxDataSource, StrRef

    for site, direction, start, count in _links(grid, maps):
        for weekly in (False, True):
            first, last = (start + 24, start + count - 1) if weekly else (start, start + 23)
            chart = BarChart() if weekly else LineChart()
            chart.legend = None
            metric = "Weekly volume" if weekly else "Seven-day hourly profile"
            style_chart(
                chart, f"{site} / {direction} / {metric}",
                "Reported class" if weekly else "Hour of day (Dubai)",
                "Vehicles per week" if weekly else "Mean vehicles per hour",
            )
            if not weekly:
                chart.x_axis.tickLblSkip = 2
            chart.add_data(Reference(sheet, min_col=8, min_row=first, max_row=last))
            categories = Reference(sheet, min_col=5, min_row=first, max_row=last)
            series = chart.series[0]
            series.cat = AxDataSource(strRef=StrRef(f=str(categories)))
            if weekly:
                chart.type = "col"
                series.graphicalProperties.solidFill = "007C78"
                series.graphicalProperties.line.noFill = True
            else:
                series.graphicalProperties.line.solidFill = "174D72"
                series.graphicalProperties.line.width = 26000
                series.marker.symbol = "circle"
                series.marker.size = 4
                series.smooth = False
            sheet.add_chart(chart, _anchor(start + (12 if weekly else 0), 687, 275))


def _schematic(site, kind, dates, paths, origins, exits, info):
    """A gate-to-gate plan, deliberately free of inferred bearings or road geometry."""
    from PIL import Image, ImageDraw, ImageFont
    import reportlab

    # Double the embedded resolution for printed handovers. Use bundled fonts offline.
    canvas = Image.new("RGB", (1360, 880), "white")
    draw = ImageDraw.Draw(canvas)
    fonts = Path(reportlab.__file__).parent / "fonts"
    navy, teal, pale = "#123B52", "#006F6A", "#EDF5F6"
    cache = {}

    def text(x, y, value, size, color=navy, *, bold=False, width=0, anchor="lm"):
        if (size, bold) not in cache:
            font = fonts / ("VeraBd.ttf" if bold else "Vera.ttf")
            try:
                cache[size, bold] = ImageFont.truetype(str(font), size)
            except OSError:
                cache[size, bold] = ImageFont.load_default(size=size)
        face = cache[size, bold]
        if width and face.getlength(value) > width:
            while value and face.getlength(value + "...") > width:
                value = value[:-1]
            value += "..."
        draw.text((x, y), value, fill=color, font=face, anchor=anchor)

    draw.rectangle((0, 0, 1359, 122), fill=navy)
    name = info.name if info else site
    text(28, 34, f"{site}   /   {kind}   /   {name}", 29, "white", bold=True, width=1302)
    coords = "Coordinates pending"
    if info and info.latitude is not None and info.longitude is not None:
        coords = f"{info.latitude:.6f}, {info.longitude:.6f}"
    text(28, 87, f"{', '.join(dates)}    |    {coords}", 23, "white", width=1300)
    if len(paths) <= 12:
        text(30, 162, "APPROACH", 23, teal, bold=True)
        text(680, 162, "PERMITTED MOVEMENT", 23, teal, bold=True, anchor="mm")
        text(975, 162, "EXIT", 23, teal, bold=True)
        height = min(96, 618 // len(paths))
        for i, (origin, label, destination) in enumerate(paths):
            top = 193 + i * height
            mid = top + height // 2
            if not i % 2:
                draw.rectangle((14, top, 1345, top + height), fill=pale)
            text(30, mid, f"A{origins.index(origin)+1}   {origin}", 24, width=355)
            text(680, mid, label, 25, navy, bold=True, width=370, anchor="mm")
            text(975, mid, f"X{exits.index(destination)+1}   {destination}", 24, width=349)
            for x in (397, 876):
                draw.line((x, mid, x + 65, mid), fill=teal, width=5)
                draw.polygon([(x + 65, mid - 10), (x + 85, mid), (x + 65, mid + 10)], fill=teal)
    else:
        # Dense intersections use the same route IDs as the companion legend, so
        # crossed arrows never hide paths. Blank cells have no configured route.
        text(32, 166, "ENTRY TO EXIT", 21, teal, bold=True)
        width, height = 1116 // len(exits), min(90, 618 // len(origins))
        lookup = {(a, b): m.split()[0] for a, m, b in paths}
        for j in range(len(exits)):
            text(228 + (j + .5) * width, 166, f"X{j+1}", 23, teal, bold=True, anchor="mm")
        for i, origin in enumerate(origins):
            top = 193 + i * height
            text(32, top + height // 2, f"A{i+1}   {origin}", 22, width=183)
            for j, destination in enumerate(exits):
                left = 228 + j * width
                label = lookup.get((origin, destination))
                draw.rectangle((left, top, left + width - 4, top + height - 4), fill=pale if label else "#F8F9FA")
                if label:
                    text(left + width / 2, top + height / 2, label, 22, bold=True, width=width-8, anchor="mm")
    text(30, 847, "Configured paths only. Schematic, not to scale. See the adjacent table for full gate names.", 24, teal)
    buffer = BytesIO()
    canvas.save(buffer, "PNG")
    buffer.seek(0)
    return buffer


def add_graphics(book, plan, grid, records, maps):
    """Attach native chart references and one labelled schematic per video site."""
    from openpyxl.drawing.image import Image

    if "ATC charts" in book.sheetnames:
        _atc_charts(book["ATC charts"], grid, maps)
    if "Movement plan" in book.sheetnames:
        sites = {site.id: site for site in plan.sites}
        row = 2
        for site, kind, dates, paths, origins, exits in _plans(grid):
            image = Image(_schematic(site, kind, dates, paths, origins, exits, sites.get(site)))
            image.width, image.height = 680, 440
            book["Movement plan"].add_image(image, _anchor(row, 680, 440))
            row += len(paths)
