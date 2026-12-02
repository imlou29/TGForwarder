"""Owner-authorized local PDF intake from the COAs topic; never forwards files."""
import asyncio
import hashlib
import json
import logging
import re
import tempfile
import time
from pathlib import Path

from tegridy_coa_identity import find_duplicate, report_identity
from tegridy_coa_scope import paused, value
from tegridy_coa_store import add_import, gb_matches, normalized, source_post, telegram_link

log = logging.getLogger("tegridy-coas")
CHAT = -1004350769620
TOPIC = 7031
# Exact posts/classifications supplied by Lou. These disambiguate reposts whose
# filenames identify the manufacturer but not the group buy. They are not a
# rule that a YuanTai-manufactured sample always belongs to the YuanTai GB.
OWNER_POSTS = {
    104770: ("COA262418-011", "YuanTai", "NAD 1000mg", "second opinion"),
    104771: ("COA262418A-001", "YuanTai", "GHK-Cu 50mg + KPV 20mg 70mg", "second opinion"),
    104772: ("COA262418-001", "YuanTai", "Eloralintide 10mg Elora", "second opinion"),
    104773: ("COA262418-002", "YuanTai", "Loretta Retatrutide + Eloralintide", "second opinion"),
    104774: ("COA262418-003", "YuanTai", "Retatrutide 30mg RT30 Reta", "second opinion"),
    104775: ("COA262418-005", "YuanTai", "KLOW 80mg", "second opinion"),
    104776: ("COA262418-006", "YuanTai", "Tesamorelin 20mg", "second opinion"),
    104777: ("COA262418-007", "YuanTai", "SS-31 50mg", "second opinion"),
    104778: ("COA262418-008", "YuanTai", "MOTS-C 40mg", "second opinion"),
    104779: ("COA262418-009", "YuanTai", "Thymosin Alpha-1 10mg TA1", "second opinion"),
    104780: ("COA262418-010", "YuanTai", "Selank 20mg", "second opinion"),
    104781: ("COA262418-012", "YuanTai", "ARA-290 20mg", "second opinion"),
}
PRODUCTS = (
    (r"ghk[\W_]*cu", "GHK-Cu"), (r"\bkpv\b", "KPV"),
    (r"\bretatrutide\b", "Retatrutide"), (r"\beloralintide\b", "Eloralintide"),
    (r"\btirzepatide\b", "Tirzepatide"), (r"\bss[\W_]*31\b", "SS-31"),
    (r"\bmots[\W_]*c\b", "MOTS-C"), (r"\bara[\W_]*290\b", "ARA-290"),
    (r"\bselank\b", "Selank"), (r"\btesamorelin\b", "Tesamorelin"),
    (r"\bklow\b", "KLOW"), (r"\bthymosin[\W_]*alpha[\W_]*1\b", "Thymosin Alpha-1"),
    (r"\bcartalax\b", "Cartalax"), (r"\bnad\b", "NAD"),
    (r"\bhcg\b", "HCG"), (r"\bhgh\b", "HGH"),
)


def enabled(db, source):
    return (source["chat"] == CHAT and source["topic"] == TOPIC and source["enabled"]
            and not paused(db, CHAT, TOPIC)
            and value(db, "coa:auto_pdf:enabled", "1") == "1")


def filename(message):
    return getattr(getattr(message, "file", None), "name", "") or ""


def is_pdf(message):
    return (getattr(getattr(message, "document", None), "mime_type", "") or "").lower() == "application/pdf"


def main_name(name):
    return bool(re.search(r"(?:^|[-_\s])Tegridy(?:[-_\s.]|$)", name, re.I))


def classify(message_id, name, caption, context, text, label=None):
    """Only explicit GB evidence and an identifiable main Tegridy report qualify."""
    if re.search(r"\bcust[o0]m\b", caption, re.I) or not main_name(name):
        return None, "custom_or_non_main_filename"
    customers = re.findall(r"(?:Customer|Client|Report\s+To)\s*:\s*([^\n]+)", text, re.I)
    if customers and any(not re.match(r"Tegridy\b", c.strip(), re.I) for c in customers):
        return None, "custom_customer"
    owner = OWNER_POSTS.get(message_id)
    identity = report_identity(text, name)
    if owner:
        if identity != "btlabs:" + owner[0]:
            return None, "report_identity_conflicts_with_owner_mapping"
        gb, product, note = owner[1:]
        if label and not gb_matches(label["gb"], gb):
            # A later explicit admin label takes precedence over this bootstrap.
            gb, product = label["gb"], label["product"]
    else:
        if not re.search(r"BT[\s._-]*L[a@]bs", text, re.I):
            return None, "laboratory_not_identified"
        if not customers:
            return None, "main_customer_not_readable"
        if label:
            gb, product = label["gb"], label["product"]
        else:
            mentions = {g for g in ("YuanTai", "Lobster", "June")
                        if gb_matches(caption + "\n" + context, g)}
            if len(mentions) != 1:
                return None, "gb_missing_or_ambiguous"
            gb = mentions.pop()
            names = [p for pattern, p in PRODUCTS if re.search(pattern, name.replace("_", " "), re.I)]
            # Composite reports need an explicit owner/admin label: never split
            # the strength or silently assign the total to one component.
            if len(names) != 1:
                return None, "product_missing_or_blend_needs_label"
            doses = re.findall(r"(?<![\d.])(\d+(?:\.\d+)?)\s*(mg|iu)\b", name.replace("_", " "), re.I)
            if len(doses) != 1:
                return None, "presentation_missing_or_ambiguous"
            product = names[0] + " " + "".join(doses[0])
            if names[0] == "Retatrutide":
                product += " RT" + doses[0][0] + " Reta"
            elif names[0] == "Tirzepatide":
                product += " TR" + doses[0][0] + " Tirz"
        readable_context = (caption + " " + context).lower().replace("@", "a")
        note = "second opinion" if re.search(r"second\s+(?:opinion|l[a4]b)", readable_context) else ""
        if re.search(r"second\s+b[a@]tch", readable_context):
            note = "second batch" + (" after customs seizure" if re.search(r"seiz|s[e3]1z", readable_context) else "")
    lower = name.lower()
    if re.search(r"[-_]ppi[-_]", lower):
        kind = "M&P"
    elif re.search(r"[-_]str[-_]", lower):
        kind = "Sterility"
    elif re.search(r"[-_]etox[-_]", lower):
        kind = "Endotoxin"
    else:
        return None, "test_type_not_explicit"
    if not identity:
        return None, "report_identity_missing_or_conflicting"
    return (gb, product + " BTLabs " + kind + (" " + note if note else "")), ""


def job_state(db, mid, status, reason="", import_id=None, *, retry=0):
    with db:
        db.execute("""UPDATE auto_pdf_jobs SET status=?,reason=?,import_id=?,
            updated_at=?,next_retry=? WHERE chat=? AND message=?""",
            (status, reason, import_id, int(time.time()), retry, CHAT, mid))


async def scan(db, client, source, recent, *, clock=time.monotonic):
    """Bounded durable discovery, then at most three PDF reads per cycle."""
    if not enabled(db, source):
        return
    from tegridy_coa_sync import fingerprint, in_topic, save_message, extract_pdf, ensure_active
    cursor = value(db, "coa:auto_pdf:cursor", "")
    discovered = list(recent)
    if cursor:
        # Catch bursts of more than 200 posts without skipping the intervening
        # PDFs. Resume from this separate cursor on the following cycle.
        discovered = [m async for m in client.iter_messages(CHAT, reply_to=TOPIC,
                      min_id=int(cursor), reverse=True, limit=200)]
    backfilled = value(db, "coa:auto_pdf:owner_backfill", "0") != "1"
    if backfilled:
        known = await client.get_messages(CHAT, ids=list(OWNER_POSTS))
        discovered += [m for m in (known or []) if m]
    for message in discovered:
        ensure_active(db, source)
        if not in_topic(message, TOPIC) or getattr(message, "action", None):
            continue
        await save_message(db, client, source, message, source["generation"], True, metadata_only=True)
        if not is_pdf(message):
            continue
        fp = fingerprint(message)
        candidate = main_name(filename(message)) and not re.search(r"\bcust[o0]m\b", message.message or "", re.I)
        initial_status = "pending" if candidate else "excluded"
        with db:
            db.execute("""INSERT INTO auto_pdf_jobs(chat,message,topic,fingerprint,updated_at,status,reason)
                VALUES (?,?,?,?,?,?,?) ON CONFLICT(chat,message) DO UPDATE SET
                fingerprint=excluded.fingerprint,
                status=CASE WHEN auto_pdf_jobs.fingerprint<>excluded.fingerprint THEN excluded.status ELSE auto_pdf_jobs.status END,
                reason=CASE WHEN auto_pdf_jobs.fingerprint<>excluded.fingerprint THEN excluded.reason ELSE auto_pdf_jobs.reason END,
                attempts=CASE WHEN auto_pdf_jobs.fingerprint<>excluded.fingerprint THEN 0 ELSE auto_pdf_jobs.attempts END,
                next_retry=CASE WHEN auto_pdf_jobs.fingerprint<>excluded.fingerprint THEN 0 ELSE auto_pdf_jobs.next_retry END""",
                (CHAT, message.id, TOPIC, fp, int(time.time()), initial_status,
                 "" if candidate else "custom_or_non_main_filename"))
    if discovered:
        # Backfill IDs are older; they never move the discovery cursor backwards.
        high = max([int(cursor or 0)] + [m.id for m in discovered if in_topic(m, TOPIC)])
        with db:
            db.execute("INSERT OR REPLACE INTO state VALUES ('coa:auto_pdf:cursor',?)", (str(high),))
    if backfilled:
        with db:
            db.execute("INSERT OR REPLACE INTO state VALUES ('coa:auto_pdf:owner_backfill','1')")
    jobs = db.execute("""SELECT * FROM auto_pdf_jobs WHERE chat=? AND topic=?
        AND status IN ('pending','retry') AND next_retry<=? ORDER BY message LIMIT 3""",
        (CHAT, TOPIC, int(time.time()))).fetchall()
    started = clock()
    for job in jobs:
        if clock() - started > 220 or not enabled(db, source):
            break
        ensure_active(db, source)
        mid = job["message"]
        message = await client.get_messages(CHAT, ids=mid)
        if not message or not in_topic(message, TOPIC) or not is_pdf(message):
            job_state(db, mid, "review", "post_missing_or_no_longer_pdf")
            continue
        # An existing manual import of this very PDF post is already sufficient.
        name = filename(message)
        identity = report_identity("", name)
        existing = next((i for i in db.execute("SELECT * FROM media_imports WHERE chat=? AND message=? ORDER BY enabled DESC,id", (CHAT, mid))
                         if (identity and report_identity(i["text"], i["filename"]) == identity)
                         or (i["origin"] == "admin" and not report_identity(i["text"], i["filename"]))), None)
        if existing:
            job_state(db, mid, "duplicate" if existing["enabled"] else "excluded",
                      "already_imported" if existing["enabled"] else "previously_removed", existing["id"])
            continue
        caption = message.message or ""
        if not main_name(name) or re.search(r"\bcust[o0]m\b", caption, re.I):
            job_state(db, mid, "excluded", "custom_or_non_main_filename")
            continue
        if (getattr(getattr(message, "file", None), "size", 0) or 0) > 15 * 1024 * 1024:
            job_state(db, mid, "review", "pdf_too_large")
            continue
        row = source_post(db, CHAT, mid)
        context = ""
        if row and row["album"]:
            context = "\n".join(r[0] for r in db.execute("SELECT caption FROM messages WHERE chat=? AND topic=? AND album=? AND deleted=0", (CHAT, TOPIC, row["album"])))
            # Album captions may be on a non-PDF member in the fetched page.
            context += "\n" + "\n".join(m.message or "" for m in recent if str(getattr(m, "grouped_id", "") or "") == row["album"])
        label = db.execute("SELECT * FROM labels WHERE chat=? AND message=?", (CHAT, mid)).fetchone()
        with db:
            db.execute("UPDATE auto_pdf_jobs SET attempts=attempts+1 WHERE chat=? AND message=?", (CHAT, mid))
        # This owner-enabled path reads PDFs through the existing account's
        # normal Telegram download API. It never forwards, alters protection,
        # accesses other topics or uploads the files to an external OCR service.
        try:
            with tempfile.TemporaryDirectory(prefix="coa-auto-") as folder:
                path = await asyncio.wait_for(client.download_media(message, file=folder + "/"), timeout=90)
                if not path:
                    raise OSError("download_unavailable")
                if Path(path).stat().st_size > 15 * 1024 * 1024:
                    job_state(db, mid, "review", "pdf_too_large")
                    continue
                digest = hashlib.sha256(Path(path).read_bytes()).hexdigest()
                text, status = await asyncio.to_thread(extract_pdf, path)
        except Exception as exc:
            # Telegram FloodWait is handled by the shared durable sync backoff.
            if getattr(exc, "seconds", None) is not None:
                raise
            attempts = job["attempts"] + 1
            job_state(db, mid, "retry" if attempts < 3 else "review",
                      "read_failed_" + type(exc).__name__,
                      retry=int(time.time()) + 120 * attempts)
            continue
        if not text.strip() or status not in ("pdf_text", "pdf_ocr_text"):
            job_state(db, mid, "review", status)
            continue
        classified, reason = classify(mid, name, caption, context, text, label)
        if not classified:
            job_state(db, mid, "excluded" if reason == "custom_customer" else "review", reason)
            continue
        gb, product = classified
        removed = find_duplicate(db, CHAT, gb, digest, text, name, include_disabled=True)
        if removed and not removed["enabled"]:
            job_state(db, mid, "excluded", "previously_removed", removed["id"])
            continue
        ensure_active(db, source)
        if not enabled(db, source):
            break
        try:
            import_id = add_import(db, CHAT, mid, gb, product, text, status, digest, name,
                                   "application/pdf", 0, 0, origin="telegram_auto")
        except ValueError:
            job_state(db, mid, "review", "admin_label_conflict")
            continue
        canonical = db.execute("SELECT message FROM media_imports WHERE id=?", (import_id,)).fetchone()[0]
        job_state(db, mid, "indexed" if canonical == mid else "duplicate",
                  "" if canonical == mid else "same_report_or_file", import_id)
        log.info("COA automatic PDF source_message=%s import=%s duplicate=%s", mid, import_id, canonical != mid)


def summary(db):
    counts = dict(db.execute("SELECT status,count(*) FROM auto_pdf_jobs GROUP BY status"))
    lines = ["Automatic main COA PDFs: " + ("ON" if value(db, "coa:auto_pdf:enabled", "1") == "1" else "OFF"),
             "Source: COAs topic 7031. Main Tegridy reports only.",
             " · ".join(k + ": " + str(v) for k, v in sorted(counts.items())) or "No PDFs discovered yet."]
    for row in db.execute("SELECT message,reason FROM auto_pdf_jobs WHERE status='review' ORDER BY message DESC LIMIT 12"):
        lines.append(telegram_link(CHAT, TOPIC, row["message"]) + " — " + row["reason"])
    lines.append("Use /coa_auto on or /coa_auto off. Correct a pending classification with /coa_label message_id | GB | product.")
    return "\n".join(lines)
