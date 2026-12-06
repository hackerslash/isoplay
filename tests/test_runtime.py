import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from isoplay.bluray import DECRYPTION_LIBS, LOADER_SUFFIX
from isoplay.runtime import configure_bluray_decryption


class BluRayRuntimeTests(unittest.TestCase):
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
