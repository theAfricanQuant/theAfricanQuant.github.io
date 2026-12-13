#!/usr/bin/env python3
"""Unit tests for SisengAI contact-form email delivery (SMTP STARTTLS and Resend API).

All network and SMTP interactions are strictly mocked — no live emails are ever sent.
"""
from __future__ import annotations

import email.utils
import os
import shutil
import smtplib
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import requests

# Ensure CHATBOT_DATA points to a temporary directory before importing chatbot/app.py
_TEST_DATA_DIR = tempfile.mkdtemp(prefix="sisengai-contact-test-")
os.environ.setdefault("CHATBOT_DATA", _TEST_DATA_DIR)

CHATBOT_DIR = Path(__file__).resolve().parents[1]
if str(CHATBOT_DIR) not in sys.path:
    sys.path.insert(0, str(CHATBOT_DIR))

import app as chatbot_app  # noqa: E402


BASE_SMTP_ENV = {
    "SISENGAI_CONTACT_SMTP_HOST": "smtp.gmail.com",
    "SISENGAI_CONTACT_SMTP_PORT": "587",
    "SISENGAI_CONTACT_SMTP_USERNAME": "forms@sisengai.com",
    "SISENGAI_CONTACT_SMTP_PASSWORD": "super-secret-app-password",
    "SISENGAI_CONTACT_FROM": "",
    "SISENGAI_CONTACT_TO": "ricky.macharm+website@sisengai.com",
    "RESEND_API_KEY": "",
}

BASE_RESEND_ENV = {
    "SISENGAI_CONTACT_FROM": "forms@sisengai.com",
    "SISENGAI_CONTACT_TO": "ricky.macharm+website@sisengai.com",
    "RESEND_API_KEY": "re_test_secret_token_12345",
}


class ContactEmailTests(unittest.TestCase):
    def _mock_smtp_context(self, mock_smtp_cls: MagicMock) -> MagicMock:
        smtp_instance = MagicMock()
        mock_smtp_cls.return_value.__enter__.return_value = smtp_instance
        mock_smtp_cls.return_value.__exit__.return_value = False
        return smtp_instance

    @patch("app.requests.post")
    @patch("app.smtplib.SMTP")
    def test_default_smtp_path_headers_and_starttls_flow(
        self, mock_smtp_cls: MagicMock, mock_post: MagicMock
    ) -> None:
        smtp_client = self._mock_smtp_context(mock_smtp_cls)
        with patch.dict(os.environ, BASE_SMTP_ENV, clear=True):
            chatbot_app.send_contact_email(
                "Alice Smith",
                "alice@example.com",
                "Workflow automation",
                "We spend 5 hours every Friday reconciling CSV exports.",
            )

        mock_post.assert_not_called()
        mock_smtp_cls.assert_called_once_with("smtp.gmail.com", 587, timeout=30)
        smtp_client.starttls.assert_called_once_with()
        smtp_client.login.assert_called_once_with("forms@sisengai.com", "super-secret-app-password")
        smtp_client.send_message.assert_called_once()

        sent_msg = smtp_client.send_message.call_args.args[0]
        self.assertEqual(
            sent_msg["From"],
            email.utils.formataddr(("Alice Smith (SisengAI Contact)", "forms@sisengai.com")),
        )
        self.assertEqual(sent_msg["To"], "ricky.macharm+website@sisengai.com")
        self.assertEqual(
            sent_msg["Reply-To"],
            email.utils.formataddr(("Alice Smith", "alice@example.com")),
        )
        self.assertEqual(sent_msg["Subject"], "[SisengAI contact] Alice Smith — Workflow automation")
        body = sent_msg.get_content()
        self.assertIn("Name: Alice Smith", body)
        self.assertIn("Email: alice@example.com", body)
        self.assertIn("Subject: Workflow automation", body)
        self.assertIn("reconciling CSV exports", body)

    @patch("app.smtplib.SMTP")
    def test_distinct_visitors_produce_distinct_subjects_for_threading(
        self, mock_smtp_cls: MagicMock
    ) -> None:
        smtp_client = self._mock_smtp_context(mock_smtp_cls)
        with patch.dict(os.environ, BASE_SMTP_ENV, clear=True):
            chatbot_app.send_contact_email(
                "Alice Smith", "alice@example.com", "Pricing question", "Interested in automation blueprint."
            )
            chatbot_app.send_contact_email(
                "Bob Jones", "bob@example.com", "Pricing question", "Interested in workflow automation."
            )

        self.assertEqual(smtp_client.send_message.call_count, 2)
        first_subject = smtp_client.send_message.call_args_list[0].args[0]["Subject"]
        second_subject = smtp_client.send_message.call_args_list[1].args[0]["Subject"]
        self.assertEqual(first_subject, "[SisengAI contact] Alice Smith — Pricing question")
        self.assertEqual(second_subject, "[SisengAI contact] Bob Jones — Pricing question")
        self.assertNotEqual(first_subject, second_subject)

    @patch("app.smtplib.SMTP")
    def test_env_overrides_contact_from_to_and_fallback_to_smtp_username(
        self, mock_smtp_cls: MagicMock
    ) -> None:
        smtp_client = self._mock_smtp_context(mock_smtp_cls)

        # Fallback to SMTP username when SISENGAI_CONTACT_FROM and SISENGAI_CONTACT_TO are unset
        fallback_env = {
            "SISENGAI_CONTACT_SMTP_USERNAME": "ricky@sisengai.com",
            "SISENGAI_CONTACT_SMTP_PASSWORD": "app-password",
        }
        with patch.dict(os.environ, fallback_env, clear=True):
            chatbot_app.send_contact_email("Dana", "dana@example.com", "AI assistant", "Tell me more about timelines.")

        fallback_msg = smtp_client.send_message.call_args.args[0]
        self.assertEqual(
            fallback_msg["From"],
            email.utils.formataddr(("Dana (SisengAI Contact)", "ricky@sisengai.com")),
        )
        self.assertEqual(fallback_msg["To"], "ricky@sisengai.com")

        # Explicit SISENGAI_CONTACT_FROM and SISENGAI_CONTACT_TO overrides at call time
        override_env = {
            "SISENGAI_CONTACT_SMTP_HOST": "smtp.custom.local",
            "SISENGAI_CONTACT_SMTP_PORT": "2587",
            "SISENGAI_CONTACT_SMTP_USERNAME": "ricky@sisengai.com",
            "SISENGAI_CONTACT_SMTP_PASSWORD": "app-password",
            "SISENGAI_CONTACT_FROM": "forms@sisengai.com",
            "SISENGAI_CONTACT_TO": "ricky.macharm+website@sisengai.com",
            "RESEND_API_KEY": "   ",  # whitespace-only must still use SMTP
        }
        with patch.dict(os.environ, override_env, clear=True):
            chatbot_app.send_contact_email("Dana", "dana@example.com", "AI assistant", "Tell me more about timelines.")

        mock_smtp_cls.assert_called_with("smtp.custom.local", 2587, timeout=30)
        override_msg = smtp_client.send_message.call_args.args[0]
        self.assertEqual(
            override_msg["From"],
            email.utils.formataddr(("Dana (SisengAI Contact)", "forms@sisengai.com")),
        )
        self.assertEqual(override_msg["To"], "ricky.macharm+website@sisengai.com")

    @patch("app.smtplib.SMTP")
    def test_header_injection_sanitized_in_name_and_subject(self, mock_smtp_cls: MagicMock) -> None:
        smtp_client = self._mock_smtp_context(mock_smtp_cls)
        with patch.dict(os.environ, BASE_SMTP_ENV, clear=True):
            chatbot_app.send_contact_email(
                "Alice\r\nBcc: attacker@evil.com\x00\x07\x1f\x7f",
                "alice@example.com",
                "Inquiry\r\nCc: bad@evil.com\nX-Injected: yes\x0b\x0c",
                "Normal message body content here.",
            )

        sent_msg = smtp_client.send_message.call_args.args[0]
        self.assertIsNone(sent_msg["Bcc"])
        self.assertIsNone(sent_msg["Cc"])
        self.assertIsNone(sent_msg["X-Injected"])

        for header_name in ("From", "To", "Reply-To", "Subject"):
            val = sent_msg[header_name]
            self.assertNotIn("\r", val)
            self.assertNotIn("\n", val)
            self.assertFalse(any(ord(ch) < 32 or ord(ch) == 127 for ch in val))

        raw_headers = sent_msg.as_string().split("\n\n", 1)[0]
        header_keys = [
            line.split(":", 1)[0].strip().lower()
            for line in raw_headers.splitlines()
            if line and not line[0].isspace() and ":" in line
        ]
        self.assertNotIn("bcc", header_keys)
        self.assertNotIn("cc", header_keys)
        self.assertNotIn("x-injected", header_keys)

    @patch("app.smtplib.SMTP")
    def test_header_injection_rejected_in_visitor_from_and_to_addresses(
        self, mock_smtp_cls: MagicMock
    ) -> None:
        with patch.dict(os.environ, BASE_SMTP_ENV, clear=True):
            for bad_email in (
                "alice@example.com\r\nBcc: attacker@evil.com",
                "alice@example.com\n",
                "alice\x00@example.com",
                "alice@example.com, attacker@evil.com",
                "not-an-email",
            ):
                with self.subTest(bad_email=bad_email):
                    with self.assertRaises(ValueError):
                        chatbot_app.send_contact_email(
                            "Alice", bad_email, "Question", "Valid message body text."
                        )

        bad_from_env = dict(BASE_SMTP_ENV, SISENGAI_CONTACT_FROM="forms@sisengai.com\r\nBcc: evil@example.com")
        with patch.dict(os.environ, bad_from_env, clear=True):
            with self.assertRaises(ValueError):
                chatbot_app.send_contact_email("Alice", "alice@example.com", "Question", "Valid message body text.")

        bad_to_env = dict(BASE_SMTP_ENV, SISENGAI_CONTACT_TO="ricky@sisengai.com\nCc: evil@example.com")
        with patch.dict(os.environ, bad_to_env, clear=True):
            with self.assertRaises(ValueError):
                chatbot_app.send_contact_email("Alice", "alice@example.com", "Question", "Valid message body text.")

        mock_smtp_cls.assert_not_called()

    @patch("app.smtplib.SMTP")
    @patch("app.requests.post")
    def test_resend_api_path_payload_auth_and_skips_smtp(
        self, mock_post: MagicMock, mock_smtp_cls: MagicMock
    ) -> None:
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_post.return_value = mock_resp

        with patch.dict(os.environ, BASE_RESEND_ENV, clear=True):
            chatbot_app.send_contact_email(
                "Alice Smith",
                "alice@example.com",
                "Client research assistant",
                "Looking to automate weekly client briefings.",
            )

        mock_smtp_cls.assert_not_called()
        mock_post.assert_called_once()
        call_args = mock_post.call_args
        self.assertEqual(call_args.args[0], "https://api.resend.com/emails")
        self.assertEqual(call_args.kwargs["timeout"], 30)
        self.assertEqual(
            call_args.kwargs["headers"],
            {
                "Authorization": "Bearer re_test_secret_token_12345",
                "Content-Type": "application/json",
            },
        )
        payload = call_args.kwargs["json"]
        # Resend JSON payload uses raw (quoted) display names, not RFC 2047 encoded words
        self.assertEqual(payload["from"], '"Alice Smith (SisengAI Contact)" <forms@sisengai.com>')
        self.assertEqual(payload["to"], ["ricky.macharm+website@sisengai.com"])
        self.assertEqual(payload["reply_to"], '"Alice Smith" <alice@example.com>')
        self.assertEqual(payload["subject"], "[SisengAI contact] Alice Smith — Client research assistant")
        self.assertIn("Looking to automate weekly client briefings.", payload["text"])

    @patch("app.smtplib.SMTP")
    @patch("app.requests.post")
    def test_resend_error_handling_never_leaks_api_key(
        self, mock_post: MagicMock, mock_smtp_cls: MagicMock
    ) -> None:
        secret = BASE_RESEND_ENV["RESEND_API_KEY"]

        # 1. HTTP 422 error (even if upstream echoes the key)
        err_resp = MagicMock()
        err_resp.status_code = 422
        err_resp.json.return_value = {"message": f"Invalid key {secret}"}
        mock_post.return_value = err_resp
        with patch.dict(os.environ, BASE_RESEND_ENV, clear=True):
            with self.assertRaises(RuntimeError) as ctx:
                chatbot_app.send_contact_email("Alice", "alice@example.com", "Help", "Message body here.")
        self.assertIn("HTTP 422", str(ctx.exception))
        self.assertNotIn(secret, str(ctx.exception))

        # 2. Timeout error
        mock_post.side_effect = requests.Timeout("timed out")
        with patch.dict(os.environ, BASE_RESEND_ENV, clear=True):
            with self.assertRaises(RuntimeError) as ctx:
                chatbot_app.send_contact_email("Alice", "alice@example.com", "Help", "Message body here.")
        self.assertIn("timed out", str(ctx.exception))
        self.assertNotIn(secret, str(ctx.exception))

        # 3. Network connection error
        mock_post.side_effect = requests.ConnectionError("dns failure")
        with patch.dict(os.environ, BASE_RESEND_ENV, clear=True):
            with self.assertRaises(RuntimeError) as ctx:
                chatbot_app.send_contact_email("Alice", "alice@example.com", "Help", "Message body here.")
        self.assertIn("network error", str(ctx.exception))
        self.assertNotIn(secret, str(ctx.exception))

        mock_smtp_cls.assert_not_called()

    @patch("app.smtplib.SMTP")
    def test_smtp_error_handling_never_leaks_password(self, mock_smtp_cls: MagicMock) -> None:
        smtp_client = self._mock_smtp_context(mock_smtp_cls)
        secret_pw = BASE_SMTP_ENV["SISENGAI_CONTACT_SMTP_PASSWORD"]
        smtp_client.login.side_effect = smtplib.SMTPAuthenticationError(535, f"bad password {secret_pw}".encode())

        with patch.dict(os.environ, BASE_SMTP_ENV, clear=True):
            with self.assertRaises(RuntimeError) as ctx:
                chatbot_app.send_contact_email("Alice", "alice@example.com", "Help", "Message body here.")
        self.assertIn("SMTP delivery failed", str(ctx.exception))
        self.assertNotIn(secret_pw, str(ctx.exception))

    @patch("app.smtplib.SMTP")
    def test_unicode_and_quoted_display_names_and_subjects(self, mock_smtp_cls: MagicMock) -> None:
        smtp_client = self._mock_smtp_context(mock_smtp_cls)
        with patch.dict(os.environ, BASE_SMTP_ENV, clear=True):
            chatbot_app.send_contact_email(
                'José "Pepe" García, Jr.',
                "jose@example.com",
                "Automatización — café workflow",
                "Hola Ricky, let's automate our weekly summaries.",
            )

        sent_msg = smtp_client.send_message.call_args.args[0]
        self.assertIn("forms@sisengai.com", sent_msg["From"])
        self.assertIn("José", sent_msg["From"])
        self.assertIn("jose@example.com", sent_msg["Reply-To"])
        self.assertEqual(
            sent_msg["Subject"],
            '[SisengAI contact] José "Pepe" García, Jr. — Automatización — café workflow',
        )
        # Ensure MIME serialization succeeds cleanly without header defects
        serialized = sent_msg.as_string()
        self.assertIn("From:", serialized)
        self.assertIn("Reply-To:", serialized)

    @patch("app.smtplib.SMTP")
    def test_whitespace_and_control_only_inputs_use_safe_fallbacks(self, mock_smtp_cls: MagicMock) -> None:
        smtp_client = self._mock_smtp_context(mock_smtp_cls)
        with patch.dict(os.environ, BASE_SMTP_ENV, clear=True):
            chatbot_app.send_contact_email(
                " \r\n\t\x00\x1f ",
                "visitor@example.com",
                "\r\n\x07   ",
                "Actual message content here.",
            )

        sent_msg = smtp_client.send_message.call_args.args[0]
        self.assertEqual(
            sent_msg["From"],
            email.utils.formataddr(("Website Visitor (SisengAI Contact)", "forms@sisengai.com")),
        )
        self.assertEqual(
            sent_msg["Reply-To"],
            email.utils.formataddr(("Website Visitor", "visitor@example.com")),
        )
        self.assertEqual(sent_msg["Subject"], "[SisengAI contact] Website Visitor — Website inquiry")

    @patch("app.smtplib.SMTP")
    @patch("app.requests.post")
    def test_missing_required_config_raises_clean_runtime_error(
        self, mock_post: MagicMock, mock_smtp_cls: MagicMock
    ) -> None:
        # Missing SMTP credentials
        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(RuntimeError) as ctx:
                chatbot_app.send_contact_email("Alice", "alice@example.com", "Help", "Message body here.")
        self.assertIn("SMTP not configured", str(ctx.exception))

        # Resend configured but missing sender
        with patch.dict(
            os.environ,
            {"RESEND_API_KEY": "re_test_123", "SISENGAI_CONTACT_TO": "ricky@sisengai.com"},
            clear=True,
        ):
            with self.assertRaises(RuntimeError) as ctx:
                chatbot_app.send_contact_email("Alice", "alice@example.com", "Help", "Message body here.")
        self.assertIn("SISENGAI_CONTACT_FROM", str(ctx.exception))

        # Resend configured but missing recipient
        with patch.dict(
            os.environ,
            {"RESEND_API_KEY": "re_test_123", "SISENGAI_CONTACT_FROM": "forms@sisengai.com"},
            clear=True,
        ):
            with self.assertRaises(RuntimeError) as ctx:
                chatbot_app.send_contact_email("Alice", "alice@example.com", "Help", "Message body here.")
        self.assertIn("SISENGAI_CONTACT_TO", str(ctx.exception))

        # Invalid SMTP port
        with patch.dict(
            os.environ,
            dict(BASE_SMTP_ENV, SISENGAI_CONTACT_SMTP_PORT="not-a-port"),
            clear=True,
        ):
            with self.assertRaises(RuntimeError) as ctx:
                chatbot_app.send_contact_email("Alice", "alice@example.com", "Help", "Message body here.")
        self.assertIn("SISENGAI_CONTACT_SMTP_PORT", str(ctx.exception))

        mock_post.assert_not_called()
        mock_smtp_cls.assert_not_called()

    @patch("app.smtplib.SMTP")
    def test_display_name_in_contact_from_env_is_normalized(self, mock_smtp_cls: MagicMock) -> None:
        smtp_client = self._mock_smtp_context(mock_smtp_cls)
        env = dict(BASE_SMTP_ENV, SISENGAI_CONTACT_FROM="SisengAI Forms <forms@sisengai.com>")
        with patch.dict(os.environ, env, clear=True):
            chatbot_app.send_contact_email("Alice", "alice@example.com", "Hello", "Checking display name env var.")

        sent_msg = smtp_client.send_message.call_args.args[0]
        self.assertEqual(
            sent_msg["From"],
            email.utils.formataddr(("Alice (SisengAI Contact)", "forms@sisengai.com")),
        )

    @patch("app.smtplib.SMTP")
    @patch("app.requests.post")
    def test_resend_sanitizes_injected_headers_in_json_payload(
        self, mock_post: MagicMock, mock_smtp_cls: MagicMock
    ) -> None:
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_post.return_value = mock_resp

        with patch.dict(os.environ, BASE_RESEND_ENV, clear=True):
            chatbot_app.send_contact_email(
                "Alice\r\nBcc: attacker@evil.com",
                "alice@example.com",
                "Question\r\nCc: bad@evil.com\x00",
                "Legitimate inquiry body.",
            )

        mock_smtp_cls.assert_not_called()
        payload = mock_post.call_args.kwargs["json"]
        for field in ("from", "reply_to", "subject"):
            self.assertNotIn("\r", payload[field])
            self.assertNotIn("\n", payload[field])
            self.assertFalse(any(ord(ch) < 32 or ord(ch) == 127 for ch in payload[field]))
        self.assertEqual(payload["to"], ["ricky.macharm+website@sisengai.com"])

    @patch("app.smtplib.SMTP")
    @patch("app.requests.post")
    def test_resend_payload_keeps_utf8_display_name_raw(
        self, mock_post: MagicMock, mock_smtp_cls: MagicMock
    ) -> None:
        """Resend accepts UTF-8 in JSON, so non-ASCII names must not be RFC 2047 encoded."""
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_post.return_value = mock_resp

        with patch.dict(os.environ, BASE_RESEND_ENV, clear=True):
            chatbot_app.send_contact_email(
                "Jörg Müller",
                "joerg@example.com",
                "Anfrage",
                "Bitte um ein Angebot für ein Kunden-Dashboard.",
            )

        payload = mock_post.call_args.kwargs["json"]
        self.assertEqual(payload["from"], '"Jörg Müller (SisengAI Contact)" <forms@sisengai.com>')
        self.assertEqual(payload["reply_to"], '"Jörg Müller" <joerg@example.com>')
        self.assertNotIn("=?", payload["from"])
        self.assertNotIn("=?", payload["reply_to"])
        self.assertEqual(payload["subject"], "[SisengAI contact] Jörg Müller — Anfrage")

    @patch("app.smtplib.SMTP")
    @patch("app.requests.post")
    def test_resend_display_name_cannot_break_out_of_quotes(
        self, mock_post: MagicMock, mock_smtp_cls: MagicMock
    ) -> None:
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_post.return_value = mock_resp

        with patch.dict(os.environ, BASE_RESEND_ENV, clear=True):
            chatbot_app.send_contact_email(
                'Mallory" <attacker@evil.com>',
                "mallory@example.com",
                "Hi",
                "Message body here.",
            )

        payload = mock_post.call_args.kwargs["json"]
        # Exactly the two quoting quotes around the display name — no breakout
        self.assertEqual(payload["from"].count('"'), 2)
        self.assertTrue(payload["from"].endswith("<forms@sisengai.com>"))
        self.assertEqual(payload["reply_to"].count('"'), 2)
        self.assertTrue(payload["reply_to"].endswith("<mallory@example.com>"))

    @patch("app.smtplib.SMTP")
    @patch("app.requests.post")
    def test_resend_path_ignores_stale_smtp_port_env(
        self, mock_post: MagicMock, mock_smtp_cls: MagicMock
    ) -> None:
        """Resend-only deploys must not fail on an unused/stale SMTP port value."""
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_post.return_value = mock_resp
        for bad_port in ("not-a-port", "   ", ""):
            with self.subTest(port=bad_port):
                env = dict(BASE_RESEND_ENV, SISENGAI_CONTACT_SMTP_PORT=bad_port)
                with patch.dict(os.environ, env, clear=True):
                    chatbot_app.send_contact_email(
                        "Alice", "alice@example.com", "Hello", "Message body here."
                    )
        mock_smtp_cls.assert_not_called()
        self.assertEqual(mock_post.call_count, 3)

    @patch("app.smtplib.SMTP")
    @patch("app.requests.post")
    def test_smtp_path_defaults_to_587_on_empty_or_whitespace_port(
        self, mock_post: MagicMock, mock_smtp_cls: MagicMock
    ) -> None:
        """Unset/empty/whitespace SMTP port falls back to 587 when SMTP is selected."""
        self._mock_smtp_context(mock_smtp_cls)
        for port_value in ("", "   "):
            with self.subTest(port=port_value):
                env = dict(BASE_SMTP_ENV, SISENGAI_CONTACT_SMTP_PORT=port_value)
                with patch.dict(os.environ, env, clear=True):
                    chatbot_app.send_contact_email(
                        "Alice", "alice@example.com", "Hello", "Message body here."
                    )
        self.assertEqual(mock_smtp_cls.call_count, 2)
        for call in mock_smtp_cls.call_args_list:
            self.assertEqual(call.args[0], "smtp.gmail.com")
            self.assertEqual(call.args[1], 587)
        mock_post.assert_not_called()

    def test_module_import_survives_empty_or_invalid_smtp_port_env(self) -> None:
        """Importing chatbot/app.py must not crash when SMTP port env is empty/non-numeric
        (e.g. a Resend-only deploy that clears the SMTP vars)."""
        env = dict(os.environ)
        env["CHATBOT_DATA"] = _TEST_DATA_DIR
        for bad_port in ("", "not-a-port"):
            env["SISENGAI_CONTACT_SMTP_PORT"] = bad_port
            proc = subprocess.run(
                [sys.executable, "-c", "import app"],
                cwd=str(CHATBOT_DIR),
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(proc.returncode, 0, msg=f"import failed with port={bad_port!r}: {proc.stderr}")


def tearDownModule() -> None:
    shutil.rmtree(_TEST_DATA_DIR, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
