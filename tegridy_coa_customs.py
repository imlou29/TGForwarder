"""Custom COA collection locations only: no certificate downloads or name index."""
import json
import re
import time

from tegridy_coa_auto import CHAT, TOPIC, OWNER_POSTS, main_name
from tegridy_coa_identity import report_identity
from tegridy_coa_scope import paused, value
from tegridy_coa_store import gb_matches, normalized, telegram_link

CUSTOM = re.compile(r"\bcust[o0]m\b", re.I)
ROOTS = (
    ("Retatrutide", r"\b(?:retatrutide|r[e3]ta(?=\b|\d)|rt(?=\d)|r(?=\d))"),
    ("Tirzepatide", r"\b(?:tirzepatide|t[i1]rz|tr)(?=\b|\d)"),
    ("Eloralintide", r"\b(?:eloralintide|el[o0]ra|lora|laura\s+lynn\s+tide)\b"),
    ("KPV", r"\b(?:kpv|kaype[e]vee)(?=\b|\d)"), ("GHK-Cu", r"\bghk(?:[\W_]*cu)?(?=\b|\d)"),
    ("SS-31", r"\bss[\W_]*31\b"), ("MOTS-C", r"\bm[o0]ts[\W_]*c\b"),
    ("ARA-290", r"\bara[\W_]*290\b"), ("KLOW", r"\bkl[o0]w(?:verine)?\b"),
    ("Selank", r"\bselank\b"), ("Tesamorelin", r"\btesamorelin\b"),
    ("Thymosin Alpha-1", r"\b(?:thymosin[\W_]*alpha[\W_]*1|ta1)\b"),
    ("NAD", r"\bn[a@]d\b"), ("Cartalax", r"\bcartalax\b"),
    ("HGH", r"\b(?:hgh|superh)\b"), ("HCG", r"\bhcg\b"),
    ("5-Amino", r"\b5[\W_]*amin[o0](?:[\W_]*1mq)?\b"),
)


def products(text):
    text = re.sub(r"\.pdf\b", " ", text or "", flags=re.I)
    text = re.sub(r"(?<=[A-Za-z])\.(?=[A-Za-z])", "", text).replace("_", " ")
    found = []
    for root, pattern in ROOTS:
        for match in re.finditer(pattern, text, re.I):
            dose = re.match(r"[\s-]*(\d+(?:\.\d+)?)\s*(mg|iu)?(?=\b|_)", text[match.end():], re.I)
            # ARA-290 / SS-31 digits belong to the molecule, not its strength.
            if dose:
                found.append(root + " " + dose[1] + (dose[2].lower() if dose[2] else "mg"))
            else:
                doses = re.findall(r"(?<![\d.])(\d+(?:\.\d+)?)\s*(mg|iu)\b", text, re.I)
                found.append(root + (" " + "".join(doses[0]) if len(doses) == 1 else ""))
    return sorted(set(found))


def compatible(a, b):
    ra, rb = products(a), products(b)
    for left in ra:
        for right in rb:
            if left == right or (left.split() == right.split()[:-1]) or (right.split() == left.split()[:-1]):
                return True
    return False


def custom_intent(query):
    return bool(CUSTOM.search(query or ""))


def setup(db):
    db.executescript("""
      CREATE TABLE IF NOT EXISTS custom_coa_posts (
        chat INTEGER NOT NULL, message INTEGER NOT NULL, album TEXT NOT NULL,
        posted INTEGER NOT NULL, poster INTEGER NOT NULL, reply_to INTEGER,
        role TEXT NOT NULL, gb TEXT NOT NULL, products TEXT NOT NULL,
        lab TEXT NOT NULL, family TEXT NOT NULL, note TEXT NOT NULL,
        reason TEXT NOT NULL DEFAULT '', PRIMARY KEY(chat,message));
      CREATE TABLE IF NOT EXISTS custom_coa_locations (
        chat INTEGER NOT NULL, message INTEGER NOT NULL, gb TEXT NOT NULL,
        product TEXT NOT NULL, lab TEXT NOT NULL, note TEXT NOT NULL,
        basis TEXT NOT NULL, updated_at INTEGER NOT NULL,
        PRIMARY KEY(chat,message,gb,product,lab));
    """)


def ingest(db, *, mid, caption="", name="", album="", posted=0, poster=0, reply_to=None, pdf=False):
    # Parse and discard filenames: no business/person names or report text are
    # kept in this directory. The original Telegram post remains the reference.
    clean = re.sub(r"(?<=[A-Za-z])\.(?=[A-Za-z])", "", caption or "")
    gb_context = re.sub(r"manufacturer\s*:?\s*(?:yuan\s*tai|lobster|june)\b", "", clean, flags=re.I)
    gbs = [g for g in ("YuanTai", "Lobster", "June") if gb_matches(gb_context, g)]
    items = products(clean + " " + name)
    header = bool(CUSTOM.search(clean) and re.search(r"\bc[o0]as?\b|certificates?", clean, re.I)
                  and not re.search(r"coming soon|will (?:be |have |send)|pending|p[3e]nding", clean, re.I))
    role = "header" if header else "custom_pdf" if pdf and not main_name(name) else "main" if pdf and main_name(name) else "context"
    identity = report_identity("", name)
    family = identity.rsplit("-", 1)[0] if identity else ""
    label = db.execute("SELECT gb,product FROM labels WHERE chat=? AND message=?", (CHAT, mid)).fetchone()
    if label:
        gbs, items = [label["gb"]], products(label["product"])
    elif mid in OWNER_POSTS and main_name(name) and identity == "btlabs:" + OWNER_POSTS[mid][0]:
        gbs, items = [OWNER_POSTS[mid][1]], products(OWNER_POSTS[mid][2])
    lab = next((lab for pattern, lab in ((r"bt[\s.@_-]*l[a@]bs", "BTLabs"), (r"janoshik|\bjano\b", "Janoshik"), (r"chromate", "Chromate"), (r"vanguard", "Vanguard"), (r"uzorak", "Uzorak")) if re.search(pattern, clean, re.I)), "")
    note = "second batch" if re.search(r"second\s+b[a@]tch", clean, re.I) else ""
    with db:
        db.execute("""INSERT INTO custom_coa_posts VALUES (?,?,?,?,?,?,?,?,?,?,?,?, '')
            ON CONFLICT(chat,message) DO UPDATE SET album=excluded.album,posted=excluded.posted,
            poster=excluded.poster,reply_to=excluded.reply_to,role=excluded.role,gb=excluded.gb,
            products=excluded.products,lab=excluded.lab,family=excluded.family,note=excluded.note""",
            (CHAT, mid, str(album or ""), posted, poster or 0, reply_to, role,
             gbs[0] if len(gbs) == 1 else "", json.dumps(items), lab, family, note))


def resolve(db):
    rows = [dict(r) for r in db.execute("SELECT * FROM custom_coa_posts WHERE chat=? ORDER BY message", (CHAT,))]
    albums, anchors = {}, []
    for row in rows:
        if row["album"]:
            albums.setdefault(row["album"], []).append(row)
        if row["role"] == "main" and row["gb"]:
            anchors.append(row)
    for item in db.execute("SELECT i.*,m.date,m.album FROM media_imports i JOIN messages m ON m.chat=i.chat AND m.id=i.message WHERE i.enabled=1 AND m.deleted=0 AND m.chat=? AND m.topic=?", (CHAT, TOPIC)):
        identity = report_identity(item["text"], item["filename"])
        if identity:
            anchors.append({"message": item["message"], "gb": item["gb"], "products": json.dumps(products(item["product"])), "family": identity.rsplit("-", 1)[0], "lab": "BTLabs", "note": "", "posted": item["date"], "poster": 0})
    by_id = {r["message"]: r for r in rows}
    headers = []
    resolved = []
    updates = []
    for row in rows:
        if row["role"] == "header":
            headers.append(row)
        if row["role"] not in ("header", "custom_pdf"):
            continue
        peers = albums.get(row["album"], []) if row["album"] else []
        header = next((p for p in peers if p["role"] == "header"), row if row["role"] == "header" else None)
        if not header and row["poster"]:
            header = next((h for h in reversed(headers) if h["poster"] == row["poster"] and
                          0 <= row["posted"] - h["posted"] <= 900 and row["message"] - h["message"] <= 200), None)
        candidates = [row] + peers + ([header] if header else [])
        if row["reply_to"] in by_id:
            candidates.append(by_id[row["reply_to"]])
        choices = {r["gb"] for r in candidates if r["gb"]}
        items = json.loads(row["products"]) or (json.loads(header["products"]) if header else [])
        lab = row["lab"] or (header["lab"] if header else "")
        basis = "explicit_source_metadata"
        if not choices and row["family"] and items:
            matches = [a for a in anchors if a["family"] == row["family"] and
                       any(compatible(p, q) for p in items for q in json.loads(a["products"]))]
            choices = {a["gb"] for a in matches}
            lab = lab or ("BTLabs" if matches else "")
            basis = "same_report_family_and_product_as_main"
        # Do not infer GB just from adjacent conversation, manufacturer or cap.
        if len(choices) != 1 or not items:
            updates.append(("gb_missing_or_ambiguous" if len(choices) != 1 else "product_missing", CHAT, row["message"]))
            continue
        target = header["message"] if header else min((p["message"] for p in peers), default=row["message"])
        for product in items:
            resolved.append((CHAT, target, next(iter(choices)), product, lab, row["note"] or (header["note"] if header else ""), basis, int(time.time())))
        updates.append(("", CHAT, row["message"]))
    with db:
        db.executemany("UPDATE custom_coa_posts SET reason=? WHERE chat=? AND message=?", updates)
        db.execute("DELETE FROM custom_coa_locations WHERE chat=?", (CHAT,))
        db.executemany("INSERT OR REPLACE INTO custom_coa_locations VALUES (?,?,?,?,?,?,?,?)", resolved)


async def scan(db, client, source, recent):
    if source["chat"] != CHAT or source["topic"] != TOPIC or not source["enabled"] or paused(db, CHAT, TOPIC):
        return
    setup(db)
    from tegridy_coa_sync import ensure_active, in_topic
    def save(message):
        if not in_topic(message, TOPIC) or getattr(message, "action", None):
            return
        reply = getattr(message, "reply_to", None)
        ingest(db, mid=message.id, caption=message.message or "",
               name=getattr(getattr(message, "file", None), "name", "") or "",
               album=getattr(message, "grouped_id", "") or "", posted=int(message.date.timestamp()),
               poster=getattr(message, "sender_id", 0) or 0,
               reply_to=getattr(reply, "reply_to_msg_id", None),
               pdf=(getattr(getattr(message, "document", None), "mime_type", "") or "").lower() == "application/pdf")
    if value(db, "coa:custom:seeded", "0") != "1":
        for row in db.execute("SELECT * FROM messages WHERE chat=? AND topic=? AND deleted=0 ORDER BY id", (CHAT, TOPIC)).fetchall():
            ingest(db, mid=row["id"], caption=row["caption"], album=row["album"], posted=row["date"])
        with db:
            db.execute("INSERT OR REPLACE INTO state VALUES ('coa:custom:seeded','1')")
    for message in recent:
        ensure_active(db, source)
        save(message)
    cursor = int(value(db, "coa:custom:history_cursor", "0"))
    count = 0
    async for message in client.iter_messages(CHAT, reply_to=TOPIC, min_id=cursor, reverse=True, limit=200):
        ensure_active(db, source)
        save(message)
        cursor = max(cursor, message.id)
        count += 1
        with db:
            db.execute("INSERT OR REPLACE INTO state VALUES ('coa:custom:history_cursor',?)", (str(cursor),))
    with db:
        db.execute("INSERT OR REPLACE INTO state VALUES ('coa:custom:history_complete',?)", ("1" if count < 200 else "0",))
    resolve(db)


def search(db, query, gb, limit=5):
    setup(db)
    if not normalized(gb):
        return {"status": "needs_gb", "results": [], "scope": "custom_directory"}
    requested = products(CUSTOM.sub("", query))
    if not requested:
        return {"status": "needs_product", "results": [], "scope": "custom_directory"}
    matches = []
    wanted_lab = next((lab for pattern, lab in ((r"bt[\s.@_-]*l[a@]bs", "BTLabs"), (r"janoshik|\bjano\b", "Janoshik"), (r"chromate", "Chromate"), (r"vanguard", "Vanguard"), (r"uzorak", "Uzorak")) if re.search(pattern, query, re.I)), "")
    for row in db.execute("""SELECT c.* FROM custom_coa_locations c JOIN sources s ON s.chat=c.chat AND s.topic=?
        WHERE s.enabled=1 ORDER BY c.message DESC,c.product""", (TOPIC,)):
        if not gb_matches(row["gb"], gb) or not any(compatible(p, row["product"]) for p in requested):
            continue
        if wanted_lab and row["lab"] != wanted_lab:
            continue
        matches.append({"message_id": row["message"], "topic": TOPIC,
                        "telegram_url": telegram_link(row["chat"], TOPIC, row["message"]),
                        "gb": row["gb"], "product": row["product"], "laboratory": row["lab"],
                        "note": row["note"], "record_type": "custom_coa_collection_location",
                        "links": [], "certificate_contents_indexed": False,
                        "individual_name_lookup_available": False})
    # One post may describe several aliases of the same collection.
    unique = {}
    for row in matches:
        key = (row["message_id"], row["laboratory"])
        if key not in unique or len(row["product"]) > len(unique[key]["product"]):
            unique[key] = row
    results = list(unique.values())
    return {"status": "custom_locations" if results else "not_found_in_catalog",
            "scope": "custom_directory", "results": results[:max(1, min(int(limit), 10))],
            "matches_total": len(results), "truncated": len(results) > limit,
            "history_complete": value(db, "coa:custom:history_complete", "0") == "1",
            "notice": "Collection locations only. Direct the member to find their name in the linked post/album. No individual custom certificate or test result has been read or verified."}


def summary(db):
    setup(db)
    count = db.execute("SELECT count(*) FROM custom_coa_locations").fetchone()[0]
    review = db.execute("SELECT count(*) FROM custom_coa_posts WHERE reason<>'' AND role IN ('header','custom_pdf')").fetchone()[0]
    complete = value(db, "coa:custom:history_complete", "0") == "1"
    return (f"Custom COA collection locations: {count}\nHistorical discovery: {'complete' if complete else 'in progress'}\n"
            f"Unresolved metadata: {review}\nOnly post/album locations are stored. Individual certificates and names are not indexed.")
