"""Conservative file/report identities shared by manual and automatic intake."""
import re


def report_identity(text, filename=""):
    # Suffixes distinguish PPI, endo and sterility reports of the same batch.
    pattern = r"\bCOA\s*(\d{6}[A-Z]?)\s*[-_]\s*(\d{3})(?!\d)"
    content = {"btlabs:COA" + a.upper() + "-" + b
               for a, b in re.findall(pattern, text or "", re.I)}
    names = {"btlabs:COA" + a.upper() + "-" + b
             for a, b in re.findall(pattern, filename or "", re.I)}
    if len(content) > 1 or len(names) > 1 or (content and names and content != names):
        return ""
    found = content or names
    return next(iter(found)) if len(found) == 1 else ""


def find_duplicate(db, chat, gb, digest, text="", filename="", include_disabled=False):
    from tegridy_coa_store import gb_matches
    identity = report_identity(text, filename)
    for item in db.execute("""SELECT i.* FROM media_imports i
        JOIN messages m ON m.chat=i.chat AND m.id=i.message
        JOIN sources s ON s.chat=m.chat AND s.topic=m.topic
        WHERE i.chat=? AND m.deleted=0 AND s.enabled=1
        ORDER BY (i.origin='admin') DESC,i.id""", (chat,)):
        if (not include_disabled and not item["enabled"]) or not gb_matches(item["gb"], gb):
            continue
        if (digest and item["sha256"] == digest) or (identity and identity == report_identity(item["text"], item["filename"])):
            return item
    return None
