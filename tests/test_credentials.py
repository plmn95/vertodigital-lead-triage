import getpass
import io
import os
import stat
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from lead_triage.__main__ import main
from lead_triage.credentials import credential
from lead_triage.haiku import Haiku


class CredentialTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.local = self.root / ".env.local"
        self.enterContext(patch("lead_triage.credentials.LOCAL_FILE", self.local))
        self.enterContext(patch.dict(os.environ, {}, clear=True))

    def test_setup_writes_private_file_and_reports_only_status(self):
        output = io.StringIO()
        with patch("getpass.getpass", side_effect=["dummy key's #value", ""]), redirect_stdout(output):
            self.assertEqual(main(["--db", str(self.root / "state.sqlite"), "setup"]), 0)

        self.assertEqual(list(self.root.iterdir()), [self.local])
        self.assertEqual(stat.S_IMODE(self.local.stat().st_mode), 0o600)
        self.assertEqual(Haiku().api_key, "dummy key's #value")
        self.assertEqual(output.getvalue(), "ANTHROPIC_API_KEY: configured\nSLACK_WEBHOOK_URL: not configured\n")

    def test_blank_preserves_quoted_value_and_update_preserves_unrelated_lines(self):
        original = b"# comment\r\nexport ANTHROPIC_API_KEY='dummy `literal` $HOME'\r\nEXTRA=unchanged\r\n"
        self.local.write_bytes(original + b"SLACK_WEBHOOK_URL=old\r\n")
        with patch("getpass.getpass", side_effect=["", "https://example.test/dummy"]), redirect_stdout(io.StringIO()):
            self.assertEqual(main(["setup"]), 0)

        self.assertEqual(self.local.read_bytes(), original + b"SLACK_WEBHOOK_URL=https://example.test/dummy\r\n")
        self.assertEqual(credential("ANTHROPIC_API_KEY"), "dummy `literal` $HOME")
        self.assertEqual(credential("SLACK_WEBHOOK_URL"), "https://example.test/dummy")

    def test_environment_precedence_skips_reading_local_file(self):
        self.local.mkdir()
        with patch.dict(os.environ, {"ANTHROPIC_API_KEY": "dummy-env"}):
            self.assertEqual(Haiku().api_key, "dummy-env")

    def test_setup_secures_existing_file_even_if_both_fields_are_skipped(self):
        original = b"ANTHROPIC_API_KEY=dummy-existing\nEXTRA=unchanged\n"
        self.local.write_bytes(original)
        self.local.chmod(0o644)
        with self.assertRaisesRegex(ValueError, "owner-only"):
            credential("ANTHROPIC_API_KEY")
        with patch("getpass.getpass", side_effect=["", ""]), redirect_stdout(io.StringIO()):
            self.assertEqual(main(["setup"]), 0)
        self.assertEqual(stat.S_IMODE(self.local.stat().st_mode), 0o600)
        self.assertEqual(self.local.read_bytes(), original)
        self.assertEqual(credential("ANTHROPIC_API_KEY"), "dummy-existing")

    def test_local_file_does_not_follow_symlinks(self):
        other_file = self.root / "other"
        original = b"ANTHROPIC_API_KEY=dummy-other\n"
        other_file.write_bytes(original)
        other_file.chmod(0o600)
        self.local.symlink_to(other_file)
        with self.assertRaises(ValueError):
            credential("ANTHROPIC_API_KEY")
        with patch("getpass.getpass", side_effect=["dummy-new", ""]), redirect_stderr(io.StringIO()):
            self.assertEqual(main(["setup"]), 1)
        self.assertTrue(self.local.is_symlink())
        self.assertEqual(other_file.read_bytes(), original)

    def test_setup_does_not_change_permissions_on_a_hard_link_target(self):
        other_file = self.root / "other"
        original = b"ANTHROPIC_API_KEY=dummy-other\n"
        other_file.write_bytes(original)
        other_file.chmod(0o644)
        os.link(other_file, self.local)
        with patch("getpass.getpass", side_effect=["", ""]), redirect_stderr(io.StringIO()):
            self.assertEqual(main(["setup"]), 1)
        self.assertEqual(stat.S_IMODE(other_file.stat().st_mode), 0o644)
        self.assertEqual(other_file.read_bytes(), original)

    def test_hidden_input_failure_does_not_save_partial_setup(self):
        with patch("getpass.getpass", side_effect=["dummy-key", getpass.GetPassWarning]), redirect_stderr(io.StringIO()):
            self.assertEqual(main(["setup"]), 1)
        self.assertFalse(self.local.exists())
