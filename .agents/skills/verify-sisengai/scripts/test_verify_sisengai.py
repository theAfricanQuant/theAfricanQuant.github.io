#!/usr/bin/env python3
"""Offline unit and regression tests for verify_sisengai.py."""

from __future__ import annotations

import contextlib
import http.client
import io
import json
import os
import pathlib
import sys
import tempfile
import unittest
from unittest import mock

SCRIPT_DIR = pathlib.Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import verify_sisengai as vs  # noqa: E402


def _make_minimal_repo(tmp_path: pathlib.Path, *, create_dark_theme: bool = True) -> pathlib.Path:
    """Create a minimal valid Quarto repo + _site fixture for offline testing."""
    (tmp_path / "html").mkdir(parents=True, exist_ok=True)
    (tmp_path / "html" / "styles.scss").write_text("/* light */\n", encoding="utf-8")
    if create_dark_theme:
        (tmp_path / "html" / "styles-dark.scss").write_text("/* dark */\n", encoding="utf-8")
    (tmp_path / "chatbot-widget.html").write_text("<!-- widget -->\n", encoding="utf-8")
    (tmp_path / "goatcounter.html").write_text("<!-- stats -->\n", encoding="utf-8")

    (tmp_path / "_quarto.yml").write_text(
        """website:
  title: "SisengAI"
  site-url: https://www.sisengai.com

format:
  html:
    include-after-body: chatbot-widget.html
    include-in-header: goatcounter.html
    theme:
      light: [cosmo, html/styles.scss]
      dark: [cosmo, html/styles-dark.scss]
""",
        encoding="utf-8",
    )

    site = tmp_path / "_site"
    (site / "blog").mkdir(parents=True, exist_ok=True)
    (site / "resume").mkdir(parents=True, exist_ok=True)
    (site / "img").mkdir(parents=True, exist_ok=True)

    html_template = (
        "<!doctype html><html><head><title>{title}</title></head>"
        "<body><h1>{title}</h1><p>Content padding to ensure realistic document size.</p>{body}</body></html>"
    )
    pages = {
        "index.html": ("Home", '<a href="services.html#blueprint">Blueprint</a><a href="https://bot.sisengai.com/studio/">Studio</a>'),
        "services.html": ("Services", '<section id="blueprint"><h2>Blueprint</h2></section>'),
        "freebies.html": ("Freebies", '<a href="free-website-brief.html">Bot</a>'),
        "free-website-brief.html": ("Free Website Chatbot", "<p>Chatbot page</p>"),
        "free-job-studio.html": ("Free Job Application Studio", "<p>Studio page</p>"),
        "contact.html": ("Contact", "<p>Contact page</p>"),
        "blog/index.html": ("Blog", "<p>Blog index</p>"),
        "resume/index.html": ("CV", '<iframe src="RickyMacharm_CV_2026.pdf#toolbar=0"></iframe><a href="detail.html">Detail</a>'),
        "resume/detail.html": ("Resume Detail", "<p>Detail</p>"),
        "privacy.html": ("Privacy Policy", "<p>Privacy</p>"),
        "about.html": ("About", "<p>About</p>"),
        "404.html": ("404", "<p>Not found</p>"),
    }
    for rel, (title, body) in pages.items():
        (site / rel).write_text(html_template.format(title=title, body=body), encoding="utf-8")

    (site / "resume" / "RickyMacharm_CV_2026.pdf").write_bytes(b"%PDF-1.4\n%%EOF\n")
    (site / "search.json").write_text("[]", encoding="utf-8")
    (site / "sitemap.xml").write_text("<urlset/>", encoding="utf-8")
    (site / "img" / "ok.png").write_bytes(b"\x89PNG\r\n\x1a\n")
    return tmp_path


class TestStaticAuditsAndThemes(unittest.TestCase):
    def test_clean_fixture_passes_static_audit_and_doctor(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = _make_minimal_repo(pathlib.Path(td))
            res = vs.run_static_site_audit(repo / "_site", repo_root=repo)
            self.assertTrue(res["ok"], res)
            self.assertEqual(res["missing_theme_files"], [])
            self.assertEqual(res["broken_internal_refs"], [])
            self.assertEqual(res["broken_fragments"], [])

            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = vs.main(["doctor", "--root", str(repo), "--static-only"])
            self.assertEqual(rc, 0, buf.getvalue())

    def test_missing_dark_theme_fails_doctor_and_static_check(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = _make_minimal_repo(pathlib.Path(td), create_dark_theme=False)
            res = vs.run_static_site_audit(repo / "_site", repo_root=repo)
            self.assertFalse(res["ok"])
            self.assertEqual(res["missing_theme_files"], ["html/styles-dark.scss"])

            buf_doc = io.StringIO()
            with contextlib.redirect_stdout(buf_doc):
                rc_doc = vs.main(["--root", str(repo), "doctor", "--static-only"])
            self.assertEqual(rc_doc, 1)
            self.assertIn("html/styles-dark.scss", buf_doc.getvalue())

            buf_chk = io.StringIO()
            with contextlib.redirect_stdout(buf_chk):
                rc_chk = vs.main(["check", "--root", str(repo), "--static-only"])
            self.assertEqual(rc_chk, 1)
            self.assertIn("MISSING THEME: html/styles-dark.scss", buf_chk.getvalue())

    def test_broken_fragment_same_origin_url_and_srcset_caught(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = _make_minimal_repo(pathlib.Path(td))
            # Remove id="blueprint" from services.html
            (repo / "_site" / "services.html").write_text(
                "<!doctype html><html><head><title>Services</title></head>"
                "<body><h1>Services</h1><p>No blueprint anchor here at all, padded text.</p></body></html>",
                encoding="utf-8",
            )
            # Add broken same-origin URL and broken srcset candidate on index.html
            (repo / "_site" / "index.html").write_text(
                "<!doctype html><html><head><title>Home</title></head><body>"
                "<h1>Home</h1><p>Padding text for non-empty page.</p>"
                '<a href="services.html#blueprint">Blueprint</a>'
                '<a href="https://sisengai.com/missing-page.html">Bad Apex</a>'
                '<a href="https://www.sisengai.com/also-missing.html">Bad WWW</a>'
                '<img src="img/ok.png" srcset="img/ok.png 1x, img/missing-2x.png 2x" alt="test">'
                "</body></html>",
                encoding="utf-8",
            )
            res = vs.run_static_site_audit(repo / "_site", repo_root=repo)
            self.assertFalse(res["ok"])
            self.assertEqual(len(res["broken_fragments"]), 1)
            self.assertEqual(res["broken_fragments"][0]["fragment"], "blueprint")

            broken_hrefs = {item["href"] for item in res["broken_internal_refs"]}
            self.assertIn("https://sisengai.com/missing-page.html", broken_hrefs)
            self.assertIn("https://www.sisengai.com/also-missing.html", broken_hrefs)
            self.assertIn("img/missing-2x.png", broken_hrefs)

            # Verify default output explicitly prints broken fragments and refs
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = vs.main(["check", "--root", str(repo), "--static-only"])
            self.assertEqual(rc, 1)
            out = buf.getvalue()
            self.assertIn("BROKEN FRAGMENT:", out)
            self.assertIn("missing-2x.png", out)

    def test_venv_contamination_and_missing_titles_printed_in_default_output(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = _make_minimal_repo(pathlib.Path(td))
            venv_html = repo / "_site" / ".venv" / "templates" / "404.html"
            venv_html.parent.mkdir(parents=True, exist_ok=True)
            venv_html.write_text(
                "<html><body><p>Foreign template with no title tag and enough body text to pass length.</p></body></html>",
                encoding="utf-8",
            )
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = vs.main(["check", "--root", str(repo), "--static-only"])
            self.assertEqual(rc, 1)
            out = buf.getvalue()
            self.assertIn("CONTAMINATED _site/.venv", out)
            self.assertIn("MISSING TITLE: .venv/templates/404.html", out)


class TestShimServerRedirectsAndErrors(unittest.TestCase):
    def test_pre_head_script_shim_injection(self) -> None:
        html = '<!doctype html><html><script>throw new Error("early");</script><head><title>X</title></head><body>hi</body></html>'
        injected = vs.inject_error_shim_into_html(html)
        shim_pos = injected.index('data-siseng-verify="error-collector"')
        early_script_pos = injected.index('throw new Error("early")')
        self.assertLess(shim_pos, early_script_pos)

        normal_html = "<!doctype html><html><head><title>Y</title><script>ok();</script></head><body>hi</body></html>"
        injected_normal = vs.inject_error_shim_into_html(normal_html)
        self.assertLess(injected_normal.index("<head>"), injected_normal.index('data-siseng-verify="error-collector"'))
        self.assertLess(injected_normal.index('data-siseng-verify="error-collector"'), injected_normal.index("ok();"))

    def test_directory_trailing_slash_301_preserved_with_shim(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = _make_minimal_repo(pathlib.Path(td))
            with vs.SiteHTTPServer(repo / "_site", inject_error_shim=True, quiet=True) as srv:
                srv.begin_route()
                conn = http.client.HTTPConnection("127.0.0.1", srv.port, timeout=5)
                conn.request("GET", "/resume")
                r1 = conn.getresponse()
                r1.read()
                self.assertEqual(r1.status, 301)
                self.assertEqual(r1.getheader("Location"), "/resume/")

                conn.request("GET", "/resume/")
                r2 = conn.getresponse()
                body = r2.read().decode("utf-8")
                self.assertEqual(r2.status, 200)
                self.assertIn('data-siseng-verify="error-collector"', body)
                conn.close()

                status, final_path, hops = vs.resolve_main_doc_status(srv.get_request_log(), "/resume")
                self.assertEqual(status, 200)
                self.assertEqual(final_path, "/resume/")
                self.assertEqual([h["status"] for h in hops], [301, 200])

    def test_404_main_doc_rejected_even_on_first_route(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = _make_minimal_repo(pathlib.Path(td))
            with vs.SiteHTTPServer(repo / "_site", inject_error_shim=True, quiet=True) as srv:
                srv.begin_route()
                conn = http.client.HTTPConnection("127.0.0.1", srv.port, timeout=5)
                conn.request("GET", "/missing-route.html")
                r = conn.getresponse()
                r.read()
                self.assertEqual(r.status, 404)
                conn.close()

                status, _fp, nav_errors = vs._validate_loaded_route(
                    srv, "/missing-route.html", f"{srv.base_url}/missing-route.html"
                )
                self.assertEqual(status, 404)
                self.assertTrue(any("HTTP 404" in e for e in nav_errors))
                self.assertIn("/missing-route.html", srv.get_not_founds())

    def test_merge_and_deduplicate_errors(self) -> None:
        shim = [
            {"kind": "console.error", "message": "boom-1"},
            {"kind": "pageerror", "message": "Uncaught Error: bad-throw"},
        ]
        native_errs = [
            {"text": "Error: bad-throw\n    at http://127.0.0.1:9999/bad.html:1:10"},
            {"text": "Error: native-only"},
        ]
        native_console = [
            {"type": "error", "text": "boom-1"},
            {"type": "log", "text": "harmless info"},
            {"type": "error", "text": "console-only"},
        ]
        merged = vs.merge_and_deduplicate_errors(shim, native_errs, native_console)
        msgs = [m["message"] for m in merged]
        self.assertEqual(len(merged), 4, merged)
        self.assertIn("boom-1", msgs)
        self.assertIn("Uncaught Error: bad-throw", msgs)
        self.assertIn("Error: native-only", msgs)
        self.assertIn("console-only", msgs)


class TestCLIFlagsAndTabCleanup(unittest.TestCase):
    def test_mutually_exclusive_static_and_skip_static(self) -> None:
        parser = vs.build_parser()
        buf = io.StringIO()
        with contextlib.redirect_stderr(buf):
            with self.assertRaises(SystemExit) as ctx:
                parser.parse_args(["check", "--static-only", "--skip-static"])
        self.assertEqual(ctx.exception.code, 2)

    def test_root_flag_accepted_before_and_after_subcommand(self) -> None:
        parser = vs.build_parser()
        a1 = parser.parse_args(["--root", "/tmp/a", "doctor", "--static-only"])
        a2 = parser.parse_args(["doctor", "--root", "/tmp/b", "--static-only"])
        self.assertEqual(a1.root, "/tmp/a")
        self.assertEqual(a2.root, "/tmp/b")

    def test_tab_close_retries_and_fails_explicitly_if_tab_remains_open(self) -> None:
        tab = vs.OrcaHeadlessTab("http://127.0.0.1:45678", orca_bin="/fake/orca", close_retries=2)
        tab.page_id = "page-stuck"

        def fake_run(args: list[str], **_kwargs):
            if args[1:3] == ["tab", "list"]:
                payload = {
                    "ok": True,
                    "result": {
                        "tabs": [
                            {"browserPageId": "page-stuck", "url": f"http://127.0.0.1:45678/"}
                        ]
                    },
                }
                return mock.Mock(returncode=0, stdout=json.dumps(payload), stderr="")
            if args[1:3] == ["tab", "close"]:
                return mock.Mock(returncode=1, stdout="", stderr="transient close failure")
            raise AssertionError(f"Unexpected args: {args}")

        with mock.patch.object(vs, "run_cmd", side_effect=fake_run), mock.patch.object(vs.time, "sleep"):
            with self.assertRaises(vs.TabCleanupError):
                tab.close()
        # page_id must NOT be silently cleared when close failed
        self.assertEqual(tab.page_id, "page-stuck")

    def test_tab_close_recovers_on_second_retry(self) -> None:
        tab = vs.OrcaHeadlessTab("http://127.0.0.1:45678", orca_bin="/fake/orca", close_retries=3)
        tab.page_id = "page-flaky"
        state = {"attempts": 0, "closed": False}

        def fake_run(args: list[str], **_kwargs):
            if args[1:3] == ["tab", "list"]:
                tabs = [] if state["closed"] else [{"browserPageId": "page-flaky", "url": "http://127.0.0.1:45678/"}]
                return mock.Mock(returncode=0, stdout=json.dumps({"ok": True, "result": {"tabs": tabs}}), stderr="")
            if args[1:3] == ["tab", "close"]:
                state["attempts"] += 1
                if state["attempts"] == 1:
                    return mock.Mock(returncode=1, stdout="", stderr="temporary error")
                state["closed"] = True
                return mock.Mock(returncode=0, stdout=json.dumps({"ok": True, "result": {"closed": True}}), stderr="")
            raise AssertionError(f"Unexpected args: {args}")

        with mock.patch.object(vs, "run_cmd", side_effect=fake_run), mock.patch.object(vs.time, "sleep"):
            tab.close()
        self.assertEqual(state["attempts"], 2)
        self.assertIsNone(tab.page_id)

    def test_wait_ready_raises_on_timeout(self) -> None:
        tab = vs.OrcaHeadlessTab("http://127.0.0.1:45678", orca_bin="/fake/orca")
        tab.page_id = "page-slow"
        with mock.patch.object(tab, "eval_json", return_value={"ready": "loading", "bodyLen": 0}):
            with self.assertRaises(RuntimeError) as ctx:
                tab.wait_ready(wait_ms=0, timeout_s=0.05)
        self.assertIn("timed out", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
