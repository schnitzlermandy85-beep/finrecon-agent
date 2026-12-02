"""Local original documents indexed by packet and document ID."""

from __future__ import annotations

import json
import re
from contextlib import closing
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from threading import Lock

from finrecon.source_checks import monetary_amount


@dataclass(frozen=True)
class OriginalLine:
    text: str
    bounds: tuple[float, float, float, float]
    confidence: float | None = None


@dataclass(frozen=True)
class OriginalPage:
    page: int
    text: str
    backend: str
    bounds: tuple[float, float, float, float]
    lines: tuple[OriginalLine, ...] = ()


def _reading_order(lines: list[OriginalLine]) -> tuple[OriginalLine, ...]:
    """Combine recognized text boxes on the same row, keeping their union on the page."""
    rows: list[list[OriginalLine]] = []
    for line in sorted(lines, key=lambda item: (item.bounds[1] + item.bounds[3], item.bounds[0])):
        if rows:
            anchor = rows[-1][0].bounds
            top, bottom = line.bounds[1], line.bounds[3]
            overlap = min(anchor[3], bottom) - max(anchor[1], top)
            if overlap > 0 and overlap >= min(anchor[3] - anchor[1], bottom - top) * 0.65:
                rows[-1].append(line)
                continue
        rows.append([line])
    return tuple(OriginalLine(
        " ".join(line.text for line in sorted(row, key=lambda item: item.bounds[0])),
        (min(line.bounds[0] for line in row), min(line.bounds[1] for line in row),
         max(line.bounds[2] for line in row), max(line.bounds[3] for line in row)),
        min(line.confidence for line in row if line.confidence is not None),
    ) for row in rows)


class OriginalDocuments:
    """Resolve only assets declared by the evaluation or deployment manifest."""

    def __init__(self, root: Path, *, use_table_layout: bool = False) -> None:
        self.root = root.resolve(strict=True)
        self.assets = {}
        with (self.root / "asset_manifest.jsonl").open(encoding="utf-8") as source:
            for line in source:
                row = json.loads(line)
                key = row["record_id"], row["doc_id"]
                path = (self.root / row["path"]).resolve()
                if key in self.assets or not path.is_relative_to(self.root) or path.suffix.lower() != ".pdf":
                    raise ValueError(f"Invalid PDF manifest row for {key}")
                self.assets[key] = path, row.get("origin", "unknown")
        self._ocr = None
        self._ocr_lock = Lock()
        self._table_layout = None
        self._table_lock = Lock()
        self.use_table_layout = use_table_layout

    def available(self, packet_id: str, document_id: str) -> bool:
        asset = self.assets.get((packet_id, document_id))
        return bool(asset and asset[0].is_file())

    def origin(self, packet_id: str, document_id: str) -> str:
        asset = self.assets.get((packet_id, document_id))
        return asset[1] if asset else "unavailable"

    @lru_cache(maxsize=2048)
    def read(self, packet_id: str, document_id: str, backend: str, max_pages: int) -> tuple[OriginalPage, ...]:
        """Read bounded pages using a manifest path never exposed to model prompts."""
        asset = self.assets.get((packet_id, document_id))
        if not asset or not asset[0].is_file():
            return ()
        if backend == "pdf_text":
            return self._text(asset[0], max_pages)
        if backend == "page_ocr":
            return self._scan(asset[0], max_pages)
        raise ValueError(f"Unsupported evidence tool: {backend}")

    @staticmethod
    def _text(path: Path, max_pages: int) -> tuple[OriginalPage, ...]:
        import pdfplumber

        with pdfplumber.open(path) as document:
            if len(document.pages) > max_pages:
                return ()
            return tuple(
                OriginalPage(i, page.extract_text(x_tolerance=2) or "", "pdf_text",
                             (0, 0, float(page.width), float(page.height)), tuple(
                                 OriginalLine(line["text"], (line["x0"], line["top"], line["x1"], line["bottom"]))
                                 for line in page.extract_text_lines(x_tolerance=2, return_chars=False)
                             ))
                for i, page in enumerate(document.pages, 1)
            )

    def reread_fields(self, packet_id: str, document_id: str, pages: tuple[OriginalPage, ...],
                      labels: tuple[str, ...], max_pages: int) -> tuple[OriginalPage, ...]:
        """Read only rows whose location is anchored by a text-layer field label."""
        if not labels or not pages:
            return ()
        anchors = re.compile(rf"^\s*(?:{'|'.join(map(re.escape, labels))})\s*:", re.I)
        locations = [(page.page, line.bounds) for page in pages for line in page.lines
                     if anchors.match(line.text)]
        # Ambiguous or unlocated fields need the full-page fallback.
        if len(locations) != len(labels) or len({page for page, _ in locations}) > max_pages:
            return ()
        asset = self.assets.get((packet_id, document_id))
        return self._scan(asset[0], max_pages, locations) if asset else ()

    @lru_cache(maxsize=256)
    def read_bank_table(self, packet_id: str, document_id: str, max_pages: int) -> tuple[OriginalPage, ...]:
        """Extract statement rows with recognized headers from an original text-layer PDF."""
        if not self.use_table_layout or not self.available(packet_id, document_id):
            return ()
        from docling.datamodel.accelerator_options import AcceleratorDevice, AcceleratorOptions
        from docling.datamodel.base_models import ConversionStatus, InputFormat
        from docling.datamodel.pipeline_options import PdfPipelineOptions
        from docling.document_converter import DocumentConverter, PdfFormatOption

        with self._table_lock:
            if self._table_layout is None:
                options = PdfPipelineOptions(do_ocr=False, do_table_structure=True,
                                             accelerator_options=AcceleratorOptions(device=AcceleratorDevice.CPU))
                self._table_layout = DocumentConverter(
                    format_options={InputFormat.PDF: PdfFormatOption(pipeline_options=options)})
            outcome = self._table_layout.convert(self.assets[packet_id, document_id][0], max_num_pages=max_pages)
        if outcome.status is not ConversionStatus.SUCCESS:
            return ()
        pages = []
        for table in outcome.document.tables:
            provenance = table.prov
            if len(provenance) != 1:
                return ()
            frame = table.export_to_dataframe(doc=outcome.document)
            names = [str(name).strip().casefold() for name in frame.columns]
            reference = "description" if "description" in names else "reference"
            required = ("date", reference, "amount", "running balance")
            if any(names.count(name) != 1 for name in required):
                continue
            indices = tuple(names.index(name) for name in required)
            evidence = provenance[0]
            height = outcome.document.pages[evidence.page_no].size.height
            bounds = evidence.bbox.to_top_left_origin(height).as_tuple()
            lines = []
            for row_number, row in enumerate(frame.itertuples(index=False, name=None), 1):
                date, detail, amount, balance = (str(row[i]).strip() for i in indices)
                if (not re.fullmatch(r"\d{1,4}[-/]\d{1,2}[-/]\d{1,4}", date)
                        or not detail or any(char in detail for char in "|\n")
                        or monetary_amount(amount) is None or monetary_amount(balance) is None):
                    return ()
                cells = [cell.bbox.to_top_left_origin(height).as_tuple() for cell in table.data.table_cells
                         if cell.start_row_offset_idx == row_number and cell.bbox]
                row_bounds = ((min(box[0] for box in cells), min(box[1] for box in cells),
                               max(box[2] for box in cells), max(box[3] for box in cells))
                              if cells else bounds)
                lines.append(OriginalLine(f"- Date {date} | Description {detail} | Amount {amount} | "
                                          f"Running Balance {balance}", row_bounds))
            if lines:
                pages.append(OriginalPage(evidence.page_no, "\n".join(line.text for line in lines),
                                          "table_layout", bounds, tuple(lines)))
        return tuple(sorted(pages, key=lambda page: (page.page, page.bounds[1])))

    def _scan(self, path: Path, max_pages: int,
              locations: list[tuple[int, tuple[float, float, float, float]]] | None = None
              ) -> tuple[OriginalPage, ...]:
        import numpy as np
        import pypdfium2 as pdfium
        from paddleocr import PaddleOCR

        # The OCR predictor may maintain mutable inference state between calls.
        with self._ocr_lock, pdfium.PdfDocument(str(path)) as document:
            if locations is None and len(document) > max_pages:
                return ()
            if self._ocr is None:
                self._ocr = PaddleOCR(device="cpu", enable_mkldnn=False, use_doc_orientation_classify=False,
                                      use_doc_unwarping=False, use_textline_orientation=False)
            pages = []
            for page_number, region in locations or [(i + 1, None) for i in range(len(document))]:
                with closing(document[page_number - 1]) as page:
                    width, height = float(page.get_width()), float(page.get_height())
                    top, bottom = (max(0., region[1] - 4), min(height, region[3] + 4)) if region else (0., height)
                    with closing(page.render(scale=3, crop=(0, height - bottom, 0, top))) as bitmap:
                        result = next(iter(self._ocr.predict(np.asarray(bitmap.to_pil()))), None)
                    lines = []
                    if result is not None:
                        for content, score, poly in zip(result.get("rec_texts", ()), result.get("rec_scores", ()),
                                                        result.get("rec_polys", ())):
                            xs, ys = zip(*poly)
                            lines.append(OriginalLine(content, (min(xs)/3, top + min(ys)/3,
                                                                max(xs)/3, top + max(ys)/3), float(score)))
                    backend = "region_ocr" if region else "page_ocr"
                    ordered = _reading_order(lines)
                    pages.append(OriginalPage(page_number, "\n".join(line.text for line in ordered), backend,
                                              (0., top, width, bottom), ordered))
            return tuple(pages)
