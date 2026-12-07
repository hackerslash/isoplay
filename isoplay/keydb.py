"""KEYDB.cfg: the AACS key database both libaacs (Blu-ray) and libhddvd-isoplay (HD DVD) read."""
import os
import re
import shutil
import sys
from pathlib import Path

DISC_ID = re.compile(r"disc ID ([0-9A-Fa-f]{40})")  # how libhddvd-isoplay names the disc in its errors


def folder():
    """Where both libraries look for KEYDB.cfg on this system."""
    if sys.platform == "darwin":
        return Path.home() / "Library/Preferences/aacs"
    if sys.platform == "win32":
        return Path(os.environ.get("APPDATA") or Path.home()) / "aacs"
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "aacs"


def has_entry(path, disc_id):
    """Whether the KEYDB.cfg at path has a line for disc_id (`0x<id> = title | ...`, any case)."""
    want = disc_id.upper().encode()
    with open(path, "rb") as f:
        for line in f:
            head = line.lstrip(b"\xef\xbb\xbf \t").split(b"=", 1)[0].strip().upper()
            if head.removeprefix(b"0X") == want:
                return True
    return False


def install(path):
    """Copy the KEYDB.cfg at path to where the libraries read it; one already there is kept as KEYDB.cfg.old."""
    dest = folder() / "KEYDB.cfg"
    if dest.exists() and dest.samefile(path):
        return dest
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists():
        dest.replace(dest.with_name("KEYDB.cfg.old"))
    shutil.copyfile(path, dest)
    return dest
