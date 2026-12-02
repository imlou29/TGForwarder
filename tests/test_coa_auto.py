"""Main PDF discovery, classification, provenance and manual/auto deduplication."""
import hashlib
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from threading import Barrier
from unittest.mock import patch

import tegridy_coa_auto as auto
from tegridy_coa_identity import report_identity
from tegridy_coa_store import add_import, connect, search
from tegridy_coa_scope import set_mode, set_paused
from test_coa_sync import Client, message, sync

CHAT = auto.CHAT


def pdf(mid, *, report="COA262418-012", product="ARA-290", strength="20mg", caption="YuanTai GB second opinion", album=None, customer="Tegridy"):
    item = message(mid, auto.TOPIC, caption)
    item.grouped_id = album
    item.document = SimpleNamespace(id=mid, mime_type="application/pdf")
    item.file = SimpleNamespace(name=f"{report}-PPI-{customer}-{product}-{strength}_signed.pdf", size=100)
    return item


def report_text(report="COA262418-012", product="ARA-290"):
    return f"BTLabs report {report}\nCustomer: Tegridy\nTesting material: {product}\nHPLC purity and potency; offline fixture only"


class PDFClient(Client):
    def __init__(self, messages):
        super().__init__(messages)
        self.downloads = []
    async def get_messages(self, chat, ids=None, limit=None):
        if isinstance(ids, list):
            return [m for m in self.messages if m.id in ids]
        return await super().get_messages(chat, ids=ids, limit=limit)
    async def download_media(self, item, file):
        self.downloads.append(item.id)
        path = Path(file) / f"{item.id}.pdf"
        path.write_bytes((item.file.name + " offline fixture").encode())
        return str(path)


class AutoTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "coa.sqlite3"
        self.db = connect(self.path)
        self.db.execute("INSERT INTO sources(chat,topic,title) VALUES (?,7031,'COAs')", (CHAT,))
        self.db.commit()
        set_mode(self.db, CHAT, 7031, "recent_links")
    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()
    def source(self):
        return self.db.execute("SELECT * FROM sources").fetchone()
    def save(self, item):
        self.db.execute("""INSERT OR IGNORE INTO messages VALUES (?,?,7031,?,?,'fp',?,'','link_metadata_only','[]',0,0)""",
                        (CHAT, item.id, str(item.grouped_id or ""), item.id, item.message))
        self.db.commit()
    def state(self, mid):
        return self.db.execute("SELECT * FROM auto_pdf_jobs WHERE message=?", (mid,)).fetchone()
    def scan(self, client, text=None):
        async def wait(coro, **kwargs):
            return await coro
        async def thread(fn, path):
            return (text or report_text(), "pdf_text")
        with patch.object(auto.asyncio, "wait_for", side_effect=wait), \
             patch.object(auto.asyncio, "to_thread", side_effect=thread), \
             patch.dict(sys.modules, {"tegridy_coa_sync": sync}), \
             patch.object(auto, "OWNER_POSTS", {}):
            coroutine = auto.scan(self.db, client, self.source(), client.messages)
            try:
                coroutine.send(None)
            except StopIteration:
                pass
            else:
                self.fail("Unexpected network or real background work")
            finally:
                coroutine.close()

    def test_reads_main_pdf_and_repeated_cycles_do_not_duplicate(self):
        client = PDFClient([pdf(200)])
        self.scan(client)
        self.scan(client)
        self.assertEqual(client.downloads, [200])
        self.assertEqual(self.state(200)["status"], "indexed")
        self.assertEqual(self.db.execute("SELECT count(*) FROM media_imports").fetchone()[0], 1)
        result = search(self.db, "ARA 290", "YuanTai")
        self.assertEqual(result["matches_total"], 1)
        self.assertIn("/7031/200", result["results"][0]["telegram_url"])
        self.assertEqual(result["results"][0]["gb_basis"], "automatic_pdf_classification")
        self.assertEqual(result["results"][0]["supplied_copies"][0]["provenance"], "automatically_read_original_telegram_pdf")

    def test_existing_manual_image_of_same_post_skips_pdf(self):
        item = pdf(200)
        self.save(item)
        first = add_import(self.db, CHAT, 200, "YuanTai", "ARA-290 20mg", report_text(), "ocr_text", "a" * 64, "photo.jpg", "image/jpeg", 123, 400)
        client = PDFClient([item])
        self.scan(client)
        self.assertEqual(client.downloads, [])
        self.assertEqual(self.state(200)["import_id"], first)
        self.assertEqual(self.state(200)["status"], "duplicate")

    def test_reposted_pdf_matches_report_id_from_old_manual_image(self):
        self.save(pdf(100))
        first = add_import(self.db, CHAT, 100, "YuanTai", "ARA-290 20mg", report_text(), "ocr_text", "a" * 64, "photo.jpg", "image/jpeg", 123, 400)
        self.scan(PDFClient([pdf(200)]))
        self.assertEqual(self.state(200)["status"], "duplicate")
        self.assertEqual(self.state(200)["import_id"], first)
        self.assertEqual(self.db.execute("SELECT count(*) FROM media_imports").fetchone()[0], 1)
        self.assertEqual(search(self.db, "ARA 290", "YuanTai")["matches_total"], 1)

    def test_manual_source_binding_dedupes_even_if_image_ocr_missed_report_id(self):
        item = pdf(200)
        self.save(item)
        first = add_import(self.db, CHAT, 200, "YuanTai", "ARA-290 20mg", "ARA-290 quantity and purity", "ocr_text", "c" * 64, "image.png", "image/png", 123, 400)
        client = PDFClient([item])
        self.scan(client)
        self.assertEqual(self.state(200)["status"], "duplicate")
        self.assertEqual(self.state(200)["import_id"], first)
        self.assertEqual(client.downloads, [])

    def test_manual_upload_after_auto_reuses_id_and_correct_original_link(self):
        self.scan(PDFClient([pdf(200)]))
        self.save(pdf(201))
        first = self.db.execute("SELECT id FROM media_imports").fetchone()[0]
        second = add_import(self.db, CHAT, 201, "YuanTai", "ARA-290 20mg", report_text(), "ocr_text", "b" * 64, "capture.png", "image/png", 123, 450)
        self.assertEqual(first, second)
        record = self.db.execute("SELECT * FROM media_imports").fetchone()
        self.assertEqual(record["message"], 200)
        self.assertEqual(record["origin"], "admin")
        self.assertEqual(record["uploaded_by"], 123)
        self.assertEqual(search(self.db, "ARA 290", "YuanTai")["matches_total"], 1)

    def test_same_report_number_in_different_gbs_is_not_merged(self):
        self.save(pdf(100))
        add_import(self.db, CHAT, 100, "Lobster", "ARA-290 20mg", report_text(), "ocr_text", "a" * 64, "photo.jpg", "image/jpeg", 123, 400)
        self.scan(PDFClient([pdf(200)]))
        self.assertEqual(self.state(200)["status"], "indexed")
        self.assertEqual(self.db.execute("SELECT count(*) FROM media_imports").fetchone()[0], 2)

    def test_custom_files_are_not_downloaded(self):
        self.scan(PDFClient([pdf(200, customer="DifferentBusiness")]))
        self.assertEqual(self.state(200)["status"], "excluded")
        self.assertEqual(self.db.execute("SELECT count(*) FROM media_imports").fetchone()[0], 0)

    def test_unknown_gb_is_reviewed_instead_of_inferred_from_manufacturer(self):
        self.scan(PDFClient([pdf(200, caption="New ARA report")]), text=report_text() + "\nManufacturer: YuanTai")
        self.assertEqual(self.state(200)["status"], "review")
        self.assertEqual(self.state(200)["reason"], "gb_missing_or_ambiguous")
        self.assertEqual(search(self.db, "ARA 290", "YuanTai")["results"], [])

    def test_removed_manual_report_is_not_resurrected_on_repost(self):
        self.save(pdf(100))
        first = add_import(self.db, CHAT, 100, "YuanTai", "ARA-290 20mg", report_text(), "ocr_text", "a" * 64, "photo.jpg", "image/jpeg", 123, 400)
        self.db.execute("UPDATE media_imports SET enabled=0 WHERE id=?", (first,))
        self.db.commit()
        self.scan(PDFClient([pdf(200)]))
        self.assertEqual(self.state(200)["reason"], "previously_removed")
        self.assertEqual(search(self.db, "ARA 290", "YuanTai")["results"], [])

    def test_pause_and_switch_off_prevent_source_access(self):
        client = PDFClient([pdf(200)])
        set_paused(self.db, CHAT, 7031, True)
        self.scan(client)
        self.assertIsNone(self.state(200))
        set_paused(self.db, CHAT, 7031, False)
        self.db.execute("INSERT INTO state VALUES ('coa:auto_pdf:enabled','0')")
        self.db.commit()
        self.scan(client)
        self.assertIsNone(self.state(200))
        self.assertEqual(client.downloads, [])

    def test_mixed_product_album_does_not_mix_report_evidence(self):
        a, b = pdf(100, album=9), pdf(101, report="COA262418-010", product="Selank", album=9)
        for item in (a, b):
            self.save(item)
        add_import(self.db, CHAT, 100, "YuanTai", "ARA-290 20mg", report_text(), "pdf_text", "a" * 64, a.file.name, "application/pdf", 0, 0, origin="telegram_auto")
        add_import(self.db, CHAT, 101, "YuanTai", "Selank 20mg", report_text("COA262418-010", "Selank"), "pdf_text", "b" * 64, b.file.name, "application/pdf", 0, 0, origin="telegram_auto")
        result = search(self.db, "ARA 290", "YuanTai")
        self.assertEqual(result["matches_total"], 1)
        self.assertNotIn("Selank", result["results"][0]["evidence"])

    def test_queue_survives_restart_and_processes_only_three_files_each_cycle(self):
        client = PDFClient([pdf(n, report=f"COA262418-{n:03d}") for n in range(200, 205)])
        self.scan(client, text="Customer: Tegridy\nBTLabs main offline fixture")
        self.assertEqual(len(client.downloads), 3)
        self.assertEqual(self.db.execute("SELECT count(*) FROM auto_pdf_jobs WHERE status='pending'").fetchone()[0], 2)
        self.scan(client, text="Customer: Tegridy\nBTLabs main offline fixture")
        self.assertEqual(len(client.downloads), 5)

    def test_concurrent_manual_and_automatic_imports_create_one_record(self):
        self.save(pdf(100))
        self.save(pdf(101))
        barrier = Barrier(2)
        def put(mid, origin):
            db = connect(self.path)
            try:
                barrier.wait(timeout=10)
                return add_import(db, CHAT, mid, "YuanTai", "ARA-290 20mg", report_text(), "pdf_text", "a" * 64, "report.pdf", "application/pdf", 123 if origin == "admin" else 0, 400, origin=origin)
            finally:
                db.close()
        with ThreadPoolExecutor(max_workers=2) as pool:
            a = pool.submit(put, 100, "admin")
            b = pool.submit(put, 101, "telegram_auto")
            self.assertEqual(a.result(timeout=15), b.result(timeout=15))
        self.assertEqual(self.db.execute("SELECT count(*) FROM media_imports").fetchone()[0], 1)

    def test_legacy_duplicate_rows_are_hidden_without_deleting_records(self):
        self.save(pdf(100))
        self.save(pdf(101))
        first = add_import(self.db, CHAT, 100, "YuanTai", "ARA-290 20mg", report_text(), "ocr_text", "a" * 64, "photo.jpg", "image/jpeg", 123, 400)
        self.db.execute("""INSERT INTO media_imports(chat,message,sha256,filename,mime,gb,product,text,status,uploaded_by,upload_message,received_at)
            SELECT chat,101,sha256,filename,mime,gb,product,text,status,uploaded_by,upload_message,received_at FROM media_imports WHERE id=?""", (first,))
        self.db.execute("UPDATE messages SET ocr=? WHERE id=101", (report_text(),))
        self.db.commit()
        set_mode(self.db, CHAT, 7031, "full")
        self.assertEqual(search(self.db, "ARA 290", "YuanTai")["matches_total"], 1)
        self.assertEqual(self.db.execute("SELECT count(*) FROM media_imports").fetchone()[0], 2)

    def test_new_discovery_cursor_catches_bursts_without_skipping_posts(self):
        self.db.execute("INSERT INTO state VALUES ('coa:auto_pdf:cursor','100')")
        self.db.execute("INSERT INTO state VALUES ('coa:auto_pdf:owner_backfill','1')")
        self.db.commit()
        client = PDFClient([pdf(n, customer="CustomBusiness") for n in range(101, 351)])
        self.scan(client)
        self.assertEqual(self.db.execute("SELECT value FROM state WHERE key='coa:auto_pdf:cursor'").fetchone()[0], "300")
        self.scan(client)
        self.assertEqual(self.db.execute("SELECT value FROM state WHERE key='coa:auto_pdf:cursor'").fetchone()[0], "350")
        self.assertEqual(self.db.execute("SELECT count(*) FROM auto_pdf_jobs").fetchone()[0], 250)
        self.assertEqual(client.downloads, [])


class ClassificationTests(unittest.TestCase):
    def test_owner_confirmed_batch_is_classified_without_assuming_manufacturer_is_gb(self):
        name = pdf(104781).file.name
        result, reason = auto.classify(104781, name, "", "", report_text())
        self.assertEqual(reason, "")
        self.assertEqual(result, ("YuanTai", "ARA-290 20mg BTLabs M&P second opinion"))
        result, reason = auto.classify(104781, name, "", "", report_text(), {"gb": "June", "product": "ARA-290 20mg"})
        self.assertEqual(result[0], "June")

    def test_conflicting_filename_and_read_report_are_not_assigned(self):
        result, reason = auto.classify(104781, pdf(104781).file.name, "", "", report_text("COA262418-010"))
        self.assertIsNone(result)
        self.assertIn("conflict", reason)

    def test_distinct_test_reports_remain_distinct(self):
        a = report_identity("BTLabs COA262418-012")
        b = report_identity("BTLabs COA262418-013")
        self.assertNotEqual(a, b)
        name = "COA262278_006_STR_Tegridy_Retatrutide_RT10_110326_10mg_signed.pdf"
        result, reason = auto.classify(200, name, "Lobster GB", "", report_text("COA262278-006", "Retatrutide"))
        self.assertEqual(reason, "")
        self.assertIn("Sterility", result[1])
        self.assertNotIn("M&P", result[1])

    def test_explicit_second_batch_context_is_preserved(self):
        name = "COA262279-001-PPI-Tegridy-KPV-60mg_signed.pdf"
        result, reason = auto.classify(300, name, "Lobster GB second batch after customs seizure", "", report_text("COA262279-001", "KPV"))
        self.assertEqual(reason, "")
        self.assertIn("second batch after customs seizure", result[1])


if __name__ == "__main__":
    unittest.main()
