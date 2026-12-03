# -*- coding: utf-8 -*-
import logging
import unittest

import helpers
from helpers import ps


class ConfigTest(unittest.TestCase):
    def test_missing_secret(self):
        cfg = helpers.config(client_secret=None)
        self.assertRaises(ps.ConfigError, ps.validate_config, cfg)

    def test_access_token_replaces_the_secret(self):
        ps.validate_config(helpers.config(client_secret=None, access_token="mock_token"))

    def test_placeholder_target_is_refused_for_load_and_check(self):
        cfg = helpers.config(target="Database Connections\\<INT connection>.sde\\sde.FMLOADER.<FEATURE_CLASS_NAME>")
        self.assertRaises(ps.ConfigError, ps.validate_config, cfg, True, True)
        ps.validate_config(cfg, needs_api=True, needs_target=False)  # dry run doesn't need it

    def test_check_does_not_need_the_secret(self):
        ps.validate_config(helpers.config(client_secret=None), needs_api=False, needs_target=True)

    def test_load_config_reads_the_environment_variable(self):
        environ = {ps.CLIENT_SECRET_ENV_VAR: "from-env"}
        cfg = ps.load_config(target_override="C:\\x.gdb\\fc", environ=environ)
        self.assertEqual(cfg.client_secret, "from-env")
        self.assertEqual(cfg.target, "C:\\x.gdb\\fc")


class SafeConsoleLoggingTest(unittest.TestCase):
    def test_non_ascii_text_on_a_cp1252_console(self):
        import io

        class Console(io.BytesIO):
            encoding = "cp1252"

            def write(self, data):
                if not isinstance(data, bytes):
                    data = data.encode(self.encoding)  # what a real cp1252 console does; raises on 'ā'
                return io.BytesIO.write(self, data)

        console = Console()
        logger = logging.getLogger("prevention_sync_console_test")
        logger.handlers = [ps._SafeStreamHandler(console)]
        logger.propagate = False
        logger.warning(u"Skipping %s", u"Brûlage – Kwākwəlaʼ")
        self.assertIn(b"Br\xfblage", console.getvalue())


class ErrorTextTest(unittest.TestCase):
    def test_unicode_message(self):
        self.assertEqual(ps._error_text(RuntimeError(u"Brûlage – Unit 3")), u"Br?lage ? Unit 3")

    def test_byte_string_message_with_non_ascii_bytes(self):
        # Python 2: unicode(e) raises UnicodeDecodeError here; the fallback decodes it as UTF-8.
        text = ps._error_text(RuntimeError(u"Brûlage".encode("utf-8")))
        self.assertIn("Br", text)
        text.encode("ascii")  # raises if anything non-ASCII got through

    def test_plain_message(self):
        self.assertEqual(ps._error_text(ps.SyncError("drop")), "drop")


class MainTest(unittest.TestCase):
    """main() wiring: exit codes, and the failure email only for load runs."""

    def setUp(self):
        self.saved = dict((name, getattr(ps, name)) for name in
                          ("load_config", "run_load", "run_dry_run", "run_check", "send_failure_email", "setup_logging"))
        self.emails = []
        ps.LOG.handlers = [logging.NullHandler()]
        ps.setup_logging = lambda *a, **k: None
        ps.send_failure_email = lambda cfg, subject, body: self.emails.append(subject)
        ps.load_config = lambda **kwargs: helpers.config()

    def tearDown(self):
        for name, value in self.saved.items():
            setattr(ps, name, value)

    def test_ok(self):
        ps.run_load = lambda cfg, summary, force=False: None
        self.assertEqual(ps.main([]), ps.EXIT_OK)
        self.assertEqual(self.emails, [])

    def test_failure_emails_and_exits_1(self):
        def fail(cfg, summary, force=False):
            raise ps.GuardError("drop")
        ps.run_load = fail
        self.assertEqual(ps.main([]), ps.EXIT_FAILED)
        self.assertEqual(len(self.emails), 1)

    def test_failed_append_says_the_layer_may_be_empty(self):
        def fail(cfg, summary, force=False):
            raise ps.LoadError("the target was truncated but Append failed")
        ps.run_load = fail
        self.assertEqual(ps.main([]), ps.EXIT_FAILED)
        self.assertIn("layer may be EMPTY", self.emails[0])

    def test_non_ascii_error_still_emails(self):
        def fail(cfg, summary, force=False):
            raise ps.LoadError(u"Append failed: Brûlage dirigé – Unit 3")
        ps.run_load = fail
        self.assertEqual(ps.main([]), ps.EXIT_FAILED)
        self.assertEqual(len(self.emails), 1)
        self.assertIn("layer may be EMPTY", self.emails[0])

    def test_config_error_exits_2_and_emails(self):
        def fail(**kwargs):
            raise ps.ConfigError("no secret")
        ps.load_config = fail
        self.assertEqual(ps.main([]), ps.EXIT_CONFIG)
        self.assertEqual(len(self.emails), 1, "a scheduled run that can't read its config still alerts")

    def test_config_error_in_check_does_not_email(self):
        def fail(**kwargs):
            raise ps.ConfigError("placeholder")
        ps.load_config = fail
        self.assertEqual(ps.main(["--check"]), ps.EXIT_CONFIG)
        self.assertEqual(self.emails, [])

    def test_unexpected_error_exits_1(self):
        def fail(cfg, summary, force=False):
            raise RuntimeError("boom")
        ps.run_load = fail
        self.assertEqual(ps.main([]), ps.EXIT_FAILED)

    def test_dry_run_failure_does_not_email(self):
        def fail(cfg, summary, output):
            raise ps.ApiError("down")
        ps.run_dry_run = fail
        self.assertEqual(ps.main(["--dry-run"]), ps.EXIT_FAILED)
        self.assertEqual(self.emails, [])

    def test_force_is_passed_through(self):
        seen = []
        ps.run_load = lambda cfg, summary, force=False: seen.append(force)
        ps.main(["--force"])
        self.assertEqual(seen, [True])


if __name__ == "__main__":
    unittest.main()
