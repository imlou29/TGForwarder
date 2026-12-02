"""Real Poppler/Tesseract checks with generated, non-user PDF fixtures."""
import importlib.util
import os
import subprocess
import shutil
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

# Reuse the platform-independent test loader for the indexer's Telegram adapter.
from test_coa_sync import sync

READY = all(shutil.which(x) for x in ("pdfinfo", "pdftotext", "pdftoppm", "tesseract")) and importlib.util.find_spec("reportlab") and importlib.util.find_spec("PIL")


@unittest.skipUnless(READY, "PDF integration dependencies are installed by Linux CI")
class PDFTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "report.pdf"
    def tearDown(self):
        self.tmp.cleanup()

    def test_native_pdf_text_is_extracted(self):
        from reportlab.pdfgen.canvas import Canvas
        canvas = Canvas(str(self.path))
        for i, line in enumerate(["Lobster RT10 laboratory certificate", "Purity result 99.8 percent, quantity result 10.3 mg", "Identity verified by mass spectrometry and analytical chromatography", "Sample identifier TEST-ONLY-100; generated offline fixture"]):
            canvas.drawString(40, 780-i*24, line)
        canvas.save()
        text, status = sync.extract_pdf(self.path)
        self.assertEqual(status, "pdf_text")
        self.assertIn("99.8", text)
        self.assertIn("RT10", text)

    def test_scanned_pdf_uses_ocr(self):
        from PIL import Image, ImageDraw, ImageFont
        from reportlab.pdfgen.canvas import Canvas
        from reportlab.lib.utils import ImageReader
        image = Image.new("RGB", (1600, 1800), "white")
        font = ImageFont.truetype("DejaVuSans.ttf", 52)
        draw = ImageDraw.Draw(image)
        for i, line in enumerate(["Lobster RT10", "Laboratory certificate", "Purity 99.8 percent", "Quantity 10.3 mg"]):
            draw.text((100, 150 + i*110), line, fill="black", font=font)
        canvas = Canvas(str(self.path))
        canvas.drawImage(ImageReader(image), 0, 0, width=595, height=670)
        canvas.save()
        text, status = sync.extract_pdf(self.path)
        self.assertEqual(status, "pdf_ocr_text")
        self.assertIn("RT10", text)
        self.assertIn("99.8", text)

    def test_page_cap_is_reported_as_partial(self):
        from reportlab.pdfgen.canvas import Canvas
        canvas = Canvas(str(self.path))
        for i in range(7):
            canvas.drawString(40, 780, "Lobster RT10 sample report for offline testing only. " * 3)
            canvas.showPage()
        canvas.save()
        text, status = sync.extract_pdf(self.path)
        self.assertEqual(status, "pdf_partial")
        self.assertIn("page 6", text)
        self.assertNotIn("page 7", text)

    def test_copy_restricted_pdf_is_read_by_ocr_without_open_password(self):
        from reportlab.pdfgen.canvas import Canvas
        from reportlab.lib.pdfencrypt import StandardEncryption
        canvas = Canvas(str(self.path), encrypt=StandardEncryption("", ownerPassword="fixture-only", canCopy=0))
        for page in range(2):
            canvas.setFont("Helvetica", 22)
            canvas.drawString(40, 780, "Tegridy ARA-290 20mg laboratory fixture")
            canvas.drawString(40, 740, "Second opinion report, page " + str(page + 1))
            canvas.showPage()
        canvas.save()
        text, status = sync.extract_pdf(self.path)
        self.assertEqual(status, "pdf_ocr_text")
        self.assertIn("Tegridy", text)
        self.assertIn("20mg", text)
        self.assertIn("PDF page 2 OCR (unverified)", text)

    def test_encrypted_pdf_with_permitted_copy_and_no_open_password_is_read(self):
        from reportlab.pdfgen.canvas import Canvas
        from reportlab.lib.pdfencrypt import StandardEncryption
        canvas = Canvas(str(self.path), encrypt=StandardEncryption("", ownerPassword="fixture-only", canCopy=1))
        for n in range(2):
            canvas.drawString(40, 780, "Tegridy NAD 1000mg second opinion, laboratory fixture only. " * 2)
            canvas.drawString(40, 750, "Purity 99.8 percent; quantity 1097.5 mg; sample TEST-ONLY")
            canvas.showPage()
        canvas.save()
        text, status = sync.extract_pdf(self.path)
        self.assertEqual(status, "pdf_text")
        self.assertIn("NAD", text)
        self.assertIn("PDF page 2 text", text)

    def test_open_password_is_not_bypassed(self):
        from reportlab.pdfgen.canvas import Canvas
        from reportlab.lib.pdfencrypt import StandardEncryption
        canvas = Canvas(str(self.path), encrypt=StandardEncryption("required", ownerPassword="fixture-only", canCopy=1))
        canvas.drawString(40, 780, "Password protected offline fixture")
        canvas.save()
        self.assertEqual(sync.extract_pdf(self.path), ("", "pdf_restricted"))



class PDFFallbackTests(unittest.TestCase):
    """Exercise failure paths even when the host lacks PDF/OCR binaries."""

    def extract(self, *, info=b"Pages: 1\nEncrypted: no\n", native=b"",
                native_error=None, render_error=None, ocr="Tegridy ARA-290 20mg fixture"):
        calls = []

        def run(command, **kwargs):
            calls.append(command[0])
            if command[0] == "pdfinfo":
                return SimpleNamespace(stdout=info)
            if command[0] == "pdftotext":
                if native_error:
                    raise native_error
                return SimpleNamespace(stdout=native)
            if command[0] == "pdftoppm":
                if render_error:
                    raise render_error
                return SimpleNamespace(stdout=b"")
            raise AssertionError(command)

        with patch.object(sync.shutil, "which", return_value="available"), \
             patch.object(sync.subprocess, "run", side_effect=run), \
             patch.object(sync, "ocr_file", return_value=ocr):
            result = sync.extract_pdf("fixture.pdf")
        return result, calls

    def test_copy_denied_skips_text_extractor_and_renders(self):
        result, calls = self.extract(info=b"Pages: 1\nEncrypted: yes (copy:no)\n")
        self.assertEqual(result[1], "pdf_ocr_text")
        self.assertIn("20mg", result[0])
        self.assertEqual(calls, ["pdfinfo", "pdftoppm"])

    def test_copy_permission_unknown_uses_rendering(self):
        result, calls = self.extract(info=b"Pages: 1\nEncrypted: yes\n")
        self.assertEqual(result[1], "pdf_ocr_text")
        self.assertNotIn("pdftotext", calls)

    def test_failed_text_extraction_falls_back_to_ocr(self):
        for error in (subprocess.CalledProcessError(1, "pdftotext"),
                      subprocess.TimeoutExpired("pdftotext", 15)):
            with self.subTest(error=type(error).__name__):
                result, calls = self.extract(native_error=error)
                self.assertEqual(result[1], "pdf_ocr_text")
                self.assertEqual(calls, ["pdfinfo", "pdftotext", "pdftoppm"])

    def test_renderer_failure_does_not_claim_success(self):
        result, _ = self.extract(render_error=subprocess.CalledProcessError(1, "pdftoppm"))
        self.assertEqual(result, ("", "pdf_empty"))

    def test_failed_render_preserves_short_native_text_as_partial(self):
        result, _ = self.extract(native=b"Readable footer",
                                 render_error=subprocess.CalledProcessError(1, "pdftoppm"))
        self.assertEqual(result[1], "pdf_partial")
        self.assertIn("Readable footer", result[0])

    def test_open_password_stops_before_any_rendering(self):
        with patch.object(sync.shutil, "which", return_value="available"), \
             patch.object(sync.subprocess, "run",
                          side_effect=subprocess.CalledProcessError(1, "pdfinfo", stderr=b"Incorrect password")) as run, \
             patch.object(sync, "ocr_file") as ocr:
            self.assertEqual(sync.extract_pdf("fixture.pdf"), ("", "pdf_restricted"))
            self.assertEqual(run.call_count, 1)
            ocr.assert_not_called()


if __name__ == "__main__":
    unittest.main()
