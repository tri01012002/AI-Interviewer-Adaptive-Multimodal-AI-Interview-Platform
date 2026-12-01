"""Provider-independent OCR contract for CV document processing."""

from __future__ import annotations

import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from typing import Literal, Protocol

OCRState = Literal[
    "available",
    "not_configured",
    "unsupported",
    "processing_failed",
    "timeout",
    "partial",
]


@dataclass(frozen=True)
class OCRPageResult:
    page_number: int
    text: str
    confidence: float | None = None
    blocks: tuple[dict[str, object], ...] = ()


@dataclass(frozen=True)
class OCRResult:
    state: OCRState
    provider_name: str
    provider_version: str | None = None
    pages: tuple[OCRPageResult, ...] = ()
    error_code: str | None = None
    processing_metadata: dict[str, object] | None = None


class OCRProvider(Protocol):
    name: str
    version: str | None

    def ocr_page(self, content: bytes, *, page_number: int) -> OCRPageResult:
        ...

    def ocr_pdf(self, content: bytes) -> OCRResult:
        ...

    def ocr_image(self, content: bytes) -> OCRResult:
        ...


class UnavailableOCRProvider:
    name = "unavailable"
    version = None

    def ocr_page(self, content: bytes, *, page_number: int) -> OCRPageResult:
        return OCRPageResult(page_number=page_number, text="")

    def ocr_pdf(self, content: bytes) -> OCRResult:
        return OCRResult(
            state="not_configured",
            provider_name=self.name,
            error_code="ocr_not_configured",
        )

    def ocr_image(self, content: bytes) -> OCRResult:
        return OCRResult(
            state="not_configured",
            provider_name=self.name,
            error_code="ocr_not_configured",
        )


class TesseractOCRProvider:
    name = "tesseract"

    def __init__(
        self,
        *,
        executable: str | None = None,
        language: str = "eng",
        timeout_seconds: float = 30.0,
    ) -> None:
        self.executable = executable or shutil.which("tesseract")
        self.language = language
        self.timeout_seconds = timeout_seconds
        self.version = self._detect_version()

    def _detect_version(self) -> str | None:
        if not self.executable:
            return None
        try:
            result = subprocess.run(
                [self.executable, "--version"],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            first_line = (result.stdout or result.stderr).splitlines()
            return first_line[0].strip() if first_line else None
        except (OSError, subprocess.TimeoutExpired):
            return None

    def _missing_language_data(self) -> bool:
        if not self.executable:
            return True
        try:
            result = subprocess.run(
                [self.executable, "--list-langs"],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            if result.returncode != 0:
                return True
            available = {
                line.strip()
                for line in (result.stdout or "").splitlines()
                if line.strip() and line.strip() != "List of available languages"
            }
            return any(
                language not in available
                for language in (
                    item for item in self.language.split("+") if item.strip()
                )
            )
        except (OSError, subprocess.TimeoutExpired):
            return True

    def ocr_page(self, content: bytes, *, page_number: int) -> OCRPageResult:
        if not self.executable:
            raise RuntimeError("ocr_missing_executable")
        if self._missing_language_data():
            raise RuntimeError("ocr_missing_language_data")
        suffix = ".png"
        if content.startswith(b"\xff\xd8\xff"):
            suffix = ".jpg"
        with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as source:
            source.write(content)
            source_path = source.name
        try:
            result = subprocess.run(
                [
                    self.executable,
                    source_path,
                    "stdout",
                    "-l",
                    self.language,
                    "--psm",
                    "6",
                    "tsv",
                ],
                capture_output=True,
                text=True,
                timeout=self.timeout_seconds,
                check=False,
            )
            if result.returncode != 0:
                raise RuntimeError("ocr_processing_failed")
            text_lines: list[str] = []
            confidences: list[float] = []
            for line in (result.stdout or "").splitlines():
                columns = line.split("\t")
                if len(columns) >= 12 and columns[0] == "5":
                    word = columns[11].strip()
                    if word:
                        text_lines.append(word)
                    try:
                        confidence = float(columns[10])
                        if confidence >= 0:
                            confidences.append(confidence)
                    except (TypeError, ValueError):
                        pass
            confidence = (
                sum(confidences) / len(confidences) / 100
                if confidences
                else None
            )
            return OCRPageResult(
                page_number=page_number,
                text=" ".join(text_lines).strip(),
                confidence=confidence,
            )
        except subprocess.TimeoutExpired as exc:
            raise TimeoutError("ocr_timeout") from exc
        finally:
            try:
                import os
                os.unlink(source_path)
            except OSError:
                pass

    def ocr_pdf(self, content: bytes) -> OCRResult:
        if not self.executable:
            return OCRResult(
                state="not_configured",
                provider_name=self.name,
                error_code="ocr_missing_executable",
            )
        if self._missing_language_data():
            return OCRResult(
                state="not_configured",
                provider_name=self.name,
                provider_version=self.version,
                error_code="ocr_missing_language_data",
            )
        try:
            import fitz  # PyMuPDF, optional local PDF renderer
        except ImportError:
            return OCRResult(
                state="unsupported",
                provider_name=self.name,
                provider_version=self.version,
                error_code="pdf_renderer_unavailable",
            )
        pages: list[OCRPageResult] = []
        partial = False
        try:
            with fitz.open(stream=content, filetype="pdf") as document:
                for page_number, page in enumerate(document, start=1):
                    pixmap = page.get_pixmap(matrix=fitz.Matrix(1.5, 1.5), alpha=False)
                    try:
                        pages.append(
                            self.ocr_page(pixmap.tobytes("png"), page_number=page_number)
                        )
                    except TimeoutError:
                        partial = True
                    except RuntimeError:
                        partial = True
        except Exception:
            return OCRResult(
                state="processing_failed",
                provider_name=self.name,
                provider_version=self.version,
                error_code="ocr_pdf_processing_failed",
            )
        usable = tuple(page for page in pages if page.text.strip())
        if usable and partial:
            state: OCRState = "partial"
        elif usable:
            state = "available"
        else:
            state = "processing_failed"
        return OCRResult(
            state=state,
            provider_name=self.name,
            provider_version=self.version,
            pages=usable,
            error_code="ocr_partial_result" if partial else None,
        )

    def ocr_image(self, content: bytes) -> OCRResult:
        if not self.executable:
            return OCRResult(
                state="not_configured",
                provider_name=self.name,
                error_code="ocr_missing_executable",
            )
        if self._missing_language_data():
            return OCRResult(
                state="not_configured",
                provider_name=self.name,
                provider_version=self.version,
                error_code="ocr_missing_language_data",
            )
        try:
            page = self.ocr_page(content, page_number=1)
        except TimeoutError as exc:
            return OCRResult(
                state="timeout",
                provider_name=self.name,
                provider_version=self.version,
                error_code=str(exc),
            )
        except RuntimeError as exc:
            return OCRResult(
                state="processing_failed",
                provider_name=self.name,
                provider_version=self.version,
                error_code=str(exc),
            )
        if not page.text.strip():
            return OCRResult(
                state="processing_failed",
                provider_name=self.name,
                provider_version=self.version,
                pages=(page,),
                error_code="ocr_empty_output",
            )
        return OCRResult(
            state="available",
            provider_name=self.name,
            provider_version=self.version,
            pages=(page,),
        )

def provider_status(provider: OCRProvider | None) -> dict[str, object]:
    selected = provider or UnavailableOCRProvider()
    state = "available" if selected.name != "unavailable" else "not_configured"
    return {
        "state": state,
        "provider_name": selected.name,
        "provider_version": selected.version,
    }


def create_configured_ocr_provider(
    provider_name: str,
    *,
    language: str = "eng",
    timeout_seconds: float = 30.0,
) -> OCRProvider:
    normalized = (provider_name or "none").strip().lower()
    if normalized in {"", "none", "off", "disabled"}:
        return UnavailableOCRProvider()
    if normalized in {"tesseract", "local"}:
        return TesseractOCRProvider(
            language=language,
            timeout_seconds=timeout_seconds,
        )
    raise ValueError("Unsupported OCR provider")
