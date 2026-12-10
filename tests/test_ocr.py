"""Tests for OCR text-layer embedding and process_document OCR text reuse."""

import shutil

import pypdf
import pytest
from pdf2image import convert_from_path
from PIL import Image, ImageChops, ImageDraw, ImageFont

import scan_namer

_HAS_TESSERACT = shutil.which("tesseract") is not None
_HAS_PDFTOPPM = shutil.which("pdftoppm") is not None

requires_ocr_binaries = pytest.mark.skipif(
    not (_HAS_TESSERACT and _HAS_PDFTOPPM),
    reason="requires tesseract and poppler (pdftoppm) on PATH",
)


def _make_image_only_pdf(path, page_texts: list[str], *, rotation: int = 0) -> str:
    """Render each string onto a raster image and save as an image-only PDF."""
    font = ImageFont.load_default(size=60)
    images = []
    for text in page_texts:
        img = Image.new("RGB", (1700, 2200), "white")
        draw = ImageDraw.Draw(img)
        draw.multiline_text((150, 200), text, fill="black", font=font, spacing=24)
        if rotation:
            img = img.rotate(rotation, expand=True)
        images.append(img)

    images[0].save(
        path,
        "PDF",
        resolution=200.0,
        save_all=True,
        append_images=images[1:],
    )
    if rotation:
        reader = pypdf.PdfReader(path)
        writer = pypdf.PdfWriter()
        for page in reader.pages:
            out_page = writer.add_page(page)
            out_page.rotate(rotation)
        with open(path, "wb") as f:
            writer.write(f)
    return str(path)


def _page_image_bytes(pdf_path: str) -> list[list[bytes]]:
    reader = pypdf.PdfReader(pdf_path)
    return [[img.data for img in page.images] for page in reader.pages]


class _FakeDrive:
    def __init__(self, source_pdf: str, uploaded_copy: str | None = None):
        self.source_pdf = source_pdf
        self.uploaded_copy = uploaded_copy
        self.updated_file_ids: list[str] = []
        self.renamed: list[tuple[str, str]] = []

    def download_file(self, file_id: str, output_path: str) -> bool:
        shutil.copyfile(self.source_pdf, output_path)
        return True

    def update_file(self, file_id: str, file_path: str) -> bool:
        self.updated_file_ids.append(file_id)
        if self.uploaded_copy is not None:
            shutil.copyfile(file_path, self.uploaded_copy)
        return True

    def rename_file(self, file_id: str, new_name: str) -> bool:
        self.renamed.append((file_id, new_name))
        return True


class _RecordingLLM:
    def __init__(self, suggestion: str = "Invoice-Acme-Dental-2025-04-15"):
        self.suggestion = suggestion
        self.calls: list[dict] = []

    def analyze_document(self, document_text=None, prompt_config=None, pdf_path=None):
        self.calls.append(
            {
                "document_text": document_text,
                "prompt_config": prompt_config,
                "pdf_path": pdf_path,
            }
        )
        return self.suggestion, {
            "prompt_tokens": 10,
            "completion_tokens": 5,
            "total_tokens": 15,
        }


def _make_namer(
    config,
    drive,
    llm,
    *,
    enable_ocr_embedding: bool = True,
    no_ocr: bool = False,
    dry_run: bool = False,
):
    namer = object.__new__(scan_namer.ScanNamer)
    namer.config = config
    namer.prompts = scan_namer.PromptManager()
    namer.dry_run = dry_run
    namer.no_ocr = no_ocr
    namer.enable_ocr_embedding = enable_ocr_embedding
    namer.download_dir = None
    namer.folder_name = None
    namer.pdf_processor = scan_namer.PDFProcessor(config)
    namer.drive_manager = drive
    namer.llm_client = llm
    return namer


def test_create_searchable_pdf_embeds_text_layer_and_preserves_images(config, tmp_path):
    orig_pdf = _make_image_only_pdf(
        tmp_path / "scan.pdf",
        ["Acme Dental Invoice 2025-04-15", "Page Two Summary"],
    )
    out_pdf = str(tmp_path / "searchable.pdf")
    proc = scan_namer.PDFProcessor(config)

    assert proc.extract_text(orig_pdf) == ""
    assert proc.detect_image_only_pdf(orig_pdf) is True
    orig_images = _page_image_bytes(orig_pdf)

    ok = proc.create_searchable_pdf(
        orig_pdf,
        ["Acme Dental Invoice 2025-04-15", "Page Two Summary"],
        out_pdf,
    )

    assert ok is True
    assert proc.get_page_count(out_pdf) == 2
    assert _page_image_bytes(out_pdf) == orig_images
    extracted = proc.extract_text(out_pdf)
    assert "Acme Dental Invoice 2025-04-15" in extracted
    assert "Page Two Summary" in extracted
    assert proc.detect_image_only_pdf(out_pdf, min_text_per_page=10) is False


def test_process_document_keeps_ocr_text_without_falling_back(
    config, tmp_path, monkeypatch
):
    orig_pdf = _make_image_only_pdf(
        tmp_path / "scan.pdf", ["Acme Dental Invoice 2025-04-15"]
    )
    uploaded_pdf = str(tmp_path / "uploaded.pdf")
    drive = _FakeDrive(orig_pdf, uploaded_copy=uploaded_pdf)
    llm = _RecordingLLM()
    namer = _make_namer(config, drive, llm, enable_ocr_embedding=True)

    monkeypatch.setattr(
        namer.pdf_processor,
        "perform_ocr",
        lambda _path, language=None: ["Acme Dental Invoice 2025-04-15"],
    )
    if hasattr(namer.pdf_processor, "perform_ocr_with_layers"):
        monkeypatch.setattr(
            namer.pdf_processor,
            "perform_ocr_with_layers",
            lambda _path, language=None: (["Acme Dental Invoice 2025-04-15"], [None]),
        )

    ok = namer.process_document(
        {"id": "file-1", "name": "20250415_Raven_Scan.pdf"}, str(tmp_path)
    )

    assert ok is True
    assert len(llm.calls) == 1
    assert llm.calls[0]["pdf_path"] is None
    assert llm.calls[0]["document_text"] is not None
    assert "Acme Dental Invoice 2025-04-15" in llm.calls[0]["document_text"]
    assert drive.updated_file_ids == ["file-1"]
    assert "Acme Dental Invoice 2025-04-15" in namer.pdf_processor.extract_text(
        uploaded_pdf
    )


def test_process_document_falls_back_to_pdf_when_ocr_returns_whitespace(
    config, tmp_path, monkeypatch
):
    orig_pdf = _make_image_only_pdf(tmp_path / "scan.pdf", ["   "])
    drive = _FakeDrive(orig_pdf)
    llm = _RecordingLLM()
    namer = _make_namer(config, drive, llm, enable_ocr_embedding=True)

    monkeypatch.setattr(
        namer.pdf_processor, "perform_ocr", lambda _path, language=None: ["   \n"]
    )
    if hasattr(namer.pdf_processor, "perform_ocr_with_layers"):
        monkeypatch.setattr(
            namer.pdf_processor,
            "perform_ocr_with_layers",
            lambda _path, language=None: (["   \n"], [None]),
        )

    ok = namer.process_document(
        {"id": "file-2", "name": "20250415_Raven_Scan.pdf"}, str(tmp_path)
    )

    assert ok is True
    assert len(llm.calls) == 1
    assert llm.calls[0]["document_text"] is None
    assert llm.calls[0]["pdf_path"] is not None


def test_process_document_respects_no_ocr_with_ocr_embedding(
    config, tmp_path, monkeypatch
):
    orig_pdf = _make_image_only_pdf(tmp_path / "scan.pdf", ["Acme Invoice"])
    drive = _FakeDrive(orig_pdf)
    llm = _RecordingLLM()
    namer = _make_namer(config, drive, llm, enable_ocr_embedding=True, no_ocr=True)

    monkeypatch.setattr(
        namer.pdf_processor,
        "perform_ocr",
        lambda _path, language=None: ["Acme Invoice"],
    )
    if hasattr(namer.pdf_processor, "perform_ocr_with_layers"):
        monkeypatch.setattr(
            namer.pdf_processor,
            "perform_ocr_with_layers",
            lambda _path, language=None: (["Acme Invoice"], [None]),
        )

    ok = namer.process_document(
        {"id": "file-3", "name": "20250415_Raven_Scan.pdf"}, str(tmp_path)
    )

    assert ok is True
    assert drive.updated_file_ids == ["file-3"]
    assert len(llm.calls) == 1
    assert llm.calls[0]["document_text"] is None
    assert llm.calls[0]["pdf_path"] is not None


def test_process_document_truncates_ocr_text_for_long_docs_while_embedding_all_pages(
    config, tmp_path, monkeypatch
):
    config.config["pdf"]["max_pages_before_extraction"] = 2
    config.config["pdf"]["extraction_pages"] = 1

    orig_pdf = _make_image_only_pdf(
        tmp_path / "long_scan.pdf",
        ["Page One Header", "Page Two Body", "Page Three Appendix"],
    )
    uploaded_pdf = str(tmp_path / "uploaded_long.pdf")
    drive = _FakeDrive(orig_pdf, uploaded_copy=uploaded_pdf)
    llm = _RecordingLLM()
    namer = _make_namer(config, drive, llm, enable_ocr_embedding=True)

    page_texts = ["Page One Header", "Page Two Body", "Page Three Appendix"]
    monkeypatch.setattr(
        namer.pdf_processor,
        "perform_ocr_with_layers",
        lambda _path, language=None: (page_texts, [None, None, None]),
    )

    ok = namer.process_document(
        {"id": "file-long", "name": "20250415_Raven_Scan.pdf"}, str(tmp_path)
    )

    assert ok is True
    assert llm.calls[0]["pdf_path"] is None
    assert "Page One Header" in llm.calls[0]["document_text"]
    assert "Page Two Body" not in llm.calls[0]["document_text"]
    assert "Page Three Appendix" not in llm.calls[0]["document_text"]

    # The uploaded searchable PDF still embeds every page.
    uploaded_text = namer.pdf_processor.extract_text(uploaded_pdf, max_pages=3)
    for expected in page_texts:
        assert expected in uploaded_text


def test_perform_ocr_with_layers_falls_back_to_image_to_string(
    config, tmp_path, monkeypatch
):
    orig_pdf = _make_image_only_pdf(tmp_path / "scan.pdf", ["Fallback Page Text"])
    out_pdf = str(tmp_path / "fallback_searchable.pdf")
    proc = scan_namer.PDFProcessor(config)

    monkeypatch.setattr(
        scan_namer,
        "convert_from_path",
        lambda _path, dpi=300: [Image.new("RGB", (100, 100), "white")],
    )

    def _boom(*_args, **_kwargs):
        raise RuntimeError("textonly_pdf unsupported")

    monkeypatch.setattr(scan_namer.pytesseract, "image_to_pdf_or_hocr", _boom)
    monkeypatch.setattr(
        scan_namer.pytesseract,
        "image_to_string",
        lambda _img, lang=None: "Fallback Page Text",
    )

    texts, layers = proc.perform_ocr_with_layers(orig_pdf)
    assert texts == ["Fallback Page Text"]
    assert layers == [None]

    assert proc.create_searchable_pdf(orig_pdf, texts, out_pdf, ocr_pdf_pages=layers)
    assert "Fallback Page Text" in proc.extract_text(out_pdf)


@requires_ocr_binaries
def test_end_to_end_ocr_creates_searchable_pdf_preserving_images(config, tmp_path):
    orig_pdf = _make_image_only_pdf(
        tmp_path / "scan.pdf",
        [
            "Acme Dental Invoice 2025-04-15\nAmount Due: 250.00",
            "Page Two Summary\nPatient: Jane",
        ],
    )
    out_pdf = str(tmp_path / "searchable.pdf")
    config.config["ocr"]["dpi"] = 200
    proc = scan_namer.PDFProcessor(config)

    assert proc.extract_text(orig_pdf) == ""
    assert proc.detect_image_only_pdf(orig_pdf) is True
    orig_images = _page_image_bytes(orig_pdf)

    ocr_texts, ocr_layers = proc.perform_ocr_with_layers(orig_pdf)
    ok = proc.create_searchable_pdf(
        orig_pdf, ocr_texts, out_pdf, ocr_pdf_pages=ocr_layers
    )

    assert ok is True
    assert proc.get_page_count(out_pdf) == 2
    assert _page_image_bytes(out_pdf) == orig_images

    extracted = proc.extract_text(out_pdf)
    for expected in ("Acme", "Dental", "Invoice", "2025-04-15", "Summary", "Jane"):
        assert expected in extracted
    assert proc.detect_image_only_pdf(out_pdf, min_text_per_page=10) is False

    # Embedded text layer must be invisible (pixel-identical rendering).
    orig_renders = convert_from_path(orig_pdf, dpi=100)
    out_renders = convert_from_path(out_pdf, dpi=100)
    for orig_img, out_img in zip(orig_renders, out_renders, strict=True):
        assert ImageChops.difference(orig_img, out_img).getbbox() is None


@requires_ocr_binaries
def test_end_to_end_ocr_rotated_page(config, tmp_path):
    orig_pdf = _make_image_only_pdf(
        tmp_path / "rotated.pdf",
        ["Rotated Receipt 2025-05-20"],
        rotation=90,
    )
    out_pdf = str(tmp_path / "rotated_searchable.pdf")
    config.config["ocr"]["dpi"] = 200
    proc = scan_namer.PDFProcessor(config)
    orig_images = _page_image_bytes(orig_pdf)

    ocr_texts, ocr_layers = proc.perform_ocr_with_layers(orig_pdf)
    ok = proc.create_searchable_pdf(
        orig_pdf, ocr_texts, out_pdf, ocr_pdf_pages=ocr_layers
    )

    assert ok is True
    assert proc.get_page_count(out_pdf) == 1
    assert _page_image_bytes(out_pdf) == orig_images
    extracted = proc.extract_text(out_pdf)
    assert "Rotated" in extracted
    assert "Receipt" in extracted
    assert "2025-05-20" in extracted

    orig_render = convert_from_path(orig_pdf, dpi=100)[0]
    out_render = convert_from_path(out_pdf, dpi=100)[0]
    assert ImageChops.difference(orig_render, out_render).getbbox() is None


@requires_ocr_binaries
def test_end_to_end_process_document_uses_real_ocr_and_uploads_searchable_pdf(
    config, tmp_path
):
    orig_pdf = _make_image_only_pdf(
        tmp_path / "scan.pdf",
        ["Acme Dental Invoice 2025-04-15\nAmount Due: 250.00"],
    )
    uploaded_pdf = str(tmp_path / "uploaded.pdf")
    config.config["ocr"]["dpi"] = 200
    orig_images = _page_image_bytes(orig_pdf)

    drive = _FakeDrive(orig_pdf, uploaded_copy=uploaded_pdf)
    llm = _RecordingLLM(suggestion="Invoice-Acme-Dental-2025-04-15")
    namer = _make_namer(config, drive, llm, enable_ocr_embedding=True, dry_run=False)

    ok = namer.process_document(
        {"id": "file-ocr", "name": "20250415_Raven_Scan.pdf"}, str(tmp_path)
    )

    assert ok is True
    assert len(llm.calls) == 1
    assert llm.calls[0]["pdf_path"] is None
    assert llm.calls[0]["document_text"] is not None
    for word in ("Acme", "Dental", "Invoice", "2025-04-15"):
        assert word in llm.calls[0]["document_text"]

    assert drive.updated_file_ids == ["file-ocr"]
    assert drive.renamed == [("file-ocr", "Invoice-Acme-Dental-2025-04-15.pdf")]
    assert namer.pdf_processor.get_page_count(uploaded_pdf) == 1
    assert _page_image_bytes(uploaded_pdf) == orig_images
    uploaded_text = namer.pdf_processor.extract_text(uploaded_pdf)
    for word in ("Acme", "Dental", "Invoice", "2025-04-15"):
        assert word in uploaded_text
