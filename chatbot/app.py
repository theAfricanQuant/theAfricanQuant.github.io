#!/usr/bin/env python3
"""
SisengAI Chatbot — self-hosted RAG chatbot (freemium product).

A customer drops one <script> tag on their site; their visitors ask
questions; we answer from the customer's own site content.

Free tier: the demo running on sisengai.com (a live lead magnet).
Paid tier: a custom bot per client — their URLs ingested, their
branding, their widget.

Run:
    python3 app.py            # serves on :8000
    python3 app.py --port 8080

Env (all optional, read from ~/.hermes/.env if present):
    CHATBOT_MODEL       LLM model name        (default deepseek-v4-flash)
    OPENCODE_GO_API_KEY API key for opencode  (fallback OPENAI_API_KEY)
    CHATBOT_BASE_URL    OpenAI-compatible URL (default opencode zen)
"""
import argparse
import hashlib
import hmac
import json
import os
import re
import smtplib
import sqlite3
import time
import urllib.parse
from collections import defaultdict, deque
from datetime import datetime, timezone
from email import utils as email_utils
from email.message import EmailMessage
from pathlib import Path

import requests
from bs4 import BeautifulSoup

try:
    from fastapi import FastAPI, HTTPException, Header, Request
    from fastapi.middleware.cors import CORSMiddleware
    from fastapi.responses import JSONResponse, HTMLResponse, PlainTextResponse
    from pydantic import BaseModel
    import uvicorn
    HAS_FASTAPI = True
except ImportError:
    HAS_FASTAPI = False
    FastAPI = object  # type: ignore[assignment,misc]
    BaseModel = object  # type: ignore[assignment,misc]
    Request = object  # type: ignore[assignment,misc]

    def Header(default=None, **_kwargs):  # type: ignore[misc]
        return default

try:
    from sklearn.feature_extraction.text import TfidfVectorizer, ENGLISH_STOP_WORDS
    from sklearn.metrics.pairwise import cosine_similarity
    HAS_SKLEARN = True
except ImportError:
    HAS_SKLEARN = False

try:
    import markdown as _markdown
    import nh3
    HAS_MARKDOWN = True
except ImportError:
    HAS_MARKDOWN = False

# ---- config ------------------------------------------------------------

def load_env():
    for p in (Path.home() / ".hermes/.env", Path(".env")):
        if p.exists():
            for line in p.read_text().splitlines():
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))

load_env()

MODEL = os.environ.get("CHATBOT_MODEL", "deepseek-v4-flash")
BASE_URL = os.environ.get("CHATBOT_BASE_URL", "https://opencode.ai/zen/go/v1")


def _pick_key() -> str:
    """Pick the API key matching the chosen base URL. With multiple dead/legacy
    keys in the env, matching by provider avoids sending the wrong key."""
    if "nousresearch" in BASE_URL:
        from nous_token import get_nous_token
        return get_nous_token()
    if "openrouter" in BASE_URL:
        return os.environ.get("OPENROUTER_API_KEY", "")
    if "opencode" in BASE_URL:
        return (
            os.environ.get("OPENCODE_GO_API_KEY")
            or os.environ.get("OPENCODE_ZEN_API_KEY")
            or ""
        )
    return os.environ.get("OPENAI_API_KEY", "")


API_KEY = _pick_key()
ADMIN_KEY = os.environ.get("CHATBOT_ADMIN_KEY", "")

# ---- contact-form email (POST /contact) --------------------------------

SMTP_HOST = os.environ.get("SISENGAI_CONTACT_SMTP_HOST", "smtp.gmail.com")
try:
    SMTP_PORT = int(os.environ.get("SISENGAI_CONTACT_SMTP_PORT") or "587")
except ValueError:
    # Import-time fallback only; _contact_email_config() re-validates at call time.
    SMTP_PORT = 587
SMTP_USERNAME = os.environ.get("SISENGAI_CONTACT_SMTP_USERNAME", "")
SMTP_PASSWORD = os.environ.get("SISENGAI_CONTACT_SMTP_PASSWORD", "")
CONTACT_FROM = os.environ.get("SISENGAI_CONTACT_FROM", SMTP_USERNAME)
CONTACT_TO = os.environ.get("SISENGAI_CONTACT_TO", SMTP_USERNAME)
RESEND_API_URL = "https://api.resend.com/emails"
CONTACT_HTTP_TIMEOUT = 30
CONTACT_SMTP_TIMEOUT = 30
_HEADER_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]+")
ALLOWED_ORIGINS = {
    o.strip().rstrip("/")
    for o in os.environ.get("CONTACT_ALLOWED_ORIGINS", "").split(",")
    if o.strip()
}

# Per-IP sliding-window rate limiter for /contact (in-memory; resets on restart).
RATE_LIMIT = 5  # max submissions per IP per hour
RATE_WINDOW = 3600
_contact_hits: dict[str, deque] = defaultdict(deque)


def _client_ip(request) -> str:
    fwd = request.headers.get("x-forwarded-for", "")
    if fwd:
        return fwd.split(",")[0].strip()
    return request.headers.get("x-real-ip") or (request.client.host if request.client else "unknown")


def _contact_rate_limited(ip: str) -> bool:
    """Record a submission attempt; True when the IP is over quota."""
    now = time.time()
    dq = _contact_hits[ip]
    while dq and now - dq[0] > RATE_WINDOW:
        dq.popleft()
    if len(dq) >= RATE_LIMIT:
        return True
    dq.append(now)
    return False


def _origin_allowed(origin: str | None) -> bool:
    """Browser requests must come from a configured origin. Missing Origin
    (curl, server-to-server) is allowed — browsers always send it on
    cross-origin POSTs, so this is CSRF protection, not authentication."""
    if not origin:
        return True
    return origin.rstrip("/") in ALLOWED_ORIGINS


def _sanitize_header_text(value: str, fallback: str = "") -> str:
    """Strip CR/LF and ASCII control characters and collapse whitespace for safe email headers."""
    cleaned = _HEADER_CTRL_RE.sub(" ", str(value or ""))
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned or fallback


def _validate_email_address(value: str, field_name: str = "email", *, allow_display_name: bool = False) -> str:
    """Validate a single email address and reject CR/LF, control characters, or multiple recipients."""
    raw = str(value or "")
    if _HEADER_CTRL_RE.search(raw):
        raise ValueError(f"Invalid {field_name}: control characters are not allowed")
    cleaned = raw.strip()
    if not cleaned:
        raise ValueError(f"Invalid {field_name}: address is empty")
    if "," in cleaned or ";" in cleaned:
        raise ValueError(f"Invalid {field_name}: multiple addresses are not allowed")
    if allow_display_name and ("<" in cleaned or ">" in cleaned):
        _, parsed = email_utils.parseaddr(cleaned)
        cleaned = parsed.strip()
    if _HEADER_CTRL_RE.search(cleaned) or not EMAIL_RE.fullmatch(cleaned):
        raise ValueError(f"Invalid {field_name}: must be a valid email address")
    return cleaned


def _contact_email_config() -> dict:
    """Read contact-email settings from environment variables at call time.

    The SMTP port is deliberately NOT parsed here: Resend-only deploys may
    carry a stale/unused SISENGAI_CONTACT_SMTP_PORT, and that must not fail.
    The port is parsed by _smtp_port_from_env() only on the SMTP path.
    """
    smtp_host = (os.environ.get("SISENGAI_CONTACT_SMTP_HOST") or "smtp.gmail.com").strip()
    smtp_username = (os.environ.get("SISENGAI_CONTACT_SMTP_USERNAME") or "").strip()
    smtp_password = os.environ.get("SISENGAI_CONTACT_SMTP_PASSWORD") or ""
    contact_from = (os.environ.get("SISENGAI_CONTACT_FROM") or "").strip()
    contact_to = (os.environ.get("SISENGAI_CONTACT_TO") or "").strip()
    resend_api_key = (os.environ.get("RESEND_API_KEY") or "").strip()
    return {
        "smtp_host": smtp_host,
        "smtp_username": smtp_username,
        "smtp_password": smtp_password,
        "contact_from": contact_from or smtp_username,
        "contact_to": contact_to or smtp_username,
        "resend_api_key": resend_api_key,
    }


def _smtp_port_from_env() -> int:
    """Parse SISENGAI_CONTACT_SMTP_PORT — called only when SMTP is the selected path.

    Unset, empty, or whitespace-only values fall back to the default 587;
    an explicitly non-numeric value is a configuration error.
    """
    raw = (os.environ.get("SISENGAI_CONTACT_SMTP_PORT") or "").strip()
    if not raw:
        return 587
    try:
        return int(raw)
    except ValueError as exc:
        raise RuntimeError("Invalid SISENGAI_CONTACT_SMTP_PORT") from exc


def _send_via_resend(
    *,
    api_key: str,
    from_header: str,
    to_addr: str,
    reply_to_header: str,
    subject_header: str,
    body: str,
) -> None:
    """Deliver a contact-form email via the Resend REST API."""
    payload = {
        "from": from_header,
        "to": [to_addr],
        "reply_to": reply_to_header,
        "subject": subject_header,
        "text": body,
    }
    try:
        resp = requests.post(
            RESEND_API_URL,
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
            },
            json=payload,
            timeout=CONTACT_HTTP_TIMEOUT,
        )
    except requests.Timeout as exc:
        raise RuntimeError("Resend API request timed out") from exc
    except requests.RequestException as exc:
        raise RuntimeError(f"Resend API network error ({type(exc).__name__})") from exc

    if resp.status_code >= 400:
        err_detail = ""
        try:
            data = resp.json()
            if isinstance(data, dict):
                err_detail = str(data.get("message") or data.get("name") or "").strip()
        except ValueError:
            err_detail = ""
        if api_key and api_key in err_detail:
            err_detail = err_detail.replace(api_key, "[REDACTED]")
        suffix = f": {err_detail}" if err_detail else ""
        raise RuntimeError(f"Resend API returned HTTP {resp.status_code}{suffix}")


def _send_via_smtp(
    *,
    smtp_host: str,
    smtp_port: int,
    smtp_username: str,
    smtp_password: str,
    from_header: str,
    to_addr: str,
    reply_to_header: str,
    subject_header: str,
    body: str,
) -> None:
    """Deliver a contact-form email via Gmail SMTP (STARTTLS)."""
    msg = EmailMessage()
    msg["From"] = from_header
    msg["To"] = to_addr
    msg["Reply-To"] = reply_to_header
    msg["Subject"] = subject_header
    msg.set_content(body)
    try:
        with smtplib.SMTP(smtp_host, smtp_port, timeout=CONTACT_SMTP_TIMEOUT) as s:
            s.starttls()
            s.login(smtp_username, smtp_password)
            s.send_message(msg)
    except (smtplib.SMTPException, OSError) as exc:
        raise RuntimeError(f"SMTP delivery failed ({type(exc).__name__})") from exc


def _formataddr_raw(display: str, addr: str) -> str:
    """RFC 5322 address whose display name stays raw UTF-8.

    email.utils.formataddr RFC-2047-encodes non-ASCII display names, which is
    correct for SMTP but shows up as encoded words in JSON APIs (Resend) that
    accept UTF-8 directly. Quote the display name after stripping characters
    that could break out of the quoted-string.
    """
    safe = display.replace("\\", "").replace('"', "").strip() or "SisengAI Contact"
    return f'"{safe}" <{addr}>'


def send_contact_email(name: str, email: str, subject: str, message: str) -> None:
    """Send the contact-form email via Resend API (when RESEND_API_KEY is set) or Gmail SMTP STARTTLS."""
    cfg = _contact_email_config()
    clean_name = _sanitize_header_text(name, fallback="Website Visitor")
    clean_subject = _sanitize_header_text(subject, fallback="Website inquiry")
    clean_email = _validate_email_address(email, field_name="visitor email")

    use_resend = bool(cfg["resend_api_key"])
    if not use_resend and not (cfg["smtp_username"] and cfg["smtp_password"]):
        raise RuntimeError("SMTP not configured (SISENGAI_CONTACT_SMTP_USERNAME/PASSWORD)")

    if not cfg["contact_from"]:
        raise RuntimeError("Contact email sender not configured (SISENGAI_CONTACT_FROM)")
    if not cfg["contact_to"]:
        raise RuntimeError("Contact email recipient not configured (SISENGAI_CONTACT_TO)")

    from_addr = _validate_email_address(
        cfg["contact_from"], field_name="SISENGAI_CONTACT_FROM", allow_display_name=True
    )
    to_addr = _validate_email_address(
        cfg["contact_to"], field_name="SISENGAI_CONTACT_TO", allow_display_name=True
    )

    # Gmail requires From == authenticated user (or a verified alias); the
    # visitor's name sits in the display label and their address in Reply-To.
    from_header = email_utils.formataddr((f"{clean_name} (SisengAI Contact)", from_addr))
    reply_to_header = email_utils.formataddr((clean_name, clean_email))
    subject_header = f"[SisengAI contact] {clean_name} — {clean_subject}"
    body = (
        f"Name: {clean_name}\n"
        f"Email: {clean_email}\n"
        f"Subject: {clean_subject}\n"
        f"Sent: {datetime.now(timezone.utc).isoformat()} UTC\n\n"
        f"Message:\n{message}\n"
    )

    if use_resend:
        _send_via_resend(
            api_key=cfg["resend_api_key"],
            # JSON API: raw UTF-8 display names, not RFC 2047 encoded words.
            from_header=_formataddr_raw(f"{clean_name} (SisengAI Contact)", from_addr),
            to_addr=to_addr,
            reply_to_header=_formataddr_raw(clean_name, clean_email),
            subject_header=subject_header,
            body=body,
        )
        return

    _send_via_smtp(
        smtp_host=cfg["smtp_host"],
        smtp_port=_smtp_port_from_env(),
        smtp_username=cfg["smtp_username"],
        smtp_password=cfg["smtp_password"],
        from_header=from_header,
        to_addr=to_addr,
        reply_to_header=reply_to_header,
        subject_header=subject_header,
        body=body,
    )

DATA_DIR = Path(os.environ.get("CHATBOT_DATA", Path.home() / "sisengai/chatbot/data"))
DATA_DIR.mkdir(parents=True, exist_ok=True)
DB_PATH = DATA_DIR / "bots.sqlite"

UA = {"User-Agent": "Mozilla/5.0 (SisengAI Chatbot; +https://sisengai.com)"}


# ---- storage (sqlite, one table per concern) --------------------------

def db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


def init_db():
    c = db()
    c.executescript("""
    CREATE TABLE IF NOT EXISTS bots (
        bot_id TEXT PRIMARY KEY,
        name TEXT NOT NULL,
        system_prompt TEXT NOT NULL DEFAULT 'You are a helpful assistant.',
        brand_color TEXT,
        aliases TEXT NOT NULL DEFAULT '{}',
        urls TEXT NOT NULL DEFAULT '[]',
        created_at TEXT DEFAULT (datetime('now'))
    );
    CREATE TABLE IF NOT EXISTS chunks (
        bot_id TEXT NOT NULL,
        chunk_id TEXT NOT NULL,
        url TEXT,
        text TEXT NOT NULL,
        PRIMARY KEY (bot_id, chunk_id)
    );
    CREATE TABLE IF NOT EXISTS bot_meta (
        bot_id TEXT NOT NULL,
        key TEXT NOT NULL,
        value TEXT NOT NULL,
        PRIMARY KEY (bot_id, key)
    );
    CREATE TABLE IF NOT EXISTS leads (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        bot_id TEXT NOT NULL,
        name TEXT,
        email TEXT NOT NULL,
        message TEXT,
        created_at TEXT DEFAULT (datetime('now'))
    );
    """)
    cols = [r["name"] for r in c.execute("PRAGMA table_info(bots)").fetchall()]
    if "aliases" not in cols:
        c.execute("ALTER TABLE bots ADD COLUMN aliases TEXT NOT NULL DEFAULT '{}'")
    c.commit()
    c.close()


# ---- ingestion ---------------------------------------------------------

# Prices are short: "£360", "£1,100", "$99". A bare length floor drops them and
# the bot then tells a visitor the site lists no prices.
VALUE_RE = re.compile(r"[\d£$€₦¥]")


def clean_text(s: str) -> str:
    return re.sub(r"\s+", " ", s).strip()


def scrape(url: str) -> list[dict]:
    """Fetch a page and return heading/paragraph chunks."""
    r = requests.get(url, headers=UA, timeout=25)
    r.raise_for_status()
    soup = BeautifulSoup(r.text, "lxml")
    for tag in soup(["script", "style", "noscript", "nav", "footer", "header"]):
        tag.decompose()
    main = soup.find("main") or soup.body or soup
    chunks, cur = [], None
    for el in main.find_all(["h1", "h2", "h3", "p", "li", "pre", "blockquote"]):
        if el.name in ("h1", "h2", "h3"):
            cur = {"heading": clean_text(el.get_text()), "text": ""}
            chunks.append(cur)
        elif cur is not None:
            t = clean_text(el.get_text())
            # Keep short values too: a bare "£360" or "£1,100" is under the old
            # 20-character floor and is exactly what a pricing question needs.
            if len(t) > 20 or (len(t) > 1 and VALUE_RE.search(t)):
                cur["text"] = (cur["text"] + " " + t).strip()
    return [{"text": f"{c['heading']}. {c['text']}"} for c in chunks if len(c["text"]) > 40]


def ingest(bot_id: str, urls: list[str]) -> int:
    c = db()
    before = c.execute("SELECT COUNT(*) AS n FROM chunks WHERE bot_id=?", (bot_id,)).fetchone()["n"]
    c.execute("DELETE FROM chunks WHERE bot_id=?", (bot_id,))
    n = 0
    for url in urls:
        try:
            for ch in scrape(url):
                cid = hashlib.md5(f"{bot_id}:{url}:{n}".encode()).hexdigest()[:16]
                c.execute("INSERT OR REPLACE INTO chunks VALUES (?,?,?,?)", (bot_id, cid, url, ch["text"]))
                n += 1
        except Exception as e:
            print(f"[ingest skip] {url}: {e}")
    if n == 0 and before:
        # A failed crawl must never empty a working index.
        c.rollback()
        c.close()
        print("[ingest] nothing scraped — keeping the existing index")
        return before
    c.commit()
    c.close()
    return n


# ---- discovery & refresh ----------------------------------------------

REFRESH_MIN_SECONDS = int(os.environ.get("CHATBOT_REFRESH_MIN_SECONDS", "60"))
REFRESH_PER_IP_PER_HOUR = int(os.environ.get("CHATBOT_REFRESH_PER_IP_PER_HOUR", "90"))
_SKIP_EXT = (".xml", ".pdf", ".zip", ".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp",
             ".css", ".js", ".ico", ".mp4", ".mp3", ".woff", ".woff2")


def _norm_url(u: str) -> str:
    """Strip the fragment and surrounding whitespace from a URL."""
    return (u or "").split("#")[0].strip()


def _page_title(url: str) -> str:
    """A readable label for a URL, derived from its slug.

    The blog's directory slug keeps the author's own capitalisation
    (2026-September-18-PyTorch-vs-TensorFlow -> "PyTorch vs TensorFlow").
    """
    parts = [p for p in urllib.parse.urlparse(url).path.split("/") if p]
    seg = parts[-2] if len(parts) >= 2 else (parts[-1] if parts else "")
    seg = re.sub(r"^\d{4}-[A-Za-z]+-\d{1,2}-", "", seg)
    seg = re.sub(r"\.html?$", "", seg).replace("-", " ").replace("_", " ").strip()
    return seg or "home"


def _sitemap_entries(seed: str) -> list[tuple[str, str]]:
    """[(url, lastmod)] from the site's sitemap — used for the site-index chunk."""
    parsed = urllib.parse.urlparse(seed)
    origin = f"{parsed.scheme}://{parsed.netloc}"
    out = []
    try:
        r = requests.get(origin + "/sitemap.xml", headers=UA, timeout=20)
        if r.status_code == 200:
            for block in re.findall(r"<url>(.*?)</url>", r.text, flags=re.S):
                loc = _norm_url((re.search(r"<loc>\s*([^<\s]+)\s*</loc>", block) or [None, ""])[1])
                mod = (re.search(r"<lastmod>([^<]+)</lastmod>", block) or [None, ""])[1][:10]
                if loc.startswith(origin) and not loc.lower().endswith(_SKIP_EXT):
                    out.append((loc, mod))
    except Exception as exc:
        print(f"[sitemap entries skip] {origin}: {exc}")
    return out


def write_site_index(bot_id: str, entries: list[tuple[str, str]], fallback_urls: list[str]) -> int:
    """One extra chunk that lists the site's pages with their last-updated dates.

    Listing pages are made of links, and a link list survives scraping as nothing
    at all — so without this chunk the bot cannot answer "what is the newest
    post?" even though every post is indexed. Written newest-first.
    """
    if not entries:
        entries = [(u, "") for u in fallback_urls]
    entries = sorted(entries, key=lambda e: e[1] or "0000-00-00", reverse=True)[:40]
    lines = []
    for url, mod in entries:
        stamp = f"{mod} — " if mod else ""
        lines.append(f"{stamp}{_page_title(url)} — {url}")
    if not lines:
        return 0
    text = ("Site index. Every page in this site's index, most recently updated first: "
            + "; ".join(lines))
    anchor = fallback_urls[0] if fallback_urls else ""
    c = db()
    c.execute("DELETE FROM chunks WHERE bot_id=? AND chunk_id='site-index'", (bot_id,))
    c.execute("INSERT INTO chunks VALUES (?,?,?,?)",
              (bot_id, "site-index", anchor, text[:20000]))
    c.commit()
    n = c.execute("SELECT COUNT(*) AS n FROM chunks WHERE bot_id=?", (bot_id,)).fetchone()["n"]
    c.close()
    return n


def _sitemap_urls(seed: str) -> list[str]:
    """Page list from the site's sitemap (Quarto emits one). Same host only."""
    parsed = urllib.parse.urlparse(seed)
    origin = f"{parsed.scheme}://{parsed.netloc}"
    found = []
    for path in ("/sitemap.xml", "/blog/sitemap.xml", "/sitemap_index.xml"):
        try:
            r = requests.get(origin + path, headers=UA, timeout=20)
            if r.status_code != 200:
                continue
            for loc in re.findall(r"<loc>\s*([^<\s]+)\s*</loc>", r.text):
                loc = _norm_url(loc)
                if loc.startswith(origin) and not loc.lower().endswith(_SKIP_EXT):
                    found.append(loc)
        except Exception as exc:
            print(f"[sitemap skip] {origin + path}: {exc}")
    return found


def discover_urls(seed_urls: list[str], max_pages: int = 120) -> list[str]:
    """Every page a bot should know about: the registered seeds plus whatever the
    site's sitemap lists. Falls back to a one-level same-host link crawl when there
    is no sitemap — so a brand-new blog post is indexed without touching the bot."""
    seeds = [_norm_url(u) for u in seed_urls if u]
    found = list(seeds)
    for u in seeds:
        found.extend(_sitemap_urls(u))
    if len(found) <= len(seeds):
        for base_url in seeds:
            try:
                soup = BeautifulSoup(requests.get(base_url, headers=UA, timeout=25).text, "lxml")
                for a in soup.find_all("a", href=True):
                    link = _norm_url(urllib.parse.urljoin(base_url, a["href"]))
                    if urllib.parse.urlparse(link).netloc == urllib.parse.urlparse(base_url).netloc:
                        found.append(link)
            except Exception as exc:
                print(f"[crawl skip] {base_url}: {exc}")
    out, seen = [], set()
    for u in found:
        if u and u not in seen and not u.lower().endswith(_SKIP_EXT):
            seen.add(u)
            out.append(u)
    return out[:max_pages]


def meta_get(c, bot_id: str, key: str) -> str | None:
    row = c.execute("SELECT value FROM bot_meta WHERE bot_id=? AND key=?", (bot_id, key)).fetchone()
    return row["value"] if row else None


def meta_set(c, bot_id: str, key: str, value: str) -> None:
    c.execute(
        "INSERT INTO bot_meta(bot_id,key,value) VALUES(?,?,?) "
        "ON CONFLICT(bot_id,key) DO UPDATE SET value=excluded.value",
        (bot_id, key, value),
    )


def refresh_bot(bot_id: str, force: bool = False) -> dict:
    """Re-crawl a bot's site and rebuild its index if that is worth doing.

    Called at the start of every widget session (and on Reset), so a visitor's
    first answer is grounded in the site as it is now, not as it was the day the
    bot was created. Throttled per bot so a crowd cannot turn the widget into a
    crawler: a crawl is only redone when the last one is older than
    CHATBOT_REFRESH_MIN_SECONDS (default 60).
    """
    c = db()
    row = c.execute("SELECT urls FROM bots WHERE bot_id=?", (bot_id,)).fetchone()
    if row is None:
        c.close()
        raise KeyError(bot_id)
    seeds = json.loads(row["urls"] or "[]")
    indexed = json.loads(meta_get(c, bot_id, "urls") or "[]")
    last = float(meta_get(c, bot_id, "refreshed_at") or 0)
    now = time.time()
    has_index_chunk = c.execute(
        "SELECT 1 FROM chunks WHERE bot_id=? AND chunk_id='site-index'", (bot_id,)).fetchone() is not None
    if not force and indexed and has_index_chunk and (now - last) < REFRESH_MIN_SECONDS:
        n = c.execute("SELECT COUNT(*) AS n FROM chunks WHERE bot_id=?", (bot_id,)).fetchone()["n"]
        c.close()
        return {"ok": True, "bot_id": bot_id, "refreshed": False, "reason": "fresh",
                "chunks": n, "urls": len(indexed), "new_urls": [],
                "checked_seconds_ago": round(now - last, 1)}
    targets = discover_urls(seeds)
    new_urls = [u for u in targets if u not in indexed]
    c.close()
    ingest(bot_id, targets)
    n = write_site_index(bot_id, _sitemap_entries(targets[0] if targets else ""), targets)
    c = db()
    meta_set(c, bot_id, "urls", json.dumps(targets))
    meta_set(c, bot_id, "refreshed_at", str(now))
    meta_set(c, bot_id, "seeded_urls", json.dumps(seeds))
    c.commit()
    c.close()
    print(f"[refresh] {bot_id}: {len(targets)} pages, {n} chunks, {len(new_urls)} new")
    return {"ok": True, "bot_id": bot_id, "refreshed": True, "reason": "rebuilt",
            "chunks": n, "urls": len(targets), "new_urls": new_urls,
            "checked_seconds_ago": 0.0}


_REFRESH_HITS: dict[str, list[float]] = defaultdict(list)


def _refresh_allowed(ip: str) -> bool:
    """Per-IP ceiling on refresh calls, so the widget cannot be used as a
    crawler amplifier against a client's site."""
    now = time.time()
    hits = [t for t in _REFRESH_HITS[ip] if now - t < 3600]
    if len(hits) >= REFRESH_PER_IP_PER_HOUR:
        _REFRESH_HITS[ip] = hits
        return False
    hits.append(now)
    _REFRESH_HITS[ip] = hits
    return True


# ---- retrieval ---------------------------------------------------------

def retrieve(bot_id: str, query: str, top_k: int = 4) -> list[dict]:
    c = db()
    rows = c.execute("SELECT url, text FROM chunks WHERE bot_id=?", (bot_id,)).fetchall()
    c.close()
    if not rows:
        return []
    if not HAS_SKLEARN:
        # crude fallback: keyword overlap + substring/prefix match
        q = query.lower()
        qw = set(re.findall(r"[a-z0-9]+", q))
        scored = []
        for r in rows:
            low = r["text"].lower()
            tw = set(re.findall(r"[a-z0-9]+", low))
            overlap = len(qw & tw)
            # nickname/partial-word boost: 'rick' must still match 'ricky'
            partial = sum(1 for t in qw if len(t) >= 3 and t in low)
            scored.append((overlap + partial, dict(r)))
        scored.sort(key=lambda x: -x[0])
        return [r for s, r in scored[:top_k] if s > 0]
    corpus = [r["text"] for r in rows]

    def ranked(sim, floor):
        out = []
        for i in sim.argsort()[-top_k:][::-1]:
            if float(sim[i]) > floor:
                out.append({"url": rows[i]["url"], "text": rows[i]["text"], "score": float(sim[i])})
        return out

    # Stage 1: word n-grams (semantic / phrase matching).
    v = TfidfVectorizer(stop_words="english", ngram_range=(1, 2)).fit_transform(corpus + [query])
    sim = cosine_similarity(v[-1], v[:-1]).flatten()
    best = float(sim.max()) if sim.size else 0.0
    if best >= 0.03:
        return ranked(sim, 0.01)

    # Stage 2: character n-grams — catches nicknames, typos and partial words,
    # so "who is rick" still finds the "Ricky Macharm" chunks. Stopwords are
    # stripped from the query first (sklearn ignores stop_words for char_wb),
    # so filler words ("what does ... do") don't dilute the name signal.
    tokens = [w for w in re.findall(r"[a-z0-9]+", query.lower()) if w not in ENGLISH_STOP_WORDS]
    q_clean = " ".join(tokens) if tokens else query.lower()
    vc = TfidfVectorizer(analyzer="char_wb", ngram_range=(3, 5)).fit_transform(corpus + [q_clean])
    sim = cosine_similarity(vc[-1], vc[:-1]).flatten()
    return ranked(sim, 0.06)


# ---- generation --------------------------------------------------------

OR_BASE = "https://openrouter.ai/api/v1"


def _route(model: str):
    """Return (base_url, api_key) for a model string. The primary model runs on
    the configured backend (Nous Portal when CHATBOT_BASE_URL is Nous; the token
    is read fresh per call so expiry self-heals); OpenRouter free models in the
    fallback chain get OpenRouter's base + key."""
    if "nousresearch" in BASE_URL and model == MODEL:
        from nous_token import get_nous_token
        return BASE_URL, get_nous_token()
    if model != MODEL:
        return OR_BASE, os.environ.get("OPENROUTER_API_KEY", "")
    return BASE_URL, API_KEY


def generate(system: str, user: str, temperature: float = 0.3) -> str:
    if not API_KEY and "openrouter" not in BASE_URL and "nousresearch" not in BASE_URL:
        return "⚠️ Chatbot backend not configured (no API key). Add OPENCODE_GO_API_KEY to ~/.hermes/.env."
    models = [MODEL] + [m.strip() for m in os.environ.get("CHATBOT_FALLBACK_MODELS", "").split(",") if m.strip()]
    last_err = None
    for model in models:
        base, key = _route(model)
        if not key:
            continue
        payload = {
            "model": model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "temperature": temperature,
            "max_tokens": 500,
        }
        try:
            r = requests.post(f"{base}/chat/completions", headers={"Authorization": f"Bearer {key}"}, json=payload, timeout=90)
            r.raise_for_status()
            data = r.json()
            return data["choices"][0]["message"]["content"].strip()
        except Exception as e:
            last_err = e
    raise last_err


def _topics(bot_id: str, max_n: int = 6) -> str:
    """Short human-readable list of what a bot can talk about (from chunk headings)."""
    c = db()
    rows = c.execute("SELECT text FROM chunks WHERE bot_id=?", (bot_id,)).fetchall()
    c.close()
    topics, seen = [], set()
    for r in rows:
        head = re.split(r"[.\n]", r["text"])[0].strip()
        head = re.sub(r"^[\W_]+", "", head).strip()
        if 2 < len(head) < 70 and head.lower() not in seen:
            topics.append(head)
            seen.add(head.lower())
        if len(topics) >= max_n:
            break
    return ", ".join(topics) if topics else "questions about this site"


_GREETINGS = {
    "hi", "hii", "hiii", "hey", "heyy", "heyyy", "hello", "hallo", "howdy", "yo",
    "hiya", "sup", "greetings", "hola", "namaste", "welcome", "good morning",
    "good afternoon", "good evening", "good day", "hey there", "hi there",
    "hello there", "what's up", "whats up", "wassup",
}
_GREET_STARTS = {"hi", "hey", "hello", "hallo", "howdy", "hiya", "yo"}


def _is_greeting(q: str) -> bool:
    t = re.sub(r"[^a-z'\s]", " ", q.lower())
    t = re.sub(r"\s+", " ", t).strip()
    if not t:
        return False
    if t in _GREETINGS:
        return True
    parts = t.split()
    return 1 <= len(parts) <= 3 and parts[0] in _GREET_STARTS


def _alias_note(q: str, aliases: dict) -> str:
    if not aliases:
        return ""
    ql = q.lower()
    for alias, canonical in aliases.items():
        if re.search(rf"\b{re.escape(str(alias).lower())}\b", ql) and str(canonical).lower() not in ql:
            return (
                f"\nNote: the visitor wrote \"{alias}\". The correct name is \"{canonical}\". "
                "If your answer mentions this person, gently and naturally clarify the correct name."
            )
    return ""


# ---- lead capture ------------------------------------------------------

EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")

_SALES_INTENT = {
    "price", "pricing", "cost", "costs", "quote", "quotes", "quotation", "estimate",
    "fee", "fees", "rate", "rates", "charge", "charges", "how much", "pay", "payment",
    "buy", "purchase", "subscribe", "subscription", "plan", "plans", "tier", "tiers",
    "hire", "hiring", "work with", "contact", "get in touch", "demo", "book a",
    "schedule", "trial", "proposal", "engagement", "start a project", "consult",
    "consultation", "onboard", "onboarding",
}

_NAME_STOP = {
    "hi", "hello", "hey", "dear", "good", "morning", "contact", "interested", "please",
    "thanks", "thank", "the", "this", "that", "my", "name", "is", "email", "mail",
    "here", "at", "i", "we", "you", "your", "our", "wanna", "want", "wanted", "like",
    "im", "am", "to", "with", "for", "about", "get", "me", "reach", "out",
}


def _is_sales_intent(q: str) -> bool:
    ql = q.lower()
    return any(k in ql for k in _SALES_INTENT)


def _extract_email(q: str) -> str | None:
    m = EMAIL_RE.search(q)
    return m.group(0).strip().lower() if m else None


def _extract_name(q: str, email: str) -> str:
    # Explicit "my name is X" is the reliable signal.
    m = re.search(r"(?:my name is|my name's)\s+([A-Za-z][A-Za-z' -]{1,40})", q, re.IGNORECASE)
    if m:
        name = re.sub(r"\s+", " ", m.group(1)).strip(" -.,")
        if 1 < len(name) <= 40:
            return name
    # Fallback: a short run of Capitalized words immediately before the email.
    before = q.split(email, 1)[0] if email in q else ""
    words = re.findall(r"[A-Za-z']+", before)
    out = []
    for w in words:
        if w[:1].isupper() and len(w) > 1 and w.lower() not in _NAME_STOP:
            out.append(w)
        else:
            break
    return " ".join(out).strip(" -.,") if out else ""


def save_lead(bot_id: str, name: str, email: str, message: str):
    c = db()
    c.execute("INSERT INTO leads(bot_id,name,email,message) VALUES(?,?,?,?)",
              (bot_id, name, email, message))
    c.commit()
    c.close()


def _lead_ask(bot, question: str) -> str:
    prompt = (
        f"{bot['system_prompt']}\n\n"
        f"A visitor asked: \"{question}\". This looks like a sales, pricing or contact inquiry.\n"
        "Respond warmly in 1-2 short sentences: briefly acknowledge their question, then ask "
        "them to leave their name and email address so a real person on our team can follow up "
        "with details. Keep it short and friendly, and vary your wording each time. "
        "No citations, no invented facts."
    )
    return generate(prompt, question, temperature=0.7)


def _lead_confirm(bot, name: str, email: str, question: str) -> str:
    prompt = (
        f"{bot['system_prompt']}\n\n"
        f"A visitor just shared their contact info: name=\"{name}\", email={email}. "
        f"Their message was: \"{question}\".\n"
        "Confirm warmly in 1-2 short sentences that we've received their details and a real "
        "person will follow up soon. Vary your wording each time. Do not invent specific "
        "next steps beyond 'a human will reach out'."
    )
    return generate(prompt, question, temperature=0.7)


def _greet(bot_id: str, bot, question: str) -> str:
    topics = _topics(bot_id)
    prompt = (
        f"{bot['system_prompt']}\n\n"
        f"A visitor just greeted you: \"{question}\".\n"
        "Greet them back warmly and briefly (1–2 short sentences), then offer to help "
        "them find what they need on this site. Vary your wording each time. "
        f"Things you can help with: {topics}.\n"
        "No citations, no invented facts."
    )
    return generate(prompt, question, temperature=0.7)


def _normalize_lists(text: str) -> str:
    """Insert blank lines before bullet lists so CommonMark parsers recognize them.

    LLM output often writes a lead-in line directly above a `- ` list with no
    blank line; strict Markdown then treats the bullets as literal text.
    """
    bullet = re.compile(r"^[ \t]*[-*+][ \t]+")
    out = []
    for line in text.split("\n"):
        if bullet.match(line) and out and out[-1].strip() and not bullet.match(out[-1]):
            out.append("")
        out.append(line)
    return "\n".join(out)


def render_markdown(text: str) -> str:
    """Convert the model's Markdown answer to sanitized HTML for the widget."""
    if not text or not HAS_MARKDOWN:
        return text
    html = _markdown.markdown(_normalize_lists(text), extensions=["fenced_code", "tables", "sane_lists"])
    return nh3.clean(
        html,
        tags={"p", "br", "strong", "em", "code", "pre", "ul", "ol", "li", "a",
              "h1", "h2", "h3", "h4", "blockquote", "table", "thead", "tbody",
              "tr", "th", "td", "hr"},
        attributes={"a": {"href", "title"}, "th": {"align"}, "td": {"align"}},
    )


def _url_label(url: str) -> str:
    p = urllib.parse.urlparse(url)
    path = p.path.strip("/")
    if path:
        return path if len(path) <= 60 else path[:57] + "…"
    return p.netloc or url


def _source_footer(sources: list[str]) -> str:
    if not sources:
        return ""
    links = " · ".join(f"[{_url_label(u)}]({u})" for u in sources[:4])
    return f"\n\n---\n**Read more:** {links}"


def answer(bot_id: str, question: str) -> dict:
    c = db()
    bot = c.execute("SELECT * FROM bots WHERE bot_id=?", (bot_id,)).fetchone()
    c.close()
    if not bot:
        raise KeyError(bot_id)

    if _is_greeting(question):
        return {"answer": _greet(bot_id, bot, question), "sources": []}

    # Collect Leads: if the visitor typed an email, capture the lead and confirm.
    email = _extract_email(question)
    if email:
        name = _extract_name(question, email)
        save_lead(bot_id, name, email, question)
        return {"answer": _lead_confirm(bot, name, email, question), "sources": [], "lead": True}

    # Collect Leads: sales / pricing / contact intent -> ask for name + email.
    if _is_sales_intent(question):
        return {"answer": _lead_ask(bot, question), "sources": [], "lead_intent": True}

    aliases = json.loads(bot["aliases"] or "{}")
    alias_note = _alias_note(question, aliases)

    ctx = retrieve(bot_id, question)
    if not ctx:
        # No matching content — respond like a human, not a canned refusal.
        topics = _topics(bot_id)
        fallback = (
            f"{bot['system_prompt']}\n\n"
            f"A visitor asked: \"{question}\"\n\n"
            "You could not find anything on this website that answers that. "
            "Reply the way a friendly, real person would — do NOT use a fixed or "
            "robotic phrase, and vary your wording from one reply to the next. "
            "Follow these rules:\n"
            "- If the question is clearly outside this website's scope (e.g. the "
            "weather, news, general-knowledge or personal questions), politely say you "
            "only help with this site's content and gently steer them back.\n"
            "- If it might relate to the site but you lack the details, ask one short, "
            "warm clarifying question, or offer a couple of things you can help with.\n"
            f"- Topics you can help with: {topics}.\n"
            "Keep it to 1–3 short sentences, no invented facts, no citations."
            f"{alias_note}"
        )
        return {"answer": generate(fallback, question, temperature=0.7), "sources": []}
    context = "\n\n".join(f"[{i+1}] {x['text']}" for i, x in enumerate(ctx))
    sys_prompt = (
        f"{bot['system_prompt']}\n\n"
        "The CONTEXT below is real content from this website (services, About, "
        "and Ricky's technical blog posts on Python, data, DuckDB and related "
        "topics). If the context answers the visitor's question, ALWAYS answer "
        "from it — blog topics like method chaining, pandas, or Python are "
        "perfectly in scope when the context covers them. Only decline when the "
        "context has nothing relevant (weather, sports, politics, or general "
        "knowledge not on this site). "
        "Be concise, warm and friendly. If the context doesn't fully cover it, "
        "say so briefly and offer to help with something related. "
        "Do NOT add citation numbers or markdown links — the source pages will be "
        "linked automatically below your answer."
        f"{alias_note}\n\n"
        f"CONTEXT:\n{context}"
    )
    ans = generate(sys_prompt, question)
    sources = list({x["url"] for x in ctx})
    footer = _source_footer(sources)
    if footer:
        ans = ans.rstrip() + footer
    return {"answer": ans, "sources": sources}


# ---- API / app ---------------------------------------------------------

class IngestReq(BaseModel):
    bot_id: str
    name: str = "Chatbot"
    urls: list[str]
    system_prompt: str = "You are a helpful customer-service assistant."
    brand_color: str = "#D4720A"
    aliases: dict = {}


class RefreshReq(BaseModel):
    bot_id: str
    force: bool = False


class ChatReq(BaseModel):
    bot_id: str
    message: str


class LeadReq(BaseModel):
    bot_id: str
    email: str
    name: str = ""
    message: str = ""


class ContactReq(BaseModel):
    name: str = ""
    email: str = ""
    subject: str = ""
    message: str = ""
    company: str = ""  # honeypot: if filled, silently succeed without sending


def create_app() -> FastAPI:
    init_db()
    app = FastAPI(title="SisengAI Chatbot", version="1.0")
    app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])

    # Mount the Website Research Assistant as a separate sub-app under /research.
    # It keeps its own CORS (restricted to SisengAI origins), its own SQLite DB
    # (WEBSITE_RESEARCH_DATA) and its own rate limits — independent of /chat & /contact.
    try:
        from website_research_assistant import create_app as create_research_app

        app.mount("/research", create_research_app())
    except Exception as exc:  # never let a research-assistant import failure kill the chatbot
        print(f"[startup] website research assistant NOT mounted: {exc}", exc_info=True)

    @app.get("/health")
    def health():
        return {"ok": True, "model": MODEL, "key_configured": bool(API_KEY), "sklearn": HAS_SKLEARN}

    @app.post("/ingest")
    def ingest_api(req: IngestReq):
        n = ingest(req.bot_id, req.urls)
        c = db()
        c.execute(
            "INSERT INTO bots(bot_id,name,system_prompt,brand_color,aliases,urls) VALUES(?,?,?,?,?,?) "
            "ON CONFLICT(bot_id) DO UPDATE SET name=excluded.name, system_prompt=excluded.system_prompt, "
            "brand_color=excluded.brand_color, aliases=excluded.aliases, urls=excluded.urls",
            (req.bot_id, req.name, req.system_prompt, req.brand_color, json.dumps(req.aliases), json.dumps(req.urls)),
        )
        c.commit()
        c.close()
        return {"ok": True, "bot_id": req.bot_id, "chunks": n}

    @app.post("/refresh")
    def refresh_api(req: RefreshReq, request: Request):
        """Re-index the bot's site before it answers. Called by the widgets at the
        start of a session and on Reset; throttled per bot and per IP."""
        if not _refresh_allowed(_client_ip(request)):
            raise HTTPException(429, "Too many refresh requests. Try again later.")
        try:
            return refresh_bot(req.bot_id, force=bool(req.force))
        except KeyError:
            raise HTTPException(404, "unknown bot_id")

    @app.post("/chat")
    def chat_api(req: ChatReq):
        try:
            res = answer(req.bot_id, req.message)
        except KeyError:
            raise HTTPException(404, "unknown bot_id")
        res["answer_html"] = render_markdown(res["answer"])
        return res

    @app.post("/lead")
    def lead_api(req: LeadReq):
        email = (_extract_email(req.email) or "").strip().lower()
        if not email or not EMAIL_RE.fullmatch(email):
            raise HTTPException(400, "a valid email is required")
        name = req.name.strip() or _extract_name(req.message, email)
        save_lead(req.bot_id, name, email, req.message.strip() or "")
        return {"ok": True, "lead": {"bot_id": req.bot_id, "name": name, "email": email}}

    @app.post("/contact")
    def contact_api(req: ContactReq, request: Request):
        ip = _client_ip(request)
        if _contact_rate_limited(ip):
            raise HTTPException(429, "Too many submissions. Try again later.")
        if not _origin_allowed(request.headers.get("origin")):
            raise HTTPException(403, "Origin not allowed.")
        # Honeypot: bots fill hidden fields — pretend success, send nothing.
        if req.company.strip():
            return {"ok": True}
        name = _sanitize_header_text(req.name)
        raw_email = req.email
        email = raw_email.strip().lower()
        subject = _sanitize_header_text(req.subject)
        message = req.message.strip()
        errors = {}
        if not (2 <= len(name) <= 100):
            errors["name"] = "must be 2–100 characters"
        if _HEADER_CTRL_RE.search(raw_email) or not email or not EMAIL_RE.fullmatch(email):
            errors["email"] = "must be a valid email address"
        if not (3 <= len(subject) <= 160):
            errors["subject"] = "must be 3–160 characters"
        if not (10 <= len(message) <= 5000):
            errors["message"] = "must be 10–5000 characters"
        if errors:
            raise HTTPException(400, detail={"errors": errors})
        try:
            send_contact_email(name, email, subject, message)
        except Exception as exc:
            # Log the technical detail server-side only; never expose SMTP/API
            # credentials or stack traces to the client.
            print(f"[contact] delivery failure from {ip} (origin={request.headers.get('origin') or '-'}): {exc}")
            raise HTTPException(503, "Email is temporarily unavailable. Please book a call instead.")
        print(f"[contact] ok from {ip} (origin={request.headers.get('origin') or '-'})")
        return {"ok": True}

    @app.get("/leads")
    def leads_api(bot_id: str | None = None, key: str | None = None,
                  x_admin_key: str | None = Header(default=None)):
        supplied = (x_admin_key or key or "").strip()
        if not ADMIN_KEY or not supplied or not hmac.compare_digest(supplied, ADMIN_KEY):
            raise HTTPException(401, "missing or invalid admin key")
        c = db()
        if bot_id:
            rows = c.execute(
                "SELECT id, bot_id, name, email, message, created_at FROM leads "
                "WHERE bot_id=? ORDER BY id DESC LIMIT 200", (bot_id,)).fetchall()
        else:
            rows = c.execute(
                "SELECT id, bot_id, name, email, message, created_at FROM leads "
                "ORDER BY id DESC LIMIT 200").fetchall()
        c.close()
        return {"leads": [dict(r) for r in rows]}

    @app.get("/widget/universal.js")
    def universal_widget():
        """Floating chat widget for ANY external website: paste a URL, the bot
        reads that site and answers questions from its content. Same look as the
        branded widget; backed by the /research service."""
        return PlainTextResponse(UNIVERSAL_WIDGET_JS, media_type="application/javascript")

    @app.get("/widget/{bot_id}.js")
    def widget(bot_id: str):
        c = db()
        bot = c.execute("SELECT * FROM bots WHERE bot_id=?", (bot_id,)).fetchone()
        c.close()
        if not bot:
            raise HTTPException(404, "unknown bot_id")
        color = bot["brand_color"] or "#D4720A"
        return PlainTextResponse(WIDGET_JS.replace("__BOT_ID__", bot_id).replace("__BRAND__", color),
                                 media_type="application/javascript")

    @app.get("/", response_class=HTMLResponse)
    def index():
        return HTMLResponse(ADMIN_HTML)

    return app


WIDGET_JS = r"""
(function(){
  var SCRIPT = document.currentScript;
  var API = window.__SISENG_API__ || (SCRIPT && SCRIPT.src ? SCRIPT.src.slice(0, SCRIPT.src.indexOf("/widget/")) : "https://sisengai.com");
  var BOT_ID = "__BOT_ID__", BRAND = "__BRAND__";
  var INK = "#18181b", LINE = "#e4e4e7", MSG_BG = "#f4f4f5", MUTED = "#71717a";
  var KEY = "sisengai_chat_" + BOT_ID;
  function loadChat() { try { var v = localStorage.getItem(KEY); return v ? JSON.parse(v) : null; } catch (e) { return null; } }
  function saveChat() {
    try {
      var items = [], els = msgs.children;
      for (var i = 0; i < els.length; i++) {
        var el = els[i];
        if (el.className.indexOf("s-typing") !== -1) continue;
        items.push(el.className.indexOf("s-msg u") !== -1 ? { w: "u", h: el.innerHTML } : { w: "a", h: el.innerHTML });
      }
      if (items.length > 60) items = items.slice(items.length - 60);
      localStorage.setItem(KEY, JSON.stringify({ items: items, open: box.style.display === "flex" }));
    } catch (e) {}
  }

  var host = document.createElement("div");
  host.id = "sisengai-chat";
  var root = host.attachShadow({ mode: "open" });

  var style = document.createElement("style");
  style.textContent =
    ":host{position:static;display:block;z-index:2147483000;color-scheme:light}" +
    "*{box-sizing:border-box;margin:0;padding:0;font-family:system-ui,-apple-system,'Segoe UI',Roboto,sans-serif}" +
    ".s-btn{position:fixed;right:18px;bottom:18px;width:58px;height:58px;border-radius:50%;border:2px solid #fff;background:" + BRAND + ";color:#fff;font-size:26px;line-height:1;cursor:pointer;box-shadow:0 6px 20px rgba(0,0,0,.4)}" +
    ".s-box{display:none;position:fixed;right:18px;bottom:88px;width:340px;max-width:calc(100vw - 36px);height:460px;max-height:calc(100vh - 130px);background:#fff;color:" + INK + ";border:1px solid #d4d4d8;border-radius:14px;box-shadow:0 16px 60px rgba(0,0,0,.5);overflow:hidden;flex-direction:column}" +
    ".s-head{background:" + BRAND + ";color:#fff;padding:13px 16px;font-weight:700;font-size:15px;flex:0 0 auto;display:flex;align-items:center;justify-content:space-between;gap:8px}" +
    ".s-reset{background:rgba(255,255,255,.18);border:none;color:#fff;font-size:11.5px;font-weight:600;padding:4px 10px;border-radius:999px;cursor:pointer;line-height:1.4}" +
    ".s-reset:hover{background:rgba(255,255,255,.32)}" +
    ".s-msgs{flex:1 1 auto;overflow-y:auto;padding:14px;font-size:14px;line-height:1.45;background:" + MSG_BG + ";color:" + INK + "}" +
    ".s-msg{max-width:85%;margin:6px 0;padding:9px 13px;border-radius:12px;overflow-wrap:break-word;white-space:pre-wrap}" +
    ".s-msg.u{margin-left:auto;background:" + BRAND + ";color:#fff}" +
    ".s-msg.a{background:#fff;color:" + INK + ";border:1px solid " + LINE + ";white-space:normal}" +
    ".s-msg.a p{margin:0 0 8px}.s-msg.a p:last-child{margin-bottom:0}" +
    ".s-msg.a ul,.s-msg.a ol{margin:2px 0 8px;padding-left:20px}" +
    ".s-msg.a li{margin:2px 0}.s-msg.a li>ul,.s-msg.a li>ol{margin-bottom:0}.s-msg.a li p{margin:0}" +
    ".s-msg.a strong{font-weight:700}.s-msg.a em{font-style:italic}" +
    ".s-msg.a code{font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;font-size:12.5px;background:" + MSG_BG + ";border:1px solid " + LINE + ";padding:1px 5px;border-radius:4px}" +
    ".s-msg.a pre{background:" + MSG_BG + ";border:1px solid " + LINE + ";border-radius:8px;padding:10px 12px;margin:8px 0;overflow-x:auto;white-space:pre}" +
    ".s-msg.a pre code{background:none;border:none;padding:0;font-size:12.5px;display:block}" +
    ".s-msg.a a{color:" + BRAND + ";text-decoration:underline}" +
    ".s-msg.a h1,.s-msg.a h2,.s-msg.a h3,.s-msg.a h4{margin:8px 0 4px;font-weight:700;font-size:1.05em}" +
    ".s-msg.a .s-src{font-size:11px;opacity:.75;margin:8px 0 0}.s-msg.a .s-src a{color:inherit;text-decoration:underline}.s-msg.a blockquote{border-left:3px solid " + LINE + ";margin:6px 0;padding:2px 0 2px 10px;color:" + MUTED + "}" +
    ".s-msg.a hr{border:none;border-top:1px solid " + LINE + ";margin:8px 0}" +
    ".s-typing{color:" + MUTED + ";font-size:12px;margin:6px 0}" +
    ".s-bar{display:flex;flex:0 0 auto;border-top:1px solid " + LINE + ";background:#fff}" +
    ".s-in{flex:1;border:none;outline:none;padding:13px 14px;font-size:14px;background:#fff;color:" + INK + ";caret-color:" + BRAND + "}" +
    ".s-in::placeholder{color:" + MUTED + "}" +
    ".s-send{border:none;background:" + BRAND + ";color:#fff;padding:0 18px;font-weight:700;font-size:14px;cursor:pointer}" +
    ".s-send:hover{filter:brightness(1.08)}";

  root.appendChild(style);

  var btn = document.createElement("button");
  btn.className = "s-btn";
  btn.type = "button";
  btn.setAttribute("aria-label", "Open chat");
  btn.textContent = "💬";

  var box = document.createElement("div");
  box.className = "s-box";
  box.innerHTML =
    '<div class="s-head"><span>Ask us anything</span><button class="s-reset" type="button" title="Clear this conversation">Reset</button></div>' +
    '<div class="s-msgs"></div>' +
    '<div class="s-bar"><input class="s-in" placeholder="Type a question…" aria-label="Your question" /><button class="s-send" type="button">Send</button></div>';

  root.appendChild(btn);
  root.appendChild(box);
  document.body.appendChild(host);

  var msgs = box.querySelector(".s-msgs");
  var input = box.querySelector(".s-in");
  var sendBtn = box.querySelector(".s-send");
  // Ground every answer in the site as it is NOW: on a new session (and on
  // Reset) the widget asks the backend to re-index the site. The crawl runs in
  // the background and the first question waits for it — capped at 20s so a slow
  // crawl can never freeze the widget.
  var priming = null;
  function prime() {
    if (priming) return priming;
    var p = fetch(API + "/refresh", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ bot_id: BOT_ID })
    }).then(function (r) { return r.json(); }).catch(function () { return null; });
    priming = Promise.race([p, new Promise(function (res) { setTimeout(res, 20000); })]);
    return priming;
  }

  var resetBtn = box.querySelector(".s-reset");
  resetBtn.addEventListener("click", function () {
    msgs.innerHTML = "";
    try { localStorage.removeItem(KEY); } catch (e) {}
    priming = null;
    prime();
    input.focus();
  });

  function add(who, txt, html) {
    var m = document.createElement("div");
    m.className = "s-msg " + (who === "u" ? "u" : "a");
    if (html) { m.innerHTML = html; } else { m.textContent = txt; }
    msgs.appendChild(m);
    msgs.scrollTop = msgs.scrollHeight;
    saveChat();
  }

  btn.addEventListener("click", function () {
    var open = box.style.display === "flex";
    box.style.display = open ? "none" : "flex";
    if (!open) { msgs.scrollTop = msgs.scrollHeight; input.focus(); }
    saveChat();
  });

  function send() {
    var q = input.value.trim();
    if (!q) return;
    add("u", q);
    input.value = "";
    var t = document.createElement("div");
    t.className = "s-typing";
    t.textContent = "…";
    msgs.appendChild(t);
    setTimeout(function () { if (t.parentNode && t.textContent === "…") t.textContent = "Checking the site for new content…"; }, 700);
    prime().then(function () {
      return fetch(API + "/chat", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ bot_id: BOT_ID, message: q }) });
    })
      .then(function (r) { return r.json(); })
      .then(function (j) { if (t.parentNode) t.remove(); add("a", j.answer || "Sorry, try again.", j.answer_html); })
      .catch(function () { if (t.parentNode) t.remove(); add("a", "Error reaching assistant."); });
  }

  sendBtn.addEventListener("click", send);
  // Keep keystrokes inside the chat widget so the host site's global search
  // shortcut (e.g. Quarto's "/" key) never steals focus mid-typing.
  function trapKey(e) { e.stopPropagation(); e.stopImmediatePropagation(); }
  input.addEventListener("keydown", function (e) { trapKey(e); if (e.key === "Enter") send(); });
  input.addEventListener("keyup", trapKey);
  input.addEventListener("keypress", trapKey);
  sendBtn.addEventListener("keydown", trapKey);
  sendBtn.addEventListener("keyup", trapKey);
  // Restore the previous chat (survives page navigations) and re-open it if
  // the visitor left it open — e.g. after clicking a link the bot shared.
  var state = loadChat();
  if (state && state.items && state.items.length) {
    for (var i = 0; i < state.items.length; i++) add(state.items[i].w, "", state.items[i].h);
    if (state.open) { box.style.display = "flex"; msgs.scrollTop = msgs.scrollHeight; }
    saveChat();
  } else {
    prime();   // new session: index the site before the visitor asks anything
  }
})();
"""

UNIVERSAL_WIDGET_JS = r"""
(function(){
  var SCRIPT = document.currentScript;
  var API = window.__SISENG_API__ || (SCRIPT && SCRIPT.src ? SCRIPT.src.slice(0, SCRIPT.src.indexOf("/widget/")) : "https://bot.sisengai.com");
  var BRAND = "#D4720A";
  var INK = "#18181b", LINE = "#e4e4e7", MSG_BG = "#f4f4f5", MUTED = "#71717a";
  var KEY = "sisengai_uni_chat";
  function loadChat() { try { var v = localStorage.getItem(KEY); return v ? JSON.parse(v) : null; } catch (e) { return null; } }
  function saveChat() {
    try {
      var items = [], els = msgs.children;
      for (var i = 0; i < els.length; i++) {
        var el = els[i];
        if (el.className.indexOf("s-typing") !== -1) continue;
        items.push(el.className.indexOf("s-msg u") !== -1 ? { w: "u", h: el.innerHTML } : { w: "a", h: el.innerHTML });
      }
      if (items.length > 60) items = items.slice(items.length - 60);
      localStorage.setItem(KEY, JSON.stringify({ items: items, open: box.style.display === "flex", session: session, url: lastUrl, ts: ts }));
    } catch (e) {}
  }

  var host = document.createElement("div");
  host.id = "sisengai-universal-chat";
  var root = host.attachShadow({ mode: "open" });

  var style = document.createElement("style");
  style.textContent =
    ":host{position:static;display:block;z-index:2147483000;color-scheme:light}" +
    "*{box-sizing:border-box;margin:0;padding:0;font-family:system-ui,-apple-system,'Segoe UI',Roboto,sans-serif}" +
    ".s-btn{position:fixed;right:18px;bottom:18px;width:58px;height:58px;border-radius:50%;border:2px solid #fff;background:" + BRAND + ";color:#fff;font-size:26px;line-height:1;cursor:pointer;box-shadow:0 6px 20px rgba(0,0,0,.4)}" +
    ".s-box{display:none;position:fixed;right:18px;bottom:88px;width:340px;max-width:calc(100vw - 36px);height:460px;max-height:calc(100vh - 130px);background:#fff;color:" + INK + ";border:1px solid #d4d4d8;border-radius:14px;box-shadow:0 16px 60px rgba(0,0,0,.5);overflow:hidden;flex-direction:column}" +
    ".s-head{background:" + BRAND + ";color:#fff;padding:13px 16px;font-weight:700;font-size:15px;flex:0 0 auto;display:flex;align-items:center;justify-content:space-between;gap:8px}" +
    ".s-reset{background:rgba(255,255,255,.18);border:none;color:#fff;font-size:11.5px;font-weight:600;padding:4px 10px;border-radius:999px;cursor:pointer;line-height:1.4}" +
    ".s-reset:hover{background:rgba(255,255,255,.32)}" +
    ".s-msgs{flex:1 1 auto;overflow-y:auto;padding:14px;font-size:14px;line-height:1.45;background:" + MSG_BG + ";color:" + INK + "}" +
    ".s-msg{max-width:85%;margin:6px 0;padding:9px 13px;border-radius:12px;overflow-wrap:break-word;white-space:pre-wrap}" +
    ".s-msg.u{margin-left:auto;background:" + BRAND + ";color:#fff}" +
    ".s-msg.a{background:#fff;color:" + INK + ";border:1px solid " + LINE + ";white-space:normal}" +
    ".s-msg.a p{margin:0 0 8px}.s-msg.a p:last-child{margin-bottom:0}" +
    ".s-msg.a ul,.s-msg.a ol{margin:2px 0 8px;padding-left:20px}" +
    ".s-msg.a li{margin:2px 0}.s-msg.a li p{margin:0}" +
    ".s-msg.a strong{font-weight:700}.s-msg.a em{font-style:italic}" +
    ".s-msg.a .s-conn{font-weight:700;font-size:15px}" +
    ".s-msg.a .s-conn strong{font-weight:800;font-size:16px}" +
    ".s-msg.a code{font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;font-size:12.5px;background:" + MSG_BG + ";border:1px solid " + LINE + ";padding:1px 5px;border-radius:4px}" +
    ".s-msg.a pre{background:" + MSG_BG + ";border:1px solid " + LINE + ";border-radius:8px;padding:10px 12px;margin:8px 0;overflow-x:auto;white-space:pre}" +
    ".s-msg.a pre code{background:none;border:none;padding:0;font-size:12.5px;display:block}" +
    ".s-msg.a h1,.s-msg.a h2,.s-msg.a h3,.s-msg.a h4{margin:8px 0 4px;font-weight:700;font-size:1.05em}" +
    ".s-msg.a .s-src{font-size:11px;opacity:.75;margin:8px 0 0}.s-msg.a .s-src a{color:inherit;text-decoration:underline}.s-msg.a blockquote{border-left:3px solid " + LINE + ";margin:6px 0;padding:2px 0 2px 10px;color:" + MUTED + "}" +
    ".s-msg.a hr{border:none;border-top:1px solid " + LINE + ";margin:8px 0}" +
    ".s-msg.a a{color:" + BRAND + ";text-decoration:underline}" +
    ".s-typing{color:" + MUTED + ";font-size:12px;margin:6px 0}" +
    ".s-bar{display:flex;flex:0 0 auto;border-top:1px solid " + LINE + ";background:#fff}" +
    ".s-in{flex:1;border:none;outline:none;padding:13px 14px;font-size:14px;background:#fff;color:" + INK + ";caret-color:" + BRAND + "}" +
    ".s-in::placeholder{color:" + MUTED + "}" +
    ".s-send{border:none;background:" + BRAND + ";color:#fff;padding:0 18px;font-weight:700;font-size:14px;cursor:pointer}" +
    ".s-send:hover{filter:brightness(1.08)}";

  root.appendChild(style);

  var btn = document.createElement("button");
  btn.className = "s-btn";
  btn.type = "button";
  btn.setAttribute("aria-label", "Open chat");
  btn.textContent = "🌐";

  var box = document.createElement("div");
  box.className = "s-box";
  box.innerHTML =
    '<div class="s-head"><span>Chat with any website</span><button class="s-reset" type="button" title="Clear this conversation">Reset</button></div>' +
    '<div class="s-msgs"></div>' +
    '<div class="s-bar"><input class="s-in" placeholder="Paste a website URL…" aria-label="Website URL" /><button class="s-send" type="button">Go</button></div>';

  root.appendChild(btn);
  root.appendChild(box);
  document.body.appendChild(host);

  var msgs = box.querySelector(".s-msgs");
  var input = box.querySelector(".s-in");
  var sendBtn = box.querySelector(".s-send");

  var session = null;
  var busy = false;
  var lastUrl = null;   // the page this chat is grounded in
  var ts = 0;           // when that page was last read

  var resetBtn = box.querySelector(".s-reset");
  resetBtn.addEventListener("click", function () {
    // Reset = a new session: clear the chat and re-read the page, so the next
    // answer comes from the site as it stands, not from a stale brief.
    var prev = lastUrl;
    session = null; lastUrl = null; ts = 0;
    msgs.innerHTML = "";
    input.placeholder = "Paste a website URL…";
    input.setAttribute("aria-label", "Website URL");
    try { localStorage.removeItem(KEY); } catch (e) {}
    input.focus();
    if (prev) { busy = true; add("u", prev); analyse(prev, null); }
  });

  function esc(s) {
    return s.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
  }
  function md(s) {
    s = esc(s);
    s = s.replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>");
    s = s.replace(/\*([^*]+)\*/g, "<em>$1</em>");
    s = s.replace(/`([^`]+)`/g, "<code>$1</code>");
    return s.split("\n").map(function (l) { return "<p>" + (l || " ") + "</p>"; }).join("");
  }
  function add(who, txt, html) {
    var m = document.createElement("div");
    m.className = "s-msg " + (who === "u" ? "u" : "a");
    if (html) { m.innerHTML = html; } else { m.textContent = txt; }
    msgs.appendChild(m);
    msgs.scrollTop = msgs.scrollHeight;
    saveChat();
  }
  function note(txt) {
    var t = document.createElement("div");
    t.className = "s-typing";
    t.textContent = txt;
    msgs.appendChild(t);
    msgs.scrollTop = msgs.scrollHeight;
    return t;
  }
  function errMsg(j) {
    var d = j && j.detail;
    if (typeof d === "string") return d;
    if (d && d.errors) return Object.keys(d.errors).map(function (k) { return k + ": " + d.errors[k]; }).join("; ");
    return "Something went wrong. Please try again.";
  }

  btn.addEventListener("click", function () {
    var open = box.style.display === "flex";
    box.style.display = open ? "none" : "flex";
    if (!open) { msgs.scrollTop = msgs.scrollHeight; input.focus(); }
    saveChat();
  });

  function confetti() {
    if (window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches) return;
    var colors = ["#D4720A", "#F59E0B", "#FBBF24", "#EF4444", "#10B981", "#3B82F6", "#8B5CF6", "#EC4899"];
    var N = 90;
    for (var i = 0; i < N; i++) {
      (function () {
        var c = document.createElement("div");
        var x = Math.random() * 100, y = -22 - Math.random() * 30;
        var vx = (Math.random() - 0.5) * 9, vy = Math.random() * 5 + 3, rot = Math.random() * 360;
        c.style.cssText = "position:fixed;left:" + x + "vw;top:" + y + "px;width:" + (6 + Math.random() * 6) + "px;height:" + (8 + Math.random() * 8) + "px;background:" + colors[i % colors.length] + ";border-radius:2px;z-index:2147483001;pointer-events:none;opacity:.95";
        root.appendChild(c);
        (function step() {
          x += vx; vx *= 0.985; y += vy; vy += 0.22; rot += 1.6;
          c.style.left = x + "vw"; c.style.top = y + "px"; c.style.transform = "rotate(" + rot + "deg)";
          if (y < window.innerHeight + 40 && x > -5 && x < 105) { requestAnimationFrame(step); } else { c.remove(); }
        })();
      })();
    }
  }

  // Re-read a page and open a fresh research session for it.
  function analyse(target, onDone) {
    var t = note("Reading that website — every page I can reach. This can take up to a minute.");
    fetch(API + "/research/analyse", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ url: target })
    }).then(function (r) { return r.json(); })
      .then(function (j) {
        if (t.parentNode) t.remove();
        busy = false;
        if (j.session_id) {
          session = j.session_id; lastUrl = target; ts = Date.now();
          var title = j.title || "this website";
          var pages = j.pages || 1;
          add("a", "", '<p class="s-conn">✅ Connected to <strong>' + esc(title) + "</strong> — " + pages
            + " page" + (pages === 1 ? "" : "s") + " indexed. Ask me anything about the site!</p>");
          confetti();
          input.placeholder = "Ask about " + title + "…";
          input.setAttribute("aria-label", "Your question");
          input.focus();
          saveChat();
          if (onDone) onDone();
        } else {
          add("a", errMsg(j));
          input.placeholder = "Paste a website URL…";
        }
      })
      .catch(function () {
        if (t.parentNode) t.remove();
        busy = false;
        add("a", "Could not reach the research service. Please try again.");
      });
  }

  function chat(q) {
    var t = note("…");
    fetch(API + "/research/chat", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ session_id: session, message: q })
    }).then(function (r) { return r.json(); })
      .then(function (j) {
        if (t.parentNode) t.remove();
        busy = false;
        if (j.answer) {
          var body = j.answer_html || md(j.answer);
          if (j.sources && j.sources.length) {
            body += '<p class="s-src">Read from: ' + j.sources.map(function (u) {
              var slash = u.indexOf("//");
              var short = slash > 0 ? u.slice(slash + 2) : u;              return '<a href="' + esc(u) + '" target="_blank" rel="noopener">' + esc(short) + "</a>";
            }).join(" · ") + "</p>";
          }
          add("a", "", body);
        } else if (j.detail && /expired/i.test(JSON.stringify(j.detail))) {
          session = null;
          if (lastUrl) {                       // session died: re-read and retry
            add("a", "That session expired — re-reading the site…");
            busy = true;
            analyse(lastUrl, function () { busy = true; chat(q); });
          } else {
            add("a", "That session expired — paste the website URL again to start a new chat.");
            input.placeholder = "Paste a website URL…";
          }
        } else {
          add("a", errMsg(j));
        }
        saveChat();
      })
      .catch(function () {
        if (t.parentNode) t.remove();
        busy = false;
        add("a", "Could not reach the research service. Please try again.");
      });
  }

  function send() {
    var q = input.value.trim();
    if (!q || busy) return;
    busy = true;
    add("u", q);
    input.value = "";
    var looksLikeUrl = /^https?:\/\//i.test(q) || /^[\w-]+(\.[\w-]+)+([\/?#]|$)/.test(q);
    if (session) { chat(q); return; }
    if (!looksLikeUrl && lastUrl) {          // a question about the page already read
      analyse(lastUrl, function () { busy = true; chat(q); });
      return;
    }
    analyse(q, null);
  }

  sendBtn.addEventListener("click", send);
  function trapKey(e) { e.stopPropagation(); e.stopImmediatePropagation(); }
  input.addEventListener("keydown", function (e) { trapKey(e); if (e.key === "Enter") send(); });
  input.addEventListener("keyup", trapKey);
  input.addEventListener("keypress", trapKey);
  sendBtn.addEventListener("keydown", trapKey);
  sendBtn.addEventListener("keyup", trapKey);
  // Restore previous chat + research session so navigation keeps the brief.
  var state = loadChat();
  if (state && state.items) {
    for (var i = 0; i < state.items.length; i++) add(state.items[i].w, "", state.items[i].h);
    lastUrl = state.url || null;
    ts = state.ts || 0;
    session = state.session || null;
    // A session left sitting for half an hour is re-read on the next question,
    // so answers keep reflecting the live page.
    if (session && ts && (Date.now() - ts) > 30 * 60 * 1000) { session = null; }
    if (session || lastUrl) { input.placeholder = "Ask about this site…"; }
    if (state.open) { box.style.display = "flex"; msgs.scrollTop = msgs.scrollHeight; }
    saveChat();
  }
})();
"""

ADMIN_HTML = """<!DOCTYPE html><html><head><title>SisengAI Chatbot Admin</title><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<style>body{font-family:system-ui,sans-serif;max-width:720px;margin:40px auto;padding:0 20px;background:#0d1117;color:#e6edf3}
h1{color:#f0f6fc} label{display:block;margin:14px 0 4px;font-weight:600;font-size:14px}
input,textarea{width:100%;padding:10px;border:1px solid #30363d;border-radius:8px;background:#161b22;color:#e6edf3;font-family:inherit}
button{background:#D4720A;color:#fff;border:none;padding:12px 20px;border-radius:8px;font-weight:700;cursor:pointer;margin-top:16px}
code{background:#161b22;padding:2px 6px;border-radius:4px}</style></head><body>
<h1>SisengAI Chatbot — Admin</h1>
<p>Create a bot, then paste the widget script into the client's site.</p>
<label>Bot ID (slug)</label><input id="bid" placeholder="my-client">
<label>Bot name</label><input id="name" placeholder="ACME Support">
<label>URLs to ingest (one per line)</label><textarea id="urls" rows="4" placeholder="https://client.com&#10;https://client.com/faq"></textarea>
<label>System prompt</label><textarea id="prompt" rows="2">You are a helpful customer-service assistant.</textarea>
<label>Brand color</label><input id="color" value="#D4720A">
<button onclick="create()">Create &amp; Ingest</button>
<pre id="out" style="white-space:pre-wrap;background:#161b22;padding:14px;border-radius:8px;margin-top:16px"></pre>
<script>
async function create(){
  var urls=document.getElementById('urls').value.split('\\n').map(s=>s.trim()).filter(Boolean);
  var body={bot_id:document.getElementById('bid').value,name:document.getElementById('name').value,urls:urls,system_prompt:document.getElementById('prompt').value,brand_color:document.getElementById('color').value};
  var r=await fetch('/ingest',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
  var j=await r.json();
  var bid=body.bot_id;
  document.getElementById('out').textContent = JSON.stringify(j,null,2)+"\\n\\nWIDGET SNIPPET (paste in client <head>):\\n<script src=\\"/widget/"+bid+".js\\"><\\/script>";
}
</script></body></html>"""


def main():
    if not HAS_FASTAPI:
        print("Missing dependencies. Run:  uv add fastapi uvicorn pydantic scikit-learn beautifulsoup4 lxml requests")
        raise SystemExit(1)
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8000)
    args = ap.parse_args()
    print(f"SisengAI Chatbot on http://{args.host}:{args.port}  (model={MODEL}, key={'yes' if API_KEY else 'NO'})")
    uvicorn.run(create_app(), host=args.host, port=args.port)


if __name__ == "__main__":
    main()
