#!/usr/bin/env python3
"""Build the patched libmpv that can open a disc image over a stream, and the BD-J jar that
matches the system's libbluray.

    python tools/build_mpv.py

Why a patch: mpv 0.42 and master open Blu-ray/DVD images only through local device paths
(bd_open_disc/dvdnav_open), so isoplay's loopback URL falls through to FFmpeg and fails. VLC
plays the same remote images by using libbluray/libdvdnav's block-reader callbacks
(bd_open_stream/dvdnav_open_stream); tools/mpv-stream-discs.patch adds exactly that to
stream_bluray.c and stream_dvdnav.c.

libdvdcss, libdvdread, libdvdnav and libbluray are built too, with fixes for streamed discs and images. libmpv lands
in build/mpv, which dev.py and build.py pick up. The BD-J jars land in
build/libbluray, built from the libbluray mpv links against: a native 1.5.0 with a 1.4.1 jar
makes libbluray disable BD-J and play the main title.

Needs: a C compiler, meson, ninja, pkg-config, mpv's dependencies (FFmpeg, libplacebo, libass,
libbluray), and ant plus a JDK for the jar. .github/workflows/build.yml installs them
on each platform.
"""
import os
import shutil
import subprocess
import sys
import tarfile
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BUILD = ROOT / "build"
SRC = BUILD / "mpv-src"
MPV_BUILD = BUILD / "mpv-build"
PREFIX = BUILD / "mpv"
MPV_PATCHES = ("mpv-stream-discs.patch", "mpv-dvd-css-error.patch", "mpv-bluray-encryption-error.patch",
               "mpv-bluray-pip.patch", "mpv-bluray-bdj-wait.patch", "mpv-dvd-menu-stills.patch",
               "mpv-bluray-video-area.patch", "mpv-menu-partial-updates.patch", "mpv-dvd-title-buttons.patch",
               "mpv-cdg-probe.patch", "mpv-dvd-highlight-subs-off.patch")
VERSION = "v0.42.0"
DVDNAV = "7.0.0"
DVDREAD = "7.1.1"
DVDCSS = "1.6.0"
BLURAY = "1.5.2"
# Pinned git commits to clone when a version's tarball is not published yet, per library:
# add the new version's commit here when pinning a version ahead of its tarball.
GIT_TAGS = {
    "libbluray": ("https://code.videolan.org/videolan/libbluray.git",
                  {"1.5.2": "9a9f9c7c10c911dcf5bb95548947b5047c72159d"}),
    "libdvdnav": ("https://code.videolan.org/videolan/libdvdnav.git",
                  {"7.0.0": "38238caf599dc9405eddf1531c858c725015f776"}),
    "libdvdread": ("https://code.videolan.org/videolan/libdvdread.git",
                   {"7.1.1": "8e43bfea6cc731f48902ce55e41c540b497b6a84"}),
    "libdvdcss": ("https://code.videolan.org/videolan/libdvdcss.git",
                  {"1.6.0": "9de0528e142d6dd31c4d198130d4a48ff3397d2b"}),
}


def run(*cmd, **kw):
    print("+", " ".join(map(str, cmd)), flush=True)
    subprocess.run(cmd, check=True, **kw)


def fetch(name, version):
    """VideoLAN's release tarball of name-version, unpacked into build/; when no tarball has been
    published for the version yet, the pinned git tag from GIT_TAGS is cloned instead."""
    src = BUILD / f"{name}-{version}"
    if src.is_dir():
        return src
    missing = None
    for ext in ("xz", "bz2"):  # releases before 1.3.4 or so ship only .tar.bz2
        archive = BUILD / f"{name}-{version}.tar.{ext}"
        url = f"https://download.videolan.org/pub/videolan/{name}/{version}/{archive.name}"
        print("+ download", url, flush=True)
        try:
            urllib.request.urlretrieve(url, archive)
            break
        except urllib.error.HTTPError as e:
            if e.code != 404:
                raise
            missing = e
    else:
        git = GIT_TAGS.get(name)
        commit = git[1].get(version) if git else None
        if commit is None:
            raise SystemExit(f"no release tarball for {name}-{version} and no pinned git commit in GIT_TAGS") \
                if git else missing
        url = git[0]
        print(f"+ git clone {url} ({version})", flush=True)
        try:
            run("git", "clone", "--depth", "1", "--branch", version, "--recurse-submodules", url, str(src))
            head = subprocess.run(["git", "-C", str(src), "rev-parse", "HEAD"],
                                  capture_output=True, text=True, check=True).stdout.strip()
            if head != commit:
                raise SystemExit(f"{name} {version} cloned at {head}, expected {commit}")
        except Exception:
            shutil.rmtree(src, ignore_errors=True)
            raise
        return src
    with tarfile.open(archive) as tar:
        tar.extractall(BUILD, filter="data")
    return src


def dvd_library(name, src, *options):
    build = BUILD / f"{name}-build"
    # Each library needs to find its own dependencies in an in-place Linux build.
    rpath = [f"-Dc_link_args=-Wl,-rpath,{PREFIX / 'lib'}"] if sys.platform == "linux" else []
    setup = ["--reconfigure", "--clearcache"] if (build / "build.ninja").exists() else []
    run("meson", "setup", *setup, build, src, "--buildtype=release", f"--prefix={PREFIX}",
        "--libdir=lib", "-Ddefault_library=shared", *rpath, *options)
    run("ninja", "-C", build, "install")


def dvdread():
    src = fetch("libdvdread", DVDREAD)
    patch = ROOT / "tools/libdvdread-css-error.patch"
    apply = ("git", "apply", f"--directory={src.relative_to(ROOT).as_posix()}")
    check = subprocess.run([*apply, "--reverse", "--check", str(patch)], cwd=ROOT, capture_output=True)
    if check.returncode:
        run(*apply, patch, cwd=ROOT)
    dvd_library("dvdread", src, "-Dlibdvdcss=enabled")


def dvdnav():
    """libdvdnav into build/mpv, fixed: restarting a stopped VM (a title's end, a menu's Stop)
    wipes the read callbacks of a disc opened on a stream, and the next read seeks through
    NULL. A crash with libdvdread's own reader, a stream of seek errors with libdvdcss's."""
    src = fetch("libdvdnav", DVDNAV)
    vm = src / "src/vm/vm.c"
    text = vm.read_text()
    wipe = "  else\n      vm->streamcb = (dvdnav_stream_cb) { NULL, NULL, NULL };"
    keep = "  else if(dvdroot)  /* a restart keeps the stream it was opened on */\n" \
           "      vm->streamcb = (dvdnav_stream_cb) { NULL, NULL, NULL };"
    if wipe in text:
        vm.write_text(text.replace(wipe, keep))
    elif keep not in text:
        raise SystemExit(f"libdvdnav {DVDNAV} no longer matches the stream-callback fix; recheck vm_reset")
    dvd_library("dvdnav", src)


def apply_once(name, directory):
    """tools/name applied to the unpacked source at directory, unless it already is."""
    patch = ROOT / "tools" / name
    apply = ("git", "apply", f"--directory={directory.relative_to(ROOT).as_posix()}")
    check = subprocess.run([*apply, "--reverse", "--check", str(patch)], cwd=ROOT, capture_output=True)
    if check.returncode:
        run(*apply, patch, cwd=ROOT)


def bluray():
    """libbluray into build/mpv, with the libudfread it carries built in and fixed: some Blu-ray
    images record their UDF metadata file as a plain file entry, which libudfread refused."""
    src = fetch("libbluray", BLURAY)
    apply_once("libudfread-file-entry.patch", src / "contrib/libudfread")
    apply_once("libbluray-bdj-video-area.patch", src)  # BD-J's video size, for mpv to apply
    dvd_library("bluray", src, "--force-fallback-for=libudfread", "-Dbdj_jar=disabled", "-Denable_tools=false")


def mpv():
    if not (SRC / ".git").is_dir():
        shutil.rmtree(SRC, ignore_errors=True)
        run("git", "clone", "-c", "core.autocrlf=false", "--depth", "1", "--branch", VERSION,
            "https://github.com/mpv-player/mpv.git", SRC)
    # From the release each time: a patch changed since the last build no longer applies over its old self
    run("git", "-C", SRC, "checkout", "--", ".")
    for name in MPV_PATCHES:
        run("git", "-C", SRC, "apply", ROOT / "tools" / name)
    # Reconfigured each time, so it links the libbluray built here, never a system one found earlier
    setup = ["--reconfigure", "--clearcache"] if (MPV_BUILD / "build.ninja").exists() else []
    # rpath: the libdvdnav beside it, for a build used in place (dev.py, LIBMPV_PATH, CI tests)
    rpath = [] if sys.platform == "win32" else [f"-Dc_link_args=-Wl,-rpath,{PREFIX / 'lib'}"]
    run("meson", "setup", *setup, MPV_BUILD, SRC, "--buildtype=release", f"--prefix={PREFIX}", "--libdir=lib", *rpath,
        "-Dlibmpv=true", "-Dcplayer=false", "-Ddvdnav=enabled",
        "-Dlibbluray=enabled", "-Dlibcurl=enabled", "-Dlua=disabled", "-Djavascript=disabled", "-Dvapoursynth=disabled",
        "-Dlibarchive=disabled", "-Drubberband=disabled", "-Dmanpage-build=disabled")
    run("ninja", "-C", MPV_BUILD)
    run("ninja", "-C", MPV_BUILD, "install")


def bdj_jar():
    """libbluray wants a jar built from its own version; Homebrew installs none at all. Its images
    stay attached to their decoder once loaded, so the JDK then reports each one failed: a disc
    menu that checks after that refuses to start, so they detach when done."""
    version = subprocess.run(["pkg-config", "--modversion", "libbluray"],
                             capture_output=True, text=True, check=True).stdout.strip()
    src = fetch("libbluray", version)
    apply_once("libbluray-bdj-image-complete.patch", src)
    dist = BUILD / "libbluray"
    shutil.rmtree(dist, ignore_errors=True)
    # A file, not -D arguments: Windows' ant.bat splits "-Dsrc_awt=:java-j2se:..." into a target
    props = {"build": (BUILD / "bdj-build").as_posix(), "dist": dist.as_posix(), "bootclasspath": "",
             "src_awt": ":java-j2se:java-build-support", "javac_path": Path(shutil.which("javac")).as_posix(),
             "javac_arg": "-Xlint:-deprecation", "version": f"j2se-{version}",
             "java_version_asm": "1.8", "java_version_bdj": "1.8"}  # JDK 17 refuses target 7
    props_file = BUILD / "bdj.properties"
    props_file.write_text("".join(f"{k}={v}\n" for k, v in props.items()))
    run("ant", "-f", src / "src/libbluray/bdj/build.xml", "-propertyfile", props_file)
    print(f"jar for libbluray {version} -> {dist}", flush=True)


def main():
    BUILD.mkdir(exist_ok=True)
    if sys.platform == "darwin":
        os.environ.setdefault("PKG_CONFIG_PATH", "/opt/homebrew/lib/pkgconfig")
    os.environ["PKG_CONFIG_PATH"] = os.pathsep.join(filter(None, (str(PREFIX / "lib/pkgconfig"),
                                                                  os.environ.get("PKG_CONFIG_PATH"))))
    dvd_library("dvdcss", fetch("libdvdcss", DVDCSS))
    dvdread()
    dvdnav()
    bluray()
    mpv()
    bdj_jar()


if __name__ == "__main__":
    main()
