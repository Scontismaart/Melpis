"""Position-based layout extraction. Only whitespace is synthesized."""
from statistics import median
import os
import re


def enabled():
    return os.getenv("MELPIS_AI_REL_OCR_LAYOUT", "").strip().lower() in {"true","1","on","yes"}


def native_rows(page, original):
    """Recover column order only when the page contains aligned tabular rows."""
    words = page.get_text("words")
    if len(words) < 4 or len(words) > 20000 or page.rotation:
        return original
    # Never discard a word if the two text extractors disagree.
    if sorted("".join(original.split())) != sorted("".join(w[4] for w in words)):
        return original
    h = median(w[3]-w[1] for w in words)
    lines = []
    for x, y, end, bottom, word, *_ in sorted(words, key=lambda w: (w[1]+w[3],w[0])):
        center = (y+bottom)/2
        if not lines or center-lines[-1][0] > h*.4:
            lines.append((center, []))
        lines[-1][1].append((x,end,word))
    rows = []
    starts = []
    for _, line in lines:
        cells = []
        last = None
        for x,end,word in sorted(line):
            if last is None or x-last > h*.85:
                cells.append([x,word])
            else:
                cells[-1][1] += " "+word
            last = end
        rows.append(" | ".join(cell[1] for cell in cells))
        if len(cells) >= 2 and any(re.search(r"\d", cell[1]) for cell in cells):
            starts.append(cells[0][0])
    if len(starts) < 2 or sum(abs(x-median(starts)) < h for x in starts[:10]) < 2:
        return original
    return "\n".join(rows)


def restore_spaces(crop, text, alignment):
    """Match empty pixel bands in the rectified line to character positions."""
    import cv2
    import numpy as np
    if crop.ndim != 3 or min(crop.shape[:2]) < 10 or not text:
        return text
    width, _, cols, *_ = alignment
    positions = [pos for group in cols for pos in group]
    if len(positions) != len(text) or width <= 0:
        return text
    gray = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY)
    _, ink = cv2.threshold(gray,0,1,cv2.THRESH_BINARY_INV | cv2.THRESH_OTSU)
    if ink.mean() > .5:
        ink = 1-ink
    ys = np.flatnonzero(ink.any(axis=1))
    if not len(ys):
        return text
    height = ys[-1]-ys[0]+1
    columns = np.flatnonzero(ink.any(axis=0))
    gaps = np.diff(columns)
    boundaries = np.flatnonzero(gaps >= max(5, height*.35))
    centers = (np.array(positions)+.5)*crop.shape[1]/width
    offsets = set()
    for b in boundaries:
        mid = columns[b] + gaps[b]/2
        n = int(np.searchsorted(centers, mid))
        if 0 < n < len(text) and text[n-1].isalnum() and text[n].isalnum():
            if text[n-1].isdecimal() and text[n].isdecimal():
                continue
            if min(mid-centers[n-1], centers[n]-mid) >= height*.09:
                offsets.add(n)
    return "".join((" " if i in offsets else "") + ch for i,ch in enumerate(text))


def layout_engine():
    from rapidocr_onnxruntime import RapidOCR

    # Bound detector upsampling on wide, short scans. Keep original recognizer
    # crops and add separators only, without modifying characters or digits.
    engine = RapidOCR(intra_op_num_threads=2, inter_op_num_threads=1, det_limit_side_len=320)
    recognize = engine.text_rec

    def aligned(crops, word_boxes=False):
        if word_boxes:
            return recognize(crops, True)
        lines, seconds = recognize(crops, True)
        return [(restore_spaces(crop, text, info), confidence)
                for crop, (text, confidence, info) in zip(crops, lines, strict=True)], seconds

    engine.text_rec = aligned
    return engine
