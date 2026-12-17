"""Plain-text and PDF renderings of the duty list (no third-party dependency)."""
from datetime import date

# Line styles: "title" and "day" are bold, "item" is indented.
Line = tuple[str, str]


def build_lines(start: date, end: date, schedule: dict[str, dict[str, list[str]]]) -> list[Line]:
    """schedule: day (ISO) -> event name -> member names, already sorted."""
    lines: list[Line] = [("title", f"Duties from {start:%d/%m/%Y} to {end:%d/%m/%Y}")]
    if not schedule:
        lines.append(("item", "Nobody is scheduled in this period."))
    for day, events in schedule.items():
        lines.append(("day", f"{date.fromisoformat(day):%A %d/%m/%Y}"))
        for event, names in events.items():
            lines.append(("item", f"{event}: {', '.join(names)}"))
    return lines


def to_text(lines: list[Line]) -> str:
    out = []
    for style, text in lines:
        if style == "title":
            out += [text, "=" * len(text)]
        elif style == "day":
            out += ["", text]
        else:
            out.append(f"  - {text}")
    return "\n".join(out) + "\n"


def _pdf_str(text: str) -> bytes:
    # Standard PDF fonts only cover Latin-1 / cp1252: other characters (emoji…) become "?".
    data = text.encode("cp1252", errors="replace")
    return data.replace(b"\\", b"\\\\").replace(b"(", b"\\(").replace(b")", b"\\)")


def to_pdf(lines: list[Line]) -> bytes:
    width, height, margin, leading = 595, 842, 50, 15
    per_page = (height - 2 * margin) // leading
    pages: list[list[Line]] = [[]]
    for line in lines:
        # Start a new page rather than leaving a day title alone at the bottom.
        needed = 2 if line[0] == "day" else 1
        if len(pages[-1]) + needed > per_page:
            pages.append([])
        pages[-1].append(line)

    # Objects: 1 catalog, 2 page tree, 3 regular font, 4 bold font, then (content, page) per page.
    objects: list[bytes] = [b"", b"", b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>",
                            b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold /Encoding /WinAnsiEncoding >>"]
    kids = []
    for page in pages:
        ops = [b"BT", f"{leading} TL".encode(), f"{margin} {height - margin} Td".encode()]
        for style, text in page:
            font, size, indent = {"title": ("F2", 16, ""), "day": ("F2", 11, ""), "item": ("F1", 10, "   ")}[style]
            gap = 8 if style == "day" else 0
            ops.append(f"/{font} {size} Tf".encode())
            if gap:
                ops.append(f"0 -{gap} Td".encode())
            ops.append(b"(" + indent.encode() + _pdf_str(text) + b") '")
        ops.append(b"ET")
        stream = b"\n".join(ops)
        objects.append(b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream")
        content_id = len(objects)
        objects.append(
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {width} {height}] "
            f"/Resources << /Font << /F1 3 0 R /F2 4 0 R >> >> /Contents {content_id} 0 R >>".encode()
        )
        kids.append(f"{len(objects)} 0 R")
    objects[0] = b"<< /Type /Catalog /Pages 2 0 R >>"
    objects[1] = f"<< /Type /Pages /Kids [{' '.join(kids)}] /Count {len(pages)} >>".encode()

    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for number, body in enumerate(objects, 1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % number + body + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
    for offset in offsets:
        out += b"%010d 00000 n \n" % offset
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objects) + 1, xref)
    return bytes(out)
