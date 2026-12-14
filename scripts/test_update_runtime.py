from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

import update


class UpdateRuntimeTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        self.source = root / "source"
        (self.source / "node_modules" / "@electron" / "asar").mkdir(parents=True)
        self.sources = root / "official"
        (self.sources / "ChatGPT-26605.app").mkdir(parents=True)
        self.runtime = self.sources / "ChatGPT-41015.app"
        self.runtime.mkdir()
        self.app = root / "Router.app"
        self.info = {"CFBundleName": "Router", "CodexMuxSigningTeamIdentifier": "adhoc", "CodexMuxRuntimeVersion": "0.178.0-alpha.5"}
        self.patcher = SimpleNamespace(SUPPORTED_CODEX_RUNTIMES={
            ("26.1212.21740", "41015"): ("0.178.0-alpha.5", "hash", ("26605",)),
        })
        for patch in (
            mock.patch.object(update, "SOURCES", self.sources),
            mock.patch.object(update, "ROOT", root),
            mock.patch.object(update, "STAGE", root / "stage"),
            mock.patch.object(update, "installed", return_value=self.info),
            mock.patch.object(update, "load_module", return_value=self.patcher),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def build(self):
        update.build_stage(self.source, self.app, "0.31.0", "26605", None)

    def test_preserves_installed_runtime_override(self):
        with mock.patch.object(update, "run") as run:
            self.build()
            command = run.call_args_list[0].args[0]
            self.assertEqual(command[command.index("--codex-source") + 1], str(self.runtime))
            self.assertIn("--allow-adhoc-signing", command)
            self.assertEqual(len(run.call_args_list), 2)

    def test_default_build_keeps_its_bundled_runtime(self):
        self.info.pop("CodexMuxRuntimeVersion")
        with mock.patch.object(update, "run") as run:
            self.build()
            self.assertNotIn("--codex-source", run.call_args_list[0].args[0])

    def test_missing_runtime_does_not_silently_downgrade(self):
        self.runtime.rmdir()
        with mock.patch.object(update, "run") as run:
            with self.assertRaisesRegex(RuntimeError, "restore the official runtime"):
                self.build()
            run.assert_not_called()

    def test_unapproved_runtime_does_not_silently_downgrade(self):
        self.patcher.SUPPORTED_CODEX_RUNTIMES.clear()
        with mock.patch.object(update, "run") as run:
            with self.assertRaisesRegex(RuntimeError, "cannot preserve Codex runtime"):
                self.build()
            run.assert_not_called()

    def test_release_without_override_support_does_not_downgrade(self):
        del self.patcher.SUPPORTED_CODEX_RUNTIMES
        with mock.patch.object(update, "run") as run:
            with self.assertRaisesRegex(RuntimeError, "cannot preserve Codex runtime"):
                self.build()
            run.assert_not_called()
