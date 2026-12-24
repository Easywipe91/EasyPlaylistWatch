"""
EasyPlaylistWatch - loggt, wann Titel in einer Spotify-Playlist hinzugefuegt
oder entfernt werden (Datum, Uhrzeit, Titel, Kuenstler, Album, hinzugefuegt von).

Nur Python-Standardbibliothek. Login per Spotify OAuth (PKCE, kein Client Secret).
"""
import base64
import collections
import datetime as dt
import hashlib
import http.server
import json
import os
import queue
import re
import secrets
import sys
import threading
import time
import tkinter as tk
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from tkinter import messagebox, ttk

APP = "EasyPlaylistWatch"
APP_VERSION = "1.0.21"
GITHUB_REPO = "Easywipe91/EasyPlaylistWatch"
REDIRECT_URI = "http://127.0.0.1:8888/callback"
SCOPES = ("playlist-read-private playlist-read-collaborative "
          "user-read-playback-state user-modify-playback-state user-read-currently-playing "
          "user-read-recently-played")
RECENT_SCOPE = "user-read-recently-played"
PLAYER_SCOPE = "user-modify-playback-state"
API = "https://api.spotify.com/v1"

# Daten liegen neben der .exe bzw. dem Skript
BASE_DIR = os.path.dirname(sys.executable if getattr(sys, "frozen", False) else os.path.abspath(__file__))
CONFIG_FILE = os.path.join(BASE_DIR, "config.json")
TOKEN_FILE = os.path.join(BASE_DIR, "token.json")
LOG_FILE = os.path.join(BASE_DIR, "playlist_log.txt")
LIMIT_FILE = os.path.join(BASE_DIR, "ratelimit.json")
USAGE_FILE = os.path.join(BASE_DIR, "usage.json")
USAGE_WARN = 3000
ROT_LOG_FILE = os.path.join(BASE_DIR, "rotation_log.txt")


# ---------------------------------------------------------------- Autostart / Tray
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"


TASK_NAME = APP  # Name der Aufgabe in der Windows-Aufgabenplanung


def autostart_parts():
    """(Programm, Argumente) fuer den Autostart."""
    if getattr(sys, "frozen", False):
        return sys.executable, "--tray"
    pyw = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")
    if not os.path.exists(pyw):
        pyw = sys.executable
    return pyw, f'"{os.path.abspath(__file__)}" --tray'


def autostart_command():
    exe, args = autostart_parts()
    return f'"{exe}" {args}'


def _run_hidden(args):
    import subprocess
    try:
        r = subprocess.run(args, capture_output=True, text=True, creationflags=0x08000000, timeout=30)
        return r.returncode, (r.stdout + r.stderr).strip()
    except Exception as e:
        return 1, str(e)


def _run_elevated(exe, params, wait_for, timeout=45):
    """Startet exe mit Admin-Rechten (Windows fragt per UAC) und wartet, bis wait_for() True liefert."""
    try:
        import ctypes
        if ctypes.windll.shell32.ShellExecuteW(None, "runas", exe, params, None, 0) <= 32:
            return False  # abgelehnt oder nicht moeglich
    except Exception:
        return False
    end = time.time() + timeout
    while time.time() < end:
        if wait_for():
            return True
        time.sleep(1)
    return wait_for()


def task_exists():
    if os.name != "nt":
        return False
    return _run_hidden(["schtasks", "/query", "/tn", TASK_NAME])[0] == 0


def _run_key_exists():
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as k:
            winreg.QueryValueEx(k, APP)
            return True
    except (ImportError, OSError):
        return False


def _run_key_set(enable):
    import winreg
    if enable:
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as k:  # legt den Schluessel ggf. an
            winreg.SetValueEx(k, APP, 0, winreg.REG_SZ, autostart_command())
        return
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as k:
            winreg.DeleteValue(k, APP)
    except FileNotFoundError:
        pass  # Schluessel oder Eintrag gibt es nicht -> nichts zu tun


def _task_xml():
    from xml.sax.saxutils import escape as e
    exe, args = autostart_parts()
    user = f"{os.environ.get('USERDOMAIN', '')}\\{os.environ.get('USERNAME', '')}".lstrip("\\")
    return f"""<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo><Description>Startet {APP} direkt bei der Anmeldung</Description></RegistrationInfo>
  <Triggers>
    <LogonTrigger><Enabled>true</Enabled><UserId>{e(user)}</UserId></LogonTrigger>
  </Triggers>
  <Principals>
    <Principal id="Author"><UserId>{e(user)}</UserId><LogonType>InteractiveToken</LogonType><RunLevel>LeastPrivilege</RunLevel></Principal>
  </Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <AllowHardTerminate>true</AllowHardTerminate>
    <StartWhenAvailable>false</StartWhenAvailable>
    <AllowStartOnDemand>true</AllowStartOnDemand>
    <Enabled>true</Enabled>
    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>
    <Priority>5</Priority>
  </Settings>
  <Actions Context="Author">
    <Exec><Command>{e(exe)}</Command><Arguments>{e(args)}</Arguments><WorkingDirectory>{e(os.path.dirname(exe))}</WorkingDirectory></Exec>
  </Actions>
</Task>
"""


def autostart_get():
    return task_exists() or _run_key_exists()


def autostart_set(enable, elevate=False):
    """Autostart ueber die Aufgabenplanung (startet ohne Verzoegerung). Klappt das nicht, Fallback auf
    den normalen Windows-Autostart. Liefert eine Beschreibung des genutzten Wegs."""
    if enable:
        xml = os.path.join(os.environ.get("TEMP", BASE_DIR), f"{APP}_task.xml")
        with open(xml, "w", encoding="utf-16") as f:
            f.write(_task_xml())
        rc, out = _run_hidden(["schtasks", "/create", "/tn", TASK_NAME, "/xml", xml, "/f"])
        if rc != 0 and elevate:
            _run_elevated("schtasks.exe", f'/create /tn "{TASK_NAME}" /xml "{xml}" /f', task_exists)
        try:
            os.remove(xml)
        except OSError:
            pass
        if task_exists():
            _run_key_set(False)  # alten Autostart-Eintrag entfernen (sonst doppelt)
            return "Aufgabenplanung (Start direkt bei Anmeldung)"
        _run_key_set(True)
        return f"normaler Windows-Autostart (Aufgabenplanung nicht erlaubt: {out[:120]})"
    _run_key_set(False)
    if task_exists():
        rc, out = _run_hidden(["schtasks", "/delete", "/tn", TASK_NAME, "/f"])
        if rc != 0 and elevate:
            _run_elevated("schtasks.exe", f'/delete /tn "{TASK_NAME}" /f', lambda: not task_exists())
        if task_exists():
            raise RuntimeError(f"Aufgabe konnte nicht entfernt werden: {out[:120]}")
    return "aus"


def make_tray_image():
    from PIL import Image, ImageDraw
    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle((2, 2, 62, 62), radius=12, fill=(88, 101, 242))
    for y in (16, 28, 40):
        d.rounded_rectangle((12, y, 38, y + 6), radius=3, fill=(255, 255, 255))
    d.rounded_rectangle((44, 30, 50, 52), radius=2, fill=(255, 255, 255))
    d.rounded_rectangle((36, 38, 58, 44), radius=2, fill=(255, 255, 255))
    return img


# ---------------------------------------------------------------- Updates (GitHub Releases)
def version_tuple(v):
    nums = [int(x) for x in re.findall(r"\d+", v or "")[:3]]
    return tuple(nums + [0] * (3 - len(nums)))


def check_for_update():
    """Liefert (version, download_url, groesse) des neuesten Releases oder None."""
    req = urllib.request.Request(f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest",
                                 headers={"Accept": "application/vnd.github+json", "User-Agent": APP})
    with urllib.request.urlopen(req, timeout=15) as r:
        rel = json.load(r)
    tag = rel.get("tag_name", "")
    if version_tuple(tag) <= version_tuple(APP_VERSION):
        return None
    for a in rel.get("assets", []):
        if a.get("name", "").lower().endswith(".exe"):
            return tag.lstrip("vV"), a["browser_download_url"], a.get("size", 0), rel.get("body", "")
    return None


def download_and_install(url, size, progress=None):
    """Laedt die neue .exe herunter und tauscht sie per Hilfsskript aus, sobald das Tool beendet ist."""
    if not getattr(sys, "frozen", False):
        raise RuntimeError("Automatisches Update geht nur mit der .exe-Version.")
    exe = sys.executable
    new = exe + ".new"
    req = urllib.request.Request(url, headers={"User-Agent": APP})
    got = 0
    with urllib.request.urlopen(req, timeout=60) as r, open(new, "wb") as f:
        while True:
            chunk = r.read(256 * 1024)
            if not chunk:
                break
            f.write(chunk)
            got += len(chunk)
            if progress:
                progress(got, size)
    if size and got != size:
        os.remove(new)
        raise RuntimeError(f"Download unvollständig ({got} von {size} Bytes).")
    install_and_restart(exe, new)


def install_and_restart(exe, new, extra_args=()):
    """Laufende .exe darf unter Windows umbenannt (nicht ueberschrieben) werden:
    alt -> .old, neu -> Originalname, dann neue Version starten."""
    old = exe + ".old"
    try:
        if os.path.exists(old):
            os.remove(old)
    except OSError:
        old = exe + f".{int(time.time())}.old"
    os.rename(exe, old)
    try:
        os.rename(new, exe)
    except OSError:
        os.rename(old, exe)  # zurueckrollen
        raise
    import subprocess
    # Wichtig: PyInstaller gibt interne Umgebungsvariablen an Kindprozesse weiter. Ohne Reset
    # haelt sich die neue .exe fuer einen Teil der alten und nutzt deren (gleich geloeschte)
    # Hilfsdateien -> Absturz "Failed to obtain/convert traceback".
    env = {k: v for k, v in os.environ.items() if not (k.startswith("_PYI") or k.startswith("_MEIPASS"))}
    env["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
    subprocess.Popen([exe, "--after-update", *extra_args], cwd=os.path.dirname(exe), close_fds=True, env=env,
                     creationflags=0x00000008 | 0x00000200)  # DETACHED_PROCESS | NEW_PROCESS_GROUP


def cleanup_old_versions():
    """Alte .old-Dateien nach einem Update entfernen (die alte Version beendet sich gerade)."""
    if not getattr(sys, "frozen", False):
        return
    d, name = os.path.split(sys.executable)
    for _ in range(30):
        left = 0
        for f in os.listdir(d):
            if f.startswith(name) and (f.endswith(".old") or f.endswith(".new")):
                try:
                    os.remove(os.path.join(d, f))
                except OSError:
                    left += 1
        if not left:
            return
        time.sleep(1)


# ---------------------------------------------------------------- SSL
def setup_ssl():
    """Nutzt den Windows-Zertifikatsspeicher (wichtig in Firmennetzen mit
    SSL-Inspection). Optional: eigene CA-Datei per config.json "ca_file"."""
    import ssl
    try:
        import truststore  # prueft wie Windows/Browser selbst
        ctx = truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        mode = "Windows-Zertifikatsspeicher"
    except ImportError:
        ctx = ssl.create_default_context()
        mode = "Python-Standard"
    ca = load_json(CONFIG_FILE, {}).get("ca_file")
    if ca and os.path.exists(ca):
        ctx.load_verify_locations(ca)
        mode += f" + {os.path.basename(ca)}"
    urllib.request.install_opener(urllib.request.build_opener(urllib.request.HTTPSHandler(context=ctx)))
    return mode


# ---------------------------------------------------------------- Spotify-App auf diesem PC
def _spotify_titles():
    """Fenstertitel der Spotify-App (auch minimiert/gesperrt). Nur Windows."""
    import ctypes
    from ctypes import wintypes as w
    u, k = ctypes.WinDLL("user32"), ctypes.WinDLL("kernel32")
    proc = ctypes.WINFUNCTYPE(w.BOOL, w.HWND, w.LPARAM)
    u.EnumWindows.argtypes = [proc, w.LPARAM]
    u.GetClassNameW.argtypes = u.GetWindowTextW.argtypes = [w.HWND, w.LPWSTR, ctypes.c_int]
    u.GetWindowThreadProcessId.argtypes = [w.HWND, ctypes.POINTER(w.DWORD)]
    k.OpenProcess.argtypes, k.OpenProcess.restype = [w.DWORD, w.BOOL, w.DWORD], w.HANDLE
    k.QueryFullProcessImageNameW.argtypes = [w.HANDLE, w.DWORD, w.LPWSTR, ctypes.POINTER(w.DWORD)]
    k.CloseHandle.argtypes = [w.HANDLE]
    titles = []

    def each(hwnd, _):
        buf = ctypes.create_unicode_buffer(512)
        u.GetClassNameW(hwnd, buf, 512)
        if not buf.value.startswith("Chrome_WidgetWin"):
            return True
        pid = w.DWORD()
        u.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        h = k.OpenProcess(0x1000, False, pid.value)
        if not h:
            return True
        size = w.DWORD(512)
        ok = k.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size))
        k.CloseHandle(h)
        if ok and buf.value.lower().endswith("\\spotify.exe"):
            u.GetWindowTextW(hwnd, buf, 512)
            titles.append(buf.value)
        return True
    u.EnumWindows(proc(each), 0)
    return titles


def spotify_local():
    """None = App laeuft nicht/unbekannt, "" = offen, aber still, sonst "Kuenstler - Titel".
    Beim Abspielen steht der Song im Fenstertitel -> kostet keine Spotify-Abfrage."""
    if os.name != "nt":
        return None
    try:
        titles = _spotify_titles()
    except Exception:
        return None
    if not titles:
        return None
    return next((t for t in titles if " - " in t and not t.startswith("Spotify")), "")


# ---------------------------------------------------------------- Hilfen
def load_json(path, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def save_json(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def now_str():
    return dt.datetime.now().strftime("%d.%m.%Y %H:%M:%S")


def utc_to_local(iso):
    if not iso:
        return "unbekannt"
    try:
        t = dt.datetime.strptime(iso, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.timezone.utc)
        return t.astimezone().strftime("%d.%m.%Y %H:%M:%S")
    except ValueError:
        return iso


def parse_playlist_id(text):
    text = text.strip()
    m = re.search(r"playlist[/:]([A-Za-z0-9]{22})", text)
    if m:
        return m.group(1)
    if re.fullmatch(r"[A-Za-z0-9]{22}", text):
        return text
    return None


def state_file(playlist_id):
    return os.path.join(BASE_DIR, f"state_{playlist_id}.json")


def diff_tracks(old, new):
    """old/new: Listen von Track-Dicts. Liefert (hinzugefuegt, entfernt).
    Schluessel = uri + added_at, damit Duplikate korrekt gezaehlt werden."""
    def key(t):
        return (t["uri"], t["added_at"])
    old_c = collections.Counter(key(t) for t in old)
    new_c = collections.Counter(key(t) for t in new)
    by_key_new = {key(t): t for t in new}
    by_key_old = {key(t): t for t in old}
    added, removed = [], []
    for k, n in (new_c - old_c).items():
        added += [by_key_new[k]] * n
    for k, n in (old_c - new_c).items():
        removed += [by_key_old[k]] * n
    added.sort(key=lambda t: t["added_at"] or "")
    return added, removed


# ---------------------------------------------------------------- Spotify
class SpotifyError(Exception):
    pass


class Spotify:
    def __init__(self, client_id):
        self.client_id = client_id
        self.token = load_json(TOKEN_FILE, {})
        self.user_names = {}
        self.lock = threading.RLock()  # Watcher + Rotation teilen sich den Token
        self.pl_lock = threading.Lock()
        self.pl_cache = {}  # playlist_id -> (snapshot_id, tracks)
        self.blocked_until = load_json(LIMIT_FILE, {}).get("until", 0)
        u = load_json(USAGE_FILE, {})
        self.usage_day = u.get("day") if u.get("day") == dt.date.today().isoformat() else dt.date.today().isoformat()
        self.usage_n = u.get("n", 0) if u.get("day") == self.usage_day else 0
        self.usage_warned = False
        self.snapshot_ttl = 0   # >0: Playlist-Aenderung hoechstens alle ttl Sekunden pruefen (gilt fuer Log + Rotation gemeinsam)
        self.snap_t = {}

    # --- OAuth (PKCE)
    def login(self):
        verifier = secrets.token_urlsafe(64)[:100]
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        state = secrets.token_urlsafe(16)
        result = {}

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                if q.get("state", [""])[0] == state:
                    result["code"] = q.get("code", [None])[0]
                    result["error"] = q.get("error", [None])[0]
                ok = bool(result.get("code"))
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers()
                msg = "Login erfolgreich. Du kannst dieses Fenster schlie&szlig;en." if ok else "Login fehlgeschlagen."
                self.wfile.write(f"<html><body style='font-family:sans-serif'><h2>{APP}</h2><p>{msg}</p></body></html>".encode())

            def log_message(self, *a):
                pass

        server = http.server.HTTPServer(("127.0.0.1", 8888), Handler)
        server.timeout = 1
        params = {
            "client_id": self.client_id,
            "response_type": "code",
            "redirect_uri": REDIRECT_URI,
            "code_challenge_method": "S256",
            "code_challenge": challenge,
            "scope": SCOPES,
            "state": state,
        }
        webbrowser.open("https://accounts.spotify.com/authorize?" + urllib.parse.urlencode(params))
        deadline = time.time() + 180
        while "code" not in result and time.time() < deadline:
            server.handle_request()
        server.server_close()
        if not result.get("code"):
            raise SpotifyError(f"Login abgebrochen ({result.get('error') or 'Zeitlimit'})")
        self._token_request({
            "grant_type": "authorization_code",
            "code": result["code"],
            "redirect_uri": REDIRECT_URI,
            "client_id": self.client_id,
            "code_verifier": verifier,
        })

    def _token_request(self, data):
        req = urllib.request.Request(
            "https://accounts.spotify.com/api/token",
            data=urllib.parse.urlencode(data).encode(),
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                tok = json.load(r)
        except urllib.error.HTTPError as e:
            raise SpotifyError(f"Token-Fehler {e.code}: {e.read().decode(errors='ignore')}")
        if "refresh_token" not in tok and "refresh_token" in self.token:
            tok["refresh_token"] = self.token["refresh_token"]
        tok["expires_at"] = time.time() + tok.get("expires_in", 3600) - 60
        self.token = tok
        save_json(TOKEN_FILE, tok)

    def logged_in(self):
        return bool(self.token.get("refresh_token"))

    def has_player_scope(self):
        return PLAYER_SCOPE in self.token.get("scope", "")

    def _access_token(self):
        with self.lock:
            if not self.logged_in():
                raise SpotifyError("Nicht eingeloggt.")
            if time.time() >= self.token.get("expires_at", 0):
                self._token_request({
                    "grant_type": "refresh_token",
                    "refresh_token": self.token["refresh_token"],
                    "client_id": self.client_id,
                })
            return self.token["access_token"]

    # --- API
    def blocked_msg(self):
        t = dt.datetime.fromtimestamp(self.blocked_until).strftime("%d.%m. %H:%M")
        return f"Spotify-Abfragelimit – Tool pausiert bis ca. {t}"

    def request(self, method, url, body=None, retry=True):
        if time.time() < self.blocked_until:  # waehrend Sperre gar nicht erst fragen
            raise SpotifyError(self.blocked_msg())
        if not url.startswith("http"):
            url = API + url
        headers = {"Authorization": "Bearer " + self._access_token()}
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        elif method in ("PUT", "POST"):
            data = b""
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        self.count_request()
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                raw = r.read()
                if not raw.strip():
                    return None
                try:
                    return json.loads(raw)
                except ValueError:  # z.B. Einreihen: Spotify antwortet ohne JSON
                    return None
        except urllib.error.HTTPError as e:
            if e.code == 401 and retry:
                self.token["expires_at"] = 0
                return self.request(method, url, body, retry=False)
            if e.code == 429:
                wait = int(e.headers.get("Retry-After", "5") or 5)
                if retry and wait <= 30:
                    time.sleep(wait + 1)
                    return self.request(method, url, body, retry=False)
                self.blocked_until = time.time() + wait + 5
                save_json(LIMIT_FILE, {"until": self.blocked_until})
                raise SpotifyError(self.blocked_msg())
            raise SpotifyError(f"API-Fehler {e.code} bei {url.split('?')[0]}: {e.read().decode(errors='ignore')[:200]}")

    def get(self, url):
        return self.request("GET", url)

    def count_request(self):
        """Zaehlt Abfragen pro Tag (nur zur Anzeige/Warnung)."""
        with self.lock:
            today = dt.date.today().isoformat()
            if today != self.usage_day:
                self.usage_day, self.usage_n, self.usage_warned = today, 0, False
            self.usage_n += 1
            if self.usage_n % 25 == 0:
                self.save_usage()

    def save_usage(self):
        save_json(USAGE_FILE, {"day": self.usage_day, "n": self.usage_n})

    # --- Player
    def player_state(self):
        return self.request("GET", "/me/player")  # None = keine aktive Wiedergabe

    def add_to_queue(self, uri, device_id=None):
        q = {"uri": uri}
        if device_id:
            q["device_id"] = device_id
        self.request("POST", "/me/player/queue?" + urllib.parse.urlencode(q))

    def play_now(self, uri, device_id=None, context=None):
        """Startet einen Song. Mit context (Playlist) so, als haette man in der Playlist
        auf den Song geklickt -> Spotify spielt danach die Playlist weiter."""
        url = "/me/player/play" + ("?device_id=" + device_id if device_id else "")
        if context:
            try:
                self.request("PUT", url, {"context_uri": context, "offset": {"uri": uri}})
                return
            except SpotifyError as e:
                if "429" in str(e) or "Abfragelimit" in str(e):
                    raise
                # z.B. Song steht nicht (mehr) in der Playlist -> einzeln starten
        self.request("PUT", url, {"uris": [uri]})

    def _dev(self, device_id):
        return "?device_id=" + device_id if device_id else ""

    def pause(self, device_id=None):
        self.request("PUT", "/me/player/pause" + self._dev(device_id))

    def resume(self, device_id=None):
        self.request("PUT", "/me/player/play" + self._dev(device_id))

    def transfer(self, device_id):
        """Wiedergabe (wieder) auf dieses Geraet holen und laufen lassen."""
        self.request("PUT", "/me/player", {"device_ids": [device_id], "play": True})

    def next_track(self, device_id=None):
        self.request("POST", "/me/player/next" + self._dev(device_id))

    def has_recent_scope(self):
        return RECENT_SCOPE in self.token.get("scope", "")

    def recently_played(self, after_s):
        """Zuletzt gehoerte Songs (max. 50) seit after_s (Unix-Zeit). Spotify fuehrt nur Songs ab ~30 s."""
        q = f"&after={int(after_s * 1000)}" if after_s else ""
        d = self.get(f"/me/player/recently-played?limit=50{q}") or {}
        return d.get("items") or []

    def get_queue(self):
        """Naechste Songs (eigene Warteschlange + Kontext)."""
        return [i for i in ((self.get("/me/player/queue") or {}).get("queue") or []) if i]

    def pick_device(self):
        devs = (self.get("/me/player/devices") or {}).get("devices", [])
        devs.sort(key=lambda d: (not d.get("is_active"), d.get("type") != "Computer"))
        return devs[0] if devs else None

    def playlist_name(self, pid):
        try:
            return (self.get(f"/playlists/{pid}?fields=name") or {}).get("name", pid)
        except Exception:  # auch Netz weg (z.B. direkt nach dem Hochfahren)
            return pid

    def playlist_tracks(self, pid, progress=None):
        """Alle Eintraege der Playlist (mit Cache ueber snapshot_id)."""
        with self.pl_lock:
            snap = None
            cache_file = os.path.join(BASE_DIR, f"playlist_cache_{pid}.json")
            cached = self.pl_cache.get(pid)
            if not cached:  # Cache von der Platte (uebersteht Neustarts)
                d = load_json(cache_file, {})
                if d.get("snapshot") and d.get("tracks") and d.get("v") == 2:  # v2: mit Abspielbarkeit
                    cached = self.pl_cache[pid] = (d["snapshot"], d["tracks"])
            if self.snapshot_ttl and cached and time.time() - self.snap_t.get(pid, 0) < self.snapshot_ttl:
                return list(cached[1])  # gerade erst geprueft (von Log oder Rotation)
            try:
                snap = (self.get(f"/playlists/{pid}?fields=snapshot_id") or {}).get("snapshot_id")
                if snap:
                    self.snap_t[pid] = time.time()
            except SpotifyError as e:
                if cached and "Abfragelimit" not in str(e):
                    return list(cached[1])  # kurze Stoerung: nicht deswegen alle Seiten neu laden
            if snap and cached and cached[0] == snap:
                return list(cached[1])
            tracks = self._fetch_tracks(pid, progress)
            if snap:
                self.pl_cache[pid] = (snap, tracks)
                save_json(cache_file, {"v": 2, "snapshot": snap, "tracks": tracks})
            return list(tracks)

    def _fetch_tracks(self, pid, progress=None):
        """Nutzt /items (seit Feb. 2026; /tracks ist gesperrt)."""
        tracks = []
        try:
            page = self.get(f"/playlists/{pid}/items?limit=50&market=from_token")
        except SpotifyError as e:
            if "API-Fehler 403" in str(e):
                raise SpotifyError("Kein Zugriff auf die Playlist (403): Der eingeloggte Account muss "
                                   "Besitzer oder Mitwirkender der Playlist sein und Premium haben.")
            raise
        while True:
            for entry in page.get("items", []):
                obj = entry.get("item") or entry.get("track")
                if not obj:
                    continue
                artists = obj.get("artists") or []
                if not artists and obj.get("show"):
                    artists = [{"name": obj["show"].get("name", "")}]
                tracks.append({
                    "uri": obj.get("uri") or obj.get("id") or obj.get("name", "?"),
                    "title": obj.get("name", "?"),
                    "artist": ", ".join(a.get("name", "") for a in artists) or "?",
                    "album": (obj.get("album") or {}).get("name", ""),
                    "added_at": entry.get("added_at"),
                    "added_by": (entry.get("added_by") or {}).get("id", ""),
                    # in deinem Land abspielbar? (ausgegraute/gesperrte Songs nimmt Spotify zwar in die
                    # Warteschlange, verwirft sie aber stillschweigend)
                    "playable": bool(obj.get("is_playable", True)) and not entry.get("is_local")
                                and not str(obj.get("uri", "")).startswith("spotify:local:"),
                })
            if progress:
                progress(len(tracks), page.get("total") or len(tracks))
            if not page.get("next"):
                break
            time.sleep(0.4)  # nicht alle Seiten auf einmal abfragen (Abfragelimit)
            page = self.get(page["next"])
        return tracks

    def user_name(self, uid):
        if not uid:
            return ""
        if uid not in self.user_names:
            try:
                self.user_names[uid] = (self.get(f"/users/{uid}") or {}).get("display_name") or uid
            except SpotifyError:
                self.user_names[uid] = uid
            except Exception:  # Netz weg -> beim naechsten Mal nochmal versuchen
                return uid
        return self.user_names[uid]


# ---------------------------------------------------------------- Watcher
class Watcher(threading.Thread):
    def __init__(self, sp, pid, interval, out):
        super().__init__(daemon=True)
        self.sp, self.pid, self.interval, self.out = sp, pid, interval, out
        self.stop_event = threading.Event()

    def log(self, line, to_file=True):
        self.out.put(line)
        if to_file:
            with open(LOG_FILE, "a", encoding="utf-8") as f:
                f.write(line + "\n")

    def fmt(self, t):
        s = f"{t['artist']} - {t['title']}"
        if t["album"]:
            s += f" [{t['album']}]"
        who = self.sp.user_name(t["added_by"])
        if who:
            s += f" (von {who})"
        return s

    def run(self):
        name = self.sp.playlist_name(self.pid)
        sfile = state_file(self.pid)
        old = load_json(sfile, None)
        errors = 0
        self.log(f"[{now_str()}] Überwachung gestartet: \"{name}\" (alle {self.interval} s)")
        while not self.stop_event.is_set():
            try:
                new = self.sp.playlist_tracks(self.pid)
                if old is None:
                    self.log(f"[{now_str()}] Startzustand gespeichert: {len(new)} Titel")
                else:
                    added, removed = diff_tracks(old, new)
                    for t in added:
                        self.log(f"[{utc_to_local(t['added_at'])}] + HINZUGEFÜGT  {self.fmt(t)}")
                    for t in removed:
                        self.log(f"[{now_str()}] - ENTFERNT     {self.fmt(t)}  "
                                 f"(war drin seit {utc_to_local(t['added_at'])})")
                    if added or removed:
                        self.log(f"[{now_str()}]   Playlist hat jetzt {len(new)} Titel")
                save_json(sfile, new)
                old = new
                errors = 0
            except Exception as e:  # Netzwerk weg etc. -> weiterversuchen
                errors += 1
                if errors <= 3 or errors % 30 == 0:
                    self.log(f"[{now_str()}] ! Fehler: {e}")
            wait = self.interval
            if time.time() < self.sp.blocked_until:
                wait = min(900, self.sp.blocked_until - time.time() + 1)
            self.stop_event.wait(wait)
        self.log(f"[{now_str()}] Überwachung gestoppt")

    def stop(self):
        self.stop_event.set()


# ---------------------------------------------------------------- Rotation
def rotation_file(playlist_id):
    return os.path.join(BASE_DIR, f"rotation_{playlist_id}.json")


class Rotation(threading.Thread):
    """Sorgt dafuer, dass jeder Song der Playlist genau einmal laeuft, bevor
    eine neue Runde beginnt. Stand wird nach jeder Aenderung gespeichert."""
    POLL = 3            # Grundtakt; meist wird laenger gewartet (siehe step)
    MAX_WAIT = 20       # spaetestens alle 20 s nachsehen (Handeingriffe erkennen)
    SPAR_MAX_WAIT = 90  # Sparmodus: mitten im Song nur alle 90 s nachsehen
    KEEP_BACK = 200     # so viele zuletzt gespielte Songs kommen in der neuen Runde erst hinten
    IDLE_WAIT = 15      # ohne Wiedergabe / bei Pause
    SPAR_IDLE_WAIT = 60
    QUEUE_BEFORE = 20   # so viele Sekunden vor Songende wird eingereiht
    REFRESH = 120       # Playlist-Aenderungen alle 2 min pruefen (1 Abfrage dank Cache)
    SPAR_REFRESH = 300
    MIN_PLAY_MS = 30000 # ab 30 s (oder halber Laufzeit) gilt ein Song als gespielt

    def __init__(self, sp, pid, out, skip_counts=False, start_playback=False, spar=True, extreme=False, exact=False,
                 prev=None):
        super().__init__(daemon=True)
        self.prev = prev         # vorige Rotation, die evtl. noch ihre letzte Abfrage beendet
        self.sp, self.pid, self.out = sp, pid, out
        self.extreme = extreme
        self.exact = exact  # Extrem sparen + Haekchen: nach der Mindest-Spielzeit gezielt nachsehen
        self.spar = spar or extreme
        if self.spar:
            self.MAX_WAIT, self.IDLE_WAIT, self.REFRESH = self.SPAR_MAX_WAIT, self.SPAR_IDLE_WAIT, self.SPAR_REFRESH
        if extreme:
            self.MAX_WAIT, self.REFRESH = 600, 600   # mitten im Song gar nicht nachsehen
        self.skip_counts = skip_counts
        self.start_playback = start_playback
        self.stop_event = threading.Event()
        self.wake = threading.Event()  # weckt den Thread sofort (Stop/Reset)
        self.reset_requested = False
        self.cmds = queue.Queue()      # Befehle aus der GUI (Play/Pause, Skip)
        self.status = "startet …"
        self.next_wait = self.POLL
        self.last_prog = 0
        self.last_seen = time.time()
        self.last_playing = False
        self.last_dur = 1
        self.peeked = None
        self.upcoming = None
        self.fresh_start = True  # nach Programmstart: erst nach 10 s Laufzeit einreihen
        self.bypass_for = None   # Song, an dessen Ende direkt gewechselt wird
        self.peek_ok = True      # /me/player/queue verfuegbar?
        self.sfile = rotation_file(pid)
        self.context = f"spotify:playlist:{pid}"
        self.planned = 0         # geplante Wartezeit bis zur naechsten Abfrage (lange Wartezeit = kein Ausfall)
        self.idle_from = None    # seit wann meldet Spotify keine laufende Wiedergabe
        self.recheck = False     # nach Pause pruefen, ob unser Song noch in der Warteschlange steht
        self.ghost = 0           # Spotify spielt am PC, meldet es aber nicht
        self.nodev = 0
        self.end_polls = 0
        self.load_state()

    def load_state(self):
        st = load_json(self.sfile, {})
        self.from_log = not st
        self.round = st.get("round", 1)
        self.played = st.get("played", [])
        self.order = st.get("order", [])
        self.queued_after = st.get("queued_after")
        self.queued_uri = st.get("queued_uri")
        self.titles = st.get("titles", {})
        self.by_key = {}
        self.reset_on_start = bool(st.get("reset"))
        self.saved_cur = st.get("last_cur")  # lief beim letzten Beenden
        self.last_active = st.get("last_active")  # wann das Tool zuletzt erfolgreich mit Spotify sprach
        self.round_started = st.get("round_started")  # Beginn der aktuellen Runde
        self.recent_ok = True
        # wie oft steht ein Song (von uns eingereiht) noch in Spotifys Warteschlange
        # Songs, die Spotify nicht abspielt (vor v1.0.21 zu streng markiert -> einmalig freigeben)
        self.unplayable = set(st.get("unplayable", [])) if st.get("v", 1) >= 2 else set()
        self.unplayable_logged = set()
        self.fails = collections.Counter()   # wie oft ein Song "verschwunden" ist
        self.suspect = None                  # eingereiht, aber nicht gekommen -> pruefen
        self.pending = collections.Counter(st.get("pending", {}) if isinstance(st.get("pending"), dict) else {})
        if self.queued_uri and not self.pending[self.queued_uri]:
            self.pending[self.queued_uri] = 1
        self.jumped = None  # per play_now direkt gestartet (verbraucht keinen Warteschlangen-Eintrag)
        self.pool = []          # aktuelle Songs der Playlist (eindeutig)
        self.cur = None
        self.cur_counted = False
        self.warned = None

    # --- Hilfen
    def log(self, line):
        line = f"[{now_str()}] {line}"
        self.out.put(("rot", line))
        with open(ROT_LOG_FILE, "a", encoding="utf-8") as f:
            f.write(line + "\n")

    def warn_once(self, key, text):
        if self.warned != key:
            self.warned = key
            self.log(text)

    def name(self, uri):
        return self.titles.get(uri, uri)

    def save(self):
        save_json(self.sfile, {
            "v": 2, "round": self.round, "played": self.played, "order": self.order,
            "queued_after": self.queued_after, "queued_uri": self.queued_uri, "last_cur": self.cur,
            "last_active": self.last_active, "round_started": self.round_started,
            "unplayable": sorted(self.unplayable),
            "pending": {u: n for u, n in self.pending.items() if n > 0 and u in self.pool},
            "titles": {u: self.titles[u] for u in self.pool if u in self.titles},
        })

    def progress(self):
        done = len([u for u in self.played if u in self.pool])
        return f"Runde {self.round} · {done}/{len(self.pool)} gespielt"

    def rebuild_from_log(self):
        """Falls rotation_<id>.json fehlt: Stand aus rotation_log.txt rekonstruieren."""
        try:
            with open(ROT_LOG_FILE, encoding="utf-8") as f:
                lines = f.readlines()
        except OSError:
            return False
        start = None
        for i in range(len(lines) - 1, -1, -1):
            m = re.search(r"▶ Runde (\d+) beginnt", lines[i])
            if m:
                start, self.round = i, int(m.group(1))
                break
        if start is None or any("⟲ Zurückgesetzt" in l for l in lines[start + 1:]):
            return False
        by_title = {self.titles[u]: u for u in self.pool if u in self.titles}
        for line in lines[start + 1:]:
            m = re.search(r"✓ [^:]+: (.+?)   \(Runde", line)
            if m and m.group(1) in by_title and by_title[m.group(1)] not in self.played:
                self.played.append(by_title[m.group(1)])
        rest = [u for u in self.pool if u not in self.played]
        for i in range(len(rest) - 1, 0, -1):
            j = secrets.randbelow(i + 1)
            rest[i], rest[j] = rest[j], rest[i]
        self.order = self.played[:] + rest
        self.log(f"⟲ Stand aus rotation_log.txt wiederhergestellt ({self.progress()})")
        self.save()
        return True

    @staticmethod
    def song_key(title, artist):
        t = re.sub(r"\s*[\(\[].*?[\)\]]|\s+-\s+.*$", "", (title or "").lower()).strip()
        t = re.sub(r"[\W_]+", "", t) or t  # Satzzeichen/Leerzeichen egal ("P: Machinery" = "p:Machinery")
        names = sorted(a.strip() for a in (artist or "").lower().split(",") if a.strip())
        return t, ",".join(names)  # Reihenfolge der Kuenstler egal

    def norm(self, item):
        """Spotify spielt manchmal eine Ersatz-Version (anderes Land, Musikvideo, Remaster)
        mit anderer ID. Auf die ID in der Playlist zurueckfuehren."""
        uri = item.get("uri")
        if uri in self.pool:
            return uri
        linked = (item.get("linked_from") or {}).get("uri")
        if linked in self.pool:
            return linked
        artists = ", ".join(a.get("name", "") for a in (item.get("artists") or []))
        key = self.song_key(item.get("name"), artists)
        if key in self.by_key:
            return self.by_key[key]
        names = set(key[1].split(",")) - {""}
        same = {u for k, u in self.by_key.items() if k[0] and k[0] == key[0] and names & set(k[1].split(","))}
        if len(same) == 1:  # gleicher Titel, mindestens ein gemeinsamer Kuenstler -> derselbe Song
            return next(iter(same))
        return uri

    def backfill(self, since, manual=False):
        """Songs nachtragen, die liefen, waehrend das Tool pausiert war (Sperre, aus, offline)."""
        if manual:
            self.recent_ok = True
            self.warned = None
        if not self.recent_ok:
            return
        if not self.sp.has_recent_scope():
            self.warn_once("norecent", "⚠ Für das Nachtragen von Songs aus Pausen bitte einmal neu einloggen")
            self.recent_ok = False
            return
        try:
            items = self.sp.recently_played(since)
        except SpotifyError as e:
            if "Abfragelimit" in str(e) or "429" in str(e):
                raise
            self.log(f"⚠ Spotify-Verlauf nicht verfügbar ({str(e)[:80]}) – Nachtragen aus Pausen aus")
            self.recent_ok = False
            return
        def ts(it):
            return (it.get("played_at") or "")[:19]
        n = 0
        for it in sorted(items, key=ts):
            tr = it.get("track") or {}
            uri = self.norm(tr)
            if uri in self.pool and uri not in self.played:
                try:
                    t = dt.datetime.strptime(ts(it), "%Y-%m-%dT%H:%M:%S").replace(tzinfo=dt.timezone.utc)
                    when = t.astimezone().strftime("%H.%M Uhr")
                except ValueError:
                    when = "?"
                self.mark_played(uri, f"lief laut Spotify-Verlauf, {when}")
                n += 1
        if len(items) >= 50:
            self.log("⚠ Pause war lang – Spotify liefert nur die letzten 50 Songs, ältere fehlen evtl.")
        if n:
            self.log(f"⟲ {n} Song(s) aus dem Spotify-Verlauf nachgetragen")
        elif manual:
            self.log(f"⟲ Verlauf abgeglichen ({len(items)} Songs geprüft) – nichts nachzutragen")

    def song_failed(self, uri, why):
        """Song kam trotz Einreihen/Start nicht -> nach 2 Fehlversuchen als nicht abspielbar markieren."""
        if not uri or uri in self.unplayable:
            return
        self.fails[uri] += 1
        self.pending[uri] = 0
        if self.fails[uri] == 1 and uri in self.order:  # spaeter nochmal versuchen, nicht sofort wieder
            self.order.remove(uri)
            self.order.append(uri)
            self.log(f"⚠ {self.name(uri)} kam nicht ({why}) – wird später nochmal versucht")
        if self.fails[uri] >= 2:
            self.unplayable.add(uri)
            self.unplayable_logged.add(uri)
            self.pending[uri] = 0
            if uri in self.pool:
                self.pool.remove(uri)
            if uri in self.order:
                self.order.remove(uri)
            self.log(f"⊘ {self.name(uri)} lässt sich nicht abspielen ({why}) – wird in dieser Runde ausgelassen")
            self.check_round_done()
            self.save()

    # --- Logik
    def refresh(self):
        def prog(n, total):
            self.status = f"lade Playlist … {n}/{total}"
        tracks = self.sp.playlist_tracks(self.pid, prog)
        pool, seen = [], set()
        self.by_key = {}
        for t in tracks:
            if not t.get("playable", True) or t["uri"] in self.unplayable:
                if t["uri"] not in self.unplayable_logged:
                    self.unplayable_logged.add(t["uri"])
                    self.log(f"⊘ nicht abspielbar (in Spotify ausgegraut/gesperrt), wird ausgelassen: "
                             f"{t['artist']} - {t['title']}")
                continue
            if t["uri"].startswith("spotify:") and t["uri"] not in seen:
                seen.add(t["uri"])
                pool.append(t["uri"])
                self.titles[t["uri"]] = f"{t['artist']} - {t['title']}"
                self.by_key[self.song_key(t["title"], t["artist"])] = t["uri"]
        had_state = bool(self.order)
        new = [u for u in pool if u not in self.order]
        gone = [u for u in self.order if u not in seen]
        self.pool = pool
        self.order = [u for u in self.order if u in seen]
        for u in new:  # neue Songs zufaellig in die offene Reihenfolge
            self.order.insert(secrets.randbelow(len(self.order) + 1), u)
        if new and had_state:
            for u in new:
                self.log(f"＋ neu im Topf: {self.name(u)}")
        for u in gone:
            if u in self.played:
                self.played.remove(u)
            self.log(f"－ aus Playlist entfernt, fällt raus: {self.name(u)}")
        self.check_round_done()
        self.save()

    def recent_songs(self):
        keep = min(self.KEEP_BACK, len(self.pool) // 2)
        pool = set(self.pool)
        return [u for u in self.played if u in pool][-keep:] if keep else []

    def new_round(self, announce=True):
        if announce:
            self.log(f"■ Runde {self.round} abgeschlossen – alle {len(self.pool)} Songs liefen")
        self.round += 1
        # die zuletzt gespielten Songs der alten Runde kommen erst ganz hinten in die neue Runde
        recent = self.recent_songs() if announce else []
        self.played = []
        self.unplayable.clear()  # neue Runde, neuer Versuch (kommen beim naechsten Playlist-Abgleich dazu)
        self.fails.clear()
        self.round_started = time.time()

        def shuffled(items):
            items = list(items)
            for i in range(len(items) - 1, 0, -1):  # Fisher-Yates
                j = secrets.randbelow(i + 1)
                items[i], items[j] = items[j], items[i]
            return items
        rs = set(recent)
        self.order = shuffled(u for u in self.pool if u not in rs) + shuffled(recent)
        extra = f", die letzten {len(recent)} der alten Runde kommen erst hinten" if recent else ""
        self.log(f"▶ Runde {self.round} beginnt ({len(self.pool)} Songs, neu gemischt{extra})")
        self.save()

    def check_round_done(self):
        if self.pool and all(u in self.played for u in self.pool):
            self.new_round()

    def mark_played(self, uri, how="gespielt"):
        if uri in self.pool and uri not in self.played:
            self.played.append(uri)
            self.log(f"✓ {how}: {self.name(uri)}   ({self.progress()})")
            self.check_round_done()
            self.save()

    def pick_next(self, exclude=None):
        ex = exclude if isinstance(exclude, (set, list, tuple)) else {exclude}
        rest = [u for u in self.order if u not in self.played and u not in ex and u in self.pool]
        if rest:
            return rest[0]
        if any(u not in self.played and u != self.cur for u in self.pool):
            return None  # es gibt noch offene Songs, sie sind nur alle ausgeschlossen
        # nur noch der aktuelle Song offen -> zufaelliger Start der naechsten Runde
        recent = set(self.recent_songs())
        cand = [u for u in self.pool if u not in ex and u not in recent] or [u for u in self.pool if u not in ex]
        return cand[secrets.randbelow(len(cand))] if cand else None

    def own_device(self):
        """Die Spotify-App auf genau diesem PC (nie Handy o.ae. starten)."""
        host = (os.environ.get("COMPUTERNAME") or "").lower()
        devs = (self.sp.get("/me/player/devices") or {}).get("devices", [])
        return next((d for d in devs if host and (d.get("name") or "").lower() == host and d.get("id")), None)

    def recover(self):
        """Nach Pause/Play ueber den Sperrbildschirm spielt Spotify manchmal weiter, ohne es zu melden.
        Dann die Wiedergabe zurueckholen. True = es wird gerade etwas unternommen."""
        if not spotify_local():
            self.ghost = 0
            return False
        self.ghost += 1
        if self.ghost == 1:      # Meldung kommt oft nur etwas verspaetet
            self.next_wait = 8
        elif self.ghost in (2, 3):
            dev = self.own_device()
            if not dev:
                self.log("⚠ Spotify spielt, meldet es aber nicht (PC fehlt in der Geräteliste) – "
                         "bitte Spotify einmal schließen und neu öffnen")
                self.ghost = 4
                self.next_wait = 300
            elif self.ghost == 2:
                self.log("⚠ Spotify spielt, meldet es aber nicht – hole die Steuerung zurück")
                self.sp.transfer(dev["id"])
                self.next_wait = 5
            else:
                nxt = self.pick_next(exclude=self.cur)
                if nxt:
                    self.jumped = nxt
                    self.sp.play_now(nxt, dev["id"], self.context)
                    self.queued_after, self.queued_uri = None, nxt
                    self.save()
                    self.log(f"▶ Wiedergabe neu gestartet: {self.name(nxt)}")
                self.next_wait = 5
        else:
            if self.ghost == 4:
                self.log("⚠ Steuerung kam nicht zurück – bitte Spotify einmal schließen und neu öffnen")
            if self.ghost >= 10:
                self.ghost = 1   # nach einer Weile nochmal von vorn
            self.next_wait = 300
        self.status = f"{self.progress()} · Spotify meldet keine Wiedergabe"
        return True

    def step(self):
        self.next_wait = self.POLL
        st = self.sp.player_state()
        item = (st or {}).get("item")
        if not (item and st.get("is_playing")):
            if self.idle_from is None:
                self.idle_from = time.time()
            self.recheck = True
            if not self.start_playback and self.recover():
                return
        else:
            self.ghost = 0
            if self.idle_from:
                since, self.idle_from = self.idle_from, None
                if time.time() - since > 90:
                    self.backfill(since)  # lief inzwischen etwas, das Spotify nicht gemeldet hat?
        if not item:
            if self.start_playback:
                dev = self.sp.pick_device()
                if not dev:
                    self.warn_once("nodev", "⚠ Kein Spotify-Gerät gefunden – Spotify öffnen")
                    self.status = f"{self.progress()} · warte auf Spotify"
                    self.nodev += 1
                    self.next_wait = 10 if self.nodev <= 3 else self.IDLE_WAIT  # nicht dauernd fragen
                    return
                self.nodev = 0
                if self.saved_cur or self.queued_uri:
                    # Es gab schon eine Wiedergabe (z.B. vor dem Herunterfahren): wie die Play-Taste
                    # in Spotify fortsetzen, statt einen Song neu zu starten (der evtl. noch in der
                    # Warteschlange steht -> sonst doppelt)
                    try:
                        self.sp.resume(dev.get("id"))
                        self.log(f"▶ Wiedergabe fortgesetzt auf \"{dev.get('name')}\"")
                        self.start_playback = False
                        self.next_wait = 3
                        return
                    except SpotifyError:
                        pass  # nichts zum Fortsetzen -> neu starten
                try:  # keinen Song nehmen, der noch (z.B. von gestern) in der Warteschlange steht
                    waiting = {self.norm(i) for i in self.sp.get_queue()}
                except SpotifyError:
                    waiting = set()
                # Spotify meldet die Warteschlange direkt nach dem Start oft leer -> auch die Songs
                # meiden, die wir uns als "noch eingereiht" gemerkt haben
                waiting |= {u for u, n in self.pending.items() if n > 0}
                nxt = self.pick_next(exclude=waiting) or self.pick_next()
                if nxt:
                    self.jumped = nxt
                    self.sp.play_now(nxt, dev.get("id"), self.context)
                    self.queued_after, self.queued_uri = None, nxt
                    self.save()
                    self.log(f"▶ Wiedergabe gestartet auf \"{dev.get('name')}\": {self.name(nxt)}")
                    self.start_playback = False
                else:
                    self.next_wait = self.IDLE_WAIT
                return
            self.warn_once("idle", "… keine Wiedergabe – übernehme, sobald in Spotify etwas läuft")
            self.status = f"{self.progress()} · wartet auf Wiedergabe"
            self.next_wait = self.IDLE_WAIT
            return
        self.start_playback = False
        self.warned = None
        uri = self.norm(item)
        prog = st.get("progress_ms") or 0
        dur = item.get("duration_ms") or 1
        playing = st.get("is_playing")
        dev_id = (st.get("device") or {}).get("id")

        # wie weit lief der vorige Song wirklich? (letzter Stand + Zeit seitdem)
        prev_est = self.last_prog + ((time.time() - self.last_seen) * 1000 if self.last_playing else 0)
        # gleicher Song nochmal von vorn - aber nur, wenn er vorher zu Ende war (nicht beim Zurueckspulen)
        restarted = uri == self.cur and prog < prev_est - 5000 \
            and prev_est >= self.last_dur - 5000
        if self.extreme and self.exact:
            prev_est = self.last_prog  # nur was wirklich gesehen wurde, nicht hochrechnen
        prev_dur = self.last_dur
        self.last_prog, self.last_seen, self.last_playing, self.last_dur = prog, time.time(), playing, dur
        prev_after = self.queued_after
        if restarted:
            self.queued_after = None
        carry = None
        if uri != self.cur or restarted:  # Songwechsel
            if self.extreme and not restarted and self.upcoming and self.upcoming[0] == uri:
                carry = self.upcoming[1:]  # Warteschlange von kurz vor Ende, ohne den Song der jetzt laeuft
            self.peeked = None
            self.upcoming = None
            if self.cur and not self.cur_counted and self.cur in self.pool and self.cur not in self.played:
                if prev_est >= min(self.MIN_PLAY_MS, prev_dur // 2):
                    self.mark_played(self.cur)  # lief lang genug, nur zwischen zwei Abfragen
                elif self.skip_counts:
                    self.mark_played(self.cur, "übersprungen (zählt)")
                else:
                    self.log(f"↷ übersprungen, kommt später nochmal: {self.name(self.cur)}")
            if uri not in self.pool:
                arts = ", ".join(a.get("name", "") for a in (item.get("artists") or []))
                self.log(f"♪ läuft, aber nicht in der Playlist erkannt: {arts} - {item.get('name')} ({uri})")
            if self.jumped and uri != self.jumped and self.queued_uri == self.jumped:
                # direkt gestartet, aber Spotify spielt etwas anderes
                self.song_failed(self.jumped, "Direktstart wurde ignoriert")
                self.jumped = None
            elif self.queued_uri and uri != self.queued_uri and prev_after == self.cur:
                if restarted and uri not in self.pool:  # dieselbe fremde Version schon wieder
                    self.song_failed(self.queued_uri, "Spotify spielt stattdessen etwas anderes")
                else:
                    self.suspect = self.queued_uri  # gleich in der Warteschlange nachsehen, ob er noch drin ist
            if uri == self.jumped:
                self.jumped = None
            elif self.pending[uri] > 0:
                self.pending[uri] -= 1  # Eintrag aus der Warteschlange verbraucht
            was_queued = uri == self.queued_uri
            # Tool frisch gestartet: nur den Song, der beim Beenden lief, zu Ende laufen lassen
            first_seen = self.cur is None and uri == self.saved_cur
            self.cur, self.cur_counted = uri, uri in self.played
            self.fails.pop(uri, None)  # laeuft ja doch
            if not was_queued and not first_seen and uri in self.pool and uri in self.played:
                nxt = self.pick_next(exclude=uri)
                if nxt:
                    self.log(f"↷ lief in Runde {self.round} schon – überspringe: {self.name(uri)}")
                    self.jumped = nxt
                    self.sp.play_now(nxt, dev_id, self.context)
                    self.queued_after, self.queued_uri = None, nxt
                    self.save()
                    return
            self.save()
            if was_queued:
                self.queued_uri = None
                if uri not in self.pool:  # wurde inzwischen aus der Playlist geloescht
                    nxt = self.pick_next(exclude=uri)
                    if nxt:
                        self.log(f"↷ eingereihter Song nicht mehr in Playlist – springe zu {self.name(nxt)}")
                        self.jumped = nxt
                        self.sp.play_now(nxt, dev_id, self.context)
                        self.queued_after, self.queued_uri = None, nxt
                        self.save()
                        return
                self.save()

        if not self.cur_counted and uri in self.pool and prog >= min(self.MIN_PLAY_MS, dur // 2):
            self.cur_counted = True
            self.mark_played(uri)

        remaining = dur - prog
        if self.fresh_start and playing:
            if prog < 10000 and remaining > (self.QUEUE_BEFORE + 1) * 1000:
                # Nach dem Start meldet Spotify die Warteschlange evtl. noch leer -> kurz abwarten
                self.status = f"{self.progress()} · prüfe Warteschlange nach Start …"
                self.next_wait = max(1, min(5, (10000 - prog) / 1000))
                return
            self.fresh_start = False
            self.peeked = None  # jetzt frisch in die Warteschlange schauen
        if self.recheck and playing:
            self.peeked = None  # nach einer Pause frisch in die Warteschlange schauen
        if carry is not None and not self.suspect and not self.recheck and dur < 150000 and self.peek_ok and not self.fresh_start:
            self.upcoming, self.peeked = carry, (uri, "start")  # kurzer Song: Start-Abfrage der Warteschlange sparen
        # Vorschau: kommt als Naechstes ein Song, der in dieser Runde schon lief?
        phase = ("final" if remaining <= 2500 else "spät" if remaining <= 6000 else
                 "früh" if remaining <= self.QUEUE_BEFORE * 1000 else "start")
        if self.spar:  # Sparmodus: nur 2 Queue-Abfragen pro Song (Start + kurz vor Ende)
            phase = "final" if remaining <= 2500 else "start"
        err = None
        if playing and self.peek_ok and self.peeked != (uri, phase):
            self.peeked = (uri, phase)  # nur 3x pro Song in die Warteschlange schauen
            try:
                upcoming = [self.norm(i) for i in self.sp.get_queue()]
                self.upcoming = upcoming
                if self.recheck and upcoming:
                    self.recheck = False
                    if self.queued_after == uri and self.queued_uri and self.queued_uri not in upcoming:
                        self.pending[self.queued_uri] = 0
                        self.queued_after = None  # Warteschlange ging in der Pause verloren -> neu einreihen
                        self.suspect = None
                if self.suspect and upcoming:  # leere Antwort sagt nichts aus
                    if self.suspect not in upcoming and self.suspect != uri:
                        self.song_failed(self.suspect, "verschwand aus der Warteschlange")
                    self.suspect = None
                nxt_up = upcoming[0] if upcoming else None
                bad = nxt_up and nxt_up in self.pool and nxt_up in self.played
                self.bypass_for = uri if bad else None
            except SpotifyError as e:
                self.upcoming = None
                if "Abfragelimit" in str(e):
                    raise
                if "API-Fehler 403" in str(e):  # sonst nur kurze Stoerung -> beim naechsten Mal wieder versuchen
                    err = e
            if err:
                self.peek_ok = False
                self.log(f"⚠ Warteschlange nicht lesbar ({err}) – Vorschau aus, nur Sofort-Skip aktiv")
        if playing and self.bypass_for == uri and remaining <= (2600 if self.extreme else 1500):
            # einen Song waehlen, der NICHT schon in der Warteschlange steht (sonst entsteht ein Doppel)
            nxt = self.pick_next(exclude={uri, *(self.upcoming or [])}) or self.pick_next(exclude=uri)
            if nxt:
                self.bypass_for = None
                self.queued_after, self.queued_uri = uri, nxt
                self.jumped = nxt
                self.sp.play_now(nxt, dev_id, self.context)
                self.save()
                self.log(f"⤼ Nächster Song in der Warteschlange lief schon – direkt gewechselt zu: {self.name(nxt)}")
                if self.extreme:
                    self.next_wait = 2
                return

        # Naechsten Song sofort bereitstellen (nicht erst kurz vor Ende) -> manuelles Skippen landet richtig
        if playing and self.queued_after != uri:
            up = self.upcoming if self.peek_ok else None
            nxt_up = up[0] if up else None
            nxt = self.pick_next(exclude=uri)  # eigene Zufallsreihenfolge hat Vorrang
            if up and nxt != up[0] and self.pending.get(up[0], 0) > 0 \
                    and up[0] in self.pool and up[0] not in self.played and up[0] != uri:
                nxt = up[0]  # unser eigener, noch offener Eintrag (z.B. von vor dem Neustart) kommt eh
            if nxt and nxt_up == nxt:
                self.queued_after, self.queued_uri = uri, nxt  # steht schon als Naechstes drin
                self.save()
                self.log(f"→ kommt als Nächstes (stand schon in der Warteschlange): {self.name(nxt)}")
            else:
                if nxt and up and nxt in up and self.pending[nxt] > 0:
                    # haben wir selbst schon eingereiht (steht nur hinter fremden Songs) -> kein Doppel
                    self.queued_after = uri
                    self.save()
                elif nxt:
                    if not (up and nxt in up):
                        self.pending[nxt] = 0  # steht nicht (mehr) drin, z.B. Warteschlange geleert
                    self.sp.add_to_queue(nxt, dev_id)
                    self.pending[nxt] += 1
                    self.queued_after, self.queued_uri = uri, nxt
                    self.save()
                    self.log(f"→ als Nächstes eingereiht: {self.name(nxt)}")

        # sparsam abfragen: bis kurz vors Ende schlafen, nur am Songwechsel sekundengenau
        if not playing:
            self.next_wait = self.IDLE_WAIT
        elif self.extreme:
            # Extrem sparen: 1x beim Start (Warteschlange + Einreihen), 1x kurz vor Ende (Warteschlange), nichts dazwischen
            if remaining > 2500:
                self.next_wait = max(1, min(self.MAX_WAIT, (remaining - 2400) / 1000))
            else:
                self.next_wait = max(1.0, remaining / 1000 + 0.4)  # gleich nach dem Songwechsel nachsehen
            if self.exact and not self.cur_counted and uri in self.pool:
                need = min(self.MIN_PLAY_MS, dur // 2) - prog  # genau dann nachsehen, wenn der Song "gespielt" ist
                if need > 0:
                    self.next_wait = min(self.next_wait, max(1.0, need / 1000 + 0.5))
        elif self.spar:
            # nur noch: gelegentlich mitten im Song, dann genau 1x kurz vor Ende (Warteschlange), dann 1x zum Umschalten
            if remaining > 2600:
                self.next_wait = max(1, min(self.MAX_WAIT, (remaining - 2400) / 1000))
            else:
                self.next_wait = 1
            if not self.cur_counted and uri in self.pool:  # "gespielt" rechtzeitig erkennen
                need = min(self.MIN_PLAY_MS, dur // 2) - prog
                self.next_wait = min(self.next_wait, max(1, need / 1000 + 0.5))
        elif remaining > (self.QUEUE_BEFORE + 1) * 1000:
            self.next_wait = min(self.MAX_WAIT, (remaining - self.QUEUE_BEFORE * 1000) / 1000)
        elif remaining > 6000:
            self.next_wait = max(1, (remaining - 5500) / 1000)
        else:
            self.next_wait = 1
        if playing and prog < 15000 and not self.spar and not self.extreme:
            self.next_wait = min(self.next_wait, 5)  # nach Songwechsel etwas oefter schauen
        self.end_polls = self.end_polls + 1 if playing and remaining <= 2600 else 0
        if self.end_polls > 10:
            self.next_wait = 30  # Spotify haengt am Songende fest -> nicht jede Sekunde fragen
        now = item.get("name", "?")
        self.status = f"{self.progress()} · {'läuft' if playing else 'pausiert'}: {now}"

    def run(self):
        last_refresh = 0
        errors = 0
        announced = False
        if self.prev and self.prev.is_alive():  # nie zwei Rotationen gleichzeitig
            self.prev.join(60)
            self.load_state()  # Stand, den die alte zuletzt gespeichert hat
        self.prev = None
        while not self.stop_event.is_set():
            try:
                if time.time() - last_refresh > self.REFRESH:
                    first = last_refresh == 0
                    if first and not announced:
                        announced = True
                        self.log("Rotation startet – lade Playlist …")
                    self.refresh()
                    last_refresh = time.time()
                    if first:
                        if self.from_log and self.rebuild_from_log():
                            pass
                        elif not self.order or not any(u in self.pool for u in self.order):
                            self.round = max(0, self.round - 1)
                            self.new_round(announce=False)
                        if self.reset_on_start:
                            self.reset_on_start = False
                            self.reset_requested = True
                        else:
                            self.log(f"Rotation aktiv: {self.progress()}")
                if self.reset_requested:
                    self.reset_requested = False
                    self.log("⟲ Zurückgesetzt – alles neu ab Runde 1")
                    self.queued_after = self.queued_uri = None
                    self.bypass_for = self.peeked = None
                    self.cur_counted = True  # laufenden Song nicht in die neue Runde 1 zaehlen
                    self.round = 0
                    self.new_round(announce=False)
                if self.last_active and time.time() - self.last_active > self.planned + 90:
                    self.backfill(self.last_active)
                    self.last_active = time.time()
                    self.save()
                while not self.cmds.empty():
                    self.handle_cmd(self.cmds.get())
                    self.next_wait = 2
                self.step()
                first_active = self.last_active is None
                self.last_active = time.time()
                self.planned = self.next_wait
                if first_active:
                    self.save()
                errors = 0
            except Exception as e:
                errors += 1
                if errors <= 3 or errors % 50 == 0:
                    self.log(f"! Fehler: {e}")
                self.status = f"Fehler: {str(e)[:70]}"
                self.next_wait = min(300, self.POLL * 2 ** min(errors, 7))  # nicht hämmern
                if time.time() < self.sp.blocked_until:
                    self.next_wait = min(900, self.sp.blocked_until - time.time() + 1)
            self.pause_until_next()
        self.log("Rotation gestoppt")
        self.status = "aus"

    def pause_until_next(self):
        """Warten. Ohne Wiedergabe nebenbei (ohne Abfrage) schauen, ob am PC Play gedrueckt wurde."""
        end = time.time() + self.next_wait
        watch = self.idle_from is not None and time.time() >= self.sp.blocked_until
        before = spotify_local() if watch else None
        while True:
            left = end - time.time()
            if left <= 0 or self.wake.wait(min(left, 3) if watch else left):
                break
            if watch:
                now = spotify_local()
                if (now is None) != (before is None) or bool(now) != bool(before):
                    self.wake.wait(2)  # Spotify kurz Zeit geben, es zu melden
                    self.nodev = 0
                    break
        self.wake.clear()

    def stop(self):
        self.stop_event.set()
        self.wake.set()

    def request_reset(self):
        self.reset_requested = True
        self.wake.set()

    def request_cmd(self, cmd):
        self.cmds.put(cmd)
        self.wake.set()

    def handle_cmd(self, cmd):
        if cmd == "scan":
            self.backfill(self.round_started, manual=True)
            return
        st = self.sp.player_state()
        item = (st or {}).get("item")
        dev_id = (st or {}).get("device", {}).get("id") if st else None
        if cmd == "playpause":
            if not item:
                self.start_playback = True  # step() startet die Wiedergabe mit dem naechsten Song
            elif st.get("is_playing"):
                self.sp.pause(dev_id)
                self.log("⏸ Pause (über Tool)")
            else:
                self.sp.resume(dev_id)
                self.log("▶ Weiter (über Tool)")
            return
        if cmd == "skip":
            if not item:
                return
            uri = self.norm(item)
            if uri == self.cur and not self.cur_counted and uri in self.pool and uri not in self.played:
                if self.skip_counts:
                    self.mark_played(uri, "übersprungen (zählt)")
                else:
                    self.log(f"↷ per Skip übersprungen, kommt später nochmal: {self.name(uri)}")
                self.cur_counted = True  # beim Songwechsel nicht nochmal werten
            up = self.upcoming or []
            ours_next = (self.queued_after == uri and self.queued_uri and self.bypass_for != uri
                         and (not up or up[0] == self.queued_uri))
            if ours_next:
                self.sp.next_track(dev_id)  # spielt unseren eingereihten Song (kein Doppel)
                self.log(f"⏭ Skip (über Tool) → {self.name(self.queued_uri)}")
            else:
                nxt = self.pick_next(exclude={uri, *up}) or self.pick_next(exclude=uri)
                if nxt:
                    self.jumped = nxt
                    self.sp.play_now(nxt, dev_id, self.context)
                    self.queued_after, self.queued_uri = uri, nxt
                    self.save()
                    self.log(f"⏭ Skip (über Tool) → {self.name(nxt)}")



# ---------------------------------------------------------------- Design
THEMES = {
    "dark": {"bg": "#1e1f22", "panel": "#2b2d31", "field": "#232428", "fg": "#e3e5e8", "muted": "#9aa0a6",
             "border": "#3a3c42", "accent": "#5865f2", "hover": "#383a40",
             "add": "#57d98a", "del": "#f2777a", "err": "#f5c451", "round": "#8ab4f8"},
    "light": {"bg": "#f3f3f3", "panel": "#e6e6e6", "field": "#ffffff", "fg": "#1f1f1f", "muted": "#5f6368",
              "border": "#c8c8c8", "accent": "#3b5bdb", "hover": "#d9d9d9",
              "add": "#1a7f37", "del": "#c62828", "err": "#b26a00", "round": "#3949ab"},
}


def set_dark_titlebar(win, dark):
    """Windows 10/11: Titelleiste des Fensters dunkel/hell schalten."""
    try:
        import ctypes
        hwnd = ctypes.windll.user32.GetParent(win.winfo_id())
        val = ctypes.c_int(1 if dark else 0)
        for attr in (20, 19):  # DWMWA_USE_IMMERSIVE_DARK_MODE (neu / alt)
            if ctypes.windll.dwmapi.DwmSetWindowAttribute(hwnd, attr, ctypes.byref(val), ctypes.sizeof(val)) == 0:
                break
    except Exception:
        pass


# ---------------------------------------------------------------- GUI
class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title(f"{APP} v{APP_VERSION}")
        self.geometry("1100x660")
        self.minsize(940, 620)
        self.cfg = load_json(CONFIG_FILE, {})
        self.out = queue.Queue()
        self.watcher = None
        self.rotation = None
        self._sp = None
        self._old_rot = None

        self.skip_var = tk.BooleanVar(value=self.cfg.get("skip_counts", False))
        self.client_var = tk.StringVar(value=self.cfg.get("client_id", ""))
        self.pl_var = tk.StringVar(value=self.cfg.get("playlist", ""))
        if self.cfg.get("interval_v") != 2:  # einmalig: neuer Standard 5 Min. (weniger Abfragen)
            self.cfg["interval"] = max(300, int(self.cfg.get("interval", 300) or 300))
            self.cfg["interval_v"] = 2
        self.int_var = tk.StringVar(value=str(self.cfg.get("interval", 300)))
        self.minplay_var = tk.StringVar(value=str(self.cfg.get("min_play_s", 30)))
        self.keep_var = tk.StringVar(value=str(self.cfg.get("keep_back", 200)))
        self.spar_var = tk.BooleanVar(value=self.cfg.get("spar", True))
        self.spar2_var = tk.BooleanVar(value=self.cfg.get("spar2", True))
        self.exact_var = tk.BooleanVar(value=self.cfg.get("exact", False))
        self.auto_var = tk.BooleanVar(value=autostart_get())
        self.start_tray_var = tk.BooleanVar(value=self.cfg.get("start_in_tray", True))
        self.close_tray_var = tk.BooleanVar(value=self.cfg.get("close_to_tray", True))
        self.dark_var = tk.BooleanVar(value=self.cfg.get("dark", True))

        # ---- Kopfzeile: Steuerung der Rotation + Fortschritt
        head = ttk.Frame(self, padding=(10, 10, 10, 6))
        head.pack(fill="x")
        self.rot_btn = ttk.Button(head, text="▶ Rotation starten", width=20, command=self.toggle_rotation)
        self.rot_btn.pack(side="left")
        ttk.Button(head, text="⏯ Play/Pause", width=13, command=lambda: self.player_cmd("playpause")).pack(side="left", padx=(8, 2))
        ttk.Button(head, text="⏭ Skip", width=8, command=lambda: self.player_cmd("skip")).pack(side="left", padx=2)
        info = ttk.Frame(head)
        info.pack(side="left", fill="x", expand=True, padx=(14, 0))
        self.rot_status = ttk.Label(info, text="aus", anchor="w")
        self.rot_status.pack(fill="x")
        self.rot_bar = ttk.Progressbar(info, orient="horizontal", mode="determinate", maximum=100)
        self.rot_bar.pack(fill="x", pady=(3, 0))

        # ---- Statusleiste unten (zuerst packen, damit sie immer sichtbar bleibt)
        sbar = ttk.Frame(self, padding=(10, 4))
        sbar.pack(side="bottom", fill="x")
        self.status = ttk.Label(sbar, text="")
        self.status.pack(side="left")
        ttk.Label(sbar, text="  ·  ").pack(side="left")
        self.usage_lbl = ttk.Label(sbar, text="")
        self.usage_lbl.pack(side="left")
        self.tray_btn = ttk.Button(sbar, text="Ins Tray", command=self.hide_to_tray)
        self.tray_btn.pack(side="right")
        self.upd_btn = ttk.Button(sbar, text="Nach Updates suchen", command=lambda: self.check_updates(manual=True))
        self.upd_btn.pack(side="right", padx=6)
        ttk.Label(sbar, text=f"v{APP_VERSION}").pack(side="right", padx=(0, 6))

        # ---- Reiter
        tabs = self.tabs = ttk.Notebook(self)
        tabs.pack(fill="both", expand=True, padx=10, pady=(0, 6))
        self.texts = {}
        self._played_sig = None

        def make_log(parent, key, path):
            box = ttk.Frame(parent)
            t = tk.Text(box, font=("Consolas", 10), state="disabled", wrap="none")
            vsb = ttk.Scrollbar(box, orient="vertical", command=t.yview)
            vsb.pack(side="right", fill="y")
            t.pack(side="left", fill="both", expand=True)
            t.configure(yscrollcommand=vsb.set)
            t.tag_config("add", foreground="#1a7f37")
            t.tag_config("del", foreground="#c62828")
            t.tag_config("err", foreground="#b26a00")
            t.tag_config("round", foreground="#3949ab")
            self.texts[key] = t
            return box

        # Reiter 1: Rotation (Log links, gespielte Songs rechts)
        rtab = ttk.Frame(tabs, padding=(0, 6, 0, 0))
        tabs.add(rtab, text="Rotation")
        paned = ttk.PanedWindow(rtab, orient="horizontal")
        paned.pack(fill="both", expand=True)
        paned.add(make_log(paned, "rot", ROT_LOG_FILE), weight=3)
        side = ttk.Frame(paned, padding=(8, 0, 0, 0))
        paned.add(side, weight=1)
        self.side_head = ttk.Label(side, text="Diese Runde gespielt", font=("Segoe UI", 9, "bold"))
        self.side_head.pack(anchor="w", pady=(0, 4))
        lb_frame = ttk.Frame(side)
        lb_frame.pack(fill="both", expand=True)
        self.played_list = tk.Listbox(lb_frame, font=("Segoe UI", 9), activestyle="none")
        sb = ttk.Scrollbar(lb_frame, orient="vertical", command=self.played_list.yview)
        self.played_list.configure(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")
        self.played_list.pack(side="left", fill="both", expand=True)

        # Reiter 2: Playlist-Änderungen
        ptab = self.ptab = ttk.Frame(tabs, padding=(0, 6, 0, 0))
        tabs.add(ptab, text="Playlist-Änderungen")
        ptool = ttk.Frame(ptab)
        ptool.pack(fill="x", pady=(0, 6))
        self.start_btn = ttk.Button(ptool, text="▶ Start", width=10, command=self.toggle)
        self.start_btn.pack(side="left")
        ttk.Label(ptool, text="Überwacht die Playlist auf hinzugefügte/entfernte Songs").pack(side="left", padx=10)
        make_log(ptab, "pl", LOG_FILE).pack(fill="both", expand=True)

        # Reiter 3: Einstellungen (4 Karten, 2x2)
        stab = ttk.Frame(tabs, padding=10)
        tabs.add(stab, text="Einstellungen")
        stab.columnconfigure(0, weight=1, uniform="c")
        stab.columnconfigure(1, weight=1, uniform="c")
        HINT = 340  # Zeilenumbruch der Hinweistexte, damit nichts aus der Karte läuft

        def card(title, r, c):
            f = ttk.LabelFrame(stab, text=title, padding=10)
            f.grid(row=r, column=c, sticky="nsew", padx=(0, 8) if c == 0 else (8, 0),
                   pady=(0, 10) if r == 0 else 0)
            f.columnconfigure(0, weight=1)
            return f

        # Karte: Verbindung
        k = card("Verbindung", 0, 0)
        ttk.Label(k, text="Client ID").grid(row=0, column=0, sticky="w")
        ttk.Entry(k, textvariable=self.client_var).grid(row=1, column=0, sticky="we", pady=(0, 6))
        ttk.Label(k, text="Playlist-Link").grid(row=2, column=0, sticky="w")
        ttk.Entry(k, textvariable=self.pl_var).grid(row=3, column=0, sticky="we", pady=(0, 8))
        kb = ttk.Frame(k)
        kb.grid(row=4, column=0, sticky="w")
        self.login_btn = ttk.Button(kb, text="Bei Spotify einloggen", command=self.do_login)
        self.login_btn.pack(side="left")
        ttk.Button(kb, text="Verbindung prüfen", command=self.diagnose).pack(side="left", padx=6)

        # Karte: Rotation
        k = card("Rotation", 0, 1)
        ttk.Checkbutton(k, text="Übersprungene Songs zählen als gespielt", variable=self.skip_var,
                        command=self.on_skip_changed).grid(row=0, column=0, sticky="w")
        mrow = ttk.Frame(k)
        mrow.grid(row=1, column=0, sticky="w", pady=(4, 8))
        ttk.Label(mrow, text="Song zählt als gespielt nach").pack(side="left")
        mp = ttk.Spinbox(mrow, from_=5, to=300, increment=5, textvariable=self.minplay_var, width=4,
                         command=self.on_minplay_changed)
        mp.pack(side="left", padx=4)
        mp.bind("<FocusOut>", lambda e: self.on_minplay_changed())
        mp.bind("<Return>", lambda e: self.on_minplay_changed())
        ttk.Label(mrow, text="Sekunden").pack(side="left")
        ttk.Checkbutton(k, text="Sparmodus (weniger Spotify-Abfragen)", variable=self.spar_var,
                        command=self.on_spar_changed).grid(row=2, column=0, sticky="w")
        ttk.Checkbutton(k, text="Extrem sparen (ca. 5 Abfragen pro Song)", variable=self.spar2_var,
                        command=self.on_spar_changed).grid(row=3, column=0, sticky="w", padx=(22, 0))
        ttk.Checkbutton(k, text="Gespielt-Zeit genau (1 Abfrage mehr)", variable=self.exact_var,
                        command=self.on_spar_changed).grid(row=4, column=0, sticky="w", padx=(44, 0))
        krow = ttk.Frame(k)
        krow.grid(row=5, column=0, sticky="w", pady=(8, 0))
        ttk.Label(krow, text="Neue Runde: die letzten").pack(side="left")
        kp = ttk.Spinbox(krow, from_=0, to=1000, increment=10, textvariable=self.keep_var, width=5,
                         command=self.on_keep_changed)
        kp.pack(side="left", padx=4)
        kp.bind("<FocusOut>", lambda e: self.on_keep_changed())
        kp.bind("<Return>", lambda e: self.on_keep_changed())
        ttk.Label(krow, text="Songs erst hinten einreihen").pack(side="left")
        kb = ttk.Frame(k)
        kb.grid(row=6, column=0, sticky="w", pady=(10, 0))
        ttk.Button(kb, text="Runde zurücksetzen", command=self.reset_rotation).pack(side="left")
        ttk.Button(kb, text="Verlauf abgleichen", command=self.scan_history).pack(side="left", padx=6)

        # Karte: Playlist-Log
        k = card("Playlist-Log", 1, 0)
        irow = ttk.Frame(k)
        irow.grid(row=0, column=0, sticky="w")
        ttk.Label(irow, text="Änderungen prüfen alle").pack(side="left")
        ip = ttk.Spinbox(irow, from_=15, to=3600, increment=60, textvariable=self.int_var, width=6,
                         command=self.on_interval_changed)
        ip.pack(side="left", padx=4)
        ip.bind("<FocusOut>", lambda e: self.on_interval_changed())
        ip.bind("<Return>", lambda e: self.on_interval_changed())
        ttk.Label(irow, text="Sekunden").pack(side="left")
        ttk.Label(k, text="Bei „Extrem sparen“ wird mindestens alle 600 Sekunden geprüft.",
                  wraplength=HINT, justify="left").grid(row=1, column=0, sticky="w", pady=(6, 8))
        ttk.Button(k, text="Log-Ordner öffnen",
                   command=lambda: os.startfile(BASE_DIR) if hasattr(os, "startfile") else None
                   ).grid(row=2, column=0, sticky="w")

        # Karte: Windows und Design
        k = card("Windows und Design", 1, 1)
        ttk.Checkbutton(k, text="Mit Windows starten", variable=self.auto_var,
                        command=self.toggle_autostart).grid(row=0, column=0, sticky="w")
        ttk.Checkbutton(k, text="Dabei im Tray starten", variable=self.start_tray_var,
                        command=self.save_cfg).grid(row=1, column=0, sticky="w", padx=(22, 0))
        ttk.Checkbutton(k, text="Schließen/Minimieren → ins Tray", variable=self.close_tray_var,
                        command=self.save_cfg).grid(row=2, column=0, sticky="w")
        ttk.Checkbutton(k, text="Dunkles Design", variable=self.dark_var,
                        command=self.on_theme_changed).grid(row=3, column=0, sticky="w")

        for key, path in (("pl", LOG_FILE), ("rot", ROT_LOG_FILE)):
            try:  # letzte Zeilen der Logdatei anzeigen
                with open(path, encoding="utf-8") as f:
                    for line in f.readlines()[-200:]:
                        self.append(line.rstrip("\n"), key)
            except OSError:
                pass

        self.apply_theme()
        self.cmds = queue.Queue()  # Befehle aus dem Tray-Thread
        self.tray = None
        self.start_tray()
        if not self.tray:
            self.tray_btn.config(state="disabled")

        self.update_status()
        self.after(300, self.poll_queue)
        self.after(4000, lambda: self.check_updates(manual=False))  # beim Start still pruefen
        self.after(6000, self.migrate_autostart)
        self.protocol("WM_DELETE_WINDOW", self.on_close)
        self.bind("<Unmap>", self.on_unmap)

        from_autostart = "--tray" in sys.argv
        # Playlist-Log startet automatisch, wenn es zuletzt an war (wie die Rotation)
        if self.cfg.get("watch_on", True) and self.client_var.get() \
                and self.pl_var.get() and os.path.exists(TOKEN_FILE):
            self.after(500, lambda: self.toggle(manual=False))
        if self.cfg.get("rotation_on") and self.client_var.get() and self.pl_var.get() \
                and os.path.exists(TOKEN_FILE):
            self.after(800, lambda: self.toggle_rotation(manual=False))
        if from_autostart and self.tray and self.cfg.get("start_in_tray", True):
            self.after(50, self.hide_to_tray)

    # --- Tray
    def start_tray(self):
        try:
            import pystray
        except ImportError:
            return
        menu = pystray.Menu(
            pystray.MenuItem("Öffnen", lambda i, it: self.cmds.put("show"), default=True),
            pystray.MenuItem(lambda it: "Stop" if self.watcher else "Start", lambda i, it: self.cmds.put("toggle")),
            pystray.MenuItem("Beenden", lambda i, it: self.cmds.put("quit")),
        )
        self.tray = pystray.Icon(APP, make_tray_image(), APP, menu)
        threading.Thread(target=self.tray.run, daemon=True).start()

    def hide_to_tray(self):
        if self.tray:
            self.withdraw()

    def show_window(self):
        self.deiconify()
        self.state("normal")
        self.lift()
        self.focus_force()

    def on_unmap(self, event):
        if event.widget is self and self.tray and self.close_tray_var.get() and self.state() == "iconic":
            self.after(10, self.withdraw)

    def toggle_autostart(self):
        want = self.auto_var.get()

        def work():
            try:
                mode = autostart_set(want, elevate=True)
                self.out.put(f"[{now_str()}] Autostart: {mode}")
            except Exception as e:
                self.out.put(f"[{now_str()}] ! Fehler: Autostart konnte nicht geändert werden: {e}")
            self.cmds.put(("autostart_done",))
        threading.Thread(target=work, daemon=True).start()

    def migrate_autostart(self):
        """Alten Registry-Autostart einmalig auf die Aufgabenplanung umstellen (ohne Nachfrage)."""
        def work():
            if _run_key_exists() and not task_exists():
                try:
                    mode = autostart_set(True, elevate=False)
                    if mode.startswith("Aufgabenplanung"):
                        self.out.put(f"[{now_str()}] Autostart umgestellt: {mode}")
                except Exception:
                    pass
        threading.Thread(target=work, daemon=True).start()

    def append(self, line, key="pl"):
        tag = ("add" if ("+ HINZUGEFÜGT" in line or "✓" in line) else
               "del" if ("- ENTFERNT" in line or "↷" in line) else
               "err" if ("! Fehler" in line or "⚠" in line) else
               "round" if ("Runde" in line and ("▶" in line or "■" in line)) else None)
        t = self.texts[key]
        t.configure(state="normal")
        t.insert("end", line + "\n", tag)
        if int(t.index("end-1c").split(".")[0]) > 2000:
            t.delete("1.0", "500.0")
        t.see("end")
        t.configure(state="disabled")

    # --- Spotify-Instanz (eine fuer alles, wegen Token-Refresh)
    def get_sp(self):
        cid = self.client_var.get().strip()
        if not self._sp or self._sp.client_id != cid:
            self._sp = Spotify(cid)
        return self._sp

    # --- Design
    def apply_theme(self):
        dark = self.dark_var.get()
        c = THEMES["dark" if dark else "light"]
        st = ttk.Style(self)
        st.theme_use("clam")
        st.configure(".", background=c["bg"], foreground=c["fg"], fieldbackground=c["field"],
                     bordercolor=c["border"], lightcolor=c["panel"], darkcolor=c["panel"],
                     troughcolor=c["bg"], selectbackground=c["accent"], selectforeground="#ffffff",
                     insertcolor=c["fg"], focuscolor=c["accent"], font=("Segoe UI", 9))
        st.configure("TButton", background=c["panel"], foreground=c["fg"], padding=(10, 4),
                     bordercolor=c["border"], focusthickness=0)
        st.map("TButton", background=[("pressed", c["accent"]), ("active", c["hover"]), ("disabled", c["bg"])],
               foreground=[("disabled", c["muted"])])
        st.configure("TCheckbutton", background=c["bg"], foreground=c["fg"],
                     indicatorbackground=c["field"], indicatorforeground=c["fg"])
        st.map("TCheckbutton", background=[("active", c["bg"])],
               indicatorbackground=[("selected", c["accent"]), ("active", c["hover"])],
               indicatorforeground=[("selected", "#ffffff")])
        st.configure("TLabelframe", background=c["bg"], bordercolor=c["border"])
        st.configure("TLabelframe.Label", background=c["bg"], foreground=c["muted"])
        st.configure("TNotebook", background=c["bg"], bordercolor=c["border"], tabmargins=(0, 2, 0, 0))
        st.configure("TNotebook.Tab", background=c["panel"], foreground=c["muted"], padding=(12, 4),
                     bordercolor=c["border"])
        st.map("TNotebook.Tab", background=[("selected", c["field"])], foreground=[("selected", c["fg"])])
        for w in ("TEntry", "TSpinbox"):
            st.configure(w, fieldbackground=c["field"], foreground=c["fg"], insertcolor=c["fg"],
                         bordercolor=c["border"], arrowcolor=c["fg"], background=c["panel"])
        st.configure("Vertical.TScrollbar", background=c["panel"], troughcolor=c["bg"],
                     bordercolor=c["bg"], arrowcolor=c["muted"])
        st.configure("Horizontal.TScrollbar", background=c["panel"], troughcolor=c["bg"],
                     bordercolor=c["bg"], arrowcolor=c["muted"])
        for w in ("Vertical.TScrollbar", "Horizontal.TScrollbar"):
            st.map(w, background=[("disabled", c["bg"]), ("active", c["hover"])])
        st.configure("TPanedwindow", background=c["border"])
        st.configure("Horizontal.TProgressbar", background=c["accent"], troughcolor=c["field"],
                     bordercolor=c["border"], lightcolor=c["accent"], darkcolor=c["accent"])
        self.configure(bg=c["bg"])
        self.option_add("*TCombobox*Listbox.background", c["field"])
        for t in self.texts.values():
            t.configure(bg=c["field"], fg=c["fg"], insertbackground=c["fg"], selectbackground=c["accent"],
                        relief="flat", highlightthickness=1, highlightbackground=c["border"],
                        highlightcolor=c["border"])
            for tag in ("add", "del", "err", "round"):
                t.tag_config(tag, foreground=c[tag])
        self.played_list.configure(bg=c["field"], fg=c["fg"], selectbackground=c["accent"],
                                   selectforeground="#ffffff", relief="flat", highlightthickness=1,
                                   highlightbackground=c["border"], highlightcolor=c["border"])
        self.after(50, lambda: set_dark_titlebar(self, dark))

    def on_theme_changed(self):
        self.cfg["dark"] = self.dark_var.get()
        self.save_cfg()
        self.apply_theme()

    # --- Seitenleiste: schon gespielte Songs dieser Runde
    def update_played_list(self):
        r = self.rotation
        if r:
            rnd, played, titles, pool = r.round, list(r.played), r.titles, r.pool
        else:
            pid = parse_playlist_id(self.pl_var.get())
            path = rotation_file(pid) if pid else None
            try:
                mt = os.path.getmtime(path) if path else None
            except OSError:
                mt = None
            if self._played_sig and self._played_sig[-1] == (path, mt):
                return  # Datei unveraendert -> nichts neu lesen
            st = load_json(path, {}) if mt else {}
            rnd, played, titles, pool = st.get("round"), st.get("played", []), st.get("titles", {}), None
        sig = (rnd, len(played), played[-1] if played else None, len(pool) if pool else None,
               None if r else (path, mt))
        if sig == self._played_sig:
            return
        self._played_sig = sig
        total = f"/{len(pool)}" if pool else ""
        self.side_head.config(text=f"Runde {rnd} – gespielt: {len(played)}{total}" if rnd else "Diese Runde gespielt")
        top = self.played_list.yview()[0]
        self.played_list.delete(0, "end")
        for i, u in enumerate(reversed(played)):
            self.played_list.insert("end", f"{len(played) - i:>4}. {titles.get(u, u)}")
        if top > 0:  # Scrollposition behalten, wenn man gerade weiter unten schaut
            self.played_list.yview_moveto(top)

    # --- Updates
    def check_updates(self, manual):
        self.upd_btn.config(state="disabled")

        def work():
            try:
                info = check_for_update()
                self.cmds.put(("update_found", info, manual))
            except Exception as e:
                self.cmds.put(("update_error", str(e), manual))
        threading.Thread(target=work, daemon=True).start()

    def on_update_result(self, kind, info, manual):
        self.upd_btn.config(state="normal")
        if kind == "update_error":
            self.upd_btn.config(text="Nach Updates suchen")
            if manual:
                messagebox.showerror(APP, f"Update-Prüfung fehlgeschlagen:\n{info}")
            return
        if not info:
            if manual:
                messagebox.showinfo(APP, f"Du hast die neueste Version (v{APP_VERSION}).")
            return
        ver, url, size, notes = info
        self.upd_btn.config(text=f"⬆ Update v{ver} verfügbar")
        if not manual and self.state() == "withdrawn":
            return  # im Tray nicht stoeren - Button zeigt das Update an
        text = f"Neue Version v{ver} verfügbar (installiert: v{APP_VERSION})."
        if notes:
            text += "\n\n" + notes[:600]
        if not messagebox.askyesno(APP, text + "\n\nJetzt aktualisieren? Das Tool startet danach neu."):
            return
        self.upd_btn.config(state="disabled", text="Lade Update …")

        def work():
            try:
                download_and_install(url, size, lambda g, t: self.cmds.put(("update_progress", g, t)))
                self.cmds.put(("update_ready",))
            except Exception as e:
                self.cmds.put(("update_error", str(e), True))
        threading.Thread(target=work, daemon=True).start()

    # --- Diagnose
    def diagnose(self):
        sp, pid = self.get_sp(), parse_playlist_id(self.pl_var.get())
        self.tabs.select(self.ptab)  # dort erscheint das Ergebnis

        def say(t):
            self.out.put(f"[{now_str()}] [Prüfung] {t}")

        def work():
            say(f"Client ID: {sp.client_id[:6]}…  Rechte im Login: {sp.token.get('scope', '(keine)')}")
            try:
                me = sp.get("/me") or {}
                say(f"Eingeloggt als: {me.get('display_name')} (ID {me.get('id')}), "
                    f"Abo: {me.get('product', 'unbekannt')}")
            except Exception as e:
                say(f"/me FEHLER: {e}")
                me = {}
            if not pid:
                say("Kein gültiger Playlist-Link eingetragen.")
                return
            try:
                pl = sp.get(f"/playlists/{pid}?fields=name,owner(id,display_name),collaborative,public") or {}
                owner = (pl.get("owner") or {}).get("id")
                say(f"Playlist: \"{pl.get('name')}\", Besitzer-ID {owner}, öffentlich={pl.get('public')}, "
                    f"gemeinsam={pl.get('collaborative')}"
                    + ("  -> Besitzer = eingeloggter Account ✔" if owner and owner == me.get("id") else
                       "  -> Besitzer ist NICHT der eingeloggte Account!"))
            except Exception as e:
                say(f"Playlist-Infos FEHLER: {e}")
            try:
                page = sp.get(f"/playlists/{pid}/items?limit=1") or {}
                say(f"Songs abrufen: OK ✔ ({page.get('total')} Einträge)")
            except Exception as e:
                say(f"Songs abrufen FEHLER: {e}")
            try:
                st = sp.player_state()
                say("Player: " + (f"aktiv auf \"{(st.get('device') or {}).get('name')}\" ✔" if st else
                                  "keine aktive Wiedergabe (ok, wenn gerade nichts läuft)"))
            except Exception as e:
                say(f"Player FEHLER: {e}")
            loc = spotify_local()
            say("Spotify-App auf diesem PC: " + ("nicht gefunden" if loc is None else
                                                 f"spielt \"{loc}\"" if loc else "offen, spielt nichts"))
            say("Prüfung fertig.")
        threading.Thread(target=work, daemon=True).start()

    # --- Rotation
    def toggle_rotation(self, manual=True):
        if self.rotation:
            self.rotation.stop()
            self._old_rot, self.rotation = self.rotation, None
            self.rot_btn.config(text="▶ Rotation starten")
            if manual:
                self.cfg["rotation_on"] = False
                self.save_cfg()
            return
        pid = parse_playlist_id(self.pl_var.get())
        sp = self.get_sp()
        if not pid or not sp.logged_in():
            messagebox.showwarning(APP, "Bitte zuerst einloggen und einen gültigen Playlist-Link eintragen.")
            return
        if not sp.has_player_scope():
            messagebox.showwarning(APP, "Für die Rotation braucht das Tool zusätzliche Rechte.\n"
                                        "Bitte einmal neu auf „Bei Spotify einloggen“ klicken.")
            return
        self.cfg["rotation_on"] = True
        self.save_cfg()
        self.rotation = Rotation(sp, pid, self.out, self.skip_var.get(), start_playback=manual,
                                 spar=self.spar_var.get(), extreme=self.spar2_var.get(),
                                 exact=self.exact_var.get(), prev=self._old_rot)
        self._old_rot = None
        sp.snapshot_ttl = 540 if self.spar2_var.get() else 0
        self.rotation.MIN_PLAY_MS = self.min_play_s() * 1000
        self.rotation.KEEP_BACK = self.keep_back()
        self.rotation.start()
        self.rot_btn.config(text="■ Rotation stoppen")

    def on_spar_changed(self):
        self.save_cfg()
        if self.rotation:
            self.out.put(("rot", f"[{now_str()}] ℹ Sparmodus gilt ab dem nächsten Start der Rotation"))

    def min_play_s(self):
        try:
            return min(300, max(5, int(self.minplay_var.get())))
        except (ValueError, AttributeError):
            return 30

    def keep_back(self):
        try:
            return min(1000, max(0, int(self.keep_var.get())))
        except (ValueError, AttributeError):
            return 200

    def on_keep_changed(self):
        if self.rotation:
            self.rotation.KEEP_BACK = self.keep_back()
        self.save_cfg()

    def on_minplay_changed(self):
        if self.rotation:
            self.rotation.MIN_PLAY_MS = self.min_play_s() * 1000
        self.save_cfg()

    def player_cmd(self, cmd):
        if self.rotation:
            self.rotation.request_cmd(cmd)
            return
        sp = self.get_sp()  # ohne Rotation: direkt an Spotify

        def work():
            try:
                st = sp.player_state()
                dev = (st or {}).get("device", {}).get("id") if st else None
                if cmd == "skip":
                    sp.next_track(dev)
                elif st and st.get("is_playing"):
                    sp.pause(dev)
                else:
                    if not dev:
                        d = sp.pick_device()
                        dev = d.get("id") if d else None
                    sp.resume(dev)
            except Exception as e:
                self.out.put(("rot", f"[{now_str()}] ! Fehler: {e}"))
        threading.Thread(target=work, daemon=True).start()

    def scan_history(self):
        if not self.rotation:
            messagebox.showinfo(APP, "Bitte zuerst die Rotation starten.")
            return
        if not self.get_sp().has_recent_scope():
            messagebox.showwarning(APP, "Dafür bitte einmal neu auf „Bei Spotify einloggen“ klicken.")
            return
        self.rotation.request_cmd("scan")

    def on_skip_changed(self):
        if self.rotation:
            self.rotation.skip_counts = self.skip_var.get()
        self.save_cfg()

    def reset_rotation(self):
        if not messagebox.askyesno(APP, "Aktuelle Runde verwerfen und neu gemischt von vorne beginnen?"):
            return
        if self.rotation:
            self.rotation.request_reset()
        else:
            pid = parse_playlist_id(self.pl_var.get())
            if pid:
                # leeren Stand speichern (nicht loeschen, sonst wird aus dem Log wiederhergestellt)
                save_json(rotation_file(pid), {"round": 0, "played": [], "order": [], "reset": True})
                line = f"[{now_str()}] ⟲ Zurückgesetzt – beginnt beim nächsten Start mit Runde 1"
                self.out.put(("rot", line))
                with open(ROT_LOG_FILE, "a", encoding="utf-8") as f:
                    f.write(line + "\n")
        self._played_sig = None

    def poll_queue(self):
        while not self.out.empty():
            msg = self.out.get()
            if isinstance(msg, tuple):
                self.append(msg[1], msg[0])
            else:
                self.append(msg)
        if self.rotation:
            self.rot_status.config(text=self.rotation.status)
            try:
                r = self.rotation
                done = len([u for u in r.played if u in r.pool])
                self.rot_bar.config(value=100 * done / len(r.pool) if r.pool else 0)
            except Exception:
                pass
        else:
            self.rot_status.config(text="aus")
            self.rot_bar.config(value=0)
        self.update_usage()
        self.update_played_list()
        while not self.cmds.empty():
            cmd = self.cmds.get()
            if isinstance(cmd, tuple):
                if cmd[0] in ("update_found", "update_error"):
                    self.on_update_result(cmd[0], cmd[1], cmd[2])
                elif cmd[0] == "autostart_done":
                    self.auto_var.set(autostart_get())
                elif cmd[0] == "update_progress":
                    g, t = cmd[1], cmd[2]
                    self.upd_btn.config(text=f"Lade Update … {g * 100 // t if t else 0} %")
                elif cmd[0] == "update_ready":
                    self.out.put(("rot", f"[{now_str()}] ⬆ Update installiert – Tool startet neu"))
                    self.quit_app()
                continue
            if cmd == "show":
                self.show_window()
            elif cmd == "toggle":
                self.toggle()
            elif cmd == "quit":
                self.quit_app()
        self.after(300, self.poll_queue)

    def update_usage(self):
        sp = self._sp
        if not sp:
            return
        n = sp.usage_n
        txt = f"Abfragen heute: {n}"
        if time.time() < sp.blocked_until:
            txt += " · gesperrt bis " + dt.datetime.fromtimestamp(sp.blocked_until).strftime("%d.%m. %H:%M")
        self.usage_lbl.config(text=txt)
        if n >= USAGE_WARN and not sp.usage_warned:
            sp.usage_warned = True
            self.out.put(("rot", f"[{now_str()}] ⚠ Schon {n} Abfragen heute – Spotify könnte bald sperren"))

    def save_cfg(self):
        self.cfg.update(client_id=self.client_var.get().strip(), playlist=self.pl_var.get().strip(),
                        interval=self.interval(), close_to_tray=self.close_tray_var.get(),
                        skip_counts=self.skip_var.get() if hasattr(self, "skip_var") else False,
                        min_play_s=self.min_play_s(), interval_v=2,
                        keep_back=self.keep_back() if hasattr(self, "keep_var") else 200,
                        spar=self.spar_var.get() if hasattr(self, "spar_var") else True,
                        spar2=self.spar2_var.get() if hasattr(self, "spar2_var") else True,
                        exact=self.exact_var.get() if hasattr(self, "exact_var") else False,
                        start_in_tray=self.start_tray_var.get() if hasattr(self, "start_tray_var") else True)
        save_json(CONFIG_FILE, self.cfg)

    def on_interval_changed(self):
        if self.watcher:
            self.watcher.interval = max(self.interval(), 600) if self.spar2_var.get() else self.interval()
        self.save_cfg()

    def interval(self):
        try:
            return max(15, int(self.int_var.get()))
        except ValueError:
            return 300

    def update_status(self):
        sp = self.get_sp()
        self.status.config(text="✔ eingeloggt" if sp.logged_in() else "nicht eingeloggt")

    def do_login(self):
        cid = self.client_var.get().strip()
        if not cid:
            messagebox.showwarning(APP, "Bitte zuerst die Client ID eintragen.")
            return
        self.save_cfg()
        self.login_btn.config(state="disabled")
        self.tabs.select(self.ptab)
        self.status.config(text="Browser-Login läuft …")

        sp = self.get_sp()

        def work():
            try:
                sp.login()
                self.out.put(f"[{now_str()}] Login erfolgreich")
            except Exception as e:
                self.out.put(f"[{now_str()}] ! Fehler: {e}")
            self.after(0, lambda: (self.login_btn.config(state="normal"), self.update_status()))
        threading.Thread(target=work, daemon=True).start()

    def toggle(self, manual=True):
        if self.watcher:
            self.watcher.stop()
            self.watcher = None
            self.start_btn.config(text="▶ Start")
            if manual:
                self.cfg["watch_on"] = False  # merken: Log bleibt auch nach Neustart aus
                self.save_cfg()
            return
        pid = parse_playlist_id(self.pl_var.get())
        if not pid:
            messagebox.showwarning(APP, "Ungültiger Playlist-Link.\nIn Spotify: Playlist → Teilen → Link kopieren.")
            return
        sp = self.get_sp()
        if not sp.logged_in():
            messagebox.showwarning(APP, "Bitte zuerst einloggen.")
            return
        self.cfg["watch_on"] = True  # merken: Log startet beim naechsten Start automatisch
        self.save_cfg()
        sp.snapshot_ttl = 540 if self.spar2_var.get() else 0
        self.watcher = Watcher(sp, pid, max(self.interval(), 600) if self.spar2_var.get() else self.interval(), self.out)
        self.watcher.start()
        self.start_btn.config(text="■ Stop")

    def on_close(self):
        if self.tray and self.close_tray_var.get():
            self.hide_to_tray()
        else:
            self.quit_app()

    def quit_app(self):
        try:
            self.save_cfg()
            if self._sp:
                self._sp.save_usage()
        except OSError:
            pass
        if self.watcher:
            self.watcher.stop()
        if self.rotation:
            self.rotation.stop()
        if self.tray:
            self.tray.stop()
        self.destroy()


def single_instance(wait_s=0):
    """Verhindert, dass das Tool doppelt laeuft (sonst wird alles doppelt eingereiht)."""
    import socket
    deadline = time.time() + wait_s
    while True:
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            s.bind(("127.0.0.1", 47391))
            s.listen(1)
            return s
        except OSError:
            s.close()
            if time.time() >= deadline:
                return None
            time.sleep(0.5)


def selftest():
    """--selftest-update: Update-Austausch mit sich selbst durchspielen.
    --selftest (nach dem Neustart): Erfolg in selftest_ok.txt vermerken."""
    if "--selftest-update" in sys.argv:
        import shutil
        shutil.copyfile(sys.executable, sys.executable + ".new")
        install_and_restart(sys.executable, sys.executable + ".new", extra_args=("--selftest",))
        sys.exit(0)
    if "--selftest-autostart" in sys.argv:
        res = []
        try:
            res.append("an: " + autostart_set(True))
            res.append(f"Aufgabe vorhanden: {task_exists()}")
            res.append(_run_hidden(["schtasks", "/query", "/tn", TASK_NAME, "/v", "/fo", "list"])[1][:1500])
            res.append("aus: " + autostart_set(False))
            res.append(f"Aufgabe vorhanden: {task_exists()}")
        except Exception:
            import traceback
            res.append("FEHLER: " + traceback.format_exc())
        with open(os.path.join(BASE_DIR, "selftest_autostart.txt"), "w", encoding="utf-8") as f:
            f.write("\n".join(res))
        sys.exit(0)
    if "--selftest" in sys.argv:
        setup_ssl()
        _spotify_titles()  # Windows-Aufrufe muessen ohne Fehler durchlaufen
        app = App()        # Fenster wirklich aufbauen
        for t in app.tabs.tabs():
            app.tabs.select(t)
            app.update()
        app.quit_app()
        with open(os.path.join(BASE_DIR, "selftest_ok.txt"), "w", encoding="utf-8") as f:
            f.write(f"v{APP_VERSION} gestartet mit {sys.argv[1:]}\n")
        sys.exit(0)


if __name__ == "__main__":
    selftest()
    _instance_lock = single_instance(wait_s=30 if "--after-update" in sys.argv else 0)
    if not _instance_lock:
        msg = f"{APP} läuft bereits (siehe Tray-Symbol unten rechts)."
        try:
            import ctypes
            ctypes.windll.user32.MessageBoxW(0, msg, APP, 0x40)
        except Exception:
            print(msg)
        sys.exit(0)
    SSL_MODE = setup_ssl()
    threading.Thread(target=cleanup_old_versions, daemon=True).start()
    app = App()
    app.out.put(f"[{now_str()}] SSL: {SSL_MODE}")
    if "--after-update" in sys.argv:
        app.out.put(("rot", f"[{now_str()}] ⬆ Update auf v{APP_VERSION} installiert"))
    app.mainloop()
