#!/usr/bin/env python3
"""Download the school's replacement PDF and extract class 11.1's day."""

from __future__ import annotations

import argparse
import datetime as dt
import json
import re
import sys
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from zoneinfo import ZoneInfo

import fitz
import pytesseract
import requests
from bs4 import BeautifulSoup
from PIL import Image, ImageOps
from pytesseract import Output

PAGE_URL = "https://co-kudrovo-r41.gosweb.gosuslugi.ru/glavnoe/raspisanie/"
MOSCOW = ZoneInfo("Europe/Moscow")
CLASS_LABEL = "11.1"
UA = "Mozilla/5.0 (compatible; SchoolScheduleWidget/1.0)"
LESSON_TIMES = {
    0: ("08:00", "08:20"),
    1: ("08:30", "09:05"),
    2: ("09:20", "09:55"),
    3: ("10:10", "10:45"),
    4: ("10:55", "11:30"),
    5: ("11:50", "12:25"),
    6: ("12:45", "13:20"),
    7: ("13:30", "14:05"),
}


@dataclass
class Word:
    text: str
    x0: float
    y0: float
    x1: float
    y1: float


def target_date(now: dt.datetime) -> dt.date:
    """The evening jobs prepare tomorrow; the 06:30 job refreshes today."""
    day = now.date() if now.hour < 12 else now.date() + dt.timedelta(days=1)
    # There is no Sunday timetable; Sunday evening prepares Monday.
    if day.weekday() == 6:
        day += dt.timedelta(days=1)
    return day


def fetch_pdf(target: dt.date) -> tuple[bytes, str]:
    response = requests.get(PAGE_URL, headers={"User-Agent": UA}, timeout=30)
    response.raise_for_status()
    soup = BeautifulSoup(response.text, "html.parser")
    links: list[tuple[str, str]] = []
    for link in soup.find_all("a", href=True):
        label = " ".join(link.get_text(" ", strip=True).split())
        href = requests.compat.urljoin(PAGE_URL, link["href"])
        if "замен" in label.casefold() and href.lower().endswith(".pdf"):
            links.append((href, label))

    # Prefer the PDF whose visible date matches the day requested. The site may
    # show several duplicate links or date formats, so also try filenames.
    candidates = []
    for href, label in links:
        haystack = f"{label} {href}"
        dates = re.findall(r"(?<!\d)(\d{1,2})[.\-/](\d{1,2})(?:[.\-/](\d{2,4}))?", haystack)
        matches_target = any(
            int(day) == target.day and int(month) == target.month
            and (not year or int(year) % 100 == target.year % 100)
            for day, month, year in dates
        )
        candidates.append((not matches_target, href, label))
    if not candidates:
        raise RuntimeError("На странице школы не найдены PDF-файлы замен")
    candidates.sort(key=lambda item: item[0])

    errors = []
    for _, href, label in candidates:
        try:
            pdf_response = requests.get(href, headers={"User-Agent": UA}, timeout=60)
            pdf_response.raise_for_status()
            if pdf_response.content[:4] == b"%PDF":
                return pdf_response.content, href
            errors.append(f"{href}: ответ не похож на PDF")
        except requests.RequestException as exc:
            errors.append(f"{href}: {exc}")
    raise RuntimeError("Не удалось скачать PDF: " + "; ".join(errors))


def ocr_page(page: fitz.Page) -> tuple[Image.Image, list[Word]]:
    # Render relative to page dimensions. All later coordinates are in PDF points.
    scale = 3.0
    pix = page.get_pixmap(matrix=fitz.Matrix(scale, scale), alpha=False)
    image = Image.open(BytesIO(pix.tobytes("png"))).convert("RGB")
    data = pytesseract.image_to_data(
        ImageOps.autocontrast(image), lang="rus", config="--psm 11",
        output_type=Output.DICT,
    )
    words = []
    for i, raw in enumerate(data["text"]):
        text = raw.strip()
        if not text:
            continue
        x0 = float(data["left"][i]) / scale
        y0 = float(data["top"][i]) / scale
        x1 = x0 + float(data["width"][i]) / scale
        y1 = y0 + float(data["height"][i]) / scale
        words.append(Word(text, x0, y0, x1, y1))
    return image, words


def horizontal_rules(page: fitz.Page) -> list[float]:
    """Collect horizontal vector rules; robust to a shifted/scaled table."""
    found = []
    for drawing in page.get_drawings():
        for item in drawing["items"]:
            if item[0] == "l":
                p0, p1 = item[1], item[2]
                if abs(p0.y - p1.y) <= 1.2 and abs(p0.x - p1.x) > 8:
                    found.append((p0.y + p1.y) / 2)
            elif item[0] == "re":
                rect = item[1]
                if rect.width > 8:
                    found.extend([rect.y0, rect.y1])
    # Merge nearly overlapping line segments.
    merged = []
    for y in sorted(found):
        if merged and abs(y - merged[-1]) < 1.5:
            merged[-1] = (merged[-1] + y) / 2
        else:
            merged.append(y)
    return merged


def locate_class(words: list[Word]) -> Word | None:
    candidates = [w for w in words if re.fullmatch(r"11\s*[.,]\s*1\.?", w.text.strip())]
    # Header occurrences sit above the timetable body. If OCR sees a lesson
    # numbered 11.1 elsewhere, choose the highest occurrence on the page.
    return min(candidates, key=lambda w: w.y0) if candidates else None


def class_bounds(page: fitz.Page, words: list[Word], header: Word) -> tuple[float, float, float]:
    """Infer class columns from the header and the table's vector separators."""
    rules = horizontal_rules(page)
    # Header row spans the whole class group, while columns beneath it may split
    # by subgroup. Find its nearest upper/lower horizontal rules, then the closest
    # enclosing vertical separators at that y band.
    above = [y for y in rules if y < header.y0]
    below = [y for y in rules if y > header.y1]
    if not above or not below:
        raise RuntimeError("Не удалось определить границы строки заголовка 11.1")
    y_top, y_bottom = max(above), min(below)
    # Only use verticals that border the class-title row. A subgroup divider
    # starts below this row and must not be mistaken for the class's outer edge.
    relevant = []
    for drawing in page.get_drawings():
        for item in drawing["items"]:
            if item[0] == "l":
                p0, p1 = item[1], item[2]
                if abs(p0.x - p1.x) <= 1.2 and abs(p0.y - p1.y) > 8:
                    low, high = min(p0.y, p1.y), max(p0.y, p1.y)
                    if low <= y_bottom + 0.1 and high >= y_top - 0.1:
                        relevant.append((p0.x + p1.x) / 2)
            elif item[0] == "re":
                rect = item[1]
                if rect.y0 <= y_bottom + 0.1 and rect.y1 >= y_top - 0.1:
                    relevant.extend([rect.x0, rect.x1])
    # The enclosing header edges are the nearest vector x-lines to either side
    # of the OCR header center; use header text extent as a fallback.
    lefts = [x for x in relevant if x < header.x0]
    rights = [x for x in relevant if x > header.x1]
    if not lefts or not rights:
        raise RuntimeError("Не удалось найти боковые границы столбца 11.1")
    x0, x1 = max(lefts), min(rights)
    # Some PDFs have split header text and a merged header; widen to the next
    # rule if the OCR label appears close to an edge.
    if not 80 <= x1 - x0 <= 350:
        raise RuntimeError("Необычная ширина колонки 11.1; отказ от неверного расписания")
    return x0, x1, y_bottom


def yellow_ratio(image: Image.Image, box: tuple[float, float, float, float], scale: float) -> float:
    x0, y0, x1, y1 = [max(0, int(v * scale)) for v in box]
    crop = image.crop((x0, y0, min(image.width, int(x1)), min(image.height, int(y1))))
    if crop.width == 0 or crop.height == 0:
        return 0
    pixels = list(crop.getdata())
    yellow = sum(1 for r, g, b in pixels if r > 210 and g > 170 and b < 100 and r - b > 100)
    return yellow / len(pixels)


def parse_class_page(page: fitz.Page, header_hint: Word | None = None) -> list[dict]:
    image, words = ocr_page(page)
    digital_words = [Word(str(w[4]), float(w[0]), float(w[1]), float(w[2]), float(w[3]))
                       for w in page.get_text("words")]
    header = header_hint or locate_class(words)
    if not header:
        return []
    x0, x1, header_bottom = class_bounds(page, words, header)
    print(f"Detected class 11.1 bounds x={x0:.1f}..{x1:.1f}, header y={header_bottom:.1f}")
    rules = [y for y in horizontal_rules(page) if y > header_bottom + 2]
    # Use the adjacent time column to identify actual timetable rows. This skips
    # the 1/2 subgroup heading and remains correct when the table moves on page.
    rows = []
    for top, bottom in zip(rules, rules[1:]):
        if not 24 <= bottom - top <= 105:
            continue
        row_words = [w for w in words if top <= (w.y0 + w.y1) / 2 < bottom]
        time_words = [w for w in row_words if x0 - 82 <= (w.x0 + w.x1) / 2 < x0]
        has_time = any(re.search(r"\d{1,2}[.:]\d{2}", w.text) for w in time_words)
        # OCR often separates the two sides of a range into adjacent tokens.
        if has_time:
            rows.append((top, bottom))
    if not rows:
        raise RuntimeError("В таблице не обнаружены строки уроков класса 11.1")

    # Keep vector line extents: some timetable rows merge both subgroups, while
    # other rows draw a divider between them.
    vertical_segments = []
    for drawing in page.get_drawings():
        for item in drawing["items"]:
            if item[0] == "l":
                p0, p1 = item[1], item[2]
                if abs(p0.x - p1.x) <= 1.2 and abs(p0.y - p1.y) > 8:
                    vertical_segments.append(((p0.x + p1.x) / 2, min(p0.y, p1.y), max(p0.y, p1.y)))
            elif item[0] == "re":
                rect = item[1]
                vertical_segments.extend([(rect.x0, rect.y0, rect.y1), (rect.x1, rect.y0, rect.y1)])
    scale = 3.0
    lessons = []
    lesson_number = 0
    for top, bottom in rows:
        if lesson_number > 7:
            break
        row_words = [w for w in words if top <= (w.y0 + w.y1) / 2 < bottom
                     and x0 - 82 <= (w.x0 + w.x1) / 2 < x0]
        row_words.sort(key=lambda w: (w.y0, w.x0))
        row_clock = " ".join(w.text for w in row_words).replace(",", ".")
        room_hits = [w.text for w in digital_words
                     if re.search(r"\d[.,]\d[.,]\d{2,}", w.text)
                     and x0 <= (w.x0 + w.x1) / 2 <= x1
                     and top <= (w.y0 + w.y1) / 2 < bottom]
        print(f"Row y={top:.1f}..{bottom:.1f}, clock={row_clock!r}, room labels={room_hits}")
        clock_match = re.search(r"(\d{1,2})[.:](\d{2})", row_clock)
        first_clock = tuple(map(int, clock_match.groups())) if clock_match else None
        clock_numbers = {
            (8, 0): 0, (8, 30): 1, (9, 20): 2, (10, 10): 3,
            (10, 55): 4, (11, 50): 5, (12, 45): 6, (13, 30): 7,
        }
        # A long table can contain horizontal dividers from adjacent classes.
        # Their band may hold the end of one time range; only use recognized
        # lesson starts, never the trailing 09:05/09:55/etc. as extra lessons.
        if first_clock not in clock_numbers:
            continue
        # Split this row only if an actual vertical line crosses it. PDF tables
        # often merge subgroup 1 and 2 for a shared lesson.
        splits = sorted({x for x, y0, y1 in vertical_segments
                         if x0 + 8 < x < x1 - 8 and min(y1, bottom) - max(y0, top) > 10})
        center = (x0 + x1) / 2
        split = min(splits, key=lambda x: abs(x - center)) if splits else None
        edges = [x0] + ([split] if split is not None else []) + [x1]
        cells = list(zip(edges, edges[1:]))
        combined = []
        for cell_x0, cell_x1 in cells:
            # Subject and cabinet are at the top of a lesson cell; cutting off
            # the lower teacher line makes the OCR less likely to mix it in.
            content_fraction = 0.92 if first_clock == (8, 0) else 0.58
            box = (cell_x0 + 1, top + 1, cell_x1 - 1, top + (bottom - top) * content_fraction)
            crop = image.crop(tuple(int(v * scale) for v in box))
            text = pytesseract.image_to_string(
                ImageOps.autocontrast(crop), lang="rus", config="--psm 6"
            )
            clean = " ".join(text.split())
            if clean:
                whole_box = (cell_x0 + 1, top + 1, cell_x1 - 1, bottom - 1)
                # Numeric room labels survive the PDF's broken Cyrillic font
                # mapping, so read them from vector text at this cell position.
                numeric_rooms = [w for w in digital_words
                                 if re.search(r"\d[.,]\d[.,]\d{2,}", w.text)
                                 and cell_x0 - 1 <= (w.x0 + w.x1) / 2 <= cell_x1 + 1
                                 and top <= (w.y0 + w.y1) / 2 < top + (bottom - top) * 0.62]
                numeric_rooms.sort(key=lambda w: abs((w.y0 + w.y1) / 2 - (top + bottom) / 2))
                vector_room = numeric_rooms[0].text if numeric_rooms else None
                room_word_box = ((numeric_rooms[0].x0, numeric_rooms[0].y0,
                                  numeric_rooms[0].x1, numeric_rooms[0].y1)
                                 if numeric_rooms else None)
                combined.append((clean, yellow_ratio(image, whole_box, scale), text, vector_room,
                                 whole_box, room_word_box))
        # Blank or fully yellow cells marked “Нет урока” are intentionally omitted.
        meaningful = [(text, yellow, raw, room_text, box, room_word_box)
                      for text, yellow, raw, room_text, box, room_word_box in combined
                      if not re.search(r"нет\s+урока", text, re.I)
                      and re.search(r"[А-Яа-яЁёA-Za-z]{3,}", text)]
        texts = [t for t, _, _, _, _, _ in meaningful]
        full = " / ".join(texts)
        is_class_hour = bool(re.search(r"классн\w*\s+час", full, re.I))
        if first_clock in clock_numbers:
            number = clock_numbers[first_clock]
        elif is_class_hour:
            number = 0
        else:
            lesson_number += 1
            number = lesson_number
        if not meaningful:
            continue
        room_match = re.search(r"\b\d[.,]\d[.,]\d{2,}(?:[-/]\d[.,]?\d+)?\b", full)
        vector_rooms = [room for _, _, _, room, _, _ in meaningful if room]
        room = (vector_rooms[0] if vector_rooms else room_match.group(0) if room_match else None)
        room = room.rstrip(".").replace(",", ".") if room else None
        # OCR cell text is multi-line: remove room and teacher after vertical bar
        # where available, keeping the lesson's first textual line.
        subject_chunks = []
        for text, _, raw, _, _, _ in meaningful:
            lines = [re.sub(r"\s+", " ", line).strip(" .|:-")
                     for line in raw.splitlines() if line.strip()]
            # Use OCR's first text line. If a wrapped subject continues onto a
            # line containing the room, append only the part before the room.
            first = lines[0] if lines else text
            if (room_match and len(lines) > 1
                    and not re.search(r"\b\d[.,]\d[.,]\d{2,}", first)
                    and len(first) < 14):
                first += " " + re.split(r"\b\d[.,]\d[.,]\d{2,}", lines[1])[0]
            subject = re.split(r"\b\d[.,]\d[.,]\d{2,}", first)[0]
            subject = re.sub(r"\s+", " ", subject).strip(" .|:-")
            letters = re.sub(r"[^А-Яа-яЁё]", "", subject)
            if (subject and (len(letters) >= 5 or subject.upper() in {"ИЗО", "ОБЖ", "МХК"})
                    and subject.casefold() not in {s.casefold() for s in subject_chunks}):
                subject_chunks.append(subject)
        if not subject_chunks:
            continue
        subject = " / ".join(subject_chunks)
        folded = subject.casefold()
        if re.search(r"классн\w*\s+час", folded):
            subject = "Классный час"
        elif folded.startswith("русский"):
            subject = "Русский язык"
        elif folded.startswith("информа") or folded.startswith("информат"):
            subject = "Информатика"
        # A lesson is yellow when most of its cell is filled. A small yellow
        # patch around just the cabinet is handled separately below.
        is_substitution = any(yellow > 0.42 for _, yellow, _, _, _, _ in meaningful)
        room_yellow = False
        for _, _, _, room_text, _, room_word_box in meaningful:
            if room_text and room_word_box and yellow_ratio(image, room_word_box, scale) > 0.22:
                room_yellow = True
        if re.search(r"нет\s+урока", full, re.I):
            continue
        lessons.append({
            "number": number,
            "start": LESSON_TIMES[number][0] if number in LESSON_TIMES else None,
            "end": LESSON_TIMES[number][1] if number in LESSON_TIMES else None,
            "subject": subject,
            "room": room,
            "substitution": is_substitution,
            "roomHighlighted": room_yellow,
        })
    return lessons


def parse_pdf(pdf_bytes: bytes, source_url: str, day: dt.date) -> dict:
    document = fitz.open(stream=pdf_bytes, filetype="pdf")
    selected: tuple[int, Word] | None = None
    for page_index, page in enumerate(document):
        # These PDFs contain searchable vector text even though their embedded
        # font map garbles Cyrillic. The numeric class label remains readable.
        digital_words = [Word(str(w[4]), float(w[0]), float(w[1]), float(w[2]), float(w[3]))
                           for w in page.get_text("words")]
        header = locate_class(digital_words)
        if not header:
            # Some future schedules may be scanned images; OCR only as fallback.
            _, ocr_words = ocr_page(page)
            header = locate_class(ocr_words)
        if header:
            selected = (page_index, header)
            break
    if selected:
        page_index, header = selected
        page = document[page_index]
        lessons = parse_class_page(page, header)
        return {
            "date": day.isoformat(),
            "class": CLASS_LABEL,
            "location": "Берёзовая, 1",
            "source": source_url,
            "updatedAt": dt.datetime.now(MOSCOW).isoformat(timespec="minutes"),
            "page": page_index + 1,
            "lessons": lessons,
        }
    raise RuntimeError("В PDF нет страницы с классом 11.1; расписание не опубликовано")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, default=Path("docs/data.json"))
    parser.add_argument("--date", help="Override target date (YYYY-MM-DD), for manual runs")
    args = parser.parse_args()
    now = dt.datetime.now(MOSCOW)
    day = dt.date.fromisoformat(args.date) if args.date else target_date(now)
    try:
        pdf, url = fetch_pdf(day)
        data = parse_pdf(pdf, url, day)
        if not data["lessons"]:
            raise RuntimeError("OCR не распознал ни одного урока; старые данные сохранены")
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(f"Published {len(data['lessons'])} lessons for {day} from {url}")
        return 0
    except Exception as exc:
        print(f"Schedule update failed: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
