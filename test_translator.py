import io
import json
import sys
import tempfile
import unittest
import zipfile
from contextlib import redirect_stdout, redirect_stderr
from pathlib import Path
from unittest.mock import patch

import translator
from epub_translator.api import DeepSeekClient, TranslationError
from epub_translator.config import load_config
from epub_translator.pipeline import translate


class TranslatorTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.cfg = load_config()
        self.cfg.cache_dir = str(self.root / "cache")
        self.book = self.root / "input.epub"
        self.output = self.root / "output.epub"
        with zipfile.ZipFile(self.book, "w") as z:
            z.writestr("chapter.xhtml", "<html><body><p>Hello world</p></body></html>")

    def test_bad_responses(self):
        client = DeepSeekClient(self.cfg, "", "test")
        with patch.object(client, "_post") as post:
            for value in [None, "", " ", 3, "[[0]]"]:
                content = json.dumps({"translations": [value]})
                post.return_value = {"choices": [{"message": {"content": content}}]}
                with self.assertRaises(TranslationError):
                    client.translate_batch(["Hello [[0]]"])
            post.return_value = {"choices": [{"message": {"content": "Oi"},
                                              "finish_reason": "length"}]}
            with self.assertRaises(TranslationError):
                client.translate_one("Hello")

    def test_cache_and_dry_run(self):
        with zipfile.ZipFile(self.book) as z, patch.object(
                DeepSeekClient, "translate_batch", return_value=["Olá mundo"]) as batch:
            translate(z, z.namelist(), self.cfg, self.output)
            _, stats = translate(z, z.namelist(), self.cfg, dry_run=True)
            self.assertEqual(stats["chunks_cached"], 1)
            self.cfg.model += "-changed"
            _, stats = translate(z, z.namelist(), self.cfg, dry_run=True)
            self.assertEqual(stats["chunks_pending"], 1)
            self.assertEqual(stats["chunks_translated"], 0)
            batch.assert_called_once()
        with zipfile.ZipFile(self.output) as z:
            self.assertIn("Olá mundo", z.read("chapter.xhtml").decode())

    def test_failed_validation_preserves_output(self):
        self.output.write_bytes(b"previous")
        with zipfile.ZipFile(self.book) as z, patch(
                "epub_translator.epub_io.validate_images", side_effect=RuntimeError):
            with self.assertRaises(RuntimeError):
                translate(z, [], self.cfg, self.output)
        self.assertEqual(self.output.read_bytes(), b"previous")

    def cli(self, *options):
        args = ["translator.py", "translate", "-i", str(self.book), *options]
        self.cfg.api_key = "fake"
        with patch.object(sys, "argv", args), patch.object(
                translator, "load_config", return_value=self.cfg), redirect_stdout(
                io.StringIO()), redirect_stderr(io.StringIO()):
            return translator.main()

    def test_path_conflicts(self):
        self.output.symlink_to(self.book)
        for flag in ["--report", "--output"]:
            with self.assertRaises(SystemExit):
                self.cli(flag, str(self.output))

    def test_partial_report(self):
        report = self.root / "report.json"
        with patch("epub_translator.epub_io.get_content_files", return_value=["chapter.xhtml"]), patch(
                "epub_translator.pipeline.translate_chunk", side_effect=TranslationError("test")):
            status = self.cli("--report", str(report), "--retry-rounds", "0")
        self.assertEqual(status, 2)
        self.assertEqual(json.loads(report.read_text())["stats"]["chunks_failed"], 1)
