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
        # A dated PDF for a different day is stale. Keep only matching dates;
        # undated documents remain eligible as a fallback.
        if matches_target or not dates:
            candidates.append((not matches_target, href, label))
    if not candidates:
        raise RuntimeError(f"На странице школы нет PDF замен на {target:%d.%m.%Y}")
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


def class_horizontal_rules(page: fitz.Page, x0: float, x1: float) -> list[float]:
    """Keep only row borders that cover the class group, not neighboring grids."""
    segments = []
    for drawing in page.get_drawings():
        for item in drawing["items"]:
            if item[0] == "l":
                p0, p1 = item[1], item[2]
                if abs(p0.y - p1.y) <= 1.2 and abs(p0.x - p1.x) > 8:
                    segments.append(((p0.y + p1.y) / 2, min(p0.x, p1.x), max(p0.x, p1.x)))
            elif item[0] == "re":
                rect = item[1]
                if rect.width > 8:
                    segments.extend([(rect.y0, rect.x0, rect.x1), (rect.y1, rect.x0, rect.x1)])
    clusters = []
    for y, left, right in sorted(segments):
        if clusters and abs(y - clusters[-1][0]) < 1.5:
            clusters[-1][1].append((left, right))
        else:
            clusters.append([y, [(left, right)]])
    required = (x1 - x0) * 0.42
    result = []
    for y, intervals in clusters:
        clipped = sorted((max(x0, left), min(x1, right)) for left, right in intervals
                         if min(x1, right) > max(x0, left))
        coverage = 0.0
        if clipped:
            left, right = clipped[0]
            for next_left, next_right in clipped[1:]:
                if next_left <= right + 1.5:
                    right = max(right, next_right)
                else:
                    coverage += right - left
                    left, right = next_left, next_right
            coverage += right - left
        if coverage >= required:
            result.append(y)
    return result


def locate_class(words: list[Word]) -> Word | None:
    candidates = [w for w in words if re.fullmatch(r"11\s*[.,]\s*1\.?", w.text.strip())]
    # Header occurrences sit above the timetable body. If OCR sees a lesson
    # numbered 11.1 elsewhere, choose the highest occurrence on the page.
    return min(candidates, key=lambda w: w.y0) if candidates else None


def class_bounds(page: fitz.Page, words: list[Word], header: Word) -> tuple[float, float, float, float]:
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
    return x0, x1, y_top, y_bottom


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
    x0, x1, header_top, header_bottom = class_bounds(page, words, header)
    rules = class_horizontal_rules(page, x0, x1)
    # Timetable headings can sit above or below the lesson grid. Find each row
    # from its printed start time in the adjacent time column, then use the
    # nearest horizontal rules for that row's bounds.
    time_x0, time_x1 = x0 - 95, x0 - 18
    start_tokens = []
    for word in digital_words:
        cx = (word.x0 + word.x1) / 2
        raw = word.text.strip().replace(",", ".")
        match = re.fullmatch(r"(\d{1,2})[.:](\d{2})-", raw)
        if match and time_x0 <= cx <= time_x1:
            start_tokens.append((word, match))

    rows = []
    for token, match in sorted(start_tokens, key=lambda pair: pair[0].y0):
        center_y = (token.y0 + token.y1) / 2
        above = [y for y in rules if y < center_y]
        below = [y for y in rules if y > center_y]
        if not above or not below:
            continue
        top, bottom = max(above), min(below)
        if not 12 <= bottom - top <= 115:
            continue
        start = f"{int(match.group(1)):02d}:{match.group(2)}"
        time_words = [w for w in digital_words
                      if time_x0 <= (w.x0 + w.x1) / 2 <= time_x1
                      and center_y < (w.y0 + w.y1) / 2 <= center_y + 34
                      and re.fullmatch(r"\d{1,2}[.:,]\d{2}", w.text.strip())]
        time_words.sort(key=lambda w: w.y0)
        end = None
        if time_words:
            end_match = re.fullmatch(r"\d{1,2}[.:,](\d{2})", time_words[0].text.strip())
            if end_match:
                hour_match = re.search(r"(\d{1,2})[.:,]\d{2}", time_words[0].text.strip())
                end = f"{int(hour_match.group(1)):02d}:{end_match.group(1)}"
                end_center = (time_words[0].y0 + time_words[0].y1) / 2
                later_rules = [y for y in rules if y > end_center]
                if later_rules:
                    bottom = max(bottom, min(later_rules))
        # Ignore the 11.1 title row itself and duplicate start labels.
        if top < header_bottom and bottom > header_top:
            continue
        number_words = [w for w in digital_words
                        if x0 - 112 <= (w.x0 + w.x1) / 2 < x0 - 52
                        and top - 2 <= (w.y0 + w.y1) / 2 < bottom + 2
                        and re.fullmatch(r"[1-7]", w.text.strip())]
        number_words.sort(key=lambda w: abs((w.y0 + w.y1) / 2 - center_y))
        rows.append((top, bottom, start, end, int(number_words[0].text) if number_words else None))
    # A time token can border two adjacent PDF shapes; retain one best band per
    # start time and vertical position.
    rows = list({(round((top + bottom) / 2, 1), start): (top, bottom, start, end, number)
                 for top, bottom, start, end, number in rows}.values())
    rows.sort(key=lambda row: row[0])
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
    for row_index, (top, bottom, start_time, end_time, printed_number) in enumerate(rows, start=1):
        row_words = [w for w in words if top <= (w.y0 + w.y1) / 2 < bottom
                     and x0 - 82 <= (w.x0 + w.x1) / 2 < x0]
        number = printed_number if printed_number is not None else (0 if start_time == "08:00" else row_index)
        row_room_words = [w for w in digital_words
                          if re.search(r"\d[.,]\d[.,]\d{2,}", w.text)
                          and x0 <= (w.x0 + w.x1) / 2 <= x1
                          and top <= (w.y0 + w.y1) / 2 < bottom]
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
            content_fraction = 0.92 if number == 0 else 0.68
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
        if not meaningful:
            continue
        room_match = re.search(r"\b\d[.,]\d[.,]\d{2,}(?:[-/]\d[.,]?\d+)?\b", full)
        vector_rooms = list(dict.fromkeys(
            w.text.rstrip(".").replace(",", ".") for w in row_room_words
        ))
        vector_rooms.extend(room for room in list(dict.fromkeys(
            room.rstrip(".").replace(",", ".")
            for _, _, _, room, _, _ in meaningful if room
        )) if room not in vector_rooms)
        room = " / ".join(vector_rooms) if vector_rooms else room_match.group(0).rstrip(".").replace(",", ".") if room_match else None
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
        if number == 0 or re.search(r"классн\w*\s+час", folded):
            subject = "Классный час"
        elif folded.startswith("русский"):
            subject = "Русский язык"
        elif folded.startswith("физик"):
            subject = "Физика"
        elif folded.startswith("инф"):
            subject = "Информатика"
        elif re.sub(r"[^а-яё]", "", folded).startswith("информ"):
            subject = "Информатика"
        elif re.sub(r"[^а-яё]", "", folded).startswith("англи"):
            subject = "Английский язык"
        # A lesson is yellow when most of its cell is filled. A small yellow
        # patch around just the cabinet is handled separately below.
        is_substitution = any(yellow > 0.42 for _, yellow, _, _, _, _ in meaningful)
        room_yellow = False
        if any(yellow_ratio(image, (w.x0, w.y0, w.x1, w.y1), scale) > 0.22
               for w in row_room_words):
            room_yellow = True
        for _, _, _, room_text, _, room_word_box in meaningful:
            if room_text and room_word_box and yellow_ratio(image, room_word_box, scale) > 0.22:
                room_yellow = True
        if re.search(r"нет\s+урока", full, re.I):
            continue
        lessons.append({
            "number": number,
            "start": start_time,
            "end": end_time,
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
