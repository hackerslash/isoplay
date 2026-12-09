"""Keep the display awake while playing: mpv's stop-screensaver lives in its own windows, not vo=libmpv."""
import ctypes
import sys


class Awake:
    def __init__(self):
        self.held = False
        self._token = None

    def hold(self, on):
        if on == self.held:
            return
        self.held = on
        try:
            if on:
                self._token = getattr(self, f"_on_{sys.platform}", self._on_linux)()
            else:
                getattr(self, f"_off_{sys.platform}", self._off_linux)()
        except Exception:  # noqa: BLE001 - power management must never break playback
            self._token = None

    def _on_darwin(self):
        cf = ctypes.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
        iokit = ctypes.CDLL("/System/Library/Frameworks/IOKit.framework/IOKit")
        cf.CFStringCreateWithCString.restype = ctypes.c_void_p
        cf.CFStringCreateWithCString.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_uint32]
        cf.CFRelease.argtypes = [ctypes.c_void_p]
        iokit.IOPMAssertionCreateWithName.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_void_p,
                                                      ctypes.POINTER(ctypes.c_uint32)]
        kind, reason = (cf.CFStringCreateWithCString(None, s, 0x08000100)  # kCFStringEncodingUTF8
                        for s in (b"PreventUserIdleDisplaySleep", b"isoplay is playing video"))
        aid = ctypes.c_uint32()
        ok = iokit.IOPMAssertionCreateWithName(kind, 255, reason, ctypes.byref(aid)) == 0  # kIOPMAssertionLevelOn
        cf.CFRelease(kind)
        cf.CFRelease(reason)
        return (iokit, aid.value) if ok else None

    def _off_darwin(self):
        if self._token:
            iokit, aid = self._token
            iokit.IOPMAssertionRelease(ctypes.c_uint32(aid))

    def _on_win32(self):
        # thread-bound: tick() calls this from the Qt main thread for both on and off
        ctypes.windll.kernel32.SetThreadExecutionState(0x80000003)  # CONTINUOUS | DISPLAY | SYSTEM_REQUIRED

    def _off_win32(self):
        ctypes.windll.kernel32.SetThreadExecutionState(0x80000000)

    def _on_linux(self):
        from PySide6.QtDBus import QDBusConnection, QDBusInterface
        # a private connection: the inhibit ends when it closes, so no uint32 cookie to pass back
        bus = QDBusConnection.connectToBus(QDBusConnection.SessionBus, "isoplay-awake")
        QDBusInterface("org.freedesktop.ScreenSaver", "/org/freedesktop/ScreenSaver",
                       "org.freedesktop.ScreenSaver", bus).call("Inhibit", "isoplay", "Playing video")
        return bus

    def _off_linux(self):
        from PySide6.QtDBus import QDBusConnection
        QDBusConnection.disconnectFromBus("isoplay-awake")
