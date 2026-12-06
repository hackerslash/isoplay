"""Names of the optional decryption providers loaded by libbluray at runtime."""
import sys

LOADER_SUFFIX = {"darwin": ".dylib", "win32": ".dll"}.get(sys.platform, ".so.0")
_ABI_SUFFIX = {"darwin": ".0", "win32": "-0"}.get(sys.platform, "")
DECRYPTION_LIBS = {name: name + _ABI_SUFFIX + LOADER_SUFFIX for name in ("libaacs", "libbdplus")}
