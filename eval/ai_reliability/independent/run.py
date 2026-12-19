"""Run offline from repository root with PYTHONPATH=. and Python -B."""
import hashlib
import json
import os
import re
import unicodedata
from pathlib import Path

import fitz

# SHA-256 after CRLF normalization
FROZEN = 'bea678a58257bef7acfca83463443e767108de52b8161d316d4de6f6f570a81e'


def fixture(config, index, cells, variant):
    with fitz.open() as doc:
        page = doc.new_page(width=720, height=240)
        gap = config["row_gap_pt"]
        xs = config["columns_pt"]
        if index % 2 == 0 and config["grid_even_cases"]:
            for x in [*xs, 710]:
                page.draw_line((x-8, 24), (x-8, 24+gap*len(cells)), width=.6)
            for i in range(len(cells)+1):
                y = 24+i*gap
                page.draw_line((xs[0]-8, y), (702, y), width=.6)
        order = [(r, c) for r in range(len(cells)) for c in range(len(xs))]
        if variant == "native_columns":
            order.sort(key=lambda pair: pair[1])
        for r, c in order:
            page.insert_text((xs[c], 50+r*gap), cells[r][c],
                             fontsize=config["font_pt"], fontname="helv" if r else "hebo")
        if variant != "scan":
            return doc.tobytes(no_new_id=True)
        s = config["scan_scale"]
        image = page.get_pixmap(matrix=fitz.Matrix(s, s))
        with fitz.open() as scan:
            target = scan.new_page(width=720, height=240)
            target.insert_image(target.rect, pixmap=image)
            return scan.tobytes(deflate=True, no_new_id=True)


def normalize(line):
    decomposed = unicodedata.normalize("NFD", line.casefold())
    plain = "".join(c for c in decomposed if not unicodedata.combining(c))
    return " ".join(plain.replace("|", " ").split())


def numbers(line):
    return re.findall(r"[-+]?\d+(?:[.,:/]\d+)*%?", line)


def evaluate(header, rows, output):
    lines = [normalize(line) for line in output.splitlines()]
    expected = [normalize(" ".join(row)) for row in rows]
    metrics = dict(exact=0, names=0, exceptions=0, associated_numbers=0)
    positions = []
    for row, full in zip(rows, expected):
        name = normalize(row[0])
        candidates = [line for line in lines if line.startswith(name + " ")]
        if len(candidates) != 1:
            continue
        line = candidates[0]
        metrics["names"] += 1
        metrics["exceptions"] += line.endswith(" " + normalize(row[-1]))
        metrics["associated_numbers"] += numbers(line) == numbers(full)
        if line == full:
            metrics["exact"] += 1
            positions.append(lines.index(line))
    metrics["ordered"] = positions == sorted(positions) and len(positions) == len(rows)
    metrics["header"] = normalize(" ".join(header)) in lines
    return metrics


def main():
    raw = Path(__file__).with_name("manifest.json").read_bytes()
    if hashlib.sha256(raw.replace(b"\r\n", b"\n")).hexdigest() != FROZEN:
        raise ValueError("Manifest changed")
    config = json.loads(raw.decode("utf-8-sig"))
    os.environ["MELPIS_AI_REL_OCR_LAYOUT"] = "true"
    from src.core.documenti.safe_extraction import extract_document

    failed = False
    for variant in config["variants"]:
        for index, (name, header, rows) in enumerate(config["cases"]):
            pdf = fixture(config, index, [header, *rows], variant)
            record = {"variant": variant, "case": name}
            try:
                result = extract_document(pdf, name + ".pdf", "application/pdf")
                record.update(evaluate(header, rows, result["text"]))
                record["ocr_pages"] = result["ocr_pages"]
                if not record["ordered"] or not record["header"]:
                    record["observed"] = result["text"]
            except Exception as error:
                record["error"] = type(error).__name__
            failed |= not record.get("ordered", False)
            print(json.dumps(record), flush=True)
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())
