from __future__ import annotations

import subprocess

import pytest

from services.cv_ocr import (
    TesseractOCRProvider,
    UnavailableOCRProvider,
    create_configured_ocr_provider,
)


def test_unconfigured_and_missing_executable_states(monkeypatch):
    provider = create_configured_ocr_provider("none")
    assert isinstance(provider, UnavailableOCRProvider)
    assert provider.ocr_image(b"fake").state == "not_configured"

    monkeypatch.setattr("shutil.which", lambda name: None)
    local = TesseractOCRProvider(executable=None)
    assert local.ocr_image(b"fake").state == "not_configured"
    assert local.ocr_image(b"fake").error_code == "ocr_missing_executable"


def test_local_adapter_missing_language_and_empty_output(monkeypatch):
    monkeypatch.setattr(
        "services.cv_ocr.shutil.which",
        lambda name: "tesseract",
    )

    def missing_lang(args, **kwargs):
        return subprocess.CompletedProcess(
            args,
            0,
            stdout="eng\n",
            stderr="",
        )

    monkeypatch.setattr("services.cv_ocr.subprocess.run", missing_lang)
    local = TesseractOCRProvider(executable="tesseract", language="vie")
    result = local.ocr_image(b"\xff\xd8\xfffake")
    assert result.state == "not_configured"
    assert result.error_code == "ocr_missing_language_data"


def test_local_adapter_success_and_timeout_cleanup(monkeypatch, tmp_path):
    monkeypatch.setattr(
        "services.cv_ocr.shutil.which",
        lambda name: "tesseract",
    )

    calls = []

    def run(args, **kwargs):
        calls.append(args)
        if "--list-langs" in args:
            return subprocess.CompletedProcess(args, 0, stdout="eng\n", stderr="")
        if "--version" in args:
            return subprocess.CompletedProcess(args, 0, stdout="tesseract 5.3.0", stderr="")
        if kwargs.get("timeout") == 0.01:
            raise subprocess.TimeoutExpired(args, timeout=0.01)
        return subprocess.CompletedProcess(
            args,
            0,
            stdout="level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext\n"
            "5\t1\t1\t1\t1\t1\t0\t0\t10\t10\t91\tPython\n",
            stderr="",
        )

    monkeypatch.setattr("services.cv_ocr.subprocess.run", run)
    local = TesseractOCRProvider(
        executable="tesseract",
        language="eng",
        timeout_seconds=30.0,
    )
    result = local.ocr_image(b"\xff\xd8\xfffake")
    assert result.state == "available"
    assert result.pages[0].text == "Python"
    assert result.pages[0].confidence == pytest.approx(0.91)

    timeout_provider = TesseractOCRProvider(
        executable="tesseract",
        language="eng",
        timeout_seconds=0.01,
    )
    timeout_result = timeout_provider.ocr_image(b"\xff\xd8\xfffake")
    assert timeout_result.state == "timeout"
