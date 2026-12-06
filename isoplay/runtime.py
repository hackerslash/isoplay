"""Point libmpv, libbluray and OpenSSL at the bundled copies before anything loads them.

Importing this module has side effects and must happen before isoplay.mpv.binding() runs.
"""
import ctypes
import os
import sys
from pathlib import Path

from isoplay.bluray import DECRYPTION_LIBS, LOADER_SUFFIX

BASE = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
MPV_DIR = BASE / "mpv"
LIB = {"darwin": "libmpv.2.dylib", "win32": "libmpv-2.dll"}.get(sys.platform, "libmpv.so.2")


def configure_bluray_decryption(directory):
    """Point libbluray at the bundled libraries, preserving explicit user overrides."""
    for name, filename in DECRYPTION_LIBS.items():
        library = directory / filename
        env = f"{name.upper()}_PATH"
        if env in os.environ or not library.is_file():
            continue
        if sys.platform == "win32":
            # libbluray resolves imports without searching the provider's directory.
            # Preload by full path so the provider's bundled imports can load first.
            try:
                ctypes.WinDLL(str(library))
            except OSError:
                continue  # libbluray will report if it cannot load a required provider
        # libbluray appends the platform suffix itself.
        os.environ[env] = str(directory / filename.removesuffix(LOADER_SUFFIX))


mpv_path = MPV_DIR / LIB
if mpv_path.is_file():
    os.environ["LIBMPV_PATH"] = str(mpv_path)
    os.environ["LIBBLURAY_CP"] = MPV_DIR.as_posix() + "/"  # a directory: libbluray finds its jars by name
else:
    mpv_path = Path(os.environ.get("LIBMPV_PATH", ""))
if mpv_path.is_absolute() and mpv_path.is_file():
    if sys.platform == "win32":
        os.add_dll_directory(str(mpv_path.parent))
    configure_bluray_decryption(mpv_path.parent)
if (BASE / "jre").is_dir():
    os.environ["JAVA_HOME"] = str(BASE / "jre")

# libcurl and urllib honour proxy variables; the loopback server must never go through one
os.environ["no_proxy"] = os.environ["NO_PROXY"] = ",".join(
    filter(None, (os.environ.get("NO_PROXY") or os.environ.get("no_proxy"), "127.0.0.1,localhost")))

import certifi  # noqa: E402
os.environ.setdefault("SSL_CERT_FILE", certifi.where())  # frozen builds inherit the build host's trust store
