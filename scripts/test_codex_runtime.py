import hashlib
from pathlib import Path
import plistlib
import tempfile
import unittest
from unittest import mock

import patch_app


class CodexRuntimeTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.source = Path(temporary.name).resolve() / "ChatGPT.app"
        resources = self.source / "Contents" / "Resources"
        self.executable = patch_app.codex_entrypoint(resources)
        self.executable.parent.mkdir(parents=True)
        self.executable.write_bytes(b"approved runtime")
        self.info_path = self.source / "Contents" / "Info.plist"
        self.info_path.write_bytes(plistlib.dumps({
            "CFBundleShortVersionString": "test-version", "CFBundleVersion": "123",
        }))
        self.approved = {("test-version", "123"): (
            "0.178.0-alpha.5", hashlib.sha256(self.executable.read_bytes()).hexdigest(), ("26605",),
        )}
        patch = mock.patch.object(patch_app, "SUPPORTED_CODEX_RUNTIMES", self.approved)
        patch.start()
        self.addCleanup(patch.stop)

    def test_unknown_source_is_rejected_without_execution(self):
        self.approved.clear()
        with mock.patch.object(patch_app, "output") as execute:
            with self.assertRaisesRegex(RuntimeError, "unsupported Codex runtime"):
                patch_app.validated_codex_runtime(self.source, "26605")
            execute.assert_not_called()

    def test_untested_desktop_combination_is_rejected(self):
        with mock.patch.object(patch_app, "output") as execute:
            with self.assertRaisesRegex(RuntimeError, "not approved for desktop"):
                patch_app.validated_codex_runtime(self.source, "unverified")
            execute.assert_not_called()

    def test_changed_executable_is_rejected_without_execution(self):
        self.executable.write_bytes(b"changed runtime")
        with mock.patch.object(patch_app, "output") as execute:
            with self.assertRaisesRegex(RuntimeError, "hash is not approved"):
                patch_app.validated_codex_runtime(self.source, "26605")
            execute.assert_not_called()

    def test_invalid_signature_is_rejected_without_execution(self):
        with mock.patch.object(patch_app, "verify_signed_code", side_effect=RuntimeError("bad signature")), mock.patch.object(patch_app, "output") as execute:
            with self.assertRaisesRegex(RuntimeError, "bad signature"):
                patch_app.validated_codex_runtime(self.source, "26605")
            execute.assert_not_called()

    def test_wrong_version_is_rejected(self):
        with mock.patch.object(patch_app, "verify_signed_code"), mock.patch.object(patch_app, "output", return_value="codex-cli 0.167.0"):
            with self.assertRaisesRegex(RuntimeError, "version does not match"):
                patch_app.validated_codex_runtime(self.source, "26605")

    def test_verified_runtime_includes_its_companion_files(self):
        resources = self.source / "Contents" / "Resources"
        runtime = resources / "codex-cli"
        companion = runtime / "bin" / "codex-code-mode-host"
        companion.parent.mkdir()
        companion.write_bytes(b"matching host")
        with mock.patch.object(patch_app, "verify_signed_code") as verify, mock.patch.object(patch_app, "output", return_value="codex-cli 0.178.0-alpha.5"):
            self.assertEqual(patch_app.validated_codex_runtime(self.source, "26605"), (runtime, "0.178.0-alpha.5"))
            self.assertEqual(verify.call_args_list, [
                mock.call(self.source, patch_app.OPENAI_DESKTOP_CODE_IDENTIFIER, patch_app.OPENAI_DISTRIBUTION_TEAM_IDENTIFIER),
                mock.call(patch_app.codex_cli_app(resources), "codex", patch_app.OPENAI_DISTRIBUTION_TEAM_IDENTIFIER),
            ])
        destination = self.source.parent / "staged" / "Resources"
        (destination / "codex-cli").mkdir(parents=True)
        (destination / "codex-cli" / "old-host").write_text("old")
        patch_app.install_codex_runtime(runtime, destination)
        self.assertFalse((destination / "codex-cli" / "old-host").exists())
        self.assertEqual((destination / "codex-cli" / "bin" / "codex-code-mode-host").read_bytes(), b"matching host")
        self.assertEqual(patch_app.codex_entrypoint(destination).read_bytes(), self.executable.read_bytes())
        self.assertEqual(companion.read_bytes(), b"matching host")
