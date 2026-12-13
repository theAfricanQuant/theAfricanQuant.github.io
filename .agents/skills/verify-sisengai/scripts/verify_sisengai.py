#!/usr/bin/env python3
"""Deterministic verification CLI for the SisengAI Quarto website.

Subcommands:
  doctor      Check local prerequisites (Quarto, theme sources, Python, loopback HTTP, _site, Orca).
  preview     Serve the rendered _site directory on a local HTTP port cleanly.
  screenshot  Capture a live PNG screenshot of a served route using Orca headless browser.
  check       Run static link/asset/fragment/theme checks plus live Orca browser console & link checks.
"""

from __future__ import annotations

import argparse
from collections import Counter
import http.server
import json
import pathlib
import re
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import uuid
from html.parser import HTMLParser
from typing import Any
from urllib.error import HTTPError
from urllib.parse import unquote, urljoin, urlparse, urlsplit
from urllib.request import Request, urlopen

REQUIRED_SITE_FILES = [
    "index.html",
    "services.html",
    "freebies.html",
    "free-website-brief.html",
    "free-job-studio.html",
    "contact.html",
    "blog/index.html",
    "resume/index.html",
    "resume/RickyMacharm_CV_2026.pdf",
    "privacy.html",
    "about.html",
    "404.html",
    "search.json",
    "sitemap.xml",
]

DEFAULT_ROUTES = [
    "/",
    "/services.html",
    "/freebies.html",
    "/free-website-brief.html",
    "/free-job-studio.html",
    "/contact.html",
    "/blog/index.html",
    "/resume/index.html",
    "/privacy.html",
    "/about.html",
]

CONTAMINATED_SITE_DIRS = (".venv", "venv", ".quarto")

BUILTIN_QUARTO_THEMES = {
    "default",
    "none",
    "pandoc",
    "brand",
    "cerulean",
    "cosmo",
    "cyborg",
    "darkly",
    "flatly",
    "journal",
    "litera",
    "lumen",
    "lux",
    "materia",
    "minty",
    "morph",
    "pulse",
    "quartz",
    "sandstone",
    "simplex",
    "sketchy",
    "slate",
    "solar",
    "spacelab",
    "superhero",
    "united",
    "vapor",
    "yeti",
    "zephyr",
}

INIT_PATH = "/__siseng_verify_init__"

# Read-only in-memory instrumentation injected ONLY during `check` HTTP responses
# before any page <script> so runtime console errors, uncaught exceptions,
# rejected promises, and failed resource loads are deterministically observable
# via `orca eval`. Never mutates _site on disk.
ERROR_COLLECTOR_SHIM = """<script data-siseng-verify="error-collector">(function(){
  if (window.__sisengVerifyInstalled) return;
  window.__sisengVerifyInstalled = true;
  const errs = window.__sisengVerifyErrors = [];
  const serialize = (a) => {
    if (typeof a === "string") return a;
    if (a instanceof Error) return a.stack || a.message || String(a);
    try { return JSON.stringify(a); } catch (_) { return String(a); }
  };
  const origErr = console.error;
  console.error = function(...args) {
    errs.push({kind: "console.error", message: args.map(serialize).join(" ")});
    return origErr.apply(this, args);
  };
  window.addEventListener("error", function(ev) {
    if (ev.target && ev.target !== window && (ev.target.src || ev.target.href)) {
      errs.push({
        kind: "resource",
        tag: ev.target.tagName || "UNKNOWN",
        url: ev.target.src || ev.target.href
      });
    } else {
      errs.push({
        kind: "pageerror",
        message: ev.message || String(ev.error || "Unknown error"),
        source: ev.filename || "",
        line: ev.lineno || 0
      });
    }
  }, true);
  window.addEventListener("unhandledrejection", function(ev) {
    const r = ev.reason;
    errs.push({
      kind: "unhandledrejection",
      message: (r && (r.stack || r.message)) ? (r.stack || r.message) : String(r)
    });
  });
})();</script>"""


class TerminationSignal(BaseException):
    """Raised on SIGTERM so `with` and `finally` blocks always tear down tabs and servers."""


class TabCleanupError(RuntimeError):
    """Raised when an Orca headless tab created by this CLI cannot be closed."""


def _strip_yaml_comment(line: str) -> str:
    in_single = False
    in_double = False
    for idx, ch in enumerate(line):
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif ch == "#" and not in_single and not in_double:
            return line[:idx]
    return line


def _unquote_yaml_scalar(value: str) -> str:
    val = value.strip()
    if len(val) >= 2 and ((val[0] == val[-1] == '"') or (val[0] == val[-1] == "'")):
        return val[1:-1].strip()
    return val


def _parse_yaml_inline_list(value: str) -> list[str]:
    stripped = value.strip()
    if stripped.startswith("[") and stripped.endswith("]"):
        inner = stripped[1:-1].strip()
        if not inner:
            return []
        return [_unquote_yaml_scalar(item) for item in inner.split(",") if _unquote_yaml_scalar(item)]
    scalar = _unquote_yaml_scalar(stripped)
    return [scalar] if scalar else []


def parse_quarto_config(repo_root: pathlib.Path) -> dict[str, Any]:
    """Extract site-url, configured local theme/CSS files, and HTML include files from _quarto.yml."""
    quarto_yml = repo_root / "_quarto.yml"
    result: dict[str, Any] = {
        "site_url": None,
        "theme_entries": [],
        "theme_files": [],
        "include_files": [],
    }
    if not quarto_yml.is_file():
        return result

    lines = quarto_yml.read_text(encoding="utf-8", errors="replace").splitlines()
    theme_entries: list[str] = []
    css_entries: list[str] = []
    include_entries: list[str] = []

    active_section: str | None = None
    active_indent = -1

    for raw_line in lines:
        cleaned = _strip_yaml_comment(raw_line).rstrip()
        if not cleaned.strip():
            continue
        indent = len(cleaned) - len(cleaned.lstrip(" "))
        stripped = cleaned.strip()

        if active_section is not None and indent <= active_indent:
            active_section = None
            active_indent = -1

        # Top/nested site-url
        m_site = re.match(r"^site-url\s*:\s*(.+)$", stripped)
        if m_site and result["site_url"] is None:
            result["site_url"] = _unquote_yaml_scalar(m_site.group(1))
            continue

        # Capture items under theme:, css:, include-* blocks
        if active_section == "theme":
            if stripped.startswith("- "):
                theme_entries.extend(_parse_yaml_inline_list(stripped[2:]))
                continue
            m_sub = re.match(r"^[A-Za-z0-9_-]+\s*:\s*(.*)$", stripped)
            if m_sub:
                val = m_sub.group(1).strip()
                if val:
                    theme_entries.extend(_parse_yaml_inline_list(val))
                continue

        if active_section == "css":
            if stripped.startswith("- "):
                css_entries.extend(_parse_yaml_inline_list(stripped[2:]))
                continue

        if active_section == "include":
            if stripped.startswith("- "):
                item = _unquote_yaml_scalar(stripped[2:])
                if item and not item.startswith("text:"):
                    include_entries.append(item)
                continue
            m_file = re.match(r"^file\s*:\s*(.+)$", stripped)
            if m_file:
                include_entries.append(_unquote_yaml_scalar(m_file.group(1)))
                continue

        m_theme = re.match(r"^theme\s*:\s*(.*)$", stripped)
        if m_theme:
            val = m_theme.group(1).strip()
            if val:
                theme_entries.extend(_parse_yaml_inline_list(val))
            else:
                active_section = "theme"
                active_indent = indent
            continue

        m_css = re.match(r"^css\s*:\s*(.*)$", stripped)
        if m_css:
            val = m_css.group(1).strip()
            if val:
                css_entries.extend(_parse_yaml_inline_list(val))
            else:
                active_section = "css"
                active_indent = indent
            continue

        m_inc = re.match(r"^include-(?:in-header|before-body|after-body)\s*:\s*(.*)$", stripped)
        if m_inc:
            val = m_inc.group(1).strip()
            if val:
                include_entries.extend(_parse_yaml_inline_list(val))
            else:
                active_section = "include"
                active_indent = indent
            continue

    def _is_local_theme_file(entry: str) -> bool:
        low = entry.lower()
        if low in BUILTIN_QUARTO_THEMES:
            return False
        if low.startswith(("http://", "https://", "//")):
            return False
        return ("/" in entry) or ("\\" in entry) or low.endswith((".scss", ".sass", ".css"))

    local_themes: list[str] = []
    for entry in theme_entries:
        if _is_local_theme_file(entry) and entry not in local_themes:
            local_themes.append(entry)
    for entry in css_entries:
        if not entry.lower().startswith(("http://", "https://", "//")) and entry not in local_themes:
            local_themes.append(entry)

    local_includes: list[str] = []
    for entry in include_entries:
        if not entry.lower().startswith(("http://", "https://", "//")) and entry not in local_includes:
            local_includes.append(entry)

    result["theme_entries"] = theme_entries
    result["theme_files"] = local_themes
    result["include_files"] = local_includes
    return result


def validate_quarto_sources(repo_root: pathlib.Path) -> dict[str, Any]:
    """Verify every local theme/CSS/include file referenced in _quarto.yml exists on disk."""
    cfg = parse_quarto_config(repo_root)
    missing_themes: list[str] = []
    missing_includes: list[str] = []
    for rel in cfg["theme_files"]:
        if not (repo_root / rel).is_file():
            missing_themes.append(rel)
    for rel in cfg["include_files"]:
        if not (repo_root / rel).is_file():
            missing_includes.append(rel)
    return {
        "site_url": cfg["site_url"],
        "theme_files": cfg["theme_files"],
        "include_files": cfg["include_files"],
        "missing_theme_files": missing_themes,
        "missing_include_files": missing_includes,
        "ok": not missing_themes and not missing_includes,
    }


def same_origin_hosts_from_site_url(site_url: str | None) -> set[str]:
    if not site_url:
        return set()
    parsed = urlparse(site_url.strip())
    host = (parsed.hostname or "").lower()
    if not host:
        return set()
    hosts = {host}
    if host.startswith("www.") and len(host) > 4:
        hosts.add(host[4:])
    return hosts


def _scan_html_insertion_offset(html_text: str) -> int:
    """Scan HTML outside comments/raw-text blocks to find earliest valid insertion offset before any <script>."""
    n = len(html_text)
    i = 0
    first_script = n
    doctype_end: int | None = None
    html_end: int | None = None
    head_end: int | None = None

    while i < n:
        lt = html_text.find("<", i)
        if lt == -1:
            break

        # Skip HTML comments: <!-- ... -->
        if html_text.startswith("<!--", lt):
            end_comment = html_text.find("-->", lt + 4)
            i = n if end_comment == -1 else end_comment + 3
            continue

        # Skip CDATA / processing instructions
        if html_text.startswith("<![CDATA[", lt):
            end_cdata = html_text.find("]]>", lt + 9)
            i = n if end_cdata == -1 else end_cdata + 3
            continue
        if html_text.startswith("<?", lt):
            end_pi = html_text.find("?>", lt + 2)
            i = n if end_pi == -1 else end_pi + 2
            continue

        # Find real tag end respecting single/double-quoted attribute values
        j = lt + 1
        in_quote: str | None = None
        while j < n:
            ch = html_text[j]
            if in_quote:
                if ch == in_quote:
                    in_quote = None
            else:
                if ch in ("'", '"'):
                    in_quote = ch
                elif ch == ">":
                    break
            j += 1
        if j >= n:
            break
        tag_end = j + 1
        tag_inner = html_text[lt + 1 : j].strip()
        low_inner = tag_inner.lower()

        if low_inner.startswith("!doctype"):
            if doctype_end is None:
                doctype_end = tag_end
            i = tag_end
            continue

        # Extract tag name (skip closing tags)
        if not tag_inner or tag_inner.startswith("/") or tag_inner.startswith("!"):
            i = tag_end
            continue

        m_name = re.match(r"^([a-zA-Z][a-zA-Z0-9:-]*)", tag_inner)
        if not m_name:
            i = tag_end
            continue
        tag_name = m_name.group(1).lower()

        if tag_name == "script":
            first_script = lt
            break
        if tag_name == "html" and html_end is None:
            html_end = tag_end
        elif tag_name == "head" and head_end is None:
            head_end = tag_end
        elif tag_name in ("style", "title", "textarea", "xmp"):
            close_m = re.search(rf"</{tag_name}\b[^>]*>", html_text[tag_end:], flags=re.IGNORECASE)
            i = n if not close_m else tag_end + close_m.end()
            continue

        i = tag_end

    for candidate in (head_end, html_end, doctype_end):
        if candidate is not None and candidate <= first_script:
            return candidate
    return 0


def inject_error_shim_into_html(html_text: str) -> str:
    """Inject ERROR_COLLECTOR_SHIM at the earliest valid HTML location outside comments and before any <script>."""
    pos = _scan_html_insertion_offset(html_text)
    return html_text[:pos] + ERROR_COLLECTOR_SHIM + html_text[pos:]


def parse_srcset(srcset_value: str) -> list[str]:
    """Extract candidate URLs from an HTML srcset attribute."""
    urls: list[str] = []
    # Split candidates on commas followed by optional whitespace and a non-whitespace URL token.
    # Handles standard `url 1x, url2 480w` and whitespace-separated descriptors.
    text = srcset_value.strip()
    if not text:
        return urls
    i = 0
    n = len(text)
    while i < n:
        while i < n and text[i] in " \t\r\n,":
            i += 1
        if i >= n:
            break
        start = i
        while i < n and text[i] not in " \t\r\n":
            i += 1
        candidate = text[start:i]
        if candidate.endswith(","):
            candidate = candidate.rstrip(",")
            if candidate:
                urls.append(candidate)
            continue
        if candidate:
            urls.append(candidate)
        # Skip descriptor tokens up to the next comma
        in_parens = False
        while i < n:
            ch = text[i]
            if ch == "(":
                in_parens = True
            elif ch == ")":
                in_parens = False
            elif ch == "," and not in_parens:
                i += 1
                break
            i += 1
    return urls


def find_repo_root(explicit_root: str | None = None) -> pathlib.Path:
    if explicit_root:
        return pathlib.Path(explicit_root).resolve()
    cwd = pathlib.Path.cwd().resolve()
    for candidate in (cwd, *cwd.parents):
        if (candidate / "_quarto.yml").is_file():
            return candidate
    # Fall back to script location: .agents/skills/verify-sisengai/scripts/verify_sisengai.py
    script_root = pathlib.Path(__file__).resolve().parents[4]
    if (script_root / "_quarto.yml").is_file():
        return script_root
    return cwd


def run_cmd(
    args: list[str],
    *,
    cwd: pathlib.Path | None = None,
    timeout: int = 120,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        args,
        cwd=str(cwd) if cwd else None,
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def parse_orca_json(proc: subprocess.CompletedProcess[str], context: str) -> dict[str, Any]:
    raw = (proc.stdout or "").strip()
    if proc.returncode != 0:
        detail = raw or (proc.stderr or "").strip() or f"exit code {proc.returncode}"
        raise RuntimeError(f"orca {context} failed: {detail}")
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"orca {context} returned non-JSON output: {raw[:300]}") from exc
    if not payload.get("ok", False):
        raise RuntimeError(f"orca {context} reported ok=false: {payload}")
    return payload


def extract_publish_quarto_version(repo_root: pathlib.Path) -> str | None:
    publish_yml = repo_root / ".github" / "workflows" / "publish.yml"
    if not publish_yml.is_file():
        return None
    text = publish_yml.read_text(encoding="utf-8", errors="replace")
    match = re.search(r"version:\s*['\"]?([0-9]+\.[0-9]+\.[0-9]+)['\"]?", text)
    return match.group(1) if match else None


def render_site(repo_root: pathlib.Path) -> None:
    quarto_bin = shutil.which("quarto")
    if not quarto_bin:
        raise RuntimeError("quarto binary not found in PATH; cannot render site.")
    src_check = validate_quarto_sources(repo_root)
    if not src_check["ok"]:
        missing = src_check["missing_theme_files"] + src_check["missing_include_files"]
        raise RuntimeError(f"Configured Quarto theme/include file(s) missing: {', '.join(missing)}")
    proc = run_cmd([quarto_bin, "render"], cwd=repo_root, timeout=300)
    combined = (proc.stdout or "") + "\n" + (proc.stderr or "")
    if proc.returncode != 0:
        raise RuntimeError(f"quarto render failed (exit {proc.returncode}):\n{combined}")
    if "Theme file not found" in combined:
        raise RuntimeError(f"quarto render reported missing theme file:\n{combined}")


def ensure_site_built(repo_root: pathlib.Path, *, force_render: bool = False) -> pathlib.Path:
    site_dir = repo_root / "_site"
    if force_render or not (site_dir / "index.html").is_file():
        render_site(repo_root)
    if not (site_dir / "index.html").is_file():
        raise RuntimeError(f"Rendered site missing {site_dir / 'index.html'}")
    return site_dir


class SiteHTTPServer:
    """Thread-backed local HTTP server for _site with directory redirects, status logging, and optional shim."""

    def __init__(
        self,
        site_dir: pathlib.Path,
        *,
        host: str = "127.0.0.1",
        port: int = 0,
        inject_error_shim: bool = False,
        quiet: bool = True,
    ) -> None:
        self.site_dir = site_dir.resolve()
        self.host = host
        self.requested_port = port
        self.inject_error_shim = inject_error_shim
        self.quiet = quiet
        self.not_founds: list[str] = []
        self.request_log: list[dict[str, Any]] = []
        self._lock = threading.Lock()
        self._httpd: http.server.ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def port(self) -> int:
        if self._httpd is None:
            raise RuntimeError("Server is not started")
        return int(self._httpd.server_address[1])

    @property
    def base_url(self) -> str:
        return f"http://{self.host}:{self.port}"

    def begin_route(self) -> None:
        with self._lock:
            self.not_founds.clear()
            self.request_log.clear()

    def get_not_founds(self) -> list[str]:
        with self._lock:
            return list(self.not_founds)

    def get_request_log(self) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(item) for item in self.request_log]

    def _record_response(self, method: str, raw_path: str, status: int, location: str | None = None) -> None:
        split = urlsplit(raw_path)
        if split.path == INIT_PATH or split.path.startswith(INIT_PATH + "/"):
            return
        with self._lock:
            self.request_log.append(
                {
                    "method": method,
                    "path": split.path,
                    "raw_path": raw_path,
                    "status": int(status),
                    "location": location,
                }
            )
            if int(status) == 404:
                self.not_founds.append(raw_path)

    def start(self) -> "SiteHTTPServer":
        owner = self

        class VerifyHandler(http.server.SimpleHTTPRequestHandler):
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                self._response_logged = False
                super().__init__(*args, directory=str(owner.site_dir), **kwargs)

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                if not owner.quiet:
                    super().log_message(format, *args)

            def _log_once(self, status: int, location: str | None = None) -> None:
                if not self._response_logged:
                    self._response_logged = True
                    owner._record_response(self.command, self.path, status, location)

            def send_error(
                self, code: int, message: str | None = None, explain: str | None = None
            ) -> None:
                self._log_once(code)
                super().send_error(code, message, explain)

            def send_response(self, code: int, message: str | None = None) -> None:
                self._log_once(code)
                super().send_response(code, message)

            def _serve_init_page(self) -> None:
                body = b"<!doctype html><html><head><title>verify-init</title></head><body></body></html>"
                self._response_logged = True  # Intentionally omit init endpoint from route logs
                super().send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(body)

            def do_HEAD(self) -> None:  # noqa: N802
                self._response_logged = False
                split = urlsplit(self.path)
                if split.path == INIT_PATH or split.path.startswith(INIT_PATH + "/"):
                    self._serve_init_page()
                    return
                translated = pathlib.Path(self.translate_path(self.path))
                if translated.is_dir() and not split.path.endswith("/"):
                    loc = split.path + "/" + (f"?{split.query}" if split.query else "")
                    self._log_once(301, loc)
                    super().send_response(301)
                    self.send_header("Location", loc)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                super().do_HEAD()

            def do_GET(self) -> None:  # noqa: N802
                self._response_logged = False
                split = urlsplit(self.path)
                if split.path == INIT_PATH or split.path.startswith(INIT_PATH + "/"):
                    self._serve_init_page()
                    return

                translated = pathlib.Path(self.translate_path(self.path))
                if translated.is_dir() and not split.path.endswith("/"):
                    loc = split.path + "/" + (f"?{split.query}" if split.query else "")
                    self._log_once(301, loc)
                    super().send_response(301)
                    self.send_header("Location", loc)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return

                if owner.inject_error_shim:
                    target = translated / "index.html" if translated.is_dir() else translated
                    if target.is_file() and target.suffix.lower() in (".html", ".htm"):
                        html_text = target.read_text(encoding="utf-8", errors="replace")
                        body = inject_error_shim_into_html(html_text).encode("utf-8")
                        self._log_once(200)
                        super().send_response(200)
                        self.send_header("Content-Type", "text/html; charset=utf-8")
                        self.send_header("Content-Length", str(len(body)))
                        self.send_header("Cache-Control", "no-store")
                        self.end_headers()
                        self.wfile.write(body)
                        return
                super().do_GET()

        class ReusableThreadingHTTPServer(http.server.ThreadingHTTPServer):
            allow_reuse_address = True
            daemon_threads = True

            def handle_error(self, request: Any, client_address: Any) -> None:
                exc_type, _, _ = sys.exc_info()
                if exc_type in (BrokenPipeError, ConnectionResetError):
                    return
                super().handle_error(request, client_address)

        self._httpd = ReusableThreadingHTTPServer((self.host, self.requested_port), VerifyHandler)
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        if self._httpd is not None:
            self._httpd.shutdown()
            self._httpd.server_close()
            self._httpd = None
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None

    def __enter__(self) -> "SiteHTTPServer":
        return self.start()

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.stop()


def resolve_main_doc_status(
    request_log: list[dict[str, Any]],
    requested_route: str,
) -> tuple[int, str, list[dict[str, Any]]]:
    """Trace the main-document navigation from requested_route through local redirects."""
    current = urlsplit(requested_route).path or "/"
    hops: list[dict[str, Any]] = []
    search_start = 0

    for _ in range(10):
        found_idx = -1
        found_entry: dict[str, Any] | None = None
        for idx in range(search_start, len(request_log)):
            entry = request_log[idx]
            if entry.get("method") == "GET" and entry.get("path") == current:
                found_idx = idx
                found_entry = entry
                break
        if found_entry is None:
            return 0, current, hops
        hops.append(found_entry)
        search_start = found_idx + 1
        status = int(found_entry.get("status") or 0)
        location = found_entry.get("location")
        if status in (301, 302, 303, 307, 308) and location:
            current = urlsplit(urljoin(current, str(location))).path or "/"
            continue
        return status, current, hops

    return 0, current, hops


def _normalize_error_signature(message: str) -> str:
    first_line = (message or "").strip().splitlines()[0] if (message or "").strip() else ""
    first_line = re.sub(r"^Uncaught\s+", "", first_line, flags=re.IGNORECASE)
    return re.sub(r"\s+", " ", first_line).strip().lower()


def merge_and_deduplicate_errors(
    shim_errors: list[dict[str, Any]],
    native_errors: list[Any],
    native_console: list[Any],
) -> list[dict[str, Any]]:
    """Preserve all shim events and deduplicate only matching native copies of the same kind & count."""
    merged: list[dict[str, Any]] = list(shim_errors)

    # Track counts of shim events by compatible native channel + normalized signature
    # so e.g. console.error("Error: x") and throw new Error("x") never collapse into one,
    # and duplicate occurrences of the same error are preserved accurately.
    console_shim_counts: Counter[str] = Counter()
    pageerror_shim_counts: Counter[str] = Counter()

    for err in shim_errors:
        kind = str(err.get("kind") or "").lower()
        msg = str(err.get("message") or err.get("url") or err)
        sig = _normalize_error_signature(msg)
        if not sig:
            continue
        if kind == "console.error":
            console_shim_counts[sig] += 1
        elif kind in ("pageerror", "unhandledrejection"):
            pageerror_shim_counts[sig] += 1

    for item in native_errors:
        if isinstance(item, dict):
            msg = str(item.get("text") or item.get("message") or item)
        else:
            msg = str(item)
        sig = _normalize_error_signature(msg)
        if sig and pageerror_shim_counts[sig] > 0:
            pageerror_shim_counts[sig] -= 1
            continue
        merged.append({"kind": "orca.error", "message": msg})

    for item in native_console:
        if not isinstance(item, dict):
            continue
        if str(item.get("type", "")).lower() != "error":
            continue
        msg = str(item.get("text") or item.get("message") or item)
        sig = _normalize_error_signature(msg)
        if sig and console_shim_counts[sig] > 0:
            console_shim_counts[sig] -= 1
            continue
        merged.append({"kind": "orca.console.error", "message": msg})

    return merged


class OrcaHeadlessTab:
    """Context manager owning one Orca headless browser tab with signal-safe creation and verified teardown."""

    def __init__(
        self,
        server_base_url: str,
        *,
        orca_bin: str | None = None,
        close_retries: int = 3,
    ) -> None:
        self.server_base_url = server_base_url.rstrip("/")
        self.session_token = uuid.uuid4().hex
        self.init_url = f"{self.server_base_url}{INIT_PATH}/{self.session_token}"
        self.orca_bin = orca_bin or shutil.which("orca")
        self.close_retries = max(1, close_retries)
        self.page_id: str | None = None

    def _run(self, subargs: list[str], *, timeout: int = 45) -> dict[str, Any]:
        if not self.orca_bin:
            raise RuntimeError("orca binary not found in PATH")
        proc = run_cmd([self.orca_bin, *subargs, "--json"], timeout=timeout)
        return parse_orca_json(proc, " ".join(subargs[:2]))

    def _list_tabs(self) -> tuple[list[dict[str, Any]] | None, str | None]:
        """Query Orca tab inventory. Distinguishes failure (None, err) from confirmed empty ([], None)."""
        if not self.orca_bin:
            return None, "orca binary not found in PATH"
        try:
            proc = run_cmd([self.orca_bin, "tab", "list", "--json"], timeout=15)
            payload = parse_orca_json(proc, "tab list")
            tabs = (payload.get("result") or {}).get("tabs")
            if not isinstance(tabs, list):
                return None, f"orca tab list missing tabs array: {payload}"
            return [t for t in tabs if isinstance(t, dict)], None
        except Exception as exc:
            return None, str(exc)

    def _matches_init_url(self, url: str) -> bool:
        """Return True only when url matches this run's exact init authority and marker path."""
        parts = urlsplit(url or "")
        expected = urlsplit(self.init_url)
        return (
            _authority_tuple(url or "") == _authority_tuple(self.init_url)
            and parts.path == expected.path
            and not parts.query
            and not parts.fragment
        )

    def _find_owned_tab_ids(self) -> tuple[list[str], bool, str | None]:
        """Identify currently open Orca tabs owned strictly by exact page_id or exact init URL.

        Never matches unrelated about:blank tabs, off-path query strings, or other hosts/ports.
        Returns (owned_ids, inventory_ok, inventory_error).
        """
        tabs, inv_err = self._list_tabs()
        owned: list[str] = []
        seen: set[str] = set()

        def _add(tid: str | None) -> None:
            if tid and tid not in seen:
                seen.add(tid)
                owned.append(tid)

        if tabs is None:
            # Inventory failed; still return known authoritative page_id so close() attempts it.
            if self.page_id:
                _add(self.page_id)
            return owned, False, inv_err

        open_by_id = {
            str(t.get("browserPageId") or t.get("pageId") or t.get("id") or ""): t for t in tabs
        }
        if self.page_id and self.page_id in open_by_id:
            _add(self.page_id)

        for tid, tab in open_by_id.items():
            if not tid:
                continue
            url = str(tab.get("url") or "")
            if self._matches_init_url(url):
                _add(tid)

        return owned, True, None

    def open(self) -> "OrcaHeadlessTab":
        if not self.orca_bin:
            raise RuntimeError("orca binary not found in PATH")

        # Start in its own session so a SIGINT sent to the terminal process group does not
        # kill `orca tab create` mid-RPC before we can learn/reconcile the created tab ID.
        proc = subprocess.Popen(
            [self.orca_bin, "tab", "create", "--headless", "--url", self.init_url, "--json"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
        try:
            stdout, stderr = proc.communicate(timeout=45)
            completed = subprocess.CompletedProcess(proc.args, proc.returncode, stdout, stderr)
            payload = parse_orca_json(completed, "tab create")
            result = payload.get("result") or {}
            page_id = result.get("browserPageId") or result.get("pageId") or result.get("id")
            if not page_id:
                raise RuntimeError(f"orca tab create did not return browserPageId: {payload}")
            self.page_id = str(page_id)
            # Prime native console/error listeners on the blank init page BEFORE route 1 navigation.
            self.clear_native_diagnostics()
            return self
        except BaseException as exc:
            # Guard the entire acquisition lifecycle: subprocess, JSON validation, page_id, and listener priming.
            prev_int = signal.getsignal(signal.SIGINT)
            prev_term = signal.getsignal(signal.SIGTERM)
            cleanup_err: Exception | None = None
            try:
                signal.signal(signal.SIGINT, signal.SIG_IGN)
                signal.signal(signal.SIGTERM, signal.SIG_IGN)
                if proc.poll() is None:
                    try:
                        stdout_late, _ = proc.communicate(timeout=4)
                        if proc.returncode == 0 and stdout_late:
                            data = json.loads(stdout_late)
                            res = data.get("result") or {}
                            pid = res.get("browserPageId") or res.get("pageId") or res.get("id")
                            if pid:
                                self.page_id = str(pid)
                    except Exception:
                        try:
                            proc.terminate()
                            proc.wait(timeout=2)
                        except Exception:
                            try:
                                proc.kill()
                            except Exception:
                                pass
                try:
                    self.close()
                except Exception as c_exc:
                    cleanup_err = c_exc
            finally:
                signal.signal(signal.SIGINT, prev_int)
                signal.signal(signal.SIGTERM, prev_term)

            if cleanup_err is not None:
                if isinstance(exc, (KeyboardInterrupt, TerminationSignal)):
                    print(f"ERROR: Tab reconciliation failed during cancellation: {cleanup_err}", file=sys.stderr)
                    raise
                raise RuntimeError(f"{exc} (additionally, tab cleanup failed: {cleanup_err})") from exc
            raise

    def clear_native_diagnostics(self) -> None:
        if not self.page_id:
            return
        for cmd in ("console --clear", "errors --clear"):
            try:
                self.exec_cmd(cmd)
            except Exception:
                # Fallback to querying base command to ensure listeners attach
                base = cmd.split()[0]
                try:
                    self.exec_cmd(base)
                except Exception:
                    pass

    def goto(self, url: str) -> None:
        if not self.page_id:
            raise RuntimeError("Orca tab is not open")
        self._run(["goto", "--page", self.page_id, "--url", url])

    def eval_json(self, expression: str) -> Any:
        if not self.page_id:
            raise RuntimeError("Orca tab is not open")
        payload = self._run(["eval", "--page", self.page_id, "--expression", expression])
        raw = (payload.get("result") or {}).get("result")
        if isinstance(raw, str):
            try:
                return json.loads(raw)
            except json.JSONDecodeError:
                return raw
        return raw

    def exec_cmd(self, command: str) -> dict[str, Any]:
        if not self.page_id:
            raise RuntimeError("Orca tab is not open")
        payload = self._run(["exec", "--page", self.page_id, "--command", command])
        return payload.get("result") or {}

    def wait_ready(self, *, wait_ms: int = 900, timeout_s: float = 15.0) -> None:
        deadline = time.monotonic() + timeout_s
        last_ready: Any = None
        ready = False
        while time.monotonic() < deadline:
            state = self.eval_json(
                "JSON.stringify({ready: document.readyState, bodyLen: document.body ? document.body.innerText.length : 0})"
            )
            if isinstance(state, dict):
                last_ready = state.get("ready")
                if last_ready == "complete":
                    ready = True
                    break
            time.sleep(0.15)
        if not ready:
            raise RuntimeError(
                f"Page readiness timed out after {timeout_s:.1f}s (last document.readyState={last_ready!r})"
            )
        if wait_ms > 0:
            time.sleep(wait_ms / 1000.0)

    def screenshot_png(self) -> pathlib.Path:
        if not self.page_id:
            raise RuntimeError("Orca tab is not open")
        payload = self._run(["screenshot", "--page", self.page_id, "--format", "png"])
        path_str = (payload.get("result") or {}).get("path")
        if not path_str:
            raise RuntimeError(f"orca screenshot did not return path: {payload}")
        return pathlib.Path(path_str)

    def _close_tab_ids(self, tab_ids: list[str], last_errors: dict[str, str]) -> None:
        assert self.orca_bin is not None
        for tid in tab_ids:
            closed_ok = False
            for attempt in range(self.close_retries):
                try:
                    proc = run_cmd(
                        [self.orca_bin, "tab", "close", "--page", tid, "--json"],
                        timeout=15,
                    )
                    payload = parse_orca_json(proc, "tab close")
                    if (payload.get("result") or {}).get("closed") is True:
                        closed_ok = True
                        break
                    last_errors[tid] = f"close returned {payload}"
                except Exception as exc:
                    last_errors[tid] = str(exc)
                # Only treat tab as already gone if inventory lookup actually succeeded
                still_open, inv_ok, _inv_err = self._find_owned_tab_ids()
                if inv_ok and tid not in still_open:
                    closed_ok = True
                    break
                time.sleep(0.25 * (attempt + 1))
            if not closed_ok:
                last_errors.setdefault(tid, "tab close did not confirm closed=true")

    def close(self) -> None:
        if not self.orca_bin:
            return
        prev_int = signal.getsignal(signal.SIGINT)
        prev_term = signal.getsignal(signal.SIGTERM)
        try:
            signal.signal(signal.SIGINT, signal.SIG_IGN)
            signal.signal(signal.SIGTERM, signal.SIG_IGN)

            last_errors: dict[str, str] = {}
            owned_ids, inv_ok, inv_err = self._find_owned_tab_ids()
            # Always attempt to close known authoritative page_id even if inventory failed
            if self.page_id and self.page_id not in owned_ids:
                owned_ids.insert(0, self.page_id)

            if owned_ids:
                self._close_tab_ids(owned_ids, last_errors)

            # Bounded authoritative verification against live tab inventory
            remaining: list[str] = []
            verify_ok = False
            verify_err: str | None = inv_err
            for attempt in range(self.close_retries):
                remaining, inv_ok, verify_err = self._find_owned_tab_ids()
                if inv_ok and not remaining:
                    verify_ok = True
                    break
                if inv_ok and remaining:
                    self._close_tab_ids(remaining, last_errors)
                if attempt + 1 < self.close_retries:
                    time.sleep(0.25 * (attempt + 1))

            if not verify_ok:
                if not inv_ok:
                    raise TabCleanupError(
                        f"Could not verify Orca tab teardown (tab list failed: {verify_err})"
                    )
                detail = "; ".join(f"{tid}: {last_errors.get(tid, 'still open')}" for tid in remaining)
                raise TabCleanupError(f"Orca tab(s) remained open after teardown ({detail})")

            self.page_id = None
        finally:
            signal.signal(signal.SIGINT, prev_int)
            signal.signal(signal.SIGTERM, prev_term)

    def __enter__(self) -> "OrcaHeadlessTab":
        return self.open()

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        try:
            self.close()
        except TabCleanupError:
            if exc_type is None:
                raise
            # Preserve original exception while still surfacing cleanup failure on stderr
            print("ERROR: Orca tab remained open after exception cleanup.", file=sys.stderr)


class _StaticLinkParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.refs: list[tuple[str, str, str]] = []
        self.ids: set[str] = set()
        self.base_href: str | None = None
        self.in_title = False
        self.title_parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        t = tag.lower()
        if t == "title":
            self.in_title = True
        if t == "base" and attr_map.get("href") and self.base_href is None:
            self.base_href = attr_map["href"].strip()
        if attr_map.get("id"):
            self.ids.add(attr_map["id"])
        if t == "a" and attr_map.get("name"):
            self.ids.add(attr_map["name"])
        if t in ("a", "link") and "href" in attr_map:
            self.refs.append((t, "href", attr_map["href"]))
        if t in ("img", "script", "iframe", "source") and "src" in attr_map:
            self.refs.append((t, "src", attr_map["src"]))
        if t in ("img", "source") and attr_map.get("srcset"):
            for candidate in parse_srcset(attr_map["srcset"]):
                self.refs.append((t, "srcset", candidate))

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() == "title":
            self.in_title = False

    def handle_data(self, data: str) -> None:
        if self.in_title:
            self.title_parts.append(data)

    @property
    def title(self) -> str:
        return "".join(self.title_parts).strip()


def _resolve_site_target(
    site_root: pathlib.Path,
    page_file: pathlib.Path,
    raw_ref: str,
    *,
    base_href: str | None,
    same_origin_hosts: set[str],
) -> tuple[pathlib.Path | None, str, str | None]:
    """Resolve an internal or same-origin URL reference to (target_path, fragment, error_reason).

    Returns (None, "", None) when the URL is external or non-navigable and should be skipped.
    """
    val = raw_ref.strip()
    if not val or val.startswith(("mailto:", "tel:", "javascript:", "data:", "blob:")):
        return None, "", None

    parsed = urlparse(val)
    if parsed.scheme in ("http", "https"):
        host = (parsed.hostname or "").lower()
        if host not in same_origin_hosts:
            return None, "", None
        path_part = unquote(parsed.path) or "/"
        fragment = unquote(parsed.fragment)
        target = (site_root / path_part.lstrip("/")).resolve()
    elif val.startswith("//"):
        parsed_proto = urlparse("https:" + val)
        host = (parsed_proto.hostname or "").lower()
        if host not in same_origin_hosts:
            return None, "", None
        path_part = unquote(parsed_proto.path) or "/"
        fragment = unquote(parsed_proto.fragment)
        target = (site_root / path_part.lstrip("/")).resolve()
    elif parsed.scheme:
        return None, "", None
    else:
        # Resolve relative, root-relative, query-only, and fragment-only references
        # through the effective document base URL (respecting <base href="...">).
        rel_page_url = "/" + page_file.relative_to(site_root).as_posix()
        page_url = "https://local.invalid" + rel_page_url
        doc_base = urljoin(page_url, base_href) if base_href else page_url
        resolved = urlparse(urljoin(doc_base, val))
        if (resolved.hostname or "").lower() not in ("local.invalid", *same_origin_hosts):
            return None, "", None
        fragment = unquote(resolved.fragment)
        path_part = unquote(resolved.path) or "/"
        target = (site_root / path_part.lstrip("/")).resolve()

    try:
        target.relative_to(site_root)
    except ValueError:
        return target, fragment, "escapes _site"

    if target.is_dir():
        target = target / "index.html"
    if not target.exists():
        return target, fragment, "missing file"
    return target, fragment, None


def run_static_site_audit(
    site_dir: pathlib.Path,
    *,
    repo_root: pathlib.Path | None = None,
) -> dict[str, Any]:
    site_root = site_dir.resolve()
    repo_dir = (repo_root or site_root.parent).resolve()

    source_validation = validate_quarto_sources(repo_dir)
    same_origin_hosts = same_origin_hosts_from_site_url(source_validation.get("site_url"))

    contaminated_paths = [
        name for name in CONTAMINATED_SITE_DIRS if (site_root / name).exists()
    ]

    missing_required: list[str] = []
    for rel in REQUIRED_SITE_FILES:
        if not (site_root / rel).is_file():
            missing_required.append(rel)

    html_files = sorted(
        p for p in site_root.rglob("*") if p.is_file() and p.suffix.lower() in (".html", ".htm")
    )
    empty_pages: list[str] = []
    missing_titles: list[str] = []
    broken_refs: list[dict[str, str]] = []
    broken_fragments: list[dict[str, str]] = []
    checked_ref_count = 0
    checked_fragment_count = 0

    parsed_pages: dict[pathlib.Path, _StaticLinkParser] = {}
    lazy_target_cache: dict[pathlib.Path, _StaticLinkParser] = {}
    for html_file in html_files:
        rel_page = html_file.relative_to(site_root).as_posix()
        text = html_file.read_text(encoding="utf-8", errors="replace")
        if len(text.strip()) < 100:
            empty_pages.append(rel_page)
        parser = _StaticLinkParser()
        parser.feed(text)
        parsed_pages[html_file.resolve()] = parser
        if not parser.title:
            missing_titles.append(rel_page)

    for html_file, parser in parsed_pages.items():
        rel_page = html_file.relative_to(site_root).as_posix()
        for tag, attr, raw in parser.refs:
            target, fragment, err_reason = _resolve_site_target(
                site_root,
                html_file,
                raw,
                base_href=parser.base_href,
                same_origin_hosts=same_origin_hosts,
            )
            if target is None and err_reason is None:
                continue
            checked_ref_count += 1
            if err_reason is not None:
                broken_refs.append(
                    {
                        "page": rel_page,
                        "tag": tag,
                        "attr": attr,
                        "href": raw,
                        "reason": err_reason,
                    }
                )
                continue

            if (
                target is not None
                and fragment
                and fragment.lower() != "top"
                and target.suffix.lower() in (".html", ".htm")
            ):
                checked_fragment_count += 1
                resolved_target = target.resolve()
                target_parser = parsed_pages.get(resolved_target) or lazy_target_cache.get(resolved_target)
                if target_parser is None and target.is_file():
                    tp = _StaticLinkParser()
                    tp.feed(target.read_text(encoding="utf-8", errors="replace"))
                    lazy_target_cache[resolved_target] = tp
                    target_parser = tp
                if target_parser is None or fragment not in target_parser.ids:
                    broken_fragments.append(
                        {
                            "page": rel_page,
                            "href": raw,
                            "target": target.relative_to(site_root).as_posix(),
                            "fragment": fragment,
                        }
                    )

    return {
        "html_files_checked": len(html_files),
        "internal_refs_checked": checked_ref_count,
        "fragments_checked": checked_fragment_count,
        "site_url": source_validation.get("site_url"),
        "missing_theme_files": source_validation["missing_theme_files"],
        "missing_include_files": source_validation["missing_include_files"],
        "contaminated_paths": contaminated_paths,
        "missing_required_files": missing_required,
        "empty_pages": empty_pages,
        "missing_titles": missing_titles,
        "broken_internal_refs": broken_refs,
        "broken_fragments": broken_fragments,
        "ok": (
            len(html_files) > 0
            and source_validation["ok"]
            and not contaminated_paths
            and not missing_required
            and not empty_pages
            and not missing_titles
            and not broken_refs
            and not broken_fragments
        ),
    }


def cmd_doctor(args: argparse.Namespace) -> int:
    repo_root = find_repo_root(args.root)
    checks: list[dict[str, Any]] = []

    def add(name: str, ok: bool, detail: str, *, warning: bool = False) -> None:
        checks.append({"name": name, "ok": ok, "warning": warning, "detail": detail})

    # 1. Repo root & _quarto.yml
    quarto_yml = repo_root / "_quarto.yml"
    add(
        "quarto_config",
        quarto_yml.is_file(),
        str(quarto_yml) if quarto_yml.is_file() else f"Missing _quarto.yml under {repo_root}",
    )

    # 2. Configured local theme/CSS & include files
    src_check = validate_quarto_sources(repo_root)
    if src_check["ok"]:
        add(
            "quarto_theme_sources",
            True,
            f"themes={src_check['theme_files']} includes={src_check['include_files']}",
        )
    else:
        missing = src_check["missing_theme_files"] + src_check["missing_include_files"]
        add(
            "quarto_theme_sources",
            False,
            f"Missing configured Quarto source file(s): {', '.join(missing)}",
        )

    # 3. Quarto CLI
    quarto_bin = shutil.which("quarto")
    if quarto_bin:
        proc = run_cmd([quarto_bin, "--version"], cwd=repo_root, timeout=15)
        qver = proc.stdout.strip() if proc.returncode == 0 else "unknown"
        ci_ver = extract_publish_quarto_version(repo_root)
        detail = f"{quarto_bin} ({qver})"
        warn = False
        if ci_ver and qver != ci_ver:
            detail += f" [note: publish.yml pins {ci_ver}]"
            warn = True
        add("quarto_cli", proc.returncode == 0, detail, warning=warn)
    else:
        add("quarto_cli", False, "quarto not found in PATH")

    # 4. Python 3 & loopback HTTP binding
    py_ok = sys.version_info >= (3, 10)
    add("python3", py_ok, f"{sys.executable} ({sys.version.split()[0]})")

    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind(("127.0.0.1", 0))
            ephemeral_port = s.getsockname()[1]
        add("loopback_http", True, f"127.0.0.1 ephemeral bind ok (tested port {ephemeral_port})")
    except OSError as exc:
        add("loopback_http", False, f"Cannot bind 127.0.0.1:0: {exc}")

    # 5. Rendered _site output (presence, completeness, no .venv contamination)
    site_dir = repo_root / "_site"
    if (site_dir / "index.html").is_file():
        contaminated = [d for d in CONTAMINATED_SITE_DIRS if (site_dir / d).exists()]
        missing = [f for f in REQUIRED_SITE_FILES if not (site_dir / f).is_file()]
        if contaminated:
            add(
                "rendered_site",
                False,
                f"Foreign directory copied into _site: {', '.join(contaminated)}. "
                "Remove _site and re-render with 'quarto render' or "
                "'UV_PROJECT_ENVIRONMENT=/tmp/sisengai-venv uv run quarto render'.",
            )
        elif missing:
            add(
                "rendered_site",
                False,
                f"_site exists but missing {len(missing)} required files: {', '.join(missing[:5])}",
            )
        else:
            html_count = len(list(site_dir.rglob("*.html")))
            add(
                "rendered_site",
                True,
                f"{site_dir} ({html_count} HTML files, all required outputs present)",
            )
    else:
        add("rendered_site", False, f"{site_dir / 'index.html'} missing — run 'quarto render' first")

    # 6. Orca headless browser runtime (skipped only under --static-only)
    if args.static_only:
        add("orca_runtime", True, "skipped (--static-only mode)", warning=True)
    else:
        orca_bin = shutil.which("orca")
        if not orca_bin:
            add("orca_runtime", False, "orca CLI not found in PATH (required for live headless browser checks)")
        else:
            proc = run_cmd([orca_bin, "status"], timeout=15)
            out = (proc.stdout or "") + "\n" + (proc.stderr or "")
            reachable = proc.returncode == 0 and "runtimeReachable: true" in out
            summary_line = ", ".join(
                line.strip()
                for line in out.splitlines()
                if line.strip().startswith(("runtimeState:", "runtimeReachable:", "runtimeConnectionState:"))
            )
            add(
                "orca_runtime",
                reachable,
                f"{orca_bin} ({summary_line or out.strip()[:120]})",
            )

    overall_ok = all(c["ok"] for c in checks)
    report = {"ok": overall_ok, "repo_root": str(repo_root), "checks": checks}

    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print(f"SisengAI verification doctor ({repo_root})")
        for c in checks:
            tag = "PASS" if c["ok"] else "FAIL"
            if c["ok"] and c["warning"]:
                tag = "WARN"
            print(f"  [{tag}] {c['name']}: {c['detail']}")
        print(f"Overall: {'OK' if overall_ok else 'FAILED'}")

    return 0 if overall_ok else 1


def cmd_preview(args: argparse.Namespace) -> int:
    repo_root = find_repo_root(args.root)
    site_dir = ensure_site_built(repo_root, force_render=args.render)

    with SiteHTTPServer(site_dir, host=args.host, port=args.port, quiet=args.quiet) as srv:
        url = f"{srv.base_url}/"
        if args.json:
            print(json.dumps({"ok": True, "url": url, "port": srv.port, "site_dir": str(site_dir)}), flush=True)
        else:
            print(f"READY {url} (serving {site_dir}; press Ctrl+C to stop)", flush=True)
        try:
            while True:
                time.sleep(0.25)
        except (KeyboardInterrupt, TerminationSignal):
            if not args.quiet and not args.json:
                print("Stopping preview server cleanly.", flush=True)
    return 0


def _authority_tuple(url: str) -> tuple[str, str, int | None]:
    parts = urlsplit(url or "")
    scheme = (parts.scheme or "").lower()
    host = (parts.hostname or "").lower()
    try:
        port = parts.port
    except ValueError:
        port = -1
    if port is None:
        if scheme == "http":
            port = 80
        elif scheme == "https":
            port = 443
    return scheme, host, port


def _canonical_local_url(base_url: str, path: str, query: str = "") -> str:
    norm_path = path or "/"
    return f"{base_url}{norm_path}" + (f"?{query}" if query else "")


def _validate_loaded_route(
    srv: SiteHTTPServer,
    requested_route: str,
    loaded_url: str,
) -> tuple[int, str, list[str]]:
    """Verify main-document HTTP 200 status and final local URL (scheme, host, port, path) after redirects."""
    errors: list[str] = []
    status, final_path, _hops = resolve_main_doc_status(srv.get_request_log(), requested_route)
    if status != 200:
        errors.append(f"Main document for {requested_route} returned HTTP {status} (expected 200)")

    parsed_loaded = urlsplit(loaded_url or "")
    if _authority_tuple(loaded_url or "") != _authority_tuple(srv.base_url):
        errors.append(f"Loaded URL {loaded_url!r} escaped local server {srv.base_url!r}")
    else:
        loaded_path = parsed_loaded.path or "/"
        acceptable = {final_path}
        if final_path.endswith("/"):
            acceptable.add(final_path + "index.html")
        elif final_path.endswith("/index.html"):
            acceptable.add(final_path[: -len("index.html")])
        if loaded_path not in acceptable:
            errors.append(
                f"Loaded URL path {loaded_path!r} did not match expected local path {final_path!r}"
            )
    return status, final_path, errors


def cmd_screenshot(args: argparse.Namespace) -> int:
    repo_root = find_repo_root(args.root)
    site_dir = ensure_site_built(repo_root, force_render=args.render)
    out_path = pathlib.Path(args.out).expanduser().resolve()
    out_path.parent.mkdir(parents=True, exist_ok=True)

    route = args.route if args.route.startswith("/") else f"/{args.route}"

    with SiteHTTPServer(site_dir, inject_error_shim=False, quiet=True) as srv:
        with OrcaHeadlessTab(srv.base_url) as tab:
            srv.begin_route()
            target_url = f"{srv.base_url}{route}"
            tab.goto(target_url)
            tab.wait_ready(wait_ms=args.wait_ms)

            if args.theme in ("light", "dark"):
                target_alt = "true" if args.theme == "dark" else "false"
                tab.eval_json(
                    f"(() => {{ if (window.quartoToggleColorScheme) {{ const isAlt = document.body.classList.contains('quarto-dark'); if (String(isAlt) !== '{target_alt}') window.quartoToggleColorScheme(); }} return document.body.className; }})()"
                )
                time.sleep(0.3)

            meta = tab.eval_json(
                "JSON.stringify({title: document.title, url: location.href, width: window.innerWidth, height: window.innerHeight})"
            )
            if not isinstance(meta, dict):
                raise RuntimeError(f"Unexpected page metadata on {route}: {meta!r}")

            status, _final_path, nav_errors = _validate_loaded_route(
                srv, route, str(meta.get("url") or "")
            )
            if nav_errors:
                raise RuntimeError(f"Refusing to save screenshot for {route}: {'; '.join(nav_errors)}")
            if not str(meta.get("title") or "").strip():
                raise RuntimeError(f"Refusing to save screenshot for {route}: empty document.title")

            tmp_png = tab.screenshot_png()
            if not tmp_png.is_file():
                raise RuntimeError(f"Orca screenshot file does not exist: {tmp_png}")
            shutil.copyfile(tmp_png, out_path)

    # Confirm captured PNG header and non-zero size after cleanup
    raw_head = out_path.read_bytes()[:8]
    if raw_head != b"\x89PNG\r\n\x1a\n":
        raise RuntimeError(f"Captured file is not a valid PNG: {out_path}")
    size_bytes = out_path.stat().st_size

    payload = {
        "ok": True,
        "route": route,
        "http_status": status,
        "out": str(out_path),
        "bytes": size_bytes,
        "page": meta,
    }
    if args.json:
        print(json.dumps(payload, indent=2))
    else:
        title = meta.get("title", "") if isinstance(meta, dict) else ""
        print(
            f"Screenshot saved: {out_path} ({size_bytes} bytes, route={route}, http={status}, title={title!r})"
        )
    return 0


def _fetch_local_url_for_check(url: str) -> tuple[int, str, str | None, str | None]:
    """Fetch a local URL following redirects; returns (status, final_url, content_type, body_or_err)."""
    try:
        with urlopen(Request(url, method="GET"), timeout=5) as resp:
            ctype = resp.headers.get("Content-Type", "")
            body = resp.read().decode("utf-8", errors="replace") if "html" in ctype.lower() else ""
            return int(resp.status), resp.geturl(), ctype, body
    except HTTPError as exc:
        return int(exc.code or 0), exc.geturl(), None, str(exc)
    except Exception as exc:
        return 0, url, None, str(exc)


def cmd_check(args: argparse.Namespace) -> int:
    if args.static_only and args.skip_static:
        raise RuntimeError("--static-only and --skip-static are mutually exclusive")

    repo_root = find_repo_root(args.root)
    site_dir = ensure_site_built(repo_root, force_render=args.render)
    source_cfg = parse_quarto_config(repo_root)
    same_origin_hosts = same_origin_hosts_from_site_url(source_cfg.get("site_url"))

    static_result: dict[str, Any] | None = None
    if not args.skip_static:
        static_result = run_static_site_audit(site_dir, repo_root=repo_root)

    live_result: dict[str, Any] | None = None
    if not args.static_only:
        routes = args.routes if args.routes else list(DEFAULT_ROUTES)
        routes = [r if r.startswith("/") else f"/{r}" for r in routes]

        route_reports: list[dict[str, Any]] = []
        unique_internal_links: dict[tuple[str, str], set[str]] = {}
        live_ids_by_url: dict[str, set[str]] = {}
        total_console_errors = 0
        total_broken_images = 0
        total_server_404s = 0
        total_nav_errors = 0

        with SiteHTTPServer(site_dir, inject_error_shim=True, quiet=True) as srv:
            with OrcaHeadlessTab(srv.base_url) as tab:
                for route in routes:
                    # Isolate per-route state BEFORE navigating
                    tab.clear_native_diagnostics()
                    srv.begin_route()
                    target_url = f"{srv.base_url}{route}"
                    tab.goto(target_url)
                    tab.wait_ready(wait_ms=args.wait_ms)

                    page_state = tab.eval_json(
                        """JSON.stringify({
                            url: location.href || "",
                            baseURI: document.baseURI || "",
                            title: document.title || "",
                            h1: (document.querySelector("h1") && document.querySelector("h1").textContent || "").trim(),
                            bodyChars: document.body ? document.body.innerText.trim().length : 0,
                            collectorInstalled: window.__sisengVerifyInstalled === true,
                            errors: Array.isArray(window.__sisengVerifyErrors) ? window.__sisengVerifyErrors : null,
                            domIds: Array.from(document.querySelectorAll("[id], a[name]"))
                                .flatMap((el) => [el.id || "", el.getAttribute("name") || ""])
                                .filter(Boolean),
                            brokenImages: Array.from(document.images)
                                .filter((img) => img.complete && img.naturalWidth === 0)
                                .map((img) => img.getAttribute("src") || img.src),
                            resolvedLinks: Array.from(document.querySelectorAll("a[href]"))
                                .map((a) => ({raw: a.getAttribute("href") || "", resolved: a.href || ""}))
                                .filter((item) => item.raw && !item.raw.startsWith("mailto:") && !item.raw.startsWith("tel:") && !item.raw.startsWith("javascript:"))
                        })"""
                    )
                    if not isinstance(page_state, dict):
                        raise RuntimeError(f"Unexpected eval response on {route}: {page_state}")

                    loaded_url_str = str(page_state.get("url") or "")
                    loaded_parsed = urlsplit(loaded_url_str)
                    if _authority_tuple(loaded_url_str) == _authority_tuple(srv.base_url):
                        loaded_path = loaded_parsed.path or "/"
                        loaded_query = loaded_parsed.query
                        loaded_canonical = _canonical_local_url(srv.base_url, loaded_path, loaded_query)
                        dom_id_set = set(page_state.get("domIds") or [])
                        live_ids_by_url.setdefault(loaded_canonical, set()).update(dom_id_set)
                        if loaded_path.endswith("/"):
                            alias = _canonical_local_url(srv.base_url, loaded_path + "index.html", loaded_query)
                            live_ids_by_url.setdefault(alias, set()).update(dom_id_set)
                        elif loaded_path.endswith("/index.html"):
                            alias = _canonical_local_url(
                                srv.base_url, loaded_path[: -len("index.html")], loaded_query
                            )
                            live_ids_by_url.setdefault(alias, set()).update(dom_id_set)

                    http_status, _final_path, nav_errors = _validate_loaded_route(
                        srv, route, str(page_state.get("url") or "")
                    )

                    shim_errors: list[dict[str, Any]] = []
                    if not page_state.get("collectorInstalled") or page_state.get("errors") is None:
                        shim_errors.append(
                            {
                                "kind": "instrumentation",
                                "message": "Error collector instrumentation did not execute on this document",
                            }
                        )
                    else:
                        shim_errors.extend(page_state.get("errors") or [])

                    native_errors = tab.exec_cmd("errors").get("errors") or []
                    native_console = tab.exec_cmd("console").get("messages") or []
                    combined_errors = merge_and_deduplicate_errors(
                        shim_errors, native_errors, native_console
                    )

                    broken_imgs = list(page_state.get("brokenImages") or [])
                    server_404s = srv.get_not_founds()

                    for item in page_state.get("resolvedLinks") or []:
                        resolved_href = str(item.get("resolved") or "")
                        parsed = urlsplit(resolved_href)
                        host_only = (parsed.hostname or "").lower()
                        if parsed.scheme in ("http", "https") and (
                            _authority_tuple(resolved_href) == _authority_tuple(srv.base_url)
                            or host_only in same_origin_hosts
                        ):
                            path_part = parsed.path or "/"
                            query_part = parsed.query
                            frag = unquote(parsed.fragment)
                            local_url = _canonical_local_url(srv.base_url, path_part, query_part)
                            unique_internal_links.setdefault((local_url, frag), set()).add(route)

                    total_console_errors += len(combined_errors)
                    total_broken_images += len(broken_imgs)
                    total_server_404s += len(server_404s)
                    total_nav_errors += len(nav_errors)

                    route_reports.append(
                        {
                            "route": route,
                            "http_status": http_status,
                            "url": page_state.get("url", ""),
                            "title": page_state.get("title", ""),
                            "h1": page_state.get("h1", ""),
                            "body_chars": page_state.get("bodyChars", 0),
                            "nav_errors": nav_errors,
                            "console_errors": combined_errors,
                            "broken_images": broken_imgs,
                            "server_404s": server_404s,
                            "ok": (
                                http_status == 200
                                and not nav_errors
                                and bool(page_state.get("title"))
                                and int(page_state.get("bodyChars", 0)) > 20
                                and not combined_errors
                                and not broken_imgs
                                and not server_404s
                            ),
                        }
                    )

            # Verify every unique internal DOM link (status + HTML fragment target) against local HTTP
            broken_live_links: list[dict[str, Any]] = []
            url_cache: dict[str, tuple[int, str, str | None, set[str] | None, str | None]] = {}
            for (link_url, frag), source_routes in sorted(unique_internal_links.items()):
                if link_url not in url_cache:
                    st, final_u, ctype, body_or_err = _fetch_local_url_for_check(link_url)
                    ids: set[str] | None = None
                    if st == 200 and ctype and "html" in ctype.lower():
                        p = _StaticLinkParser()
                        p.feed(body_or_err or "")
                        ids = p.ids
                    url_cache[link_url] = (st, final_u, ctype, ids, None if st == 200 else body_or_err)

                st, final_u, ctype, ids, err = url_cache[link_url]
                combined_ids = set(ids) if ids is not None else None
                if combined_ids is not None:
                    combined_ids.update(live_ids_by_url.get(link_url, set()))
                    final_parsed = urlsplit(final_u)
                    final_canonical = _canonical_local_url(
                        srv.base_url, final_parsed.path or "/", final_parsed.query
                    )
                    combined_ids.update(live_ids_by_url.get(final_canonical, set()))
                link_parsed = urlsplit(link_url)
                path_display = (
                    (link_parsed.path or "/")
                    + (f"?{link_parsed.query}" if link_parsed.query else "")
                    + (f"#{frag}" if frag else "")
                )
                if st != 200:
                    broken_live_links.append(
                        {
                            "path": path_display,
                            "status": st,
                            "reason": "http error",
                            "error": err,
                            "found_on": sorted(source_routes),
                        }
                    )
                elif frag and frag.lower() != "top" and combined_ids is not None and frag not in combined_ids:
                    broken_live_links.append(
                        {
                            "path": path_display,
                            "status": st,
                            "reason": f"missing fragment #{frag}",
                            "error": None,
                            "found_on": sorted(source_routes),
                        }
                    )

        live_ok = (
            len(route_reports) > 0
            and all(r["ok"] for r in route_reports)
            and total_nav_errors == 0
            and total_console_errors == 0
            and total_broken_images == 0
            and total_server_404s == 0
            and not broken_live_links
        )
        live_result = {
            "routes_checked": len(route_reports),
            "nav_error_count": total_nav_errors,
            "console_error_count": total_console_errors,
            "broken_image_count": total_broken_images,
            "server_404_count": total_server_404s,
            "unique_internal_links_checked": len(unique_internal_links),
            "broken_internal_links": broken_live_links,
            "routes": route_reports,
            "ok": live_ok,
        }

    if static_result is None and live_result is None:
        raise RuntimeError("No audit phase executed; refusing to report success.")

    overall_ok = (static_result["ok"] if static_result is not None else True) and (
        live_result["ok"] if live_result is not None else True
    )
    report = {
        "ok": overall_ok,
        "site_dir": str(site_dir),
        "static": static_result,
        "live": live_result,
    }

    if args.json:
        print(json.dumps(report, indent=2))
    else:
        if static_result is not None:
            s_tag = "PASS" if static_result["ok"] else "FAIL"
            print(
                f"[{s_tag}] Static site audit: {static_result['html_files_checked']} HTML files, "
                f"{static_result['internal_refs_checked']} internal refs checked, "
                f"{static_result['fragments_checked']} HTML fragments checked, "
                f"{len(static_result['broken_internal_refs'])} broken refs, "
                f"{len(static_result['broken_fragments'])} broken fragments, "
                f"{len(static_result['missing_required_files'])} missing required files, "
                f"{len(static_result['missing_theme_files'])} missing themes"
            )
            for item in static_result["contaminated_paths"]:
                print(
                    f"  CONTAMINATED _site/{item}: remove _site and re-render with "
                    "'quarto render' or 'UV_PROJECT_ENVIRONMENT=/tmp/sisengai-venv uv run quarto render'"
                )
            for item in static_result["missing_theme_files"]:
                print(f"  MISSING THEME: {item}")
            for item in static_result["missing_include_files"]:
                print(f"  MISSING INCLUDE: {item}")
            for item in static_result["missing_required_files"]:
                print(f"  MISSING REQUIRED: {item}")
            for page in static_result["empty_pages"]:
                print(f"  EMPTY PAGE: {page}")
            for page in static_result["missing_titles"]:
                print(f"  MISSING TITLE: {page}")
            for ref in static_result["broken_internal_refs"][:20]:
                print(
                    f"  BROKEN REF: {ref['page']} <{ref['tag']} {ref['attr']}={ref['href']!r}> ({ref['reason']})"
                )
            for frag in static_result["broken_fragments"][:20]:
                print(
                    f"  BROKEN FRAGMENT: {frag['page']} href={frag['href']!r} "
                    f"(missing #{frag['fragment']} in {frag['target']})"
                )
        if live_result is not None:
            l_tag = "PASS" if live_result["ok"] else "FAIL"
            print(
                f"[{l_tag}] Live Orca headless check: {live_result['routes_checked']} routes, "
                f"{live_result['nav_error_count']} nav errors, "
                f"{live_result['console_error_count']} console/runtime errors, "
                f"{live_result['broken_image_count']} broken images, "
                f"{live_result['server_404_count']} server 404s, "
                f"{live_result['unique_internal_links_checked']} unique internal links "
                f"({len(live_result['broken_internal_links'])} broken)"
            )
            for r in live_result["routes"]:
                r_tag = "OK" if r["ok"] else "FAIL"
                print(
                    f"  [{r_tag}] {r['route']} (HTTP {r['http_status']}) — title={r['title']!r} "
                    f"nav_errs={len(r['nav_errors'])} errors={len(r['console_errors'])} "
                    f"broken_imgs={len(r['broken_images'])} 404s={len(r['server_404s'])}"
                )
                for ne in r["nav_errors"]:
                    print(f"    NAV ERROR: {ne}")
                for err in r["console_errors"]:
                    print(f"    ERROR: {err}")
                for img in r["broken_images"]:
                    print(f"    BROKEN IMG: {img}")
                for nf in r["server_404s"]:
                    print(f"    SERVER 404: {nf}")
            for bl in live_result["broken_internal_links"]:
                print(
                    f"  BROKEN LINK: {bl['path']} (HTTP {bl['status']}, {bl['reason']}) "
                    f"from {', '.join(bl['found_on'])}"
                )
        print(f"Overall: {'OK' if overall_ok else 'FAILED'}")

    return 0 if overall_ok else 1


def build_parser() -> argparse.ArgumentParser:
    # Support --root both before AND after the subcommand cleanly.
    sub_root_parent = argparse.ArgumentParser(add_help=False)
    sub_root_parent.add_argument(
        "--root",
        default=argparse.SUPPRESS,
        help="Path to repository root (auto-detected via _quarto.yml).",
    )

    parser = argparse.ArgumentParser(
        prog="verify_sisengai.py",
        description="Deterministic verification CLI for the SisengAI Quarto website.",
    )
    parser.add_argument(
        "--root",
        default=None,
        help="Path to repository root (auto-detected via _quarto.yml).",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_doc = sub.add_parser("doctor", parents=[sub_root_parent], help="Check prerequisites and rendered site health.")
    p_doc.add_argument("--static-only", action="store_true", help="Skip Orca runtime check (for CI).")
    p_doc.add_argument("--json", action="store_true", help="Emit machine-readable JSON.")
    p_doc.set_defaults(func=cmd_doctor)

    p_prev = sub.add_parser("preview", parents=[sub_root_parent], help="Serve the rendered _site locally on localhost.")
    p_prev.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1).")
    p_prev.add_argument("--port", type=int, default=0, help="Port to bind (default: 0 for ephemeral).")
    p_prev.add_argument("--render", action="store_true", help="Run 'quarto render' before serving.")
    p_prev.add_argument("--quiet", action="store_true", help="Suppress per-request HTTP logs.")
    p_prev.add_argument("--json", action="store_true", help="Emit startup readiness JSON.")
    p_prev.set_defaults(func=cmd_preview)

    p_shot = sub.add_parser("screenshot", parents=[sub_root_parent], help="Capture a PNG screenshot via Orca headless browser.")
    p_shot.add_argument("--route", default="/", help="Route path to capture (default: /).")
    p_shot.add_argument("--out", required=True, help="Output PNG file path (keep outside git repo).")
    p_shot.add_argument("--render", action="store_true", help="Run 'quarto render' before capturing.")
    p_shot.add_argument(
        "--wait-ms",
        type=int,
        default=1200,
        help="Post-load settle/observation window in ms after document.readyState==='complete' (default: 1200).",
    )
    p_shot.add_argument("--theme", choices=("light", "dark"), help="Optional Quarto color scheme toggle.")
    p_shot.add_argument("--json", action="store_true", help="Emit machine-readable JSON.")
    p_shot.set_defaults(func=cmd_screenshot)

    p_chk = sub.add_parser("check", parents=[sub_root_parent], help="Run console error and internal link checks.")
    p_chk.add_argument("--routes", nargs="+", help="Specific route paths to check in headless browser.")
    p_chk.add_argument("--render", action="store_true", help="Run 'quarto render' before checking.")
    mode_group = p_chk.add_mutually_exclusive_group()
    mode_group.add_argument("--static-only", action="store_true", help="Run static link/asset/theme audit only (for CI).")
    mode_group.add_argument("--skip-static", action="store_true", help="Skip static _site audit; run live browser only.")
    p_chk.add_argument(
        "--wait-ms",
        type=int,
        default=900,
        help="Per-route runtime observation window in ms after document.readyState==='complete' (default: 900).",
    )
    p_chk.add_argument("--json", action="store_true", help="Emit machine-readable JSON.")
    p_chk.set_defaults(func=cmd_check)

    return parser


def _install_signal_handlers() -> None:
    def _handle_sigterm(_signum: int, _frame: Any) -> None:
        raise TerminationSignal("Received SIGTERM")

    signal.signal(signal.SIGTERM, _handle_sigterm)


def main(argv: list[str] | None = None) -> int:
    _install_signal_handlers()
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except KeyboardInterrupt:
        return 130
    except TerminationSignal:
        return 143
    except Exception as exc:
        if getattr(args, "json", False):
            print(json.dumps({"ok": False, "error": str(exc)}, indent=2))
        else:
            print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
