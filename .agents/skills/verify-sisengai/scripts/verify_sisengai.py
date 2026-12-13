#!/usr/bin/env python3
"""Deterministic verification CLI for the SisengAI Quarto website.

Subcommands:
  doctor      Check local prerequisites (Quarto, Python, loopback HTTP, _site, Orca).
  preview     Serve the rendered _site directory on a local HTTP port cleanly.
  screenshot  Capture a live PNG screenshot of a served route using Orca headless browser.
  check       Run static link/asset checks plus live Orca browser console & link checks.
"""

from __future__ import annotations

import argparse
import functools
import http.server
import json
import os
import pathlib
import re
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
from html.parser import HTMLParser
from typing import Any
from urllib.parse import unquote, urljoin, urlparse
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

# Read-only in-memory instrumentation injected ONLY during `check` HTTP responses
# so runtime console errors, uncaught exceptions, rejected promises, and failed
# resource loads are deterministically observable via `orca eval`. Never mutates _site.
ERROR_COLLECTOR_SHIM = """<script data-siseng-verify="error-collector">(function(){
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
    proc = run_cmd([quarto_bin, "render"], cwd=repo_root, timeout=300)
    if proc.returncode != 0:
        raise RuntimeError(
            f"quarto render failed (exit {proc.returncode}):\n{proc.stdout}\n{proc.stderr}"
        )


def ensure_site_built(repo_root: pathlib.Path, *, force_render: bool = False) -> pathlib.Path:
    site_dir = repo_root / "_site"
    if force_render or not (site_dir / "index.html").is_file():
        render_site(repo_root)
    if not (site_dir / "index.html").is_file():
        raise RuntimeError(f"Rendered site missing {site_dir / 'index.html'}")
    return site_dir


class SiteHTTPServer:
    """Thread-backed local HTTP server for _site with optional HTML error-hook injection."""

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

    def reset_not_founds(self) -> None:
        with self._lock:
            self.not_founds.clear()

    def get_not_founds(self) -> list[str]:
        with self._lock:
            return list(self.not_founds)

    def start(self) -> "SiteHTTPServer":
        owner = self

        class VerifyHandler(http.server.SimpleHTTPRequestHandler):
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                super().__init__(*args, directory=str(owner.site_dir), **kwargs)

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                if not owner.quiet:
                    super().log_message(format, *args)

            def send_error(
                self, code: int, message: str | None = None, explain: str | None = None
            ) -> None:
                if code == 404:
                    with owner._lock:
                        owner.not_founds.append(self.path)
                super().send_error(code, message, explain)

            def do_GET(self) -> None:  # noqa: N802
                if owner.inject_error_shim:
                    translated = pathlib.Path(self.translate_path(self.path))
                    if translated.is_dir():
                        translated = translated / "index.html"
                    if translated.is_file() and translated.suffix.lower() in (".html", ".htm"):
                        html_text = translated.read_text(encoding="utf-8", errors="replace")
                        head_match = re.search(r"<head\b[^>]*>", html_text, flags=re.IGNORECASE)
                        if head_match:
                            pos = head_match.end()
                            html_text = html_text[:pos] + ERROR_COLLECTOR_SHIM + html_text[pos:]
                        else:
                            html_text = ERROR_COLLECTOR_SHIM + html_text
                        body = html_text.encode("utf-8")
                        self.send_response(200)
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


class OrcaHeadlessTab:
    """Context manager owning one Orca headless browser tab by exact browserPageId."""

    def __init__(self, initial_url: str, *, orca_bin: str | None = None) -> None:
        self.initial_url = initial_url
        self.orca_bin = orca_bin or shutil.which("orca")
        self.page_id: str | None = None

    def _run(self, subargs: list[str], *, timeout: int = 45) -> dict[str, Any]:
        if not self.orca_bin:
            raise RuntimeError("orca binary not found in PATH")
        proc = run_cmd([self.orca_bin, *subargs, "--json"], timeout=timeout)
        return parse_orca_json(proc, " ".join(subargs[:2]))

    def open(self) -> "OrcaHeadlessTab":
        payload = self._run(["tab", "create", "--headless", "--url", self.initial_url])
        result = payload.get("result") or {}
        page_id = result.get("browserPageId") or result.get("pageId") or result.get("id")
        if not page_id:
            raise RuntimeError(f"orca tab create did not return browserPageId: {payload}")
        self.page_id = str(page_id)
        return self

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
        while time.monotonic() < deadline:
            state = self.eval_json(
                "JSON.stringify({ready: document.readyState, bodyLen: document.body ? document.body.innerText.length : 0})"
            )
            if isinstance(state, dict) and state.get("ready") == "complete":
                break
            time.sleep(0.15)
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

    def close(self) -> None:
        if self.page_id and self.orca_bin:
            page_id = self.page_id
            self.page_id = None
            try:
                run_cmd([self.orca_bin, "tab", "close", "--page", page_id, "--json"], timeout=15)
            except Exception:
                pass

    def __enter__(self) -> "OrcaHeadlessTab":
        return self.open()

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()


class _StaticLinkParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.refs: list[tuple[str, str, str]] = []
        self.in_title = False
        self.title_parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        t = tag.lower()
        if t == "title":
            self.in_title = True
        if t in ("a", "link") and "href" in attr_map:
            self.refs.append((t, "href", attr_map["href"]))
        if t in ("img", "script", "iframe", "source") and "src" in attr_map:
            self.refs.append((t, "src", attr_map["src"]))

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() == "title":
            self.in_title = False

    def handle_data(self, data: str) -> None:
        if self.in_title:
            self.title_parts.append(data)

    @property
    def title(self) -> str:
        return "".join(self.title_parts).strip()


def run_static_site_audit(site_dir: pathlib.Path) -> dict[str, Any]:
    site_root = site_dir.resolve()
    missing_required: list[str] = []
    for rel in REQUIRED_SITE_FILES:
        if not (site_root / rel).is_file():
            missing_required.append(rel)

    html_files = sorted(site_root.rglob("*.html"))
    empty_pages: list[str] = []
    missing_titles: list[str] = []
    broken_refs: list[dict[str, str]] = []
    checked_ref_count = 0

    for html_file in html_files:
        rel_page = str(html_file.relative_to(site_root))
        text = html_file.read_text(encoding="utf-8", errors="replace")
        if len(text.strip()) < 100:
            empty_pages.append(rel_page)
        parser = _StaticLinkParser()
        parser.feed(text)
        if not parser.title:
            missing_titles.append(rel_page)
        for tag, attr, raw in parser.refs:
            val = raw.strip()
            if not val or val.startswith(
                ("#", "mailto:", "tel:", "javascript:", "data:", "http://", "https://", "//")
            ):
                continue
            parsed = urlparse(val)
            path_part = unquote(parsed.path)
            if not path_part:
                continue
            checked_ref_count += 1
            if path_part.startswith("/"):
                target = (site_root / path_part.lstrip("/")).resolve()
            else:
                target = (html_file.parent / path_part).resolve()
            try:
                target.relative_to(site_root)
            except ValueError:
                broken_refs.append(
                    {"page": rel_page, "tag": tag, "attr": attr, "href": val, "reason": "escapes _site"}
                )
                continue
            if target.is_dir():
                target = target / "index.html"
            if not target.exists():
                broken_refs.append(
                    {"page": rel_page, "tag": tag, "attr": attr, "href": val, "reason": "missing file"}
                )

    return {
        "html_files_checked": len(html_files),
        "internal_refs_checked": checked_ref_count,
        "missing_required_files": missing_required,
        "empty_pages": empty_pages,
        "missing_titles": missing_titles,
        "broken_internal_refs": broken_refs,
        "ok": (
            len(html_files) > 0
            and not missing_required
            and not empty_pages
            and not missing_titles
            and not broken_refs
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

    # 2. Quarto CLI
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

    # 3. Python 3 & loopback HTTP binding
    py_ok = sys.version_info >= (3, 10)
    add("python3", py_ok, f"{sys.executable} ({sys.version.split()[0]})")

    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind(("127.0.0.1", 0))
            ephemeral_port = s.getsockname()[1]
        add("loopback_http", True, f"127.0.0.1 ephemeral bind ok (tested port {ephemeral_port})")
    except OSError as exc:
        add("loopback_http", False, f"Cannot bind 127.0.0.1:0: {exc}")

    # 4. Rendered _site output
    site_dir = repo_root / "_site"
    if (site_dir / "index.html").is_file():
        missing = [f for f in REQUIRED_SITE_FILES if not (site_dir / f).is_file()]
        if missing:
            add(
                "rendered_site",
                False,
                f"_site exists but missing {len(missing)} required files: {', '.join(missing[:5])}",
            )
        else:
            html_count = len(list(site_dir.rglob("*.html")))
            add("rendered_site", True, f"{site_dir} ({html_count} HTML files, all required outputs present)")
    else:
        add("rendered_site", False, f"{site_dir / 'index.html'} missing — run 'quarto render' first")

    # 5. Orca headless browser runtime (skipped only under --static-only)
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

    stop_event = threading.Event()

    def _handle_sig(signum: int, _frame: Any) -> None:
        stop_event.set()

    signal.signal(signal.SIGINT, _handle_sig)
    signal.signal(signal.SIGTERM, _handle_sig)

    with SiteHTTPServer(site_dir, host=args.host, port=args.port, quiet=args.quiet) as srv:
        url = f"{srv.base_url}/"
        if args.json:
            print(json.dumps({"ok": True, "url": url, "port": srv.port, "site_dir": str(site_dir)}), flush=True)
        else:
            print(f"READY {url} (serving {site_dir}; press Ctrl+C to stop)", flush=True)
        try:
            while not stop_event.is_set():
                stop_event.wait(0.25)
        finally:
            if not args.quiet and not args.json:
                print("Stopping preview server cleanly.", flush=True)
    return 0


def cmd_screenshot(args: argparse.Namespace) -> int:
    repo_root = find_repo_root(args.root)
    site_dir = ensure_site_built(repo_root, force_render=args.render)
    out_path = pathlib.Path(args.out).expanduser().resolve()
    out_path.parent.mkdir(parents=True, exist_ok=True)

    route = args.route if args.route.startswith("/") else f"/{args.route}"

    with SiteHTTPServer(site_dir, inject_error_shim=False, quiet=True) as srv:
        target_url = f"{srv.base_url}{route}"
        with OrcaHeadlessTab(target_url) as tab:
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
        "out": str(out_path),
        "bytes": size_bytes,
        "page": meta,
    }
    if args.json:
        print(json.dumps(payload, indent=2))
    else:
        title = meta.get("title", "") if isinstance(meta, dict) else ""
        print(f"Screenshot saved: {out_path} ({size_bytes} bytes, route={route}, title={title!r})")
    return 0


def _check_local_url_status(url: str) -> tuple[int, str | None]:
    req = Request(url, method="HEAD")
    try:
        with urlopen(req, timeout=5) as resp:
            return int(resp.status), None
    except Exception as exc:
        # Some handlers reject HEAD; fall back to GET
        try:
            with urlopen(Request(url, method="GET"), timeout=5) as resp:
                return int(resp.status), None
        except Exception as exc2:
            code = getattr(exc2, "code", getattr(exc, "code", 0))
            return int(code or 0), str(exc2)


def cmd_check(args: argparse.Namespace) -> int:
    repo_root = find_repo_root(args.root)
    site_dir = ensure_site_built(repo_root, force_render=args.render)

    static_result: dict[str, Any] | None = None
    if not args.skip_static:
        static_result = run_static_site_audit(site_dir)

    live_result: dict[str, Any] | None = None
    if not args.static_only:
        routes = args.routes if args.routes else list(DEFAULT_ROUTES)
        routes = [r if r.startswith("/") else f"/{r}" for r in routes]

        route_reports: list[dict[str, Any]] = []
        unique_internal_links: dict[str, set[str]] = {}
        total_console_errors = 0
        total_broken_images = 0
        total_server_404s = 0

        with SiteHTTPServer(site_dir, inject_error_shim=True, quiet=True) as srv:
            first_url = f"{srv.base_url}{routes[0]}"
            with OrcaHeadlessTab(first_url) as tab:
                for idx, route in enumerate(routes):
                    srv.reset_not_founds()
                    target_url = f"{srv.base_url}{route}"
                    if idx > 0:
                        tab.goto(target_url)
                    tab.wait_ready(wait_ms=args.wait_ms)

                    page_state = tab.eval_json(
                        """JSON.stringify({
                            title: document.title || "",
                            h1: (document.querySelector("h1") && document.querySelector("h1").textContent || "").trim(),
                            bodyChars: document.body ? document.body.innerText.trim().length : 0,
                            errors: window.__sisengVerifyErrors || [],
                            brokenImages: Array.from(document.images)
                                .filter((img) => img.complete && img.naturalWidth === 0)
                                .map((img) => img.getAttribute("src") || img.src),
                            internalLinks: Array.from(document.querySelectorAll("a[href]"))
                                .map((a) => a.getAttribute("href") || "")
                                .filter((h) => h && !h.startsWith("#") && !h.startsWith("mailto:") && !h.startsWith("tel:") && !h.startsWith("javascript:"))
                        })"""
                    )
                    if not isinstance(page_state, dict):
                        raise RuntimeError(f"Unexpected eval response on {route}: {page_state}")

                    # Also collect Orca agent-browser native errors/console if populated
                    orca_errs = tab.exec_cmd("errors").get("errors") or []
                    orca_console = [
                        m
                        for m in (tab.exec_cmd("console").get("messages") or [])
                        if isinstance(m, dict) and str(m.get("type", "")).lower() == "error"
                    ]

                    combined_errors: list[dict[str, Any]] = list(page_state.get("errors") or [])
                    for item in orca_errs:
                        combined_errors.append({"kind": "orca.error", "message": str(item)})
                    for item in orca_console:
                        combined_errors.append({"kind": "orca.console.error", "message": str(item)})

                    broken_imgs = list(page_state.get("brokenImages") or [])
                    server_404s = srv.get_not_founds()

                    for raw_href in page_state.get("internalLinks") or []:
                        resolved = urljoin(target_url, raw_href)
                        parsed = urlparse(resolved)
                        if parsed.scheme in ("http", "https") and parsed.netloc == f"{srv.host}:{srv.port}":
                            clean_url = f"{parsed.scheme}://{parsed.netloc}{parsed.path}"
                            unique_internal_links.setdefault(clean_url, set()).add(route)

                    total_console_errors += len(combined_errors)
                    total_broken_images += len(broken_imgs)
                    total_server_404s += len(server_404s)

                    route_reports.append(
                        {
                            "route": route,
                            "title": page_state.get("title", ""),
                            "h1": page_state.get("h1", ""),
                            "body_chars": page_state.get("bodyChars", 0),
                            "console_errors": combined_errors,
                            "broken_images": broken_imgs,
                            "server_404s": server_404s,
                            "ok": (
                                bool(page_state.get("title"))
                                and int(page_state.get("bodyChars", 0)) > 20
                                and not combined_errors
                                and not broken_imgs
                                and not server_404s
                            ),
                        }
                    )

            # Verify every unique internal DOM link against the local HTTP server
            broken_live_links: list[dict[str, Any]] = []
            for link_url, source_routes in sorted(unique_internal_links.items()):
                status, err = _check_local_url_status(link_url)
                if status != 200:
                    broken_live_links.append(
                        {
                            "path": urlparse(link_url).path,
                            "status": status,
                            "error": err,
                            "found_on": sorted(source_routes),
                        }
                    )

        live_ok = (
            all(r["ok"] for r in route_reports)
            and total_console_errors == 0
            and total_broken_images == 0
            and total_server_404s == 0
            and not broken_live_links
        )
        live_result = {
            "routes_checked": len(route_reports),
            "console_error_count": total_console_errors,
            "broken_image_count": total_broken_images,
            "server_404_count": total_server_404s,
            "unique_internal_links_checked": len(unique_internal_links),
            "broken_internal_links": broken_live_links,
            "routes": route_reports,
            "ok": live_ok,
        }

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
                f"{len(static_result['broken_internal_refs'])} broken refs, "
                f"{len(static_result['missing_required_files'])} missing required files"
            )
            for item in static_result["missing_required_files"]:
                print(f"  MISSING: {item}")
            for ref in static_result["broken_internal_refs"][:20]:
                print(f"  BROKEN REF: {ref['page']} <{ref['tag']} {ref['attr']}={ref['href']!r}> ({ref['reason']})")
        if live_result is not None:
            l_tag = "PASS" if live_result["ok"] else "FAIL"
            print(
                f"[{l_tag}] Live Orca headless check: {live_result['routes_checked']} routes, "
                f"{live_result['console_error_count']} console/runtime errors, "
                f"{live_result['broken_image_count']} broken images, "
                f"{live_result['server_404_count']} server 404s, "
                f"{live_result['unique_internal_links_checked']} unique internal links "
                f"({len(live_result['broken_internal_links'])} broken)"
            )
            for r in live_result["routes"]:
                r_tag = "OK" if r["ok"] else "FAIL"
                print(
                    f"  [{r_tag}] {r['route']} — title={r['title']!r} "
                    f"errors={len(r['console_errors'])} broken_imgs={len(r['broken_images'])} 404s={len(r['server_404s'])}"
                )
                for err in r["console_errors"]:
                    print(f"    ERROR: {err}")
                for img in r["broken_images"]:
                    print(f"    BROKEN IMG: {img}")
                for nf in r["server_404s"]:
                    print(f"    SERVER 404: {nf}")
            for bl in live_result["broken_internal_links"]:
                print(f"  BROKEN LINK: {bl['path']} (HTTP {bl['status']}) from {', '.join(bl['found_on'])}")
        print(f"Overall: {'OK' if overall_ok else 'FAILED'}")

    return 0 if overall_ok else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="verify_sisengai.py",
        description="Deterministic verification CLI for the SisengAI Quarto website.",
    )
    parser.add_argument("--root", help="Path to repository root (auto-detected via _quarto.yml).")
    sub = parser.add_subparsers(dest="command", required=True)

    p_doc = sub.add_parser("doctor", help="Check prerequisites and rendered site health.")
    p_doc.add_argument("--static-only", action="store_true", help="Skip Orca runtime check (for CI).")
    p_doc.add_argument("--json", action="store_true", help="Emit machine-readable JSON.")
    p_doc.set_defaults(func=cmd_doctor)

    p_prev = sub.add_parser("preview", help="Serve the rendered _site locally on localhost.")
    p_prev.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1).")
    p_prev.add_argument("--port", type=int, default=0, help="Port to bind (default: 0 for ephemeral).")
    p_prev.add_argument("--render", action="store_true", help="Run 'quarto render' before serving.")
    p_prev.add_argument("--quiet", action="store_true", help="Suppress per-request HTTP logs.")
    p_prev.add_argument("--json", action="store_true", help="Emit startup readiness JSON.")
    p_prev.set_defaults(func=cmd_preview)

    p_shot = sub.add_parser("screenshot", help="Capture a PNG screenshot via Orca headless browser.")
    p_shot.add_argument("--route", default="/", help="Route path to capture (default: /).")
    p_shot.add_argument("--out", required=True, help="Output PNG file path (keep outside git repo).")
    p_shot.add_argument("--render", action="store_true", help="Run 'quarto render' before capturing.")
    p_shot.add_argument("--wait-ms", type=int, default=1200, help="Settle wait after load in ms.")
    p_shot.add_argument("--theme", choices=("light", "dark"), help="Optional Quarto color scheme toggle.")
    p_shot.add_argument("--json", action="store_true", help="Emit machine-readable JSON.")
    p_shot.set_defaults(func=cmd_screenshot)

    p_chk = sub.add_parser("check", help="Run console error and internal link checks.")
    p_chk.add_argument("--routes", nargs="+", help="Specific route paths to check in headless browser.")
    p_chk.add_argument("--render", action="store_true", help="Run 'quarto render' before checking.")
    p_chk.add_argument("--static-only", action="store_true", help="Run static link/asset audit only (for CI).")
    p_chk.add_argument("--skip-static", action="store_true", help="Skip static _site audit; run live browser only.")
    p_chk.add_argument("--wait-ms", type=int, default=900, help="Settle wait per route in ms.")
    p_chk.add_argument("--json", action="store_true", help="Emit machine-readable JSON.")
    p_chk.set_defaults(func=cmd_check)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except KeyboardInterrupt:
        return 130
    except Exception as exc:
        if getattr(args, "json", False):
            print(json.dumps({"ok": False, "error": str(exc)}, indent=2))
        else:
            print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
