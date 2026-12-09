#!/usr/bin/env python3
"""
Scan Namer - Automatically rename scanned documents in Google Drive
using LLM analysis of document content.
"""

import argparse
import base64
import io
import json
import logging
import logging.handlers
import os
import re
import socket
import sys
import tempfile
from datetime import datetime

# from pathlib import Path
from typing import Any

import pypdf
import pytesseract

# ignore lint errors related to unresolved imports; using uv to avoid using venv
import requests
from dotenv import load_dotenv
from google.auth.exceptions import GoogleAuthError
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from googleapiclient.http import MediaFileUpload, MediaIoBaseDownload
from pdf2image import convert_from_path
from pypdf.generic import (
    DecodedStreamObject,
    DictionaryObject,
    NameObject,
)


def prefer_ipv4() -> None:
    """Reorder DNS results so IPv4 addresses are tried before IPv6.

    On networks that advertise IPv6 (AAAA records resolve) but have no working
    IPv6 route, Python's socket layer tries each IPv6 address first and blocks
    on connect until the per-address TCP timeout expires — turning a sub-second
    request into minutes. Unlike curl (which uses Happy Eyeballs to race the
    families in parallel), CPython connects to getaddrinfo results strictly in
    order. Sorting IPv4 first makes every HTTP client in this process (requests,
    the Google API client, and the provider SDKs alike) connect over IPv4
    immediately, while leaving IPv6 as a fallback so IPv6-only hosts still
    resolve.

    Idempotent: re-applying does not stack wrappers.
    """
    if getattr(socket.getaddrinfo, "_ipv4_preferred", False):
        return
    _orig_getaddrinfo = socket.getaddrinfo

    def _ipv4_first(*args, **kwargs):
        results = _orig_getaddrinfo(*args, **kwargs)
        return sorted(results, key=lambda r: 0 if r[0] == socket.AF_INET else 1)

    _ipv4_first._ipv4_preferred = True  # type: ignore[attr-defined]
    socket.getaddrinfo = _ipv4_first  # type: ignore[assignment]


APP_DIR = os.path.dirname(os.path.abspath(__file__))


def default_config_file() -> str:
    """Return ``$XDG_CONFIG_HOME/scan-namer/config.json``.

    Falls back to ``~/.config`` when XDG_CONFIG_HOME is unset, empty or
    relative (the XDG Base Directory spec says to ignore relative values).
    """
    base = os.environ.get("XDG_CONFIG_HOME", "")
    if not os.path.isabs(base):
        base = os.path.join(os.path.expanduser("~"), ".config")
    return os.path.join(base, "scan-namer", "config.json")


# Log rotation: keep the active file under 5 MB plus three backups.
LOG_MAX_BYTES = 5 * 1024 * 1024
LOG_BACKUP_COUNT = 3


def default_log_file() -> str:
    """Return ``$XDG_STATE_HOME/scan-namer/scan_namer.log``.

    Falls back to ``~/.local/state`` when XDG_STATE_HOME is unset, empty or
    relative (the XDG Base Directory spec says to ignore relative values).
    """
    base = os.environ.get("XDG_STATE_HOME", "")
    if not os.path.isabs(base):
        base = os.path.join(os.path.expanduser("~"), ".local", "state")
    return os.path.join(base, "scan-namer", "scan_namer.log")


logger = logging.getLogger(__name__)


def expand_config_path(key: str, raw: Any, require_absolute: bool = False) -> str:
    """Expand ``~`` and ``$VAR``/``${VAR}`` in the path configured at ``key``.

    Exits with an error for a non-string or empty value, a reference to an
    unset variable, or (with ``require_absolute``) a relative result.
    """
    if not isinstance(raw, str) or not raw.strip():
        logger.error(f"{key} must be a non-empty path string, got {raw!r}")
        sys.exit(1)
    path = os.path.expanduser(os.path.expandvars(raw.strip()))
    if "$" in path:
        logger.error(
            f"{key} {raw!r} references an unset environment variable "
            f"(expanded to {path!r})"
        )
        sys.exit(1)
    if require_absolute and not os.path.isabs(path):
        logger.error(f"{key} {raw!r} must be an absolute path (expanded to {path!r})")
        sys.exit(1)
    return path


class ConfigManager:
    """Manages configuration loading and validation."""

    def __init__(self, config_file: str | None = None):
        if config_file is None:
            config_file = default_config_file()
        self.config_file = expand_config_path("config file", config_file)
        self.config = self._load_config()
        self._validate_config()

    def _load_config(self) -> dict[str, Any]:
        """Load configuration from JSON file."""
        try:
            with open(self.config_file) as f:
                config_data = json.load(f)
                return config_data
        except FileNotFoundError:
            logger.error(
                f"Configuration file {self.config_file} not found. Copy "
                f"config.json.example from {APP_DIR} to "
                f"{default_config_file()} (or pass --config)."
            )
            sys.exit(1)
        except json.JSONDecodeError as e:
            logger.error(f"Invalid JSON in {self.config_file}: {e}")
            sys.exit(1)

    def _validate_config(self) -> None:
        """Validate required configuration sections exist."""
        required_sections = ["llm", "pdf", "google_drive", "logging"]
        for section in required_sections:
            if section not in self.config:
                logger.error(f"Missing required config section: {section}")
                sys.exit(1)
        # Requests leave sampling parameters unset so each model uses its default.
        if "temperature" in self.config["llm"] or os.getenv("LLM_TEMPERATURE"):
            logger.warning(
                "llm.temperature / LLM_TEMPERATURE is no longer used: every model "
                "samples at its default. Remove the setting."
            )

    def get(self, key_path: str, default=None) -> Any:
        """Get configuration value using dot notation (e.g., 'llm.api_key')."""
        # Check for environment variable override first
        env_value = self._get_env_override(key_path)
        if env_value is not None:
            return env_value

        # Fall back to config file value
        keys = key_path.split(".")
        value = self.config
        for key in keys:
            if isinstance(value, dict) and key in value:
                value = value[key]
            else:
                return default
        return value

    def _get_env_override(self, key_path: str) -> Any:
        """Check for environment variable override for a config key."""
        # Map config keys to environment variable names
        env_mappings = {
            "llm.provider": "LLM_PROVIDER",
            "llm.model": "LLM_MODEL",
            "llm.max_tokens": "LLM_MAX_TOKENS",
            "pdf.max_pages_before_extraction": "PDF_MAX_PAGES_BEFORE_EXTRACTION",
            "pdf.extraction_pages": "PDF_EXTRACTION_PAGES",
            "ocr.enable_embedding": "OCR_ENABLE_EMBEDDING",
            "ocr.min_text_per_page": "OCR_MIN_TEXT_PER_PAGE",
            "ocr.language": "OCR_LANGUAGE",
            "ocr.dpi": "OCR_DPI",
            "google_drive.credentials_file": "GOOGLE_DRIVE_CREDENTIALS_FILE",
            "google_drive.token_file": "GOOGLE_DRIVE_TOKEN_FILE",
            "logging.level": "LOG_LEVEL",
            "logging.format": "LOG_FORMAT",
            "logging.date_format": "LOG_DATE_FORMAT",
            "logging.file": "LOG_FILE",
        }

        env_var = env_mappings.get(key_path)
        if env_var:
            env_value = os.getenv(env_var)
            if env_value is not None:
                # Convert string values to appropriate types
                return self._convert_env_value(env_value, key_path)

        return None

    def _convert_env_value(self, value: str, key_path: str) -> Any:
        """Convert environment variable string to appropriate type."""
        # Integer conversions
        if key_path in [
            "llm.max_tokens",
            "pdf.max_pages_before_extraction",
            "pdf.extraction_pages",
        ]:
            try:
                return int(value)
            except ValueError:
                logger.warning(f"Invalid integer value for {key_path}: {value}")
                return None

        # Boolean conversions
        if key_path in ["auto_select_first_folder"]:
            return value.lower() in ("true", "1", "yes", "on")

        # String values (no conversion needed)
        return value


class PromptManager:
    """Manages prompt templates from JSON file."""

    def __init__(self, prompts_file: str = os.path.join(APP_DIR, "prompts.json")):
        self.prompts_file = prompts_file
        self.prompts = self._load_prompts()

    def _load_prompts(self) -> dict[str, Any]:
        """Load prompts from JSON file."""
        try:
            with open(self.prompts_file) as f:
                prompts_data = json.load(f)
                return prompts_data
        except FileNotFoundError:
            logger.error(f"Prompts file {self.prompts_file} not found")
            sys.exit(1)
        except json.JSONDecodeError as e:
            logger.error(f"Invalid JSON in {self.prompts_file}: {e}")
            sys.exit(1)

    def get_prompt(self, prompt_key: str) -> dict[str, Any]:
        """Get prompt configuration by key."""
        if prompt_key not in self.prompts:
            raise ValueError(f"Prompt key '{prompt_key}' not found")
        return self.prompts[prompt_key]


class GoogleDriveManager:
    """Handles Google Drive authentication and operations."""

    def __init__(self, config: ConfigManager):
        self.config = config
        self.service: Any | None = None
        self._authenticate()

    def _drive_file_path(self, name: str) -> str | None:
        """Return the expanded ``google_drive.<name>`` path, or None if unset.

        ``~`` and ``$VAR``/``${VAR}`` are expanded; a relative path stays
        relative to the working directory.
        """
        key = f"google_drive.{name}"
        raw = self.config.get(key)
        if raw is None:
            return None
        return expand_config_path(key, raw)

    @staticmethod
    def _write_token(path: str, data: str) -> None:
        """Write the OAuth token readable only by the owner (mode 600).

        An existing file is truncated and tightened to 600 as well.
        """
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w") as token:
            token.write(data)

    def _authenticate(self) -> None:
        """Authenticate with Google Drive API."""
        creds = None
        token_file = self._drive_file_path("token_file")
        creds_file = self._drive_file_path("credentials_file")
        scopes = self.config.get("google_drive.scopes")

        # Load existing token
        if token_file and os.path.exists(token_file):
            creds = Credentials.from_authorized_user_file(token_file, scopes)

        # If no valid credentials, get new ones
        if not creds or not creds.valid:
            if creds and creds.expired and creds.refresh_token:
                try:
                    creds.refresh(Request())
                    logger.info("Refreshed Google Drive credentials")
                except GoogleAuthError as e:
                    logger.warning(f"Failed to refresh credentials: {e}")
                    creds = None

            if not creds:
                if not creds_file or not os.path.exists(creds_file):
                    logger.error(
                        f"Google Drive credentials file {creds_file} not found"
                    )
                    logger.error(
                        "Please download OAuth 2.0 credentials from Google Cloud "
                        "Console and set google_drive.credentials_file (or "
                        "GOOGLE_DRIVE_CREDENTIALS_FILE) to its path"
                    )
                    sys.exit(1)

                flow = InstalledAppFlow.from_client_secrets_file(creds_file, scopes)
                creds = flow.run_local_server(port=0)
                logger.info("Completed Google Drive OAuth flow")

            # Save the credentials
            if token_file:
                self._write_token(token_file, creds.to_json())
                logger.info(f"Saved credentials to {token_file}")

        self.service = build("drive", "v3", credentials=creds)
        logger.info("Successfully authenticated with Google Drive")

    def list_folders(self, parent_id: str = "root") -> list[dict[str, Any]]:
        """List folders in Google Drive."""
        if self.service is None:
            logger.error("Google Drive service not initialized")
            return []
        try:
            query = (
                f"'{parent_id}' in parents and "
                "mimeType='application/vnd.google-apps.folder' and trashed=false"
            )
            results = (
                self.service.files()
                .list(q=query, fields="files(id,name,parents)")
                .execute()
            )
            return results.get("files", [])
        except HttpError as e:
            logger.error(f"Error listing folders: {e}")
            return []

    def select_folder(self) -> str | None:
        """Allow user to select a Google Drive folder."""
        print("\nAvailable folders in your Google Drive:")
        folders = self.list_folders()

        if not folders:
            print("No folders found in root directory.")
            return None

        for i, folder in enumerate(folders, 1):
            print(f"{i}. {folder['name']}")

        print(f"{len(folders) + 1}. Enter custom folder path")

        try:
            choice = input(f"\nSelect folder (1-{len(folders) + 1}): ").strip()
            choice_num = int(choice)

            if 1 <= choice_num <= len(folders):
                selected = folders[choice_num - 1]
                logger.info(
                    f"Selected folder: {selected['name']} (ID: {selected['id']})"
                )
                return selected["id"]
            elif choice_num == len(folders) + 1:
                folder_path = input("Enter folder path or ID: ").strip()
                return folder_path
            else:
                print("Invalid selection")
                return None
        except (ValueError, KeyboardInterrupt):
            print("Invalid input or cancelled")
            return None

    def resolve_folder(self, name: str) -> str | None:
        """Resolve a root folder by name (case-insensitive).

        Returns the folder id on a single unambiguous match. On no match or
        multiple matches, logs a warning and returns None so the caller can
        fall back to the interactive selection menu.
        """
        folders = self.list_folders()
        matches = [f for f in folders if f.get("name", "").lower() == name.lower()]
        if len(matches) == 1:
            selected = matches[0]
            logger.info(
                f"Using configured folder: {selected['name']} (ID: {selected['id']})"
            )
            return selected["id"]
        if not matches:
            logger.warning(
                f"Folder '{name}' not found in Google Drive root; showing selection "
                "menu"
            )
        else:
            logger.warning(
                f"Multiple folders named '{name}' found; showing selection menu"
            )
        return None

    def list_pdfs(self, folder_id: str) -> list[dict[str, Any]]:
        """List PDF files in a Google Drive folder."""
        if self.service is None:
            logger.error("Google Drive service not initialized")
            return []
        try:
            query = (
                f"'{folder_id}' in parents and mimeType='application/pdf' and "
                "trashed=false"
            )
            results = (
                self.service.files()
                .list(
                    q=query,
                    fields="files(id,name,size,modifiedTime)",
                    orderBy="modifiedTime desc",
                )
                .execute()
            )
            files = results.get("files", [])
            logger.info(f"Found {len(files)} PDF files in folder")
            return files
        except HttpError as e:
            logger.error(f"Error listing PDFs: {e}")
            return []

    def download_file(self, file_id: str, output_path: str) -> bool:
        """Download a file from Google Drive."""
        if self.service is None:
            logger.error("Google Drive service not initialized")
            return False
        try:
            request = self.service.files().get_media(fileId=file_id)
            with open(output_path, "wb") as f:
                downloader = MediaIoBaseDownload(f, request)
                done = False
                while not done:
                    _status, done = downloader.next_chunk()
            logger.debug(f"Downloaded file to {output_path}")
            return True
        except HttpError as e:
            logger.error(f"Error downloading file: {e}")
            return False

    def rename_file(self, file_id: str, new_name: str) -> bool:
        """Rename a file in Google Drive."""
        if self.service is None:
            logger.error("Google Drive service not initialized")
            return False
        try:
            self.service.files().update(
                fileId=file_id, body={"name": new_name}
            ).execute()
            logger.info(f"Renamed file to: {new_name}")
            return True
        except HttpError as e:
            logger.error(f"Error renaming file: {e}")
            return False

    def update_file(self, file_id: str, file_path: str) -> bool:
        """Update a file in Google Drive with a new version."""
        if self.service is None:
            logger.error("Google Drive service not initialized")
            return False
        try:
            # Create media upload object
            media = MediaFileUpload(
                file_path, mimetype="application/pdf", resumable=True
            )

            # Update the file
            self.service.files().update(fileId=file_id, media_body=media).execute()

            logger.info(f"Updated file {file_id} with new content from {file_path}")
            return True
        except HttpError as e:
            logger.error(f"Error updating file: {e}")
            return False
        except Exception as e:
            logger.exception(f"Unexpected error updating file: {e}")
            return False


class PDFProcessor:
    """Handles PDF processing operations."""

    def __init__(self, config: ConfigManager):
        self.config = config
        self.max_pages = config.get("pdf.max_pages_before_extraction", 3)
        self.extraction_pages = config.get("pdf.extraction_pages", 3)

    def get_page_count(self, pdf_path: str) -> int:
        """Get the number of pages in a PDF."""
        try:
            with open(pdf_path, "rb") as f:
                reader = pypdf.PdfReader(f)
                return len(reader.pages)
        except Exception as e:
            logger.exception(f"Error reading PDF {pdf_path}: {e}")
            return 0

    def extract_pages(
        self, input_path: str, output_path: str, num_pages: int | None = None
    ) -> bool:
        """Extract first N pages from PDF to a new file."""
        if num_pages is None:
            extraction_pages = self.config.get("pdf.extraction_pages", 3)
            num_pages = extraction_pages if isinstance(extraction_pages, int) else 3

        try:
            with open(input_path, "rb") as input_file:
                reader = pypdf.PdfReader(input_file)
                writer = pypdf.PdfWriter()

                pages_to_extract = min(num_pages, len(reader.pages))
                for i in range(pages_to_extract):
                    writer.add_page(reader.pages[i])

                with open(output_path, "wb") as output_file:
                    writer.write(output_file)

            logger.debug(f"Extracted {pages_to_extract} pages to {output_path}")
            return True
        except Exception as e:
            logger.exception(f"Error extracting pages: {e}")
            return False

    def extract_text(self, pdf_path: str, max_pages: int | None = None) -> str:
        """Extract text content from PDF for LLM analysis."""
        if max_pages is None:
            extraction_pages = self.config.get("pdf.extraction_pages", 3)
            max_pages = extraction_pages if isinstance(extraction_pages, int) else 3

        try:
            text_content = []
            with open(pdf_path, "rb") as f:
                reader = pypdf.PdfReader(f)
                pages_to_process = min(max_pages, len(reader.pages))

                for i in range(pages_to_process):
                    page = reader.pages[i]
                    page_text = page.extract_text()
                    if page_text.strip():
                        text_content.append(
                            f"--- Page {i + 1} ---\n{page_text.strip()}"
                        )

            full_text = "\n\n".join(text_content)
            logger.debug(
                f"Extracted {len(full_text)} characters of text from "
                f"{pages_to_process} pages"
            )
            return full_text

        except Exception as e:
            logger.exception(f"Error extracting text from PDF {pdf_path}: {e}")
            return ""

    def should_extract(self, page_count: int) -> bool:
        """Determine if PDF should be truncated based on page count."""
        max_pages = self.config.get("pdf.max_pages_before_extraction", 3)
        if isinstance(max_pages, int):
            return page_count > max_pages
        return page_count > 3

    def detect_image_only_pdf(
        self, pdf_path: str, min_text_per_page: int | None = None
    ) -> bool:
        """Detect if a PDF contains only images with no extractable text."""
        if min_text_per_page is None:
            min_text_per_page = self.config.get("ocr.min_text_per_page", 50)
        try:
            total_text_length = 0
            page_count = 0

            with open(pdf_path, "rb") as f:
                reader = pypdf.PdfReader(f)
                page_count = len(reader.pages)

                for page in reader.pages:
                    page_text = page.extract_text()
                    total_text_length += len(page_text.strip())

            # Calculate average text per page
            avg_text_per_page = total_text_length / page_count if page_count > 0 else 0

            # If average text per page is less than threshold, consider it image-only
            is_image_only = avg_text_per_page < min_text_per_page

            logger.debug(
                f"PDF text analysis: {total_text_length} chars across {page_count} "
                "pages "
                f"(avg: {avg_text_per_page:.1f} chars/page). Image-only: "
                f"{is_image_only}"
            )

            return is_image_only

        except Exception as e:
            logger.exception(f"Error detecting image-only PDF: {e}")
            return False

    def perform_ocr_with_layers(
        self, pdf_path: str, language: str | None = None
    ) -> tuple[list[str], list[bytes | None]]:
        """Run OCR on each page, returning ``(texts, textonly_pdf_layers)``.

        Uses Tesseract's ``textonly_pdf=1`` output so a single OCR pass produces
        both extracted text and a word-positioned invisible PDF text layer per
        page. Falls back to ``image_to_string`` (with a ``None`` layer) for any
        page where PDF-layer generation fails.
        """
        ocr_texts: list[str] = []
        ocr_layers: list[bytes | None] = []

        if language is None:
            language = self.config.get("ocr.language", "eng")
        dpi = self.config.get("ocr.dpi", 300)

        try:
            logger.info(f"Converting PDF to images for OCR (DPI: {dpi})...")
            images = convert_from_path(pdf_path, dpi=dpi)

            for i, image in enumerate(images):
                logger.debug(f"Performing OCR on page {i + 1}/{len(images)}...")
                try:
                    layer_bytes = pytesseract.image_to_pdf_or_hocr(
                        image,
                        lang=language,
                        extension="pdf",
                        config="-c textonly_pdf=1",
                    )
                    layer_page = pypdf.PdfReader(io.BytesIO(layer_bytes)).pages[0]
                    ocr_texts.append(layer_page.extract_text() or "")
                    ocr_layers.append(layer_bytes)
                except Exception:
                    logger.warning(
                        f"textonly_pdf OCR failed on page {i + 1}; falling back to "
                        "plain text OCR",
                        exc_info=True,
                    )
                    try:
                        text = pytesseract.image_to_string(image, lang=language)
                        ocr_texts.append(text)
                    except Exception as e:
                        logger.exception(f"OCR failed on page {i + 1}: {e}")
                        ocr_texts.append("")
                    ocr_layers.append(None)

            logger.info(f"OCR completed on {len(images)} pages")
            return ocr_texts, ocr_layers

        except Exception as e:
            logger.exception(f"Error performing OCR: {e}")
            return [], []

    def perform_ocr(self, pdf_path: str, language: str | None = None) -> list[str]:
        """Perform OCR on a PDF and return text for each page."""
        texts, _ = self.perform_ocr_with_layers(pdf_path, language=language)
        return texts

    @staticmethod
    def _escape_pdf_text(text: str) -> str:
        safe = text.encode("latin-1", errors="replace").decode("latin-1")
        return safe.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")

    @classmethod
    def _build_invisible_text_page(
        cls, text: str, width: float, height: float
    ) -> pypdf.PageObject:
        """Create a 1-page PDF overlay containing ``text`` in invisible mode (3 Tr)."""
        writer = pypdf.PdfWriter()
        page = writer.add_blank_page(width=width, height=height)
        font_dict = DictionaryObject(
            {
                NameObject("/Type"): NameObject("/Font"),
                NameObject("/Subtype"): NameObject("/Type1"),
                NameObject("/BaseFont"): NameObject("/Helvetica"),
                NameObject("/Encoding"): NameObject("/WinAnsiEncoding"),
            }
        )
        page[NameObject("/Resources")] = DictionaryObject(
            {
                NameObject("/Font"): DictionaryObject(
                    {NameObject("/F1"): writer._add_object(font_dict)}
                )
            }
        )
        lines = [line for line in text.splitlines() if line.strip()]
        start_y = max(height - 20.0, 12.0)
        ops = [f"BT /F1 10.0 Tf 3 Tr 12.0 TL 10 {start_y:.1f} Td"]
        for idx, line in enumerate(lines):
            escaped = cls._escape_pdf_text(line)
            ops.append(f"({escaped}) Tj" if idx == 0 else f"T* ({escaped}) Tj")
        ops.append("ET")
        stream = DecodedStreamObject()
        stream.set_data("\n".join(ops).encode("latin-1"))
        page[NameObject("/Contents")] = writer._add_object(stream)

        buf = io.BytesIO()
        writer.write(buf)
        buf.seek(0)
        return pypdf.PdfReader(buf).pages[0]

    @staticmethod
    def _layer_transform(
        out_page: pypdf.PageObject, layer_page: pypdf.PageObject
    ) -> pypdf.Transformation:
        """Return the transform mapping upright ``layer_page`` onto ``out_page``."""
        box = out_page.cropbox
        ow = float(box.width)
        oh = float(box.height)
        tx = float(box.left)
        ty = float(box.bottom)
        lw = float(layer_page.mediabox.width)
        lh = float(layer_page.mediabox.height)
        if lw <= 0 or lh <= 0:
            return pypdf.Transformation().translate(tx, ty)

        rot = out_page.rotation % 360
        if rot == 90:
            return (
                pypdf.Transformation()
                .rotate(90)
                .translate(lh, 0)
                .scale(ow / lh, oh / lw)
                .translate(tx, ty)
            )
        if rot == 180:
            return (
                pypdf.Transformation()
                .rotate(180)
                .translate(lw, lh)
                .scale(ow / lw, oh / lh)
                .translate(tx, ty)
            )
        if rot == 270:
            return (
                pypdf.Transformation()
                .rotate(270)
                .translate(0, lw)
                .scale(ow / lh, oh / lw)
                .translate(tx, ty)
            )
        return pypdf.Transformation().scale(ow / lw, oh / lh).translate(tx, ty)

    def create_searchable_pdf(
        self,
        original_pdf_path: str,
        ocr_text_list: list[str],
        output_path: str,
        ocr_pdf_pages: list[bytes | None] | None = None,
    ) -> bool:
        """Create a searchable PDF by embedding an invisible OCR text layer per page.

        Preserves original page images, dimensions, and page count. Uses
        Tesseract's word-positioned ``textonly_pdf`` layers when supplied via
        ``ocr_pdf_pages``, falling back to a ``pypdf`` invisible text overlay
        from ``ocr_text_list``.
        """
        try:
            with open(original_pdf_path, "rb") as input_file:
                reader = pypdf.PdfReader(input_file)
                writer = pypdf.PdfWriter()

                for page_num, page in enumerate(reader.pages):
                    out_page = writer.add_page(page)
                    layer_page: pypdf.PageObject | None = None

                    if (
                        ocr_pdf_pages is not None
                        and page_num < len(ocr_pdf_pages)
                        and ocr_pdf_pages[page_num]
                    ):
                        layer_reader = pypdf.PdfReader(
                            io.BytesIO(ocr_pdf_pages[page_num])
                        )
                        if layer_reader.pages:
                            layer_page = layer_reader.pages[0]

                    if (
                        layer_page is None
                        and page_num < len(ocr_text_list)
                        and ocr_text_list[page_num].strip()
                    ):
                        box = out_page.cropbox
                        rot = out_page.rotation % 360
                        vis_w, vis_h = (
                            (float(box.height), float(box.width))
                            if rot in (90, 270)
                            else (float(box.width), float(box.height))
                        )
                        layer_page = self._build_invisible_text_page(
                            ocr_text_list[page_num], vis_w, vis_h
                        )

                    if layer_page is not None:
                        transform = self._layer_transform(out_page, layer_page)
                        out_page.merge_transformed_page(
                            layer_page, transform, over=False
                        )

                writer.add_metadata(
                    {
                        "/OCR": "Tesseract",
                        "/OCRDate": str(datetime.now().astimezone()),
                    }
                )

                with open(output_path, "wb") as output_file:
                    writer.write(output_file)

                logger.info(f"Created searchable PDF at {output_path}")
                return True

        except Exception as e:
            logger.exception(f"Error creating searchable PDF: {e}")
            return False


class BaseLLMClient:
    """Base class for LLM clients."""

    def __init__(
        self,
        config: ConfigManager,
        provider: str,
        model: str,
        max_tokens: int | None = None,
    ):
        self.config = config
        self.provider = provider
        self.model = model
        # Use command line override if provided, otherwise fall back to config
        if max_tokens is not None:
            self.max_tokens = max_tokens
            logger.info(f"Using command line override: max_tokens = {max_tokens}")
        else:
            self.max_tokens = config.get("llm.max_tokens", 1000)
        self.token_costs: list[dict[str, Any]] = []

    def analyze_document(
        self,
        document_text: str | None = None,
        prompt_config: dict[str, Any] | None = None,
        pdf_path: str | None = None,
    ) -> tuple[str | None, dict[str, Any]]:
        """Send document text or PDF to LLM for analysis.

        Args:
            document_text: Extracted text content (if available)
            prompt_config: Prompt configuration dictionary
            pdf_path: Path to PDF file for direct upload (if text extraction failed)
        """
        raise NotImplementedError("Subclasses must implement analyze_document")

    def _encode_pdf_to_base64(self, pdf_path: str) -> str:
        """Encode PDF file to base64 for API upload."""
        try:
            with open(pdf_path, "rb") as pdf_file:
                pdf_bytes = pdf_file.read()
                return base64.b64encode(pdf_bytes).decode("utf-8")
        except OSError as e:
            logger.error(f"Error encoding PDF to base64: {e}")
            return ""

    def _parse_secret_file(
        self, path: str, env_var_name: str, any_name: bool = False
    ) -> str | None:
        """Read a secret from a file.

        Accepts either a raw secret (the file's first non-empty line) or a
        shell-style assignment line such as:
            export ANTHROPIC_API_KEY=foo
            source ANTHROPIC_API_KEY="foo"
            ANTHROPIC_API_KEY="foo"
        Surrounding single/double quotes on an assignment value are stripped.

        With ``any_name``, a file whose only assignment names a different
        upper-case variable yields that value; several such assignments are
        ambiguous and yield None.
        """
        try:
            with open(path) as f:
                lines = f.readlines()
        except OSError as e:
            logger.warning(f"Could not read secret file {path}: {e}")
            return None

        assign = re.compile(
            r"^\s*(?:(?:export|source)\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.+?)\s*$"
        )
        assignments = [m for m in (assign.match(line) for line in lines) if m]
        matching = [m for m in assignments if m.group(1) == env_var_name]
        # Only upper-case names count as other variables, so a raw key such
        # as "abc123==" is not mistaken for an assignment.
        assignments = [
            m for m in assignments if re.fullmatch(r"[A-Z_][A-Z0-9_]*", m.group(1))
        ]
        if matching:
            chosen = matching[0]
        elif any_name and len(assignments) == 1:
            chosen = assignments[0]
        elif any_name and assignments:
            logger.warning(
                f"Secret file {path} assigns several variables but not "
                f"{env_var_name}; cannot tell which one holds the key"
            )
            return None
        else:
            chosen = None
        if chosen:
            value = chosen.group(2)
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                value = value[1:-1]
            return value or None

        for line in lines:
            stripped = line.strip()
            if stripped:
                return stripped
        return None

    def _resolve_secret(self, env_var_name: str) -> str | None:
        """Resolve a secret from the environment, else an app-dir file.

        The environment always wins. The file must be named exactly
        ``env_var_name`` (no extension) and live in the application directory.
        """
        value = os.getenv(env_var_name)
        if value:
            return value
        path = os.path.join(APP_DIR, env_var_name)
        if os.path.isfile(path):
            return self._parse_secret_file(path, env_var_name)
        return None

    def _api_key_file_path(self) -> str | None:
        """Return this provider's expanded ``api_key_file``, or None if unset.

        ``~`` and ``$VAR``/``${VAR}`` references are expanded; the result must
        be an absolute path. Invalid values exit with an error.
        """
        key = f"llm.providers.{self.provider}.api_key_file"
        raw = self.config.get(key)
        if raw is None:
            return None
        return expand_config_path(key, raw, require_absolute=True)

    def _load_api_key_file(self, env_var_name: str) -> None:
        """Set ``env_var_name`` from this provider's ``api_key_file``, if any.

        The environment wins: the file is read only when ``env_var_name`` is
        unset or empty. The path is validated either way. A configured file
        that is missing, unreadable or holds no key is logged and skipped.
        """
        path = self._api_key_file_path()
        if path is None or os.getenv(env_var_name):
            return
        if not os.path.isfile(path):
            logger.warning(f"API key file {path} for {self.provider} not found")
            return
        value = self._parse_secret_file(path, env_var_name, any_name=True)
        if not value:
            logger.warning(f"API key file {path} for {self.provider} holds no key")
            return
        os.environ[env_var_name] = value

    def _get_api_key(self) -> str:
        """Resolve this provider's API key from env, its key file or app-dir file."""
        api_key_env = self.config.get(f"llm.providers.{self.provider}.api_key_env")
        if not isinstance(api_key_env, str):
            logger.error(
                f"Invalid API key environment variable name for {self.provider}"
            )
            sys.exit(1)
        self._load_api_key_file(api_key_env)
        api_key = self._resolve_secret(api_key_env)
        if not api_key:
            logger.error(
                f"API key not found. Set environment variable {api_key_env}, "
                f"set llm.providers.{self.provider}.api_key_file in the config, or "
                f"place it in a file named {api_key_env} in {APP_DIR}."
            )
            sys.exit(1)
        return api_key

    PDF_STRATEGIES = frozenset(
        {
            "inline_base64_document",
            "files_api_responses",
            "genai_files_upload",
            "rasterize_to_images",
            "none",
        }
    )

    def pdf_strategy(self) -> str:
        """Return the configured PDF-handling strategy for this provider+model.

        Defaults to "none" if missing or unrecognized.
        """
        strategies = self.config.get(f"llm.providers.{self.provider}.pdf_strategy", {})
        if isinstance(strategies, dict):
            value = strategies.get(self.model, "none")
            if isinstance(value, str) and value in self.PDF_STRATEGIES:
                return value
        return "none"

    def accepts_pdf(self) -> bool:
        """True if this model has any non-text PDF strategy configured."""
        return self.pdf_strategy() != "none"

    def _rasterize_pdf_to_pngs(self, pdf_path: str) -> list[bytes]:
        """Render the first `pdf.extraction_pages` pages of `pdf_path` to PNG bytes.

        Uses the pdf2image library (already a dependency for OCR). Returns an
        empty list on error.
        """
        try:
            extraction_pages = self.config.get("pdf.extraction_pages", 3)
            if not isinstance(extraction_pages, int) or extraction_pages < 1:
                extraction_pages = 3
            dpi = self.config.get("ocr.dpi", 200)
            if not isinstance(dpi, int) or dpi < 72:
                dpi = 200
            images = convert_from_path(
                pdf_path,
                dpi=dpi,
                first_page=1,
                last_page=extraction_pages,
            )
            png_pages: list[bytes] = []
            for img in images:
                buf = io.BytesIO()
                img.save(buf, format="PNG", optimize=True)
                png_pages.append(buf.getvalue())
            logger.info(
                f"Rasterized {len(png_pages)} page(s) from {pdf_path} "
                f"(dpi={dpi}, max_pages={extraction_pages})"
            )
            return png_pages
        except Exception as e:
            logger.exception(f"Failed to rasterize PDF {pdf_path}: {e}")
            return []

    def get_total_costs(self) -> dict[str, int]:
        """Get total token costs for all requests."""
        if not self.token_costs:
            return {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}

        return {
            "prompt_tokens": sum(cost["prompt_tokens"] for cost in self.token_costs),
            "completion_tokens": sum(
                cost["completion_tokens"] for cost in self.token_costs
            ),
            "total_tokens": sum(cost["total_tokens"] for cost in self.token_costs),
        }


class XAIClient(BaseLLMClient):
    """X.AI (Grok) API client."""

    def __init__(
        self,
        config: ConfigManager,
        provider: str,
        model: str,
        max_tokens: int | None = None,
    ):
        super().__init__(config, provider, model, max_tokens)
        self.api_key = self._get_api_key()
        self.endpoint = config.get(f"llm.providers.{provider}.api_endpoint")

    def _files_url(self) -> str:
        """Derive the xAI Files API URL from the chat-completions endpoint."""
        suffix = "/chat/completions"
        base = self.endpoint if isinstance(self.endpoint, str) else ""
        if base.endswith(suffix):
            base = base[: -len(suffix)]
        return base.rstrip("/") + "/files"

    def _responses_url(self) -> str:
        """Derive the xAI Responses API URL from the chat-completions endpoint."""
        suffix = "/chat/completions"
        base = self.endpoint if isinstance(self.endpoint, str) else ""
        if base.endswith(suffix):
            base = base[: -len(suffix)]
        return base.rstrip("/") + "/responses"

    def _analyze_pdf_via_files_api(
        self,
        pdf_path: str,
        prompt_config: dict[str, Any],
    ) -> tuple[str | None, dict[str, Any]]:
        """Upload PDF via Files API then call Responses API to analyze it."""
        auth_headers = {"Authorization": f"Bearer {self.api_key}"}
        file_id: str | None = None
        try:
            # Step 1: Upload PDF to Files API
            with open(pdf_path, "rb") as pdf_file:
                pdf_bytes = pdf_file.read()

            logger.info(f"Uploading PDF to xAI Files API: {pdf_path}")
            upload_resp = requests.post(
                self._files_url(),
                headers=auth_headers,
                files={
                    "file": (os.path.basename(pdf_path), pdf_bytes, "application/pdf")
                },
                data={"purpose": "assistants"},
                timeout=60,
            )
            upload_resp.raise_for_status()
            upload_data = upload_resp.json()
            file_id = upload_data.get("id")
            if not file_id:
                logger.error(
                    "xAI Files API returned no file id. Response: "
                    f"{upload_resp.text[:300]}"
                )
                return None, {}
            logger.info(f"xAI file uploaded, file_id={file_id}")

            # Step 2: Call Responses API with file_id
            system_prompt = prompt_config.get("system_prompt", "")
            user_prompt = prompt_config.get("user_prompt", "")
            full_user_text = (
                f"{user_prompt}\n\nPlease analyze this PDF document:"
                if user_prompt
                else "Please analyze this PDF document:"
            )

            # Include system prompt as a leading input_text if present
            content_blocks: list[dict[str, Any]] = []
            if system_prompt:
                content_blocks.append({"type": "input_text", "text": system_prompt})
            content_blocks.append({"type": "input_text", "text": full_user_text})
            content_blocks.append({"type": "input_file", "file_id": file_id})

            payload: dict[str, Any] = {
                "model": self.model,
                "input": [
                    {
                        "role": "user",
                        "content": content_blocks,
                    }
                ],
                "max_output_tokens": self.max_tokens,
            }

            resp_headers = dict(auth_headers)
            resp_headers["Content-Type"] = "application/json"

            logger.info(f"Calling xAI Responses API for model {self.model}")
            response = requests.post(
                self._responses_url(),
                headers=resp_headers,
                json=payload,
                timeout=120,
            )
            response.raise_for_status()
            result = response.json()

            # Parse usage from Responses API shape
            usage = result.get("usage", {})
            cost_info = {
                "prompt_tokens": usage.get(
                    "input_tokens", usage.get("prompt_tokens", 0)
                ),
                "completion_tokens": usage.get(
                    "output_tokens", usage.get("completion_tokens", 0)
                ),
                "total_tokens": usage.get("total_tokens", 0),
            }
            if cost_info["total_tokens"] == 0:
                cost_info["total_tokens"] = (
                    cost_info["prompt_tokens"] + cost_info["completion_tokens"]
                )
            self.token_costs.append(cost_info)

            # Parse text from Responses API output shape:
            # output[*].content[*].text  (type == "output_text")
            suggested_name: str | None = None
            output = result.get("output", [])
            for out_item in output:
                content = out_item.get("content", [])
                for block in content:
                    text = block.get("text") or block.get("output_text")
                    if text:
                        suggested_name = str(text).strip()
                        break
                if suggested_name:
                    break

            if suggested_name is None:
                # Fallback: look for any top-level text field
                suggested_name = result.get("text") or result.get("output_text")
                if suggested_name:
                    suggested_name = str(suggested_name).strip()

            if not suggested_name:
                logger.error(
                    "xAI Responses API returned no text. Full response: "
                    f"{str(result)[:500]}"
                )
                return None, cost_info

            logger.info(f"X.AI suggested filename: {suggested_name}")
            return suggested_name, cost_info

        except requests.HTTPError as e:
            body = getattr(e.response, "text", "") if e.response is not None else ""
            status = e.response.status_code if e.response is not None else "?"
            logger.error(f"xAI Files/Responses API HTTP {status} error: {body[:300]}")
            return None, {}
        except Exception as e:
            logger.exception(f"xAI Files/Responses API error: {e}")
            return None, {}
        finally:
            if file_id:
                try:
                    requests.delete(
                        self._files_url() + f"/{file_id}",
                        headers=auth_headers,
                        timeout=15,
                    )
                    logger.debug(f"Deleted xAI file {file_id}")
                except requests.RequestException as e:
                    logger.warning(f"Could not delete xAI file {file_id}: {e}")

    def _analyze_via_rasterized_pages(
        self, pdf_path: str, prompt_config: dict[str, Any]
    ) -> tuple[str | None, dict[str, Any]]:
        """Rasterize PDF pages to PNG and analyze via chat/completions image_url."""
        try:
            png_pages = self._rasterize_pdf_to_pngs(pdf_path)
            if not png_pages:
                logger.error("No pages rasterized from PDF")
                return None, {}

            content: list[dict[str, Any]] = [
                {
                    "type": "text",
                    "text": (
                        prompt_config.get("user_prompt", "")
                        + "\n\nThe document is provided as images of its pages."
                    ),
                }
            ]
            for png in png_pages:
                b64 = base64.b64encode(png).decode("utf-8")
                content.append(
                    {
                        "type": "image_url",
                        "image_url": {"url": f"data:image/png;base64,{b64}"},
                    }
                )

            messages = [
                {
                    "role": "system",
                    "content": prompt_config.get("system_prompt", ""),
                },
                {"role": "user", "content": content},
            ]

            headers = {
                "Authorization": f"Bearer {self.api_key}",
                "Content-Type": "application/json",
            }
            payload = {
                "model": self.model,
                "messages": messages,
                "max_tokens": self.max_tokens,
            }

            endpoint = self.endpoint
            if not isinstance(endpoint, str):
                logger.error("Invalid API endpoint configuration")
                return None, {}
            response = requests.post(
                endpoint, json=payload, headers=headers, timeout=120
            )
            response.raise_for_status()
            result = response.json()

            usage = result.get("usage", {})
            cost_info = {
                "prompt_tokens": usage.get("prompt_tokens", 0),
                "completion_tokens": usage.get("completion_tokens", 0),
                "total_tokens": usage.get("total_tokens", 0),
            }
            self.token_costs.append(cost_info)

            suggested_name = result["choices"][0]["message"]["content"].strip()
            logger.info(
                f"X.AI suggested filename (from rasterized PDF): {suggested_name}"
            )
            return suggested_name, cost_info
        except Exception as e:
            logger.exception(f"X.AI rasterized-PDF analysis error: {e}")
            return None, {}

    def analyze_document(
        self,
        document_text: str | None = None,
        prompt_config: dict[str, Any] | None = None,
        pdf_path: str | None = None,
    ) -> tuple[str | None, dict[str, Any]]:
        """Send document text or PDF to Grok for analysis."""
        try:
            if prompt_config is None:
                logger.error("Prompt config is required")
                return None, {}

            if pdf_path:
                strategy = self.pdf_strategy()
                if strategy == "files_api_responses":
                    return self._analyze_pdf_via_files_api(pdf_path, prompt_config)
                if strategy == "rasterize_to_images":
                    return self._analyze_via_rasterized_pages(pdf_path, prompt_config)
                if strategy == "none":
                    logger.error(
                        f"Model {self.model} has pdf_strategy='none'; cannot process "
                        "PDF. "
                        f"Use a PDF-capable model or extract text first."
                    )
                    return None, {}
                logger.error(
                    f"X.AI client does not implement pdf_strategy='{strategy}' "
                    f"for model {self.model}."
                )
                return None, {}

            if not document_text:
                logger.error("Neither document text nor PDF path provided")
                return None, {}

            # Text path: use chat/completions as before
            headers = {
                "Authorization": f"Bearer {self.api_key}",
                "Content-Type": "application/json",
            }

            user_message = (
                f"{prompt_config.get('user_prompt', '')}\n\nDocument "
                f"content:\n{document_text}"
            )
            messages = [
                {
                    "role": "system",
                    "content": prompt_config.get("system_prompt", ""),
                },
                {"role": "user", "content": user_message},
            ]

            payload = {
                "model": self.model,
                "messages": messages,
                "max_tokens": self.max_tokens,
            }

            endpoint = self.endpoint
            if not isinstance(endpoint, str):
                logger.error("Invalid API endpoint configuration")
                return None, {}
            response = requests.post(
                endpoint, json=payload, headers=headers, timeout=60
            )
            response.raise_for_status()
            result = response.json()

            usage = result.get("usage", {})
            cost_info = {
                "prompt_tokens": usage.get("prompt_tokens", 0),
                "completion_tokens": usage.get("completion_tokens", 0),
                "total_tokens": usage.get("total_tokens", 0),
            }
            self.token_costs.append(cost_info)

            suggested_name = result["choices"][0]["message"]["content"].strip()
            logger.info(f"X.AI suggested filename: {suggested_name}")

            return suggested_name, cost_info

        except Exception as e:
            logger.exception(f"X.AI API error: {e}")
            return None, {}


class AnthropicClient(BaseLLMClient):
    """Anthropic Claude API client."""

    def __init__(
        self,
        config: ConfigManager,
        provider: str,
        model: str,
        max_tokens: int | None = None,
    ):
        super().__init__(config, provider, model, max_tokens)
        self.api_key = self._get_api_key()
        self._setup_client()

    def _setup_client(self) -> None:
        try:
            import anthropic

            self.client = anthropic.Anthropic(api_key=self.api_key)
        except ImportError:
            logger.error(
                "Anthropic library not installed. Please install with: pip install "
                "anthropic"
            )
            sys.exit(1)

    def _analyze_via_rasterized_pages(
        self, pdf_path: str, prompt_config: dict[str, Any]
    ) -> tuple[str | None, dict[str, Any]]:
        """Rasterize PDF pages to PNG and analyze via Anthropic image content blocks."""
        try:
            png_pages = self._rasterize_pdf_to_pngs(pdf_path)
            if not png_pages:
                logger.error("No pages rasterized from PDF")
                return None, {}

            content: list[dict[str, Any]] = []
            for png in png_pages:
                b64 = base64.b64encode(png).decode("utf-8")
                content.append(
                    {
                        "type": "image",
                        "source": {
                            "type": "base64",
                            "media_type": "image/png",
                            "data": b64,
                        },
                    }
                )
            content.append(
                {
                    "type": "text",
                    "text": (
                        prompt_config.get("user_prompt", "")
                        + "\n\nThe document is provided as images of its pages."
                    ),
                }
            )

            response = self.client.messages.create(
                model=self.model,
                max_tokens=self.max_tokens,
                system=prompt_config.get("system_prompt", ""),
                messages=[{"role": "user", "content": content}],
            )

            cost_info = {
                "prompt_tokens": response.usage.input_tokens,
                "completion_tokens": response.usage.output_tokens,
                "total_tokens": response.usage.input_tokens
                + response.usage.output_tokens,
            }
            self.token_costs.append(cost_info)

            suggested_name = response.content[0].text.strip()
            logger.info(
                f"Claude suggested filename (from rasterized PDF): {suggested_name}"
            )
            return suggested_name, cost_info
        except Exception as e:
            logger.exception(f"Anthropic rasterized-PDF analysis error: {e}")
            return None, {}

    def analyze_document(
        self,
        document_text: str | None = None,
        prompt_config: dict[str, Any] | None = None,
        pdf_path: str | None = None,
    ) -> tuple[str | None, dict[str, Any]]:
        """Send document text or PDF to Claude for analysis."""
        try:
            if prompt_config is None:
                logger.error("Prompt config is required")
                return None, {}

            # Prepare message content based on available input
            if document_text:
                user_message = (
                    f"{prompt_config.get('user_prompt', '')}\n\nDocument "
                    f"content:\n{document_text}"
                )
                messages = [{"role": "user", "content": user_message}]
            elif pdf_path:
                strategy = self.pdf_strategy()
                if strategy == "inline_base64_document":
                    pdf_base64 = self._encode_pdf_to_base64(pdf_path)
                    if not pdf_base64:
                        return None, {}

                    user_message = (
                        f"{prompt_config.get('user_prompt', '')}\n\nPlease analyze "
                        "this PDF document:"
                    )
                    messages = [
                        {
                            "role": "user",
                            "content": [
                                {"type": "text", "text": user_message},
                                {
                                    "type": "document",
                                    "source": {
                                        "type": "base64",
                                        "media_type": "application/pdf",
                                        "data": pdf_base64,
                                    },
                                },
                            ],
                        }
                    ]
                elif strategy == "rasterize_to_images":
                    return self._analyze_via_rasterized_pages(pdf_path, prompt_config)
                elif strategy == "none":
                    logger.error(
                        f"Model {self.model} has pdf_strategy='none'; cannot process "
                        "PDF. "
                        f"Use a PDF-capable model or extract text first."
                    )
                    return None, {}
                else:
                    logger.error(
                        "Anthropic client does not implement "
                        f"pdf_strategy='{strategy}' "
                        f"for model {self.model}."
                    )
                    return None, {}
            else:
                logger.error("Neither document text nor PDF path provided")
                return None, {}

            response = self.client.messages.create(
                model=self.model,
                max_tokens=self.max_tokens,
                system=prompt_config.get("system_prompt", ""),
                messages=messages,
            )

            cost_info = {
                "prompt_tokens": response.usage.input_tokens,
                "completion_tokens": response.usage.output_tokens,
                "total_tokens": response.usage.input_tokens
                + response.usage.output_tokens,
            }
            self.token_costs.append(cost_info)

            suggested_name = response.content[0].text.strip()
            logger.info(f"Claude suggested filename: {suggested_name}")

            return suggested_name, cost_info

        except Exception as e:
            logger.exception(f"Anthropic API error: {e}")
            return None, {}


class OpenAIClient(BaseLLMClient):
    """OpenAI GPT API client."""

    def __init__(
        self,
        config: ConfigManager,
        provider: str,
        model: str,
        max_tokens: int | None = None,
    ):
        super().__init__(config, provider, model, max_tokens)
        self.api_key = self._get_api_key()
        self._setup_client()

    def _setup_client(self) -> None:
        try:
            import openai

            self.client = openai.OpenAI(api_key=self.api_key)
        except ImportError:
            logger.error(
                "OpenAI library not installed. Please install with: pip install openai"
            )
            sys.exit(1)

    def _extract_usage(self, response: Any) -> dict[str, int]:
        """Extract token usage from a chat-completions response.

        Defensive against missing/zero usage fields, which can happen with
        local OpenAI-compatible servers (e.g., LM Studio, llama.cpp).
        """
        usage = getattr(response, "usage", None)
        if usage is None:
            return {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
        return {
            "prompt_tokens": getattr(usage, "prompt_tokens", 0) or 0,
            "completion_tokens": getattr(usage, "completion_tokens", 0) or 0,
            "total_tokens": getattr(usage, "total_tokens", 0) or 0,
        }

    def _analyze_via_rasterized_pages(
        self, pdf_path: str, prompt_config: dict[str, Any]
    ) -> tuple[str | None, dict[str, Any]]:
        """Rasterize PDF pages to PNG and analyze via OpenAI chat image_url."""
        try:
            png_pages = self._rasterize_pdf_to_pngs(pdf_path)
            if not png_pages:
                logger.error("No pages rasterized from PDF")
                return None, {}

            content: list[dict[str, Any]] = [
                {
                    "type": "text",
                    "text": (
                        prompt_config.get("user_prompt", "")
                        + "\n\nThe document is provided as images of its pages."
                    ),
                }
            ]
            for png in png_pages:
                b64 = base64.b64encode(png).decode("utf-8")
                content.append(
                    {
                        "type": "image_url",
                        "image_url": {"url": f"data:image/png;base64,{b64}"},
                    }
                )

            messages = [
                {"role": "system", "content": prompt_config.get("system_prompt", "")},
                {"role": "user", "content": content},
            ]

            response = self.client.chat.completions.create(
                model=self.model,
                messages=messages,
                max_tokens=self.max_tokens,
            )

            cost_info = self._extract_usage(response)
            self.token_costs.append(cost_info)

            suggested_name = response.choices[0].message.content.strip()
            logger.info(
                f"OpenAI suggested filename (from rasterized PDF): {suggested_name}"
            )
            return suggested_name, cost_info
        except Exception as e:
            logger.exception(f"OpenAI rasterized-PDF analysis error: {e}")
            return None, {}

    def _analyze_pdf_via_files_api(
        self, pdf_path: str, prompt_config: dict[str, Any]
    ) -> tuple[str | None, dict[str, Any]]:
        """Upload PDF via Files API, then analyze via Responses API input_file."""
        file_id: str | None = None
        try:
            with open(pdf_path, "rb") as fh:
                uploaded = self.client.files.create(file=fh, purpose="user_data")
            file_id = getattr(uploaded, "id", None)
            if not file_id:
                logger.error("OpenAI Files API returned no file id")
                return None, {}
            logger.info(f"OpenAI file uploaded, file_id={file_id}")

            system_prompt = prompt_config.get("system_prompt", "")
            user_prompt = prompt_config.get("user_prompt", "")
            full_user_text = (
                f"{user_prompt}\n\nPlease analyze this PDF document:"
                if user_prompt
                else "Please analyze this PDF document:"
            )

            content_blocks: list[dict[str, Any]] = []
            if system_prompt:
                content_blocks.append({"type": "input_text", "text": system_prompt})
            content_blocks.append({"type": "input_text", "text": full_user_text})
            content_blocks.append({"type": "input_file", "file_id": file_id})

            response = self.client.responses.create(
                model=self.model,
                input=[{"role": "user", "content": content_blocks}],
                max_output_tokens=self.max_tokens,
            )

            usage = getattr(response, "usage", None)
            cost_info = {
                "prompt_tokens": getattr(usage, "input_tokens", 0) or 0,
                "completion_tokens": getattr(usage, "output_tokens", 0) or 0,
                "total_tokens": getattr(usage, "total_tokens", 0) or 0,
            }
            if cost_info["total_tokens"] == 0:
                cost_info["total_tokens"] = (
                    cost_info["prompt_tokens"] + cost_info["completion_tokens"]
                )
            self.token_costs.append(cost_info)

            suggested_name: str | None = getattr(response, "output_text", None)
            if suggested_name is None:
                output = getattr(response, "output", None) or []
                for out_item in output:
                    content = getattr(out_item, "content", None) or []
                    for block in content:
                        text = getattr(block, "text", None)
                        if text:
                            suggested_name = str(text)
                            break
                    if suggested_name:
                        break

            if not suggested_name:
                logger.error("OpenAI Responses API returned no text")
                return None, cost_info

            suggested_name = suggested_name.strip()
            logger.info(f"OpenAI suggested filename: {suggested_name}")
            return suggested_name, cost_info
        except Exception as e:
            logger.exception(f"OpenAI Files/Responses API error: {e}")
            return None, {}
        finally:
            if file_id:
                try:
                    self.client.files.delete(file_id)
                    logger.debug(f"Deleted OpenAI file {file_id}")
                except Exception as e:
                    logger.warning(
                        f"Could not delete OpenAI file {file_id}: {e}", exc_info=True
                    )

    def analyze_document(
        self,
        document_text: str | None = None,
        prompt_config: dict[str, Any] | None = None,
        pdf_path: str | None = None,
    ) -> tuple[str | None, dict[str, Any]]:
        """Send document text or PDF to OpenAI for analysis."""
        try:
            if prompt_config is None:
                logger.error("Prompt config is required")
                return None, {}

            # Prepare message content based on available input
            if document_text:
                user_message = (
                    f"{prompt_config.get('user_prompt', '')}\n\nDocument "
                    f"content:\n{document_text}"
                )
                messages = [
                    {
                        "role": "system",
                        "content": prompt_config.get("system_prompt", ""),
                    },
                    {"role": "user", "content": user_message},
                ]
            elif pdf_path:
                strategy = self.pdf_strategy()
                if strategy == "files_api_responses":
                    return self._analyze_pdf_via_files_api(pdf_path, prompt_config)
                if strategy == "rasterize_to_images":
                    return self._analyze_via_rasterized_pages(pdf_path, prompt_config)
                if strategy == "none":
                    logger.error(
                        f"Model {self.model} has pdf_strategy='none'; cannot process "
                        "PDF. "
                        f"Use a PDF-capable model or extract text first."
                    )
                    return None, {}
                logger.error(
                    f"OpenAI client does not implement pdf_strategy='{strategy}' "
                    f"for model {self.model}."
                )
                return None, {}
            else:
                logger.error("Neither document text nor PDF path provided")
                return None, {}

            response = self.client.chat.completions.create(
                model=self.model,
                messages=messages,
                max_tokens=self.max_tokens,
            )

            cost_info = self._extract_usage(response)
            self.token_costs.append(cost_info)

            suggested_name = response.choices[0].message.content.strip()
            logger.info(f"OpenAI suggested filename: {suggested_name}")

            return suggested_name, cost_info

        except Exception as e:
            logger.exception(f"OpenAI API error: {e}")
            return None, {}


class LMStudioClient(OpenAIClient):
    """LM Studio client.

    LM Studio exposes an OpenAI-compatible /v1/chat/completions endpoint at
    a user-configurable local URL. The `openai` Python SDK is reused with a
    custom `base_url`. No API key is required by LM Studio itself; if one is
    not configured we pass a placeholder string to satisfy the SDK.
    """

    def _get_api_key(self) -> str:
        """Return the configured API key, or a placeholder if unset.

        LM Studio does not authenticate by default. Resolve from env, the
        configured ``api_key_file``, or an app-dir file named after
        ``api_key_env``; if none is present, return a non-empty placeholder so
        the openai SDK does not refuse to construct.
        """
        api_key_env = self.config.get(f"llm.providers.{self.provider}.api_key_env")
        if isinstance(api_key_env, str):
            self._load_api_key_file(api_key_env)
            api_key = self._resolve_secret(api_key_env)
            if api_key:
                return api_key
        return "lm-studio"

    def _setup_client(self) -> None:
        """Set up the openai SDK pointed at the local LM Studio endpoint."""
        try:
            import openai
        except ImportError:
            logger.error(
                "OpenAI library not installed. Please install with: pip install openai"
            )
            sys.exit(1)

        endpoint = self.config.get(f"llm.providers.{self.provider}.api_endpoint")
        if not isinstance(endpoint, str) or not endpoint:
            logger.error(
                f"Invalid or missing api_endpoint for provider {self.provider}"
            )
            sys.exit(1)

        # The openai SDK expects the base URL (e.g. http://localhost:1234/v1),
        # not the full chat-completions URL. Strip a trailing slash first so
        # configured endpoints like ".../chat/completions/" still match the
        # suffix check, then strip the suffix, then strip any remaining slash.
        suffix = "/chat/completions"
        base_url = endpoint.rstrip("/")
        if base_url.endswith(suffix):
            base_url = base_url[: -len(suffix)]
        base_url = base_url.rstrip("/")

        self.client = openai.OpenAI(api_key=self.api_key, base_url=base_url)
        logger.info(f"LM Studio client initialized: base_url={base_url}")


class GoogleClient(BaseLLMClient):
    """Google Vertex AI API client."""

    def __init__(
        self,
        config: ConfigManager,
        provider: str,
        model: str,
        max_tokens: int | None = None,
    ):
        super().__init__(config, provider, model, max_tokens)
        self.project_id = self._get_project_id()
        self.location = config.get(f"llm.providers.{provider}.location", "us-central1")
        self._setup_client()

    def _get_project_id(self) -> str:
        project_env = self.config.get(f"llm.providers.{self.provider}.project_id_env")
        if not isinstance(project_env, str):
            logger.error(
                f"Invalid project ID environment variable name for {self.provider}"
            )
            sys.exit(1)
        project_id = self._resolve_secret(project_env)
        if not project_id:
            logger.error(
                f"Project ID not found. Set environment variable {project_env} or "
                f"place it in a file named {project_env} in {APP_DIR}."
            )
            sys.exit(1)
        return project_id

    def _setup_client(self) -> None:
        try:
            from google import genai

            # Initialize Google Gen AI client for Vertex AI
            self.client = genai.Client(
                project=self.project_id,
                location=self.location,
            )

        except ImportError:
            logger.error(
                "Google Gen AI library not installed. Please install with: pip "
                "install google-genai"
            )
            sys.exit(1)

    def _analyze_via_rasterized_pages(
        self, pdf_path: str, prompt_config: dict[str, Any]
    ) -> tuple[str | None, dict[str, Any]]:
        """Rasterize PDF pages to PNG and analyze via Google Gen AI image parts."""
        try:
            from google.genai import types

            png_pages = self._rasterize_pdf_to_pngs(pdf_path)
            if not png_pages:
                logger.error("No pages rasterized from PDF")
                return None, {}

            system_prompt = prompt_config.get("system_prompt", "")
            user_prompt = prompt_config.get("user_prompt", "")
            full_prompt = (
                f"{system_prompt}\n\n{user_prompt}\n\n"
                "The document is provided as images of its pages."
            )

            contents: list[Any] = [full_prompt]
            for png in png_pages:
                contents.append(types.Part.from_bytes(data=png, mime_type="image/png"))

            response = self.client.models.generate_content(
                model=self.model,
                contents=contents,
                config={
                    "max_output_tokens": self.max_tokens,
                },
            )

            estimated_prompt_tokens = (
                len(full_prompt) // 4 + len(png_pages) * 1500
            )  # rough estimate: ~1500 tokens per image
            estimated_completion_tokens = len(response.text) // 4
            cost_info = {
                "prompt_tokens": estimated_prompt_tokens,
                "completion_tokens": estimated_completion_tokens,
                "total_tokens": estimated_prompt_tokens + estimated_completion_tokens,
            }
            self.token_costs.append(cost_info)

            suggested_name = response.text.strip()
            logger.info(
                f"Google AI suggested filename (from rasterized PDF): {suggested_name}"
            )
            return suggested_name, cost_info
        except Exception as e:
            logger.exception(f"Google AI rasterized-PDF analysis error: {e}")
            return None, {}

    def analyze_document(
        self,
        document_text: str | None = None,
        prompt_config: dict[str, Any] | None = None,
        pdf_path: str | None = None,
    ) -> tuple[str | None, dict[str, Any]]:
        """Send document text or PDF to Google Gen AI for analysis."""
        try:
            if prompt_config is None:
                logger.error("Prompt config is required")
                return None, {}

            system_prompt = prompt_config.get("system_prompt", "")
            user_prompt = prompt_config.get("user_prompt", "")

            # Prepare content based on available input
            if document_text:
                full_prompt = (
                    f"{system_prompt}\n\n{user_prompt}\n\nDocument "
                    f"content:\n{document_text}"
                )
                contents = [full_prompt]
            elif pdf_path:
                strategy = self.pdf_strategy()
                if strategy == "genai_files_upload":
                    try:
                        uploaded_file = self.client.files.upload(file=pdf_path)
                        full_prompt = (
                            f"{system_prompt}\n\n{user_prompt}\n\nPlease analyze this "
                            "PDF document:"
                        )
                        contents = [full_prompt, uploaded_file]
                    except Exception as upload_error:
                        logger.exception(f"Failed to upload PDF: {upload_error}")
                        return None, {}
                elif strategy == "rasterize_to_images":
                    return self._analyze_via_rasterized_pages(pdf_path, prompt_config)
                elif strategy == "none":
                    logger.error(
                        f"Model {self.model} has pdf_strategy='none'; cannot process "
                        "PDF. "
                        f"Use a PDF-capable model or extract text first."
                    )
                    return None, {}
                else:
                    logger.error(
                        f"Google client does not implement pdf_strategy='{strategy}' "
                        f"for model {self.model}."
                    )
                    return None, {}
            else:
                logger.error("Neither document text nor PDF path provided")
                return None, {}

            response = self.client.models.generate_content(
                model=self.model,
                contents=contents,
                config={
                    "max_output_tokens": self.max_tokens,
                },
            )

            # Google Gen AI SDK doesn't provide detailed token usage
            # Approximate token count (rough estimate)
            if document_text:
                estimated_prompt_tokens = (
                    len(
                        f"{system_prompt}\n\n{user_prompt}\n\nDocument "
                        f"content:\n{document_text}"
                    )
                    // 4
                )
            else:
                estimated_prompt_tokens = (
                    len(f"{system_prompt}\n\n{user_prompt}") // 4 + 1000
                )  # Estimate for PDF
            estimated_completion_tokens = len(response.text) // 4

            cost_info = {
                "prompt_tokens": estimated_prompt_tokens,
                "completion_tokens": estimated_completion_tokens,
                "total_tokens": estimated_prompt_tokens + estimated_completion_tokens,
            }
            self.token_costs.append(cost_info)

            suggested_name = response.text.strip()
            logger.info(f"Google AI suggested filename: {suggested_name}")

            return suggested_name, cost_info

        except Exception as e:
            logger.exception(f"Google AI API error: {e}")
            return None, {}


class LLMClientFactory:
    """Factory for creating LLM clients."""

    @staticmethod
    def create_client(
        config: ConfigManager,
        provider: str | None = None,
        model: str | None = None,
        max_tokens: int | None = None,
    ) -> BaseLLMClient:
        """Create appropriate LLM client based on provider."""
        provider_explicit = provider is not None

        # Resolve provider: CLI flag wins, else config default.
        if provider is None:
            provider = config.get("llm.provider", "xai")

        # Validate provider exists before resolving its model.
        providers_config = config.get("llm.providers", {})
        if not isinstance(providers_config, dict) or provider not in providers_config:
            available = (
                list(providers_config) if isinstance(providers_config, dict) else []
            )
            logger.error(f"Unknown provider '{provider}'. Available: {available}")
            sys.exit(1)

        # Resolve model:
        #   --model            -> use it
        #   --provider (no -m) -> that provider's default_model
        #   neither            -> config.llm.model, else provider default_model
        provider_default = config.get(f"llm.providers.{provider}.default_model")
        if model is not None:
            effective_model = model
        elif provider_explicit:
            effective_model = provider_default
        else:
            effective_model = config.get("llm.model") or provider_default
        model = effective_model

        if not model:
            logger.error(
                f"Provider '{provider}' has no default_model configured in the "
                "config file"
            )
            sys.exit(1)

        # Validate the resolved model is allowed for this provider (hard fail).
        available_models = config.get(f"llm.providers.{provider}.available_models", [])
        if (
            isinstance(available_models, list)
            and available_models
            and model not in available_models
        ):
            logger.error(
                f"Model '{model}' is not valid for provider '{provider}'. "
                f"Available models for '{provider}': {available_models}"
            )
            sys.exit(1)

        logger.info(f"Using {provider} provider with model: {model}")

        # Create appropriate client
        if provider == "xai":
            return XAIClient(config, provider, model, max_tokens)
        elif provider == "anthropic":
            return AnthropicClient(config, provider, model, max_tokens)
        elif provider == "openai":
            return OpenAIClient(config, provider, model, max_tokens)
        elif provider == "google":
            return GoogleClient(config, provider, model, max_tokens)
        elif provider == "lmstudio":
            return LMStudioClient(config, provider, model, max_tokens)
        else:
            logger.error(f"No client implementation for provider: {provider}")
            sys.exit(1)


class ScanNamer:
    """Main application class."""

    def __init__(
        self,
        config_file: str | None = None,
        dry_run: bool = False,
        model: str | None = None,
        provider: str | None = None,
        no_ocr: bool = False,
        max_tokens: int | None = None,
        enable_ocr_embedding: bool = False,
        download_dir: str | None = None,
        folder_name: str | None = None,
    ):
        self.config = ConfigManager(config_file)
        self.prompts = PromptManager()
        self.dry_run = dry_run
        self.no_ocr = no_ocr
        self.enable_ocr_embedding = enable_ocr_embedding
        self.folder_name = folder_name

        self.download_dir = self._resolve_download_dir(download_dir)

        self._setup_logging()

        # Initialize components.
        # Build the LLM client first so invalid --provider/--model fail fast,
        # before the eager Google Drive OAuth round-trip.
        self.llm_client = LLMClientFactory.create_client(
            self.config, provider=provider, model=model, max_tokens=max_tokens
        )
        self.pdf_processor = PDFProcessor(self.config)
        self.drive_manager = GoogleDriveManager(self.config)

        # Validate --no-ocr flag with model capabilities
        if self.no_ocr and not self.llm_client.accepts_pdf():
            logger.warning(
                f"Warning: --no-ocr flag used with model '{self.llm_client.model}' "
                "which has pdf_strategy='none'."
            )
            logger.warning(
                "PDF fallback will not work. Consider using a PDF-capable model."
            )
            self._print_pdf_capable_models()

    @staticmethod
    def _resolve_download_dir(download_dir: str | None) -> str | None:
        """Expand ``~`` and ``$VAR`` in ``--download``; exit if it is missing."""
        if not download_dir:
            return None
        path = expand_config_path("--download", download_dir)
        if not os.path.isdir(path):
            logger.error(f"Download directory does not exist: {path}")
            sys.exit(1)
        return path

    def _setup_logging(self) -> None:
        """Set up logging configuration."""
        import datetime

        log_level = getattr(logging, self.config.get("logging.level", "INFO"))
        log_format = self.config.get(
            "logging.format", "%(asctime)s - %(levelname)s - %(message)s"
        )
        # logging.file (or LOG_FILE) overrides the default; a relative value
        # is placed in the default log directory, not the working directory.
        default_log = default_log_file()
        configured = self.config.get("logging.file")
        if configured is None:
            log_file = default_log
        else:
            log_file = os.path.join(
                os.path.dirname(default_log),
                expand_config_path("logging.file", configured),
            )
        os.makedirs(os.path.dirname(log_file), mode=0o700, exist_ok=True)

        # Create custom formatter for RFC3339/ISO8601 with milliseconds
        class RFC3339Formatter(logging.Formatter):
            def formatTime(self, record, datefmt=None) -> str:  # noqa: N802 - overrides logging.Formatter API
                dt = datetime.datetime.fromtimestamp(record.created, tz=datetime.UTC)
                # Format with 3 decimal places for milliseconds
                return dt.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"

        formatter = RFC3339Formatter(log_format)

        # Create handlers
        file_handler = logging.handlers.RotatingFileHandler(
            log_file,
            maxBytes=LOG_MAX_BYTES,
            backupCount=LOG_BACKUP_COUNT,
            encoding="utf-8",
        )
        file_handler.setFormatter(formatter)

        console_handler = logging.StreamHandler(sys.stdout)
        console_handler.setFormatter(formatter)

        # Configure root logger
        logging.basicConfig(level=log_level, handlers=[file_handler, console_handler])

    def _is_generic_filename(self, filename: str) -> bool:
        """Check if filename appears to be generic/auto-generated."""
        # Get patterns from environment variable or use defaults
        patterns_env = os.getenv("GENERIC_FILENAME_PATTERNS")
        if patterns_env:
            generic_patterns = [pattern.strip() for pattern in patterns_env.split(",")]
        else:
            generic_patterns = [
                "raven_scan",
                # 'scan_',
                # 'document_',
                # 'img_',
                # 'file_',
            ]

        filename_lower = filename.lower()
        return any(pattern in filename_lower for pattern in generic_patterns)

    def _clean_filename(self, filename: str) -> str:
        """Clean and validate filename from LLM response."""
        import re

        # Remove any quotes or extra whitespace
        filename = filename.strip().strip("\"'")

        # Remove any file extension if present (we'll add .pdf later)
        if filename.lower().endswith(".pdf"):
            filename = filename[:-4]

        # Replace invalid characters with underscores
        filename = re.sub(r'[<>:"/\\|?*]', "_", filename)

        # Replace multiple underscores/spaces with single underscore
        filename = re.sub(r"[_\s]+", "_", filename)

        # Remove leading/trailing underscores
        filename = filename.strip("_")

        # Limit length to reasonable size
        max_length = int(os.getenv("MAX_FILENAME_LENGTH", "100"))
        if len(filename) > max_length:
            filename = filename[:max_length]

        # Ensure it's not empty
        if not filename or filename.isspace():
            return ""

        return filename

    def _print_pdf_capable_models(self) -> None:
        """Print models that support PDF uploads for current provider."""
        provider = self.llm_client.provider
        strategies = self.config.get(f"llm.providers.{provider}.pdf_strategy", {})
        capable_models = [
            model for model, strat in strategies.items() if strat and strat != "none"
        ]

        if capable_models:
            logger.info(
                f"PDF-capable models for {provider}: {', '.join(capable_models)}"
            )
        else:
            logger.info(f"No PDF-capable models configured for {provider}")

    def process_document(self, file_info: dict[str, Any], temp_dir: str) -> bool:
        """Process a single document."""
        file_id = file_info["id"]
        original_name = file_info["name"]
        document_text = None  # Initialize variable to avoid scope issues

        logger.info(f"Processing: {original_name}")

        # Check if filename is generic
        if not self._is_generic_filename(original_name):
            logger.info(f"Skipping non-generic filename: {original_name}")
            return True

        # Download the file
        temp_pdf_path = os.path.join(temp_dir, f"temp_{file_id}.pdf")
        if not self.drive_manager.download_file(file_id, temp_pdf_path):
            return False

        try:
            # Get page count
            page_count = self.pdf_processor.get_page_count(temp_pdf_path)
            logger.info(f"Document has {page_count} pages")

            ocr_text: str | None = None
            # Check if OCR embedding is enabled and PDF is image-only
            if self.enable_ocr_embedding and self.pdf_processor.detect_image_only_pdf(
                temp_pdf_path
            ):
                logger.info(
                    "Detected image-only PDF, performing OCR to create searchable "
                    "PDF..."
                )

                ocr_results, ocr_pdf_pages = self.pdf_processor.perform_ocr_with_layers(
                    temp_pdf_path
                )

                if ocr_results:
                    searchable_pdf_path = os.path.join(
                        temp_dir, f"searchable_{file_id}.pdf"
                    )
                    try:
                        if self.pdf_processor.create_searchable_pdf(
                            temp_pdf_path,
                            ocr_results,
                            searchable_pdf_path,
                            ocr_pdf_pages=ocr_pdf_pages,
                        ):
                            if not self.dry_run:
                                if self.drive_manager.update_file(
                                    file_id, searchable_pdf_path
                                ):
                                    logger.info(
                                        "Successfully uploaded searchable PDF to "
                                        "Google Drive"
                                    )
                                else:
                                    logger.error(
                                        "Failed to upload searchable PDF to Google "
                                        "Drive"
                                    )
                            else:
                                logger.info(
                                    "DRY RUN - Would upload searchable PDF to Google "
                                    "Drive"
                                )
                    finally:
                        if os.path.exists(searchable_pdf_path):
                            os.unlink(searchable_pdf_path)

                    pages_for_naming = (
                        ocr_results[: self.pdf_processor.extraction_pages]
                        if self.pdf_processor.should_extract(page_count)
                        else ocr_results
                    )
                    ocr_text = "\n\n".join(
                        f"--- Page {i + 1} ---\n{text.strip()}"
                        for i, text in enumerate(pages_for_naming)
                        if text.strip()
                    )
                    if ocr_text:
                        logger.info(f"Extracted {len(ocr_text)} characters from OCR")
                    else:
                        ocr_text = None
                else:
                    logger.warning(
                        "OCR produced no results, continuing with normal processing"
                    )

            # Determine if we should use extracted/OCR text or direct PDF upload
            use_pdf_upload = self.no_ocr
            pdf_path_for_upload = None

            if not use_pdf_upload:
                if ocr_text:
                    document_text = ocr_text
                else:
                    # Try to extract text from PDF for LLM analysis
                    if self.pdf_processor.should_extract(page_count):
                        logger.info(
                            f"Document has {page_count} pages, extracting text from "
                            f"first {self.pdf_processor.extraction_pages}"
                        )
                        document_text = self.pdf_processor.extract_text(
                            temp_pdf_path, self.pdf_processor.extraction_pages
                        )
                    else:
                        logger.info(
                            f"Document has {page_count} pages, extracting all text"
                        )
                        document_text = self.pdf_processor.extract_text(temp_pdf_path)

                    # Check if text extraction failed
                    if not document_text.strip():
                        logger.warning(
                            "No text content extracted from PDF - falling back to PDF "
                            "upload"
                        )
                        use_pdf_upload = True
                        document_text = None

            if use_pdf_upload:
                # Prepare PDF for upload (use shortened version if applicable)
                if self.pdf_processor.should_extract(page_count):
                    # Create a shortened PDF for upload
                    shortened_pdf_path = os.path.join(
                        temp_dir, f"shortened_{file_id}.pdf"
                    )
                    if self.pdf_processor.extract_pages(
                        temp_pdf_path,
                        shortened_pdf_path,
                        self.pdf_processor.extraction_pages,
                    ):
                        pdf_path_for_upload = shortened_pdf_path
                        logger.info(
                            "Using shortened PDF "
                            f"({self.pdf_processor.extraction_pages} pages) for "
                            "upload"
                        )
                    else:
                        pdf_path_for_upload = temp_pdf_path
                        logger.warning(
                            "Failed to create shortened PDF, using full document"
                        )
                else:
                    pdf_path_for_upload = temp_pdf_path
                    logger.info("Using full PDF for upload")

            # Analyze with LLM
            prompt_config = self.prompts.get_prompt("document_naming")
            if document_text:  # type: ignore
                logger.info("Analyzing document using extracted text")
                suggested_name, cost_info = self.llm_client.analyze_document(
                    document_text=document_text, prompt_config=prompt_config
                )
            elif pdf_path_for_upload:
                logger.info("Analyzing document using PDF upload")
                suggested_name, cost_info = self.llm_client.analyze_document(
                    pdf_path=pdf_path_for_upload, prompt_config=prompt_config
                )
            else:
                logger.error("No document content available for analysis")
                return False

            if not suggested_name:
                logger.error("Failed to get filename suggestion from LLM")
                return False

            # Clean and validate the suggested filename
            suggested_name = self._clean_filename(suggested_name)
            if not suggested_name:
                logger.error("LLM returned invalid filename")
                return False

            # Ensure the filename has .pdf extension
            if not suggested_name.lower().endswith(".pdf"):
                suggested_name += ".pdf"

            # Log token costs
            logger.info(
                f"Token usage - Prompt: {cost_info.get('prompt_tokens', 0)}, "
                f"Completion: {cost_info.get('completion_tokens', 0)}, "
                f"Total: {cost_info.get('total_tokens', 0)}"
            )

            if self.dry_run:
                print("DRY RUN - Would rename:")
                print(f"  From: {original_name}")
                print(f"  To:   {suggested_name}")
                if self.download_dir:
                    local_path = os.path.join(self.download_dir, suggested_name)
                    print(f"  Download to: {local_path}")
                return True
            else:
                # Rename the file
                if self.drive_manager.rename_file(file_id, suggested_name):
                    logger.info(
                        f"Successfully renamed: {original_name} -> {suggested_name}"
                    )
                    # Download the renamed file if requested
                    if self.download_dir:
                        local_path = os.path.join(self.download_dir, suggested_name)
                        if self.drive_manager.download_file(file_id, local_path):
                            logger.info(f"Downloaded to: {local_path}")
                        else:
                            logger.warning(
                                f"Failed to download {suggested_name} to {local_path}"
                            )
                    return True
                else:
                    logger.error(f"Failed to rename file: {original_name}")
                    return False

        finally:
            # Clean up temp files
            if os.path.exists(temp_pdf_path):
                os.unlink(temp_pdf_path)
            # Clean up shortened PDF if it was created
            shortened_pdf_path = os.path.join(temp_dir, f"shortened_{file_id}.pdf")
            if os.path.exists(shortened_pdf_path):
                os.unlink(shortened_pdf_path)

    def run(self) -> None:
        """Main execution method."""
        try:
            logger.info("Starting Scan Namer")

            # The credentials file was already validated (with ~/$VAR
            # expansion) when GoogleDriveManager authenticated in __init__.
            if self.dry_run:
                logger.info("Running in DRY RUN mode - no files will be renamed")

            # Resolve folder: CLI --folder > config google_drive.folder_name.
            # A unique name match skips the menu; otherwise fall back to it.
            effective_folder_name = self.folder_name or self.config.get(
                "google_drive.folder_name"
            )
            folder_id = None
            if effective_folder_name:
                folder_id = self.drive_manager.resolve_folder(effective_folder_name)
            if not folder_id:
                folder_id = self.drive_manager.select_folder()
            if not folder_id:
                logger.error("No folder selected")
                return

            # Get PDF files
            pdf_files = self.drive_manager.list_pdfs(folder_id)
            if not pdf_files:
                logger.info("No PDF files found in selected folder")
                return

            eligible_files = [
                f for f in pdf_files if self._is_generic_filename(f["name"])
            ]
            logger.info(
                f"Found {len(eligible_files)} eligible files with generic names"
            )

            if not eligible_files:
                logger.info("No files with generic names found")
                return

            # In dry run mode, only process the first file
            if self.dry_run:
                eligible_files = eligible_files[:1]

            # Process files
            with tempfile.TemporaryDirectory() as temp_dir:
                processed = 0
                failed = 0

                for file_info in eligible_files:
                    try:
                        if self.process_document(file_info, temp_dir):
                            processed += 1
                        else:
                            failed += 1
                    except Exception as e:
                        logger.exception(
                            f"Unexpected error processing {file_info['name']}: {e}"
                        )
                        failed += 1

                # Summary
                total_costs = self.llm_client.get_total_costs()
                logger.info(
                    f"Processing complete - Processed: {processed}, Failed: {failed}"
                )
                logger.info(
                    f"Total token usage - Prompt: {total_costs['prompt_tokens']}, "
                    f"Completion: {total_costs['completion_tokens']}, "
                    f"Total: {total_costs['total_tokens']}"
                )

        except KeyboardInterrupt:
            logger.info("Process interrupted by user")
        except Exception as e:
            logger.error(f"Unexpected error: {e}")
            raise


def main() -> None:
    """Entry point."""
    # Avoid multi-minute stalls on networks with broken IPv6 routing (see
    # prefer_ipv4 docstring). Affects Google Drive calls and every LLM provider.
    prefer_ipv4()
    load_dotenv()  # Load environment variables from .env file

    parser = argparse.ArgumentParser(
        description="Automatically rename scanned documents in Google Drive"
    )
    parser.add_argument(
        "--config",
        default=None,
        help=(
            "Configuration file path (default: "
            "$XDG_CONFIG_HOME/scan-namer/config.json, or "
            "~/.config/scan-namer/config.json)"
        ),
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Test mode - process one file without renaming",
    )
    parser.add_argument(
        "--verbose", "-v", action="store_true", help="Enable verbose logging"
    )
    parser.add_argument(
        "--provider", help="LLM provider (xai, anthropic, openai, google)"
    )
    parser.add_argument(
        "--model",
        help=(
            "Override LLM model (e.g., grok-4-0709, claude-sonnet-4-20250514, "
            "gpt-4.1, gemini-2.5-flash)"
        ),
    )
    parser.add_argument(
        "--list-providers",
        action="store_true",
        help="List available providers and exit",
    )
    parser.add_argument(
        "--list-models",
        action="store_true",
        help="List available models for all providers and exit",
    )
    parser.add_argument(
        "--no-ocr",
        action="store_true",
        help=(
            "Skip text extraction and upload PDF files directly to LLM (requires "
            "PDF-capable model)"
        ),
    )
    parser.add_argument(
        "--tokens",
        type=int,
        help="Override max_tokens limit for LLM requests (e.g., --tokens 3000)",
        metavar="N",
    )
    parser.add_argument(
        "--enable-ocr-embedding",
        action="store_true",
        help="Enable OCR for image-only PDFs and embed text for searchability",
    )
    parser.add_argument(
        "--download",
        nargs="?",
        const="~/Downloads",
        default=None,
        metavar="DIR",
        help="Download renamed files to a local directory (default: ~/Downloads)",
    )
    parser.add_argument(
        "--folder",
        help=(
            "Google Drive folder name to use (overrides config "
            "google_drive.folder_name); skips the menu when uniquely matched"
        ),
        metavar="NAME",
    )

    args = parser.parse_args()

    # Handle list-providers command
    if args.list_providers:
        try:
            config = ConfigManager(args.config)
            providers = config.get("llm.providers", {})
            current_provider = config.get("llm.provider")

            print("Available LLM providers:")
            for provider in providers:
                marker = " (current)" if provider == current_provider else ""
                print(f"  - {provider}{marker}")

            if not providers:
                print("  No providers configured in the config file")
            return
        except (AttributeError, TypeError, ValueError) as e:
            print(f"Error loading configuration: {e}")
            sys.exit(1)

    # Handle list-models command
    if args.list_models:
        try:
            config = ConfigManager(args.config)
            providers = config.get("llm.providers", {})
            current_provider = config.get("llm.provider")
            current_model = config.get("llm.model")

            print("Available LLM models by provider:")
            for provider, provider_config in providers.items():
                marker = " (current provider)" if provider == current_provider else ""
                print(f"\n{provider}{marker}:")

                models = provider_config.get("available_models", [])
                default_model = provider_config.get("default_model")
                strategies = provider_config.get("pdf_strategy", {})

                for model in models:
                    markers = []
                    if model == current_model and provider == current_provider:
                        markers.append("current")
                    if model == default_model:
                        markers.append("default")
                    strat = strategies.get(model, "none")
                    if strat and strat != "none":
                        markers.append(f"PDF: {strat}")

                    marker_str = f" ({', '.join(markers)})" if markers else ""
                    print(f"  - {model}{marker_str}")

                if not models:
                    print("  No models configured")

            if not providers:
                print("  No providers configured in the config file")
            return
        except (AttributeError, TypeError, ValueError) as e:
            print(f"Error loading configuration: {e}")
            sys.exit(1)

    # Override log level if verbose
    if args.verbose:
        logging.getLogger().setLevel(logging.DEBUG)

    try:
        app = ScanNamer(
            config_file=args.config,
            dry_run=args.dry_run,
            model=args.model,
            provider=args.provider,
            no_ocr=args.no_ocr,
            max_tokens=args.tokens,
            enable_ocr_embedding=args.enable_ocr_embedding,
            download_dir=args.download,
            folder_name=args.folder,
        )
        app.run()
    except KeyboardInterrupt:
        print("\nOperation cancelled by user")
        sys.exit(1)
    except Exception as e:
        logger.exception(f"Fatal error: {e}")
        sys.exit(1)


if __name__ == "__main__":
    main()
