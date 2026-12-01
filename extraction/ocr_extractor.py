"""Reads label photos with Tesseract, then reuses the text parsers on what it read.

Same interface as TextExtractor, so the rules cannot tell the difference.
"""
import os
import re

import pytesseract
from django.conf import settings

from .base import BaseExtractor, ExtractedValue, ExtractionResult
from .parsers import mentions_mfg_date, mentions_mrp, mentions_net_quantity
from .preprocess import load_image, preprocess
from .text_extractor import TextExtractor


def _clean(token):
    """Lowercase and drop punctuation so 'MRP:' and 'mrp' compare equal."""
    return re.sub(r"[^\w]", "", token.lower())


# Tesseract page modes. The default (3) reads columns of paragraphs well but skips text inside
# boxes, such as the empty "N. QTY: / MFD:" panel on a chip pack. Mode 11 hunts for scattered
# words and finds those. We run both and merge what they find.
PSM_PAGE = 3
PSM_SPARSE = 11


def read_words(img, psm=PSM_PAGE):
    """Run Tesseract on one preprocessed image.
    Returns (words, text). Each word is {text, conf (0..1), box (pixels), line}."""
    pytesseract.pytesseract.tesseract_cmd = settings.TESSERACT_CMD
    # Tesseract looks for its language files in the folder named by this variable.
    os.environ["TESSDATA_PREFIX"] = str(settings.TESSDATA_DIR)
    data = pytesseract.image_to_data(
        img, lang=settings.OCR_LANGUAGES, output_type=pytesseract.Output.DICT,
        config=f"--psm {psm}",
    )
    words = []
    for i, text in enumerate(data["text"]):
        text = text.strip()
        conf = float(data["conf"][i])
        if not text or conf < 0:  # Tesseract uses -1 for "not a word"
            continue
        words.append({
            "text": text,
            "conf": conf / 100,
            "box": (data["left"][i], data["top"][i], data["width"][i], data["height"][i]),
            "line": (data["block_num"][i], data["par_num"][i], data["line_num"][i]),
        })

    # Rebuild the text line by line so the parsers see normal looking lines.
    lines, order = {}, []
    for w in words:
        if w["line"] not in lines:
            lines[w["line"]] = []
            order.append(w["line"])
        lines[w["line"]].append(w["text"])
    text = "\n".join(" ".join(lines[key]) for key in order)
    return words, text


def locate(value, words, image_size):
    """Best-effort: find the OCR words that spell `value` and return their combined box
    as fractions of the image, plus the average confidence of those words.
    Returns (bbox or None, confidence or None). Parsers may tidy a value, so a miss is normal."""
    targets = [_clean(t) for t in value.split() if _clean(t)]
    if not targets:
        return None, None
    # Skip punctuation-only words ("&", "-") on both sides, or a value like
    # "Mfd. & Packed by" would stop matching at the "&".
    words = [w for w in words if _clean(w["text"])]
    cleaned = [_clean(w["text"]) for w in words]

    best = []  # longest run of consecutive words matching the start of the value
    for start in range(len(words)):
        run = []
        for offset, target in enumerate(targets):
            pos = start + offset
            if pos < len(words) and cleaned[pos] == target:
                run.append(words[pos])
            else:
                break
        if len(run) > len(best):
            best = run
    if not best:
        return None, None

    left = min(w["box"][0] for w in best)
    top = min(w["box"][1] for w in best)
    right = max(w["box"][0] + w["box"][2] for w in best)
    bottom = max(w["box"][1] + w["box"][3] for w in best)
    width, height = image_size
    bbox = [left / width, top / height, (right - left) / width, (bottom - top) / height]
    return bbox, sum(w["conf"] for w in best) / len(best)


def _caption_missing(text):
    """True if the text neither has nor mentions one of: net quantity, mfg date, MRP."""
    found = TextExtractor().extract(text).fields
    return not (
        ("net_quantity" in found or mentions_net_quantity(text))
        and ("mfg_date" in found or mentions_mfg_date(text))
        and ("mrp" in found or mentions_mrp(text))
    )


class OCRExtractor(BaseExtractor):
    """`source` is a list of image file paths (one product = one or more images)."""

    def extract(self, source):
        text_extractor = TextExtractor()
        image_texts = []
        best = {}  # field name -> ExtractedValue, keeping the most confident find

        for index, path in enumerate(source):
            prepared = preprocess(load_image(path))
            page_words, page_text = read_words(prepared, PSM_PAGE)
            # The slow second pass is only worth it when a caption the rules care about (quantity,
            # manufacture date, MRP) is neither found nor even mentioned by the first pass.
            if _caption_missing(page_text):
                sparse_words, sparse_text = read_words(prepared, PSM_SPARSE)
            else:
                sparse_words, sparse_text = [], ""
            # Sparse text is appended so captions only it found (e.g. "MFD:") are visible to the rules.
            image_texts.append(page_text + "\n" + sparse_text)

            found_by_page = set()
            for words, text in ((page_words, page_text), (sparse_words, sparse_text)):
                is_sparse = words is sparse_words
                average = sum(w["conf"] for w in words) / len(words) if words else 0.0
                for name, found in text_extractor.extract(text).fields.items():
                    # The sparse pass reads in a jumbled order, so it only fills gaps the page pass left.
                    if is_sparse and name in found_by_page:
                        continue
                    if not is_sparse:
                        found_by_page.add(name)
                    bbox, confidence = locate(found.value, words, prepared.size)
                    candidate = ExtractedValue(
                        value=found.value,
                        # If we could not pin the words down, fall back to the image average.
                        confidence=round(confidence if confidence is not None else average, 2),
                        bbox=bbox,
                        image_index=index,
                    )
                    # A field found in any image or pass counts; if several have it, keep the surest.
                    if name not in best or candidate.confidence > best[name].confidence:
                        best[name] = candidate

        return ExtractionResult(
            raw_text="\n\n".join(image_texts), fields=best, image_texts=image_texts
        )
