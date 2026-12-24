from pathlib import Path
from types import SimpleNamespace

import pytest


ROOT = Path(__file__).resolve().parents[1]


def test_required_and_optional_dependencies_are_documented():
    requirements = (ROOT / "requirements.txt").read_text().lower()
    required = {line.strip().split(";")[0].strip() for line in requirements.splitlines()
                if line.strip() and not line.lstrip().startswith("#")}
    assert {"zeroconf", "pandas", "pdfplumber", "pypdf2", "pydub", "ddgs"} <= required
    for package in ("screen_brightness_control", "pyside6", "pyfiglet"):
        assert package in requirements


def test_spreadsheet_and_pdf_processing(tmp_path):
    pytest.importorskip("pandas")
    openpyxl = pytest.importorskip("openpyxl")
    pypdf = pytest.importorskip("PyPDF2")
    pytest.importorskip("pdfplumber")
    pytest.importorskip("google.generativeai")
    from actions.file_processor import _process_data, _process_pdf

    workbook = openpyxl.Workbook()
    workbook.active.append(["name", "value"])
    workbook.active.append(["sample", 1])
    spreadsheet = tmp_path / "data.xlsx"
    workbook.save(spreadsheet)
    assert "Rows: 1, Columns: 2" in _process_data(spreadsheet, "excel", "info", {})

    pdf = tmp_path / "sample.pdf"
    writer = pypdf.PdfWriter()
    writer.add_blank_page(width=100, height=100)
    with pdf.open("wb") as file:
        writer.write(file)
    assert "PDF: 1 pages" in _process_pdf(pdf, "info", {})


def test_discovery_uses_zeroconf(monkeypatch):
    zeroconf = pytest.importorskip("zeroconf")
    from helios_ai_connect.gateway.discovery import GatewayDiscovery

    registered = []
    client = SimpleNamespace(register_service=registered.append,
                             unregister_service=lambda info: None, close=lambda: None)
    monkeypatch.setattr(zeroconf, "Zeroconf", lambda **kwargs: client)
    discovery = GatewayDiscovery()
    assert discovery.start(host="127.0.0.1", port=8765)
    assert len(registered) == 1
    discovery.stop()
