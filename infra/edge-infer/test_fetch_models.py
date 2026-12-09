"""Offline checks for downloading one artifact into the backend cache."""

import importlib.util
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

HERE = Path(__file__).parent
SPEC = importlib.util.spec_from_file_location("fetch_models", HERE / "fetch-models.py")
fetch_models = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(fetch_models)
CARD = HERE / "testdata" / "models.json"


class RuntimeDownloadTests(unittest.TestCase):
    def setUp(self):
        cache = tempfile.TemporaryDirectory()
        self.addCleanup(cache.cleanup)
        self.cache = Path(cache.name)

    def test_missing_runtime_token_does_not_download(self):
        with (
            patch.dict(os.environ, {"HF_TOKEN": ""}),
            patch.object(subprocess, "run") as curl,
            self.assertRaisesRegex(ValueError, "HF_TOKEN"),
        ):
            fetch_models.package(CARD, self.cache, False, "detector")
        curl.assert_not_called()
        self.assertEqual(list(self.cache.iterdir()), [])

    def test_checksum_mismatch_discards_the_download(self):
        with self.assertRaisesRegex(ValueError, "detector SHA-256 mismatch"):
            self.download(b"wrong weights")
        self.assertEqual(list(self.cache.iterdir()), [])

    def test_verified_download_publishes_only_the_requested_role(self):
        weights = (CARD.parent / "model.txt").read_bytes()
        self.download(weights)
        self.assertEqual([file.name for file in self.cache.iterdir()], ["detector.onnx"])
        self.assertEqual((self.cache / "detector.onnx").read_bytes(), weights)

    def download(self, contents):
        def curl(args, *, input, env, **kwargs):
            self.assertEqual(input, "Authorization: Bearer fake-token\n")
            self.assertNotIn("HF_TOKEN", env)
            self.assertFalse(any("fake-token" in arg for arg in args))
            Path(args[args.index("--output") + 1]).write_bytes(contents)
            return subprocess.CompletedProcess(args, 0)

        with patch.dict(os.environ, {"HF_TOKEN": "fake-token"}), patch.object(
            subprocess, "run", side_effect=curl
        ):
            fetch_models.package(CARD, self.cache, False, "detector")
