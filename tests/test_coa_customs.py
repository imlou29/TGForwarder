"""Custom collection locations never become ordinary COA reports or name lookups."""
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import tegridy_coa_customs as custom
from tegridy_coa_store import connect, search
from tegridy_coa_scope import set_paused, set_mode
from test_coa_sync import Client, message, sync
from test_coa_auto import PDFClient, pdf

CHAT = custom.CHAT


class CustomDirectoryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = connect(Path(self.tmp.name) / "coa.sqlite3")
        self.db.execute("INSERT INTO sources(chat,topic,title) VALUES (?,7031,'COAs')", (CHAT,))
        self.db.commit()
    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()
    def put(self, mid, caption="", **kwargs):
        custom.ingest(self.db, mid=mid, caption=caption, **kwargs)
    def resolve(self):
        custom.resolve(self.db)
    def run_scan(self, client):
        source = self.db.execute("SELECT * FROM sources").fetchone()
        with patch.dict(sys.modules, {"tegridy_coa_sync": sync}):
            coro = custom.scan(self.db, client, source, client.messages[-2:])
            try:
                coro.send(None)
            except StopIteration:
                pass
            else:
                self.fail("Unexpected asynchronous I/O")
            finally:
                coro.close()

    def test_explicit_custom_request_returns_location_without_names_or_results(self):
        self.put(100, "Lobster RT10 BTLabs custom COAs are below", poster=12, posted=100)
        self.resolve()
        found = search(self.db, "custom R10", "Lobster")
        self.assertEqual(found["status"], "custom_locations")
        self.assertEqual(found["results"][0]["telegram_url"], "https://t.me/c/4350769620/7031/100")
        self.assertEqual(found["results"][0]["product"], "Retatrutide 10mg")
        self.assertFalse(found["results"][0]["certificate_contents_indexed"])
        self.assertFalse(found["results"][0]["individual_name_lookup_available"])
        self.assertEqual(found["results"][0]["links"], [])

    def test_ordinary_requests_do_not_return_or_advertise_custom_locations(self):
        self.put(100, "Lobster RT10 custom COAs are below")
        self.resolve()
        self.db.execute("INSERT INTO messages VALUES (?,100,7031,'',100,'fp','Lobster RT10 custom COAs are below','','link_metadata_only','[]',0,0)", (CHAT,))
        self.db.execute("INSERT INTO messages VALUES (?,101,7031,'',101,'fp','Lobster RT10 main Tegridy COA','','link_or_text','[]',0,0)", (CHAT,))
        self.db.commit()
        result = search(self.db, "RT10", "Lobster")
        self.assertEqual(result["matches_total"], 1)
        self.assertEqual(result["results"][0]["message_id"], 101)
        self.assertNotIn("custom", result["results"][0]["evidence"].lower())
        self.assertNotIn("custom_directory", result)

    def test_required_gb_and_product_and_conflicting_gb(self):
        self.put(100, "Lobster RT10 custom COAs here")
        self.resolve()
        self.assertEqual(search(self.db, "custom RT10", "")["status"], "needs_gb")
        self.assertEqual(search(self.db, "custom COA", "Lobster")["status"], "needs_product")
        self.assertEqual(search(self.db, "custom RT10", "YuanTai")["results"], [])

    def test_same_album_gb_context_and_post_reference(self):
        self.put(100, "YuanTai GB custom COAs", album="7")
        self.put(101, name="COA262418-042-PPI-PrivateBusiness-Retatrutide-30mg.pdf", pdf=True, album="7")
        self.resolve()
        result = search(self.db, "custom RT30", "YuanTai")
        self.assertEqual(result["matches_total"], 1)
        self.assertEqual(result["results"][0]["message_id"], 100)
        self.assertNotIn("PrivateBusiness", str(result))
        self.assertNotIn("PrivateBusiness", str(self.db.execute("SELECT * FROM custom_coa_posts").fetchall()))

    def test_ambiguity_is_not_guessed_from_manufacturer_or_nearby_topic(self):
        self.put(100, "YuanTai GB RT10 main report", name="COA262418-001-PPI-Tegridy-Retatrutide-10mg.pdf", pdf=True)
        self.put(101, "Manufacturer YuanTai", name="COA262419-003-PPI-Business-Retatrutide-10mg.pdf", pdf=True)
        self.resolve()
        # No same-family anchor, explicit GB or same-album association.
        self.assertEqual(search(self.db, "custom RT10", "Lobster")["results"], [])

    def test_matching_report_family_and_product_can_identify_collection(self):
        self.put(100, "Lobster GB main report", name="COA262279-001-PPI-Tegridy-KPV-60mg.pdf", pdf=True)
        self.put(101, "custom COAs are below", poster=12, posted=100)
        self.put(102, name="COA262279-004-PPI-Business-KPV-60mg.pdf", pdf=True, poster=12, posted=120)
        self.resolve()
        result = search(self.db, "custom KPV60mg", "Lobster")
        self.assertEqual(result["matches_total"], 1)
        self.assertEqual(result["results"][0]["message_id"], 101)

    def test_different_presentations_and_gbs_are_not_mixed(self):
        for mid, caption in ((100, "Lobster RT10 custom COAs here"), (101, "Lobster RT30 custom COAs here"), (102, "YuanTai RT10 custom COAs here")):
            self.put(mid, caption)
        self.resolve()
        found = search(self.db, "custom RT10", "Lobster")
        self.assertEqual([r["message_id"] for r in found["results"]], [100])

    def test_non_custom_update_is_not_a_collection(self):
        self.put(100, "Lobster RT10 customs seizure, second batch report")
        self.put(101, "Lobster RT10 custom COAs will be coming soon")
        self.resolve()
        self.assertEqual(search(self.db, "custom RT10", "Lobster")["results"], [])
        self.assertFalse(custom.custom_intent("RT10 customs seizure"))

    def test_historical_scan_is_metadata_only_resumable_and_catches_bursts(self):
        client = PDFClient([pdf(n, customer="Business", caption="Lobster RT10 custom COAs", report=f"COA262261-{n:03d}") for n in range(100, 350)])
        self.run_scan(client)
        self.assertEqual(self.db.execute("SELECT value FROM state WHERE key='coa:custom:history_cursor'").fetchone()[0], "299")
        self.assertEqual(client.downloads, [])
        self.run_scan(client)
        self.assertEqual(self.db.execute("SELECT value FROM state WHERE key='coa:custom:history_complete'").fetchone()[0], "1")
        total = self.db.execute("SELECT count(*) FROM custom_coa_posts").fetchone()[0]
        self.run_scan(client)
        self.assertEqual(self.db.execute("SELECT count(*) FROM custom_coa_posts").fetchone()[0], total)
        self.assertEqual(client.downloads, [])

    def test_pause_and_disabled_source_prevent_network_access(self):
        client = PDFClient([pdf(100)])
        set_paused(self.db, CHAT, 7031, True)
        self.run_scan(client)
        self.assertEqual(self.db.execute("SELECT count(*) FROM custom_coa_posts").fetchone()[0], 0)
        set_paused(self.db, CHAT, 7031, False)
        self.db.execute("UPDATE sources SET enabled=0")
        self.db.commit()
        self.run_scan(client)
        self.assertEqual(self.db.execute("SELECT count(*) FROM custom_coa_posts").fetchone()[0], 0)

    def test_repeat_resolution_deduplicates_album_locations(self):
        self.put(100, "Lobster RT10 custom COAs", album="8")
        for mid in range(101, 105):
            self.put(mid, name=f"COA262261-{mid:03d}-PPI-Business-Retatrutide-10mg.pdf", pdf=True, album="8")
        self.resolve()
        self.resolve()
        self.assertEqual(search(self.db, "custom RT10", "Lobster")["matches_total"], 1)


if __name__ == "__main__":
    unittest.main()
