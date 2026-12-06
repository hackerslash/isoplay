import io
import os
import runpy
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import build
from isoplay import runtime
from isoplay.bluray import DECRYPTION_LIBS, LOADER_SUFFIX
from isoplay.runtime import configure_bluray_decryption


class BluRayRuntimeTests(unittest.TestCase):
    def test_an_external_libmpv_bundle_configures_its_providers(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, clear=True):
            directory = Path(tmp)
            mpv = directory / runtime.LIB
            mpv.touch()
            aacs = directory / DECRYPTION_LIBS["libaacs"]
            aacs.touch()
            os.environ["LIBMPV_PATH"] = str(mpv)
            with patch("sys._MEIPASS", str(directory), create=True), patch("sys.platform", "linux"):
                runpy.run_path(runtime.__file__)
            self.assertEqual(os.environ["LIBAACS_PATH"], str(aacs).removesuffix(LOADER_SUFFIX))

    def test_bundle_paths_are_configured_without_overriding_user_paths(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, clear=True):
            directory = Path(tmp)
            aacs = directory / DECRYPTION_LIBS["libaacs"]
            aacs.touch()
            with patch("isoplay.runtime.sys.platform", "linux"):
                configure_bluray_decryption(directory)
                automatic_path = str(aacs).removesuffix(LOADER_SUFFIX)
                self.assertEqual(os.environ["LIBAACS_PATH"], automatic_path)
                self.assertNotIn("LIBBDPLUS_PATH", os.environ)

                os.environ["LIBAACS_PATH"] = "custom-libaacs"
                configure_bluray_decryption(directory)
                self.assertEqual(os.environ["LIBAACS_PATH"], "custom-libaacs")


class BundleBuildTests(unittest.TestCase):
    def test_smoke_check_uses_bundled_decryption_providers(self):
        overrides = {name: "external" for name in ("HDDVD_LIB", "LIBAACS_PATH", "LIBBDPLUS_PATH")}
        with patch.dict(os.environ, overrides), patch("build.subprocess.run") as run:
            build.check("isoplay")
        env = run.call_args.kwargs["env"]
        self.assertEqual(env["ISOPLAY_CHECK_QT"], "1")
        self.assertFalse(overrides.keys() & env.keys())

    def test_an_interrupted_download_leaves_no_cached_file(self):
        class InterruptedDownload(io.BytesIO):
            def read(self, size=-1):
                if self.tell():
                    raise OSError("connection lost")
                return super().read(size)

        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "archive.tar.gz"
            with patch("build.urllib.request.urlopen", return_value=InterruptedDownload(b"partial")):
                with self.assertRaisesRegex(OSError, "connection lost"):
                    build.download("https://example.invalid/archive.tar.gz", dest)
            self.assertFalse(dest.exists())

            with patch("build.urllib.request.urlopen", return_value=io.BytesIO(b"complete")):
                build.download("https://example.invalid/archive.tar.gz", dest)
            self.assertEqual(dest.read_bytes(), b"complete")
