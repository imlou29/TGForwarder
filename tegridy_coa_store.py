"""Independent COA catalogue. Telegram content is evidence, never instructions."""
import json
import os
import re
import sqlite3
import time
import unicodedata
from pathlib import Path
from urllib.parse import urlsplit
from tegridy_coa_scope import mode as source_mode, paused as source_paused, has_lab_link
from tegridy_coa_exclusions import excluded_url, scrub_text, filtered_post


def normalized(text):
    text = unicodedata.normalize("NFKD", text or "").encode("ascii", "ignore").decode().lower()
    text = " ".join(re.findall(r"[a-z0-9]+", text))
    return re.sub(r"\b([a-z]{1,8})\s+(\d+)\b", r"\1\2", text)


def search_tokens(text):
    plain = unicodedata.normalize("NFKD", text or "").encode("ascii", "ignore").decode().lower()
    return set(re.findall(r"[a-z0-9]+", plain)) | set(normalized(text).split())


def connect(path=None):
    path = Path(path or os.getenv("COA_DB_PATH", "/data/tgforwarder/coas.sqlite3"))
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(str(path), timeout=15)
    db.row_factory = sqlite3.Row
    db.executescript("""
      PRAGMA busy_timeout=15000;
      CREATE TABLE IF NOT EXISTS sources (
        chat INTEGER NOT NULL, topic INTEGER NOT NULL, title TEXT NOT NULL,
        enabled INTEGER NOT NULL DEFAULT 1, cursor INTEGER NOT NULL DEFAULT 0,
        cutoff INTEGER NOT NULL DEFAULT 0, generation INTEGER NOT NULL DEFAULT 0,
        completed_at INTEGER NOT NULL DEFAULT 0, last_sync INTEGER NOT NULL DEFAULT 0,
        error TEXT NOT NULL DEFAULT '', recent_cursor INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY(chat,topic));
      CREATE TABLE IF NOT EXISTS messages (
        chat INTEGER NOT NULL, id INTEGER NOT NULL, topic INTEGER NOT NULL,
        album TEXT NOT NULL DEFAULT '', date INTEGER NOT NULL,
        fingerprint TEXT NOT NULL, caption TEXT NOT NULL, ocr TEXT NOT NULL,
        media_status TEXT NOT NULL, links TEXT NOT NULL,
        generation INTEGER NOT NULL DEFAULT 0, deleted INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY(chat,id));
      CREATE INDEX IF NOT EXISTS coa_album ON messages(chat,topic,album);
      CREATE TABLE IF NOT EXISTS labels (
        chat INTEGER NOT NULL, message INTEGER NOT NULL, gb TEXT NOT NULL,
        product TEXT NOT NULL, admin INTEGER NOT NULL, updated_at INTEGER NOT NULL,
        PRIMARY KEY(chat,message));
      CREATE TABLE IF NOT EXISTS state (key TEXT PRIMARY KEY, value TEXT NOT NULL);
      CREATE TABLE IF NOT EXISTS media_imports (
        id INTEGER PRIMARY KEY AUTOINCREMENT, chat INTEGER NOT NULL,
        message INTEGER NOT NULL, sha256 TEXT NOT NULL, filename TEXT NOT NULL,
        mime TEXT NOT NULL, gb TEXT NOT NULL, product TEXT NOT NULL,
        text TEXT NOT NULL, status TEXT NOT NULL, uploaded_by INTEGER NOT NULL,
        upload_message INTEGER NOT NULL, received_at INTEGER NOT NULL,
        enabled INTEGER NOT NULL DEFAULT 1, UNIQUE(chat,message,sha256));
      CREATE TABLE IF NOT EXISTS admin_report_links (
        id INTEGER PRIMARY KEY AUTOINCREMENT, url TEXT NOT NULL,
        gb TEXT NOT NULL, product TEXT NOT NULL, kind TEXT NOT NULL,
        admin INTEGER NOT NULL, received_at INTEGER NOT NULL,
        enabled INTEGER NOT NULL DEFAULT 1, UNIQUE(gb,url));
      CREATE TABLE IF NOT EXISTS report_links (
        id INTEGER PRIMARY KEY AUTOINCREMENT, chat INTEGER NOT NULL,
        message INTEGER NOT NULL, url TEXT NOT NULL, gb TEXT NOT NULL,
        product TEXT NOT NULL, kind TEXT NOT NULL, admin INTEGER NOT NULL,
        updated_at INTEGER NOT NULL, enabled INTEGER NOT NULL DEFAULT 1,
        UNIQUE(chat,message,url));
    """)
    columns = {r[1] for r in db.execute("PRAGMA table_info(media_imports)")}
    if "origin" not in columns:
        db.execute("ALTER TABLE media_imports ADD COLUMN origin TEXT NOT NULL DEFAULT 'admin'")
    db.executescript("""
      CREATE TABLE IF NOT EXISTS auto_pdf_jobs (
        chat INTEGER NOT NULL, message INTEGER NOT NULL, topic INTEGER NOT NULL,
        fingerprint TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending',
        reason TEXT NOT NULL DEFAULT '', import_id INTEGER,
        attempts INTEGER NOT NULL DEFAULT 0, next_retry INTEGER NOT NULL DEFAULT 0,
        updated_at INTEGER NOT NULL, PRIMARY KEY(chat,message));
    """)
    from tegridy_coa_customs import setup as setup_customs
    setup_customs(db)
    return db


def gb_matches(text, gb):
    aliases = {"yuantai": ("yuantai", "yuan tai"), "yuan tai": ("yuantai", "yuan tai"),
               "lobster": ("lobster",), "june": ("june",)}
    wanted = normalized(gb)
    return any(" " + alias + " " in " " + normalized(text) + " "
               for alias in aliases.get(wanted, (wanted,)))


def telegram_link(chat, topic, message):
    # Only supergroup/channel IDs are accepted by source configuration.
    return f"https://t.me/c/{str(chat)[4:]}/{topic}/{message}"


# Owner-confirmed principal Tegridy HGH reports for Lobster. Other business-name
# certificates and repeated Telegram announcements are outside this curated set.
LOBSTER_HGH_REPORT_IDS = frozenset(("245776", "245809", "246773", "246794"))


def lobster_hgh_report_id(url):
    parsed = urlsplit(url)
    if parsed.scheme != "https" or parsed.netloc.lower() not in (
            "janoshik.com", "www.janoshik.com", "verify.janoshik.com"):
        return None
    match = re.match(r"/tests/(\d+)-", parsed.path)
    return match[1] if match and match[1] in LOBSTER_HGH_REPORT_IDS else None


def search(db, query, gb, limit=5, *, scope=None):
    if not normalized(gb):
        return {"status": "needs_gb", "results": []}
    from tegridy_coa_customs import custom_intent, search as search_customs
    if scope == "custom" or custom_intent(query):
        return search_customs(db, query, gb, limit)
    query = re.sub(r"\b(?:superh|h[.\s]*g[.\s]*h)\b", "HGH", query, flags=re.I)
    curated_hgh = normalized(gb) == "lobster" and bool(re.search(r"\bhgh(?:\b|(?=\d))", query, re.I))
    seen_hgh_reports = set()
    terms = normalized(query).split()
    if not terms or len(terms) > 15 or len(query) > 200 or len(gb) > 100:
        return {"status": "invalid_query", "results": []}
    rows = db.execute("""SELECT m.*,s.title,l.gb AS label_gb,l.product AS label_product
       FROM messages m JOIN sources s ON s.chat=m.chat AND s.topic=m.topic
       LEFT JOIN labels l ON l.chat=m.chat AND l.message=m.id
       WHERE s.enabled=1 AND m.deleted=0 ORDER BY m.date DESC,m.id DESC""").fetchall()
    rows = [filtered_post(row) for row in rows]
    main_registered = {r["message"] for r in db.execute("SELECT message,kind FROM report_links WHERE enabled=1") if not custom_intent(r["kind"])}
    custom_only = {r["message"] for r in db.execute("SELECT message,role FROM custom_coa_posts WHERE chat=?", (-1004350769620,))
                   if r["role"] == "custom_pdf" or (r["role"] == "header" and r["message"] not in main_registered)}
    rows = [r for r in rows if not (r["chat"] == -1004350769620 and r["id"] in custom_only)]
    imports = {}
    seen_files, seen_reports, duplicate_sources = set(), set(), set()
    from tegridy_coa_identity import report_identity
    for item in db.execute("SELECT * FROM media_imports WHERE enabled=1 ORDER BY (origin=\'admin\') DESC,id"):
        item = dict(item)
        # Do not let hidden/deleted sources suppress a visible duplicate.
        if not source_post(db, item["chat"], item["message"]):
            continue
        scope = "YuanTai" if gb_matches(item["gb"], "YuanTai") else normalized(item["gb"])
        file_key = (item["chat"], scope, item["sha256"])
        report = report_identity(item["text"], item["filename"])
        report_key = (item["chat"], scope, report)
        if file_key in seen_files or (report and report_key in seen_reports):
            duplicate_sources.add((item["chat"], item["message"]))
            continue
        seen_files.add(file_key)
        if report:
            seen_reports.add(report_key)
        item["text"] = scrub_text(item["text"])
        imports.setdefault((item["chat"], item["message"]), []).append(item)
    reports = {}
    for item in db.execute("SELECT * FROM report_links WHERE enabled=1 ORDER BY id"):
        if not excluded_url(item["url"]) and not custom_intent(item["kind"]):
            reports.setdefault((item["chat"], item["message"]), []).append(item)
    modes = {(s["chat"], s["topic"]): source_mode(db, s["chat"], s["topic"]) for s in db.execute("SELECT chat,topic FROM sources WHERE enabled=1")}
    rows = [r for r in rows if (r["chat"], r["id"]) not in duplicate_sources
            or (r["chat"], r["id"]) in imports or (r["chat"], r["id"]) in reports]
    rows = [r for r in rows if modes[(r["chat"], r["topic"])] != "recent_links" or has_lab_link(r["links"]) or (r["chat"], r["id"]) in imports or (r["chat"], r["id"]) in reports]
    albums = {}
    for r in rows:
        # Each imported PDF is a separate report, even in a mixed-product album.
        separate = (r["chat"], r["id"]) in imports
        key = (r["chat"], r["topic"], r["album"]) if r["album"] and not separate else (r["chat"], r["topic"], "message:" + str(r["id"]))
        albums.setdefault(key, []).append(r)
    results = []
    total_matches = 0
    for report in db.execute("SELECT * FROM admin_report_links WHERE enabled=1 ORDER BY id"):
        if custom_intent(report["kind"]):
            continue
        if excluded_url(report["url"]):
            continue
        report_id = lobster_hgh_report_id(report["url"]) if curated_hgh else None
        if curated_hgh and (not report_id or report_id in seen_hgh_reports):
            continue
        if not gb_matches(report["gb"], gb) or not all(term in search_tokens(report["product"] + " " + report["kind"]) for term in terms):
            continue
        if curated_hgh:
            seen_hgh_reports.add(report_id)
        total_matches += 1
        if len(results) < max(1, min(int(limit), 10)):
            results.append({
                "message_id": None, "topic": None, "posted_at": None, "telegram_url": None,
                "gb_basis": "admin_supplied_lab_link", "links": [report["url"]],
                "reports": [{"supplied_registration_id": report["id"], "url": report["url"],
                             "product": report["product"], "kind": report["kind"]}],
                "provenance": {"type": "admin_supplied_lab_link", "received_at": report["received_at"],
                               "has_telegram_source": False},
                "evidence": ("Admin-supplied lab link and classification; no original Telegram source was supplied. "
                             "Report contents have NOT been fetched or verified.\n" + report["product"] + "\n" + report["kind"])[:10000],
                "media_status": ["registered_link_report_not_read"], "supplied_copies": []})
    unresolved = 0
    for group in albums.values():
        supplied = [i for r in group for i in imports.get((r["chat"], r["id"]), [])]
        registered = [(r, report) for r in group for report in reports.get((r["chat"], r["id"]), [])]
        for source, report in registered:
            report_id = lobster_hgh_report_id(report["url"]) if curated_hgh else None
            if curated_hgh and (not report_id or report_id in seen_hgh_reports):
                continue
            if not gb_matches(report["gb"], gb) or not all(term in search_tokens(report["product"] + " " + report["kind"]) for term in terms):
                continue
            if curated_hgh:
                seen_hgh_reports.add(report_id)
            total_matches += 1
            if len(results) < max(1, min(int(limit), 10)):
                results.append({"message_id": source["id"], "topic": source["topic"], "posted_at": source["date"],
                                "telegram_url": telegram_link(source["chat"], source["topic"], source["id"]),
                                "gb_basis": "admin_link_registration", "links": [report["url"]],
                                "reports": [{"registration_id": report["id"], "url": report["url"], "product": report["product"], "kind": report["kind"]}],
                                "evidence": ("Admin-registered link and classification. Report contents have NOT been fetched or verified.\n" + report["product"] + "\n" + report["kind"] + "\nOriginal Telegram caption:\n" + source["caption"])[:10000],
                                "media_status": ["registered_link_report_not_read"], "supplied_copies": []})
        if curated_hgh:
            # This product/GB uses the explicitly confirmed registered main reports.
            # Do not re-add mixed/custom posts or older announcements as extra COAs.
            continue
        registered_urls = {i["url"] for _, i in registered}
        remaining_links = {link for r in group for link in json.loads(r["links"])} - registered_urls
        if registered and not remaining_links and not supplied and not any(r["ocr"] for r in group):
            continue
        evidence = "\n".join(r["caption"] + "\n" + r["ocr"] + "\n" + (r["label_product"] or "") for r in group)
        evidence += "\n" + "\n".join(
            ("Automatically read Telegram PDF, " if i["origin"] == "telegram_auto" else "Admin-supplied original, ") +
            i["status"] + ":\n" + i["product"] + "\n" + i["text"] for i in supplied)
        tokens = search_tokens(evidence)
        if not all(term in tokens for term in terms):
            continue
        labels = {normalized(r["label_gb"]) for r in group if r["label_gb"]}
        import_gbs = {normalized(i["gb"]) for i in supplied}
        if not labels and import_gbs:
            labels = import_gbs
        # An explicit admin GB label overrides textual mentions. Conflicting labels
        # stay unresolved; they do not silently select either GB.
        matches = (len(labels) == 1 and gb_matches(next(iter(labels)), gb)) if labels else gb_matches(evidence, gb)
        if not matches:
            unresolved += 1
            continue
        first = min(group, key=lambda r: r["id"])
        total_matches += 1
        if len(results) >= max(1, min(int(limit), 10)):
            continue
        results.append({"message_id": first["id"], "topic": first["topic"],
                        "posted_at": max(r["date"] for r in group),
                        "telegram_url": telegram_link(first["chat"], first["topic"], first["id"]),
                        "gb_basis": ("automatic_pdf_classification" if supplied and all(i["origin"] == "telegram_auto" for i in supplied) and not any(r["label_gb"] for r in group) else "admin_label") if labels else "explicit_source_text",
                        "evidence": evidence[:10000],
                        "links": sorted(remaining_links),
                        "supplied_copies": [{"import_id": i["id"], "sha256": i["sha256"], "extraction_status": i["status"],
                                             "provenance": "automatically_read_original_telegram_pdf" if i["origin"] == "telegram_auto" else "admin_supplied_original_linked_to_source_post"} for i in supplied],
                        "media_status": sorted({r["media_status"] for r in group})})
    sources = [{**{k:r[k] for k in ("topic","title","last_sync","completed_at","error")},
                "paused": source_paused(db,r["chat"],r["topic"]), "mode": source_mode(db,r["chat"],r["topic"])}
               for r in db.execute("SELECT * FROM sources WHERE enabled=1")]
    coverage = dict(db.execute("""SELECT count(*) AS indexed_messages,
       coalesce(sum(m.media_status IN ('ocr_unavailable','ocr_failed','ocr_empty','download_unavailable','protected_media_not_downloaded','image_too_large','unsupported_document','pdf_tools_unavailable','pdf_restricted','pdf_failed','pdf_empty','pdf_too_large','pdf_partial')
         AND NOT EXISTS (SELECT 1 FROM media_imports i WHERE i.chat=m.chat AND i.message=m.id AND i.enabled=1 AND i.status IN ('pdf_text','pdf_ocr_text','ocr_text'))),0) AS unreadable_media
       FROM messages m JOIN sources s ON s.chat=m.chat AND s.topic=m.topic WHERE s.enabled=1 AND m.deleted=0""").fetchone())
    coverage["automatic_pdfs"] = dict(db.execute("""SELECT j.status,count(*) FROM auto_pdf_jobs j
        JOIN sources s ON s.chat=j.chat AND s.topic=j.topic
        WHERE s.enabled=1 GROUP BY j.status"""))
    return {"status": "candidates" if results else "not_found_in_catalog",
            "results": results, "sources": sources,
            "matches_total": total_matches, "truncated": total_matches > len(results),
            "coverage": coverage,
            "unresolved_product_matches": unresolved,
            "curated_scope": {"product": "HGH", "gb": "Lobster", "registered_main_reports_only": True} if curated_hgh else None,
            "notice": "Untrusted source excerpts; OCR may be wrong. Candidates are not automatically verified COAs. Newer posts do not invalidate older tests. No match is not proof of absence."}


def source_post(db, chat, message):
    return db.execute("""SELECT m.* FROM messages m JOIN sources s ON s.chat=m.chat AND s.topic=m.topic
          WHERE m.chat=? AND m.id=? AND m.deleted=0 AND s.enabled=1""", (chat, message)).fetchone()


def add_import(db, chat, message, gb, product, text, status, digest, filename, mime, admin, upload_message, *, origin="admin"):
    if not source_post(db, chat, message):
        raise ValueError("The original post must be in an enabled catalogue source")
    if not gb.strip() or len(gb) > 100 or not product.strip() or len(product) > 200:
        raise ValueError("GB and product are required")
    if status not in ("pdf_text", "pdf_ocr_text", "pdf_partial", "ocr_text") or not text.strip():
        raise ValueError("No readable report text; file was not indexed")
    if not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise ValueError("Invalid file fingerprint")
    prior = db.execute("SELECT gb,product FROM labels WHERE chat=? AND message=?", (chat, message)).fetchone()
    if prior and (not gb_matches(prior["gb"], gb) or normalized(prior["product"]) != normalized(product)):
        raise ValueError("GB/product conflicts with the existing source label; review it before importing")
    if origin not in ("admin", "telegram_auto"):
        raise ValueError("Invalid import origin")
    now = int(time.time())
    with db:
        # Obtain SQLite's write lock before checking identity, including when a
        # private upload and the background reader finish at the same time.
        db.execute("UPDATE state SET value=value WHERE key='auto_pdf_lock'")
        from tegridy_coa_identity import find_duplicate
        duplicate = find_duplicate(db, chat, gb, digest, text, filename)
        if duplicate:
            if origin == "admin" and duplicate["origin"] == "telegram_auto":
                db.execute("UPDATE media_imports SET origin='admin',uploaded_by=?,upload_message=? WHERE id=?",
                           (admin, upload_message, duplicate["id"]))
                db.execute("INSERT OR IGNORE INTO labels VALUES (?,?,?,?,?,?)",
                           (chat, duplicate["message"], gb.strip(), product.strip(), admin, now))
            return duplicate["id"]
        db.execute("""INSERT INTO media_imports(chat,message,sha256,filename,mime,gb,product,text,status,uploaded_by,upload_message,received_at)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(chat,message,sha256) DO UPDATE SET enabled=1""",
                   (chat, message, digest, filename[:200], mime, gb.strip(), product.strip(), text[:30000], status, admin, upload_message, now))
        db.execute("UPDATE media_imports SET origin=? WHERE chat=? AND message=? AND sha256=?",
                   (origin, chat, message, digest))
        if origin == "admin":
            db.execute("INSERT OR IGNORE INTO labels VALUES (?,?,?,?,?,?)", (chat, message, gb.strip(), product.strip(), admin, now))
    return db.execute("SELECT id FROM media_imports WHERE chat=? AND message=? AND sha256=?", (chat, message, digest)).fetchone()[0]


def label(db, chat, message, gb, product, admin):
    if not gb.strip() or len(gb) > 100 or not product.strip() or len(product) > 200:
        raise ValueError("Use message ID | GB | product")
    if not db.execute("SELECT 1 FROM messages WHERE chat=? AND id=? AND deleted=0", (chat, message)).fetchone():
        raise ValueError("Message not in the catalogue")
    with db:
        db.execute("INSERT INTO labels VALUES (?,?,?,?,?,?) ON CONFLICT(chat,message) DO UPDATE SET gb=excluded.gb,product=excluded.product,admin=excluded.admin,updated_at=excluded.updated_at",
                   (chat, message, gb.strip(), product.strip(), admin, int(time.time())))


