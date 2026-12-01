"""Pure-logic tests for CV similarity comparison engine."""
from __future__ import annotations

import random
import shutil
from pathlib import Path

from PIL import Image, ImageDraw

from utilshub.core.cv_compare import StoredCvMatch, compare_cvs, compute_text_similarity, sort_stored_matches


def _write_text_pdf(path: Path, lines: list[str]) -> None:
    import pymupdf as fitz

    doc = fitz.open()
    page = doc.new_page(width=595, height=842)
    y = 72
    for line in lines:
        page.insert_text((72, y), line, fontsize=12)
        y += 20
    doc.save(str(path))
    doc.close()


def _fake_scan(seed: int, size=(800, 1100)) -> Image.Image:
    rnd = random.Random(seed)
    img = Image.new("RGB", size, "white")
    draw = ImageDraw.Draw(img)
    for row in range(36):
        y = 60 + row * 24
        x = 60
        while x < size[0] - 80:
            if rnd.random() < 0.85:
                w = rnd.randint(20, 70)
                draw.rectangle([x, y, min(size[0] - 80, x + w), y + 8], fill=(20, 20, 20))
                x += w + rnd.randint(10, 20)
            else:
                x += 30
    return img


def test_identical_bytes_similarity(tmp_path: Path) -> None:
    a = tmp_path / "cv_a.txt"
    b = tmp_path / "cv_b.txt"
    a.write_text("John Smith\nSenior Software Engineer at Acme Corp\nPython SQL Docker\n", encoding="utf-8")
    shutil.copy2(a, b)

    sim = compare_cvs(a, b)
    assert sim.identical_bytes is True
    assert sim.overall_pct == 100
    assert sim.text_pct == 100
    assert sim.reason == "Identical file"


def test_same_text_different_files(tmp_path: Path) -> None:
    a = tmp_path / "a.txt"
    b = tmp_path / "b.txt"
    text = (
        "Jane Roe\nPoultry Farm Supervisor\nPhone: +964 750 123 4567\n"
        "Experience: 7 years managing hatchery operations, biosecurity, and feed logistics.\n"
    )
    a.write_text(text, encoding="utf-8")
    b.write_text("  " + text + "\n\n", encoding="utf-8")

    sim = compare_cvs(a, b)
    assert sim.identical_bytes is False
    assert sim.text_pct == 100
    assert sim.overall_pct == 100
    assert sim.visual_pct is None


def test_updated_cv_vs_different_cv(tmp_path: Path) -> None:
    base_text = (
        "Ahmed Ali Hassan\nElectrical Engineer\nPhone: 7501234567\nEmail: ahmed.ali@example.com\n"
        "Skills: AutoCAD, PLC programming, Power distribution, Maintenance scheduling, Team leadership.\n"
        "Experience:\n2018-2022 Site Electrical Engineer at Baghdad Power Co.\n"
        "2022-2025 Senior Electrical Engineer at Basra Industrial Plant.\n"
        "Education: B.Sc. Electrical Engineering, University of Baghdad.\n"
    )
    updated_text = base_text + "2025-2026 Lead Maintenance Engineer at Erbil Energy Group.\nCertified PMP.\n"
    other_text = (
        "Maria Garcia Lopez\nPastry Chef and Bakery Manager\nPhone: 5559876543\n"
        "Skills: Sourdough fermentation, French pastry, Chocolate tempering, Menu costing.\n"
        "Experience: 10 years leading hotel kitchens in Madrid and Barcelona.\n"
        "Education: Culinary Arts Diploma, Le Cordon Bleu.\n"
    )

    sim_updated = compute_text_similarity(updated_text, base_text)
    sim_other = compute_text_similarity(other_text, base_text)
    assert sim_updated is not None and sim_other is not None
    assert 0.60 <= sim_updated <= 0.96
    assert sim_other < 0.30
    assert sim_updated > sim_other + 0.40


def test_visual_and_combined_breakdown_on_text_pdfs_and_images(tmp_path: Path) -> None:
    pdf_a = tmp_path / "new.pdf"
    pdf_b = tmp_path / "old.pdf"
    base_lines = [
        "John Smith - Senior Software Engineer",
        "Email: john.smith@example.com | Phone: +1 415 555 0134",
        "Skills: Python, SQL, Docker, Kubernetes, FastAPI",
        "Experience: 8 years building backend services at Acme Inc.",
        "Education: B.S. Computer Science, State University",
    ]
    _write_text_pdf(pdf_a, base_lines + ["2026: Staff Engineer at CloudScale"])
    _write_text_pdf(pdf_b, base_lines)

    sim_pdf = compare_cvs(pdf_a, pdf_b)
    assert sim_pdf.identical_bytes is False
    assert sim_pdf.overall_pct is not None and sim_pdf.overall_pct >= 70
    assert sim_pdf.text_pct is not None and sim_pdf.text_pct >= 70
    # Must still compute visual similarity even when the PDF has embedded text
    assert sim_pdf.visual_pct is not None and sim_pdf.visual_pct >= 60

    img_a = tmp_path / "scan1.png"
    img_b = tmp_path / "scan2.png"
    img_c = tmp_path / "other.png"
    _fake_scan(1).save(img_a)
    _fake_scan(1).rotate(90, expand=True).save(img_b)
    _fake_scan(999).save(img_c)

    sim_same_scan = compare_cvs(img_a, img_b)
    sim_diff_scan = compare_cvs(img_a, img_c)
    assert sim_same_scan.visual_pct is not None and sim_same_scan.visual_pct >= 80
    assert sim_diff_scan.visual_pct is not None
    assert sim_same_scan.visual_pct > sim_diff_scan.visual_pct


def test_stub_or_corrupt_pdf_handled_gracefully(tmp_path: Path) -> None:
    new_txt = tmp_path / "new.txt"
    stub_pdf = tmp_path / "old.pdf"
    new_txt.write_text("Jane Roe\nEngineer with 5 years experience\n", encoding="utf-8")
    stub_pdf.write_bytes(b"%PDF-1.4 old")

    sim = compare_cvs(new_txt, stub_pdf)
    assert sim.overall is None
    assert sim.overall_pct is None
    assert sim.label == "N/A"
    assert sim.reason == "Not comparable"


def test_sort_stored_matches_prefers_higher_similarity(tmp_path: Path) -> None:
    from utilshub.core.cv_compare import CvSimilarity

    m1 = StoredCvMatch(tmp_path / "low.pdf", 0.90, CvSimilarity(0.35, 0.35, None))
    m2 = StoredCvMatch(tmp_path / "high.pdf", 0.88, CvSimilarity(0.96, 0.96, None))
    ordered = sort_stored_matches([m1, m2])
    assert [m.path.name for m in ordered] == ["high.pdf", "low.pdf"]
