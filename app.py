"""Video Downloader: desktop window. The interface itself lives in ui/index.html."""

import base64
import ctypes
import os
import subprocess
import sys

import updater

updater.activate()  # must precede the first yt_dlp import

import yt_dlp

import core

TITLE = "Video Downloader"
# Default colours; keep in sync with --bg in ui/index.html
BACKGROUND = {"dark": "#0B101C", "light": "#EDF1F8"}


def _resource(*parts):
    base = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(base, *parts)


def _windows_theme():
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                            r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize") as key:
            return "light" if winreg.QueryValueEx(key, "AppsUseLightTheme")[0] else "dark"
    except (ImportError, OSError):
        return "dark"


def _own_window():
    """Handle of this app's window (matched by process, not just by title)."""
    from ctypes import wintypes
    user32 = ctypes.windll.user32
    found = []

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def visit(hwnd, _):
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(wintypes.HWND(hwnd), ctypes.byref(pid))
        if pid.value == os.getpid():
            text = ctypes.create_unicode_buffer(256)
            user32.GetWindowTextW(wintypes.HWND(hwnd), text, 256)
            if text.value == TITLE:
                found.append(hwnd)
                return False
        return True

    user32.EnumWindows(visit, 0)
    return found[0] if found else None


def _paint_title_bar(colour):
    """Match the native title bar to the app (Windows only, best effort)."""
    try:
        from ctypes import wintypes
        hwnd = _own_window()
        if not hwnd:
            return
        set_attr = ctypes.windll.dwmapi.DwmSetWindowAttribute
        set_attr.argtypes = [wintypes.HWND, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD]
        rgb = colour.lstrip("#")
        r, g, b = (int(rgb[i:i + 2], 16) for i in (0, 2, 4))
        dark = ctypes.c_int(r * 299 + g * 587 + b * 114 < 140000)  # picks white or black title text
        set_attr(hwnd, 20, ctypes.byref(dark), 4)  # DWMWA_USE_IMMERSIVE_DARK_MODE
        bgr = ctypes.c_int(int(rgb[4:6] + rgb[2:4] + rgb[0:2], 16))
        set_attr(hwnd, 35, ctypes.byref(bgr), 4)  # DWMWA_CAPTION_COLOR (Windows 11)
    except Exception:
        pass


def _claim_taskbar_identity():
    """Without this, `python app.py` shows up on the taskbar as Python."""
    if getattr(sys, "frozen", False):
        return  # app.exe already has its own identity and icon
    try:
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("VideoDownloader.App")
    except Exception:
        pass


def _set_window_icon():
    """Icon for the title bar and the taskbar (Windows only, best effort)."""
    try:
        from ctypes import wintypes
        hwnd = _own_window()
        if not hwnd:
            return
        user32 = ctypes.windll.user32
        load = user32.LoadImageW
        load.argtypes = [wintypes.HINSTANCE, wintypes.LPCWSTR, wintypes.UINT,
                         ctypes.c_int, ctypes.c_int, wintypes.UINT]
        load.restype = wintypes.HANDLE
        send = user32.SendMessageW
        send.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
        send.restype = ctypes.c_ssize_t
        # (WM_SETICON slot, system metric): small = title bar, big = taskbar
        for slot, metric in ((0, 49), (1, 11)):
            size = user32.GetSystemMetrics(metric)
            icon = load(None, _resource("ui", "icon.ico"), 1, size, size, 0x10)
            if icon:
                send(hwnd, 0x0080, slot, icon)
    except Exception:
        pass


def _logos():
    """Optional official logos: ui/logos/youtube.svg or .png, and the same for spotify."""
    found = {}
    for name in ("youtube", "spotify"):
        for ext, mime in (("svg", "image/svg+xml"), ("png", "image/png")):
            try:
                with open(_resource("ui", "logos", f"{name}.{ext}"), "rb") as fh:
                    data = base64.b64encode(fh.read()).decode()
            except OSError:
                continue
            found[name] = f"data:{mime};base64,{data}"
            break
    return found


class Api:
    """Methods the page can call. pywebview runs each call on its own thread.

    Attributes start with an underscore so pywebview doesn't expose them.
    """

    def __init__(self):
        self._window = None
        self._settings = core.load_settings()
        self._theme = self._settings["theme"] or _windows_theme()
        self._results = {}  # token -> analysed link
        self._token = 0
        self._job = None
        self._update_text = ""

    def _look(self):
        """Window colours to start with: the last ones shown, if the theme is the same."""
        look = self._settings["look"]
        if look and look["theme"] == self._theme:
            return look
        return {"theme": self._theme, "bg": BACKGROUND[self._theme], "bar": BACKGROUND[self._theme]}

    def paint(self, look):
        """The page reports its window colours here whenever they change."""
        if core.valid_setting("look", look):
            self._settings["look"] = {k: look[k] for k in ("theme", "bg", "bar")}
            core.save_settings(self._settings)
            _paint_title_bar(look["bar"])

    def _apply(self):
        """Store the settings, then return what the page should show."""
        core.save_settings(self._settings)
        self._theme = self._settings["theme"] or _windows_theme()
        return {"settings": self._settings, "theme": self._theme}

    # ── Start-up and settings ────────────────────────────────────────────

    def boot(self):
        _set_window_icon()
        _paint_title_bar(self._look()["bar"])
        return {
            "settings": self._settings,
            "theme": self._theme,
            "ytdlp": yt_dlp.version.__version__,
            "ffmpeg": core.HAS_FFMPEG,
            "logos": _logos(),
        }

    def save(self, changes):
        self._settings.update({k: v for k, v in changes.items() if core.valid_setting(k, v)})
        return self._apply()

    def reset(self):
        """Back to defaults, except for the download folder and language."""
        keep = {k: self._settings[k] for k in ("folder", "language")}
        self._settings = {**core.default_settings(), **keep}
        return self._apply()

    def choose_folder(self):
        import webview
        # pywebview 6 renamed the constant
        kind = webview.FileDialog.FOLDER if hasattr(webview, "FileDialog") else webview.FOLDER_DIALOG
        current = self._settings["folder"]
        picked = self._window.create_file_dialog(
            kind, directory=current if os.path.isdir(current) else "")
        if not picked:
            return None
        folder = picked if isinstance(picked, str) else picked[0]
        self.save({"folder": folder})
        return folder

    def open_folder(self):
        folder = self._job.folder if self._job else self._settings["folder"]
        if not os.path.isdir(folder):
            return False
        if sys.platform == "win32":
            os.startfile(folder)
        else:
            subprocess.Popen(["open" if sys.platform == "darwin" else "xdg-open", folder])
        return True

    # ── Links and downloads ──────────────────────────────────────────────

    def analyse(self, url):
        try:
            result = core.analyse(url)
        except (Exception, SystemExit) as e:
            return {"error": core.clean_error(e)}
        self._token += 1
        token = self._token
        self._results = {token: result}
        return {**result, "token": token}

    def start(self, request):
        """request: token, scope ("single"/"playlist"), picks, kind, quality, audio."""
        if self._job and self._job.running:
            return {"error": "A download is already running."}
        result = self._results.get(request["token"])
        if not result:
            return {"error": "Look the link up again first."}

        folder = self._settings["folder"]
        playlist = result["playlist"]
        whole = request["scope"] == "playlist" and playlist is not None
        if whole:
            items = [playlist["items"][i] for i in request["picks"]]
            if self._settings["subfolder"]:
                folder = core.playlist_folder(folder, playlist["title"])
        elif result["single"]:
            items = [result["single"]]
        else:
            items = [playlist["items"][i] for i in request["picks"][:1]]
        if not items:
            return {"error": "Select at least one item."}

        kind = "audio" if result["source"] == "spotify" else request["kind"]
        audio = request["audio"] if result["source"] == "spotify" else "mp3"
        self._job = core.Job(items, folder, kind, request["quality"], audio, 
                             numbered=whole and self._settings["numbered"],
                             bitrate=self._settings["bitrate"],
                             speed_limit=self._settings["speedLimit"])
        self._job.start()
        return {"ok": True}

    def status(self):
        return self._job.snapshot() if self._job else None

    def cancel(self):
        if self._job:
            self._job.cancel()

    # ── Updates ──────────────────────────────────────────────────────────

    def update_progress(self):
        return self._update_text

    def run_updates(self):
        """Check every package and install what can be installed."""
        def say(verb):
            def report(name):
                self._update_text = f"{verb} {name}"
            return report

        self._update_text = "Checking"
        try:
            results = updater.check_all(progress=say("Checking"))
            updated, failures = updater.install_all(results, progress=say("Updating"))
        except Exception as e:
            return {"error": f"The update check failed: {core.clean_error(e)}"}

        by_name = {r.package.name: r for r in results}
        change = lambda r: {"name": r.package.name, "from": r.current, "to": r.latest}
        return {
            "updated": [change(by_name[n]) for n in updated],
            "rebuild": [change(r) for r in results if r.outdated and r.blocked],
            "failed": [{"name": n, "why": why} for n, why in failures]
                      + [{"name": r.package.name, "why": r.blocked}
                         for r in results if r.latest is None],
        }

    def restart(self):
        updater.restart()
        self._window.destroy()


def _fail(message):
    try:
        ctypes.windll.user32.MessageBoxW(None, message, TITLE, 0x10)
    except AttributeError:
        print(message, file=sys.stderr)
    sys.exit(1)


def _window_size():
    try:
        metric = ctypes.windll.user32.GetSystemMetrics
        return min(1120, metric(0) - 60), min(860, metric(1) - 90)
    except AttributeError:
        return 1120, 860


def main():
    try:
        import webview
    except ImportError:
        _fail("The pywebview package is missing.\n\nInstall it with:\npython -m pip install pywebview")

    _claim_taskbar_identity()
    api = Api()
    with open(_resource("ui", "index.html"), encoding="utf-8") as fh:
        # Set the theme up front so the window never flashes the wrong colours
        look = api._look()
        html = fh.read().replace(
            'data-theme="dark" data-skin="modern"',
            f'data-theme="{api._theme}" data-skin="{api._settings["skin"]}" style="--bg: {look["bg"]}"', 1)

    width, height = _window_size()
    api._window = webview.create_window(
        TITLE, html=html, js_api=api, width=width, height=height, min_size=(720, 560),
        background_color=look["bg"], text_select=True, zoomable=True)
    if sys.platform == "win32":
        webview.start(gui="edgechromium")
    else:
        webview.start()


if __name__ == "__main__":
    main()
