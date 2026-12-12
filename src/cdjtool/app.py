#!/usr/bin/env python3
"""Lokalne zaplecze CDJ Tool; w wydaniu offline składniki są dołączone do aplikacji."""
import http.server
import json
import os
import re
import plistlib
import secrets
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
import webbrowser
import concurrent.futures
import tempfile

WIN = sys.platform == "win32"
if WIN:
    os.environ.setdefault("PYTHONUTF8", "1")
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import winplat
    winplat.install_no_window_patch()
else:
    import fcntl

KAT = os.path.dirname(os.path.abspath(__file__))


def wersja_programu():
    """Wersja do stopki okna: wersja.txt zapisany przy budowaniu paczki, w kodzie zrodlowym pierwszy wpis CHANGELOG."""
    try:
        with open(os.path.join(KAT, "wersja.txt"), encoding="utf-8") as fh:
            w = fh.read().strip()
        if w:
            return w
    except OSError:
        pass
    try:
        with open(os.path.join(KAT, "..", "..", "CHANGELOG.md"), encoding="utf-8") as fh:
            m = re.search(r"^## *\[?v?([0-9][0-9.]*)", fh.read(), re.M)
        if m:
            return m.group(1) + " (dev)"
    except OSError:
        pass
    return "?"


WERSJA = wersja_programu()


def _plik_ustawien():
    baza = winplat.support_dir() if sys.platform == "win32" else os.path.expanduser("~/Library/Application Support/CDJ-Tool")
    return os.environ.get("CDJ_USTAWIENIA") or os.path.join(baza, "ustawienia.json")


def wczytaj_ustawienia():
    """Ustawienia okna (jezyk, opcje). Okno dostaje przy kazdym starcie inny port, a z nim pusty localStorage,
    wiec trzymamy je w pliku obok korekt edytora."""
    try:
        with open(_plik_ustawien(), encoding="utf-8") as fh:
            d = json.load(fh)
        return {str(k): str(v) for k, v in d.items()} if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


_ustawienia_blokada = threading.Lock()


def zapisz_ustawienie(klucz, wartosc):
    """Zapis jednego ustawienia. Przegladarka wysyla kilka zapisow naraz, a serwer obsluguje je rownolegle:
    bez blokady i osobnego pliku tymczasowego zapisy nakladaly sie w jednym pliku i JSON sie psul
    (wtedy przy starcie wszystkie ustawienia byly tracone)."""
    klucz = str(klucz)
    if not re.fullmatch(r"cdj_[A-Za-z0-9_]{1,40}", klucz):
        raise ValueError("zly klucz")
    p = _plik_ustawien()
    with _ustawienia_blokada:
        d = wczytaj_ustawienia()
        if wartosc is None:
            d.pop(klucz, None)
        else:
            d[klucz] = str(wartosc)[:200]
        os.makedirs(os.path.dirname(p), exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(p), prefix="ustawienia-", suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(d, fh, ensure_ascii=False, indent=0)
        os.replace(tmp, p)
sys.dont_write_bytecode = True  # do not modify the (signed) app bundle at run time
NATIVE = os.environ.get("CDJ_NATIVE") == "1"
BUNDLED = os.environ.get("CDJ_BUNDLED") == "1"
PORT = int(os.environ.get("CDJ_PORT", "0" if NATIVE else "8766"))
TOKEN = secrets.token_urlsafe(18)
DEV = os.environ.get("CDJ_DEV") == "1"
OSASCRIPT = os.environ.get("CDJ_OSASCRIPT", "osascript")
SUPPORT = winplat.support_dir() if WIN else os.path.expanduser("~/Library/Application Support/CDJ-Tool")
# Plik dziennika: wrapper macOS (CDJToolApp.swift) przekierowuje tu stderr backendu;
# na Windows ten sam katalog, jesli program piszacy logi go uzywa. Sluzy do wyswietlenia
# sciezki w oknie i do eksportu dziennika (/api/log); brak pliku to 404, nie blad.
LOG_SCIEZKA = os.path.join(SUPPORT, "CDJ-Tool.log")
VENV = os.path.join(SUPPORT, "venv")
VENV_PY = os.path.join(VENV, "bin", "python3")
if WIN:
    os.makedirs(SUPPORT, exist_ok=True)


def jest_wolumin(sciezka):
    """Czy ścieżka to korzeń pendrive'a (macOS: /Volumes/X, Windows: litera dysku)."""
    s = str(sciezka or "")
    return winplat.jest_pendrive(s) if WIN else s.startswith("/Volumes/")

LOCK = threading.Lock()
STAN = {
    "setup": {"stan": "sprawdzam", "log": []},
    "job": {"stan": "brak"},
    "benchmark": {"stan": "brak"},
    "klon": {"stan": "brak"},
    "raport": {"stan": "brak"},
    "ostatnio": time.time(),
    "widziano": False,
}
PODGLADY = {}
PROC = {"p": None}
FFMPEG = {"sciezka": os.environ.get("CDJ_FFMPEG", "")}


_LOG = {"fh": None, "zle": False}


def _dopisz_log(linia):
    """Dopisuje linie do pliku dziennika od razu, zeby dalo sie go czytac na biezaco (tail -f)."""
    if _LOG["zle"]:
        return
    try:
        if _LOG["fh"] is None:
            _LOG["fh"] = open(LOG_SCIEZKA, "a", encoding="utf-8")
        _LOG["fh"].write(time.strftime("%H:%M:%S ") + linia.rstrip("\n") + "\n")
        _LOG["fh"].flush()
    except Exception:  # noqa: BLE001 - brak pliku lub praw zapisu nie moze zatrzymac eksportu
        _LOG["zle"] = True


def dodaj_log(lista, linia, limit=500):
    lista.append(linia.rstrip())
    del lista[:-limit]
    _dopisz_log(linia)


def python_roboczy():
    if BUNDLED and WIN:
        return os.environ["CDJ_PYTHON"]
    if BUNDLED:
        return os.path.join(os.path.dirname(KAT), "Frameworks", "Python3Bundled.framework",
                            "Versions", "3.9", "bin", "python3.9")
    # If the app-specific environment exists, always use it for analysis.
    # A stray CDJ_DEV variable in the launch environment must not send the
    # worker to Apple's system Python, where NumPy may be unavailable/broken.
    if os.path.isfile(VENV_PY):
        return VENV_PY
    return sys.executable if DEV else VENV_PY


# ------------------------------------------------------------ instalacja ---
def uruchom_z_logiem(cmd, log):
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1)
    for linia in p.stdout:
        with LOCK:
            dodaj_log(log, linia)
    return p.wait()


def przygotuj():
    s = STAN["setup"]
    try:
        if BUNDLED:
            env = dict(os.environ)
            env.pop("PYTHONPATH", None)
            probe_code = ("import os, sys; sys.path.insert(0, os.environ['CDJ_SITE_PACKAGES']); "
                          + ("import numpy, scipy" if WIN else "import numpy, scipy, imageio_ffmpeg"))
            probe = subprocess.run([python_roboczy(), "-c", probe_code],
                                   capture_output=True, text=True, env=env,
                                   **({"encoding": "utf-8", "errors": "replace"} if WIN else {}))
            if probe.returncode != 0:
                raise RuntimeError("Nie udało się uruchomić dołączonych bibliotek: " +
                                   (probe.stderr or probe.stdout).strip())
            ffmpeg = FFMPEG["sciezka"]
            if not ffmpeg or not os.path.isfile(ffmpeg) or (not WIN and not os.access(ffmpeg, os.X_OK)):
                raise RuntimeError("W pakiecie brakuje programu FFmpeg.")
            sprawdzenie = subprocess.run([ffmpeg, "-version"], capture_output=True)
            if sprawdzenie.returncode != 0:
                raise RuntimeError("Dołączony FFmpeg nie uruchamia się.")
            s["stan"] = "gotowe"
            return
        if DEV:
            FFMPEG["sciezka"] = os.environ.get("CDJ_FFMPEG") or shutil.which("ffmpeg") or ""
            if not FFMPEG["sciezka"]:
                raise RuntimeError("Tryb deweloperski: zainstaluj ffmpeg lub ustaw CDJ_FFMPEG. / "
                                   "Dev mode: install ffmpeg or set CDJ_FFMPEG.")
            s["stan"] = "gotowe"
            return
        if os.path.exists(VENV_PY) and subprocess.run(
                [VENV_PY, "-c", "import numpy, scipy, imageio_ffmpeg"], capture_output=True).returncode == 0:
            pass
        else:
            s["stan"] = "instalacja"
            os.makedirs(SUPPORT, exist_ok=True)
            if uruchom_z_logiem([sys.executable, "-m", "venv", VENV], s["log"]) != 0:
                raise RuntimeError("Nie udalo sie utworzyc srodowiska Pythona.")
            kod = uruchom_z_logiem([VENV_PY, "-m", "pip", "install", "--disable-pip-version-check",
                                    "numpy", "scipy", "imageio-ffmpeg"], s["log"])
            if kod != 0:
                raise RuntimeError("Instalacja skladnikow nie powiodla sie. Sprawdz polaczenie z internetem.")
        r = subprocess.run([VENV_PY, "-c", "import imageio_ffmpeg; print(imageio_ffmpeg.get_ffmpeg_exe())"],
                           capture_output=True, text=True)
        kandydaci = [r.stdout.strip()] if r.returncode == 0 else []
        systemowy = shutil.which("ffmpeg")
        if systemowy:
            kandydaci.append(systemowy)
        try:
            kod = ("import imageio_ffmpeg, glob, os; "
                   "print('\\n'.join(glob.glob(os.path.join(os.path.dirname("
                   "imageio_ffmpeg.__file__), 'binaries', 'ffmpeg-*'))))")
            b = subprocess.run([VENV_PY, "-c", kod], capture_output=True, text=True)
            if b.returncode == 0:
                kandydaci.extend(b.stdout.splitlines())
        except Exception:  # noqa: BLE001
            pass
        FFMPEG["sciezka"] = ""
        for kandydat in kandydaci:
            if not kandydat or not os.path.isfile(kandydat) or not os.access(kandydat, os.X_OK):
                continue
            sprawdzenie = subprocess.run([kandydat, "-version"], capture_output=True, text=True)
            if sprawdzenie.returncode == 0:
                FFMPEG["sciezka"] = kandydat
                break
        if not FFMPEG["sciezka"]:
            szczegoly = (r.stderr or r.stdout or "").strip()
            raise RuntimeError("Nie znaleziono działającego programu ffmpeg. " + szczegoly)
        s["stan"] = "gotowe"
    except Exception as e:  # noqa: BLE001
        s["stan"] = "blad"
        s["blad"] = str(e)


# ------------------------------------------------------------ wybor folderu -
# Tytuly systemowych okien wyboru piszemy sami, wiec musza byc w jezyku okna. Jezyk przychodzi z kazdym
# zadaniem z interfejsu (pole "jezyk"), bo macOS nie tlumaczy naszych napisow.
OKNA = {
    "pl": {"wybierz": "Wybierz", "kopia": "Wybierz folder na kopię utworu",
           "mp3": "Wybierz folder z utworami MP3", "biblioteka": "Wybierz plik biblioteki Apple Music (XML)",
           "pendrive": "Wybierz pendrive (cały dysk, np. w Finderze w sekcji Lokalizacje)"},
    "en": {"wybierz": "Choose", "kopia": "Choose the folder for the copy of the track",
           "mp3": "Choose the folder with your audio files", "biblioteka": "Choose the Apple Music library file (XML)",
           "pendrive": "Choose the USB stick (the whole drive, in Finder under Locations)"},
    "de": {"wybierz": "Wählen", "kopia": "Ordner für die Kopie des Titels wählen",
           "mp3": "Ordner mit den Audiodateien wählen", "biblioteka": "Datei der Apple-Music-Mediathek wählen (XML)",
           "pendrive": "USB-Stick wählen (ganzes Laufwerk, im Finder unter Orte)"},
    "fr": {"wybierz": "Choisir", "kopia": "Choisissez le dossier de la copie du morceau",
           "mp3": "Choisissez le dossier de vos fichiers audio", "biblioteka": "Choisissez le fichier de la bibliothèque Apple Music (XML)",
           "pendrive": "Choisissez la clé USB (le disque entier, dans Emplacements du Finder)"},
    "es": {"wybierz": "Elegir", "kopia": "Elige la carpeta para la copia de la pista",
           "mp3": "Elige la carpeta de tus archivos de audio", "biblioteka": "Elige el archivo de la biblioteca de Apple Music (XML)",
           "pendrive": "Elige el pendrive (el disco completo, en Lugares del Finder)"},
    "it": {"wybierz": "Scegli", "kopia": "Scegli la cartella per la copia del brano",
           "mp3": "Scegli la cartella dei file audio", "biblioteka": "Scegli il file della libreria Apple Music (XML)",
           "pendrive": "Scegli la chiavetta (l'intero disco, in Posizioni del Finder)"},
}
JEZYK_UI = "en"


def ustaw_jezyk(dane):
    global JEZYK_UI
    j = str(dane.get("jezyk") or "")[:2].lower()
    JEZYK_UI = j if j in OKNA else "en"


def _okno(klucz):
    return OKNA.get(JEZYK_UI, OKNA["en"])[klucz]


def wybierz_folder(komunikat, start=None):
    if WIN:
        return winplat.wybierz_folder(komunikat, start, korzen_komputer=(start == "/Volumes"))
    domyslny = ""
    if start and os.path.isdir(start):
        domyslny = ' default location (POSIX file "%s" as alias)' % start.replace('"', "")
    skrypt = ('tell application "System Events"\n activate\n'
              ' set f to POSIX path of (choose folder with prompt "%s"%s)\nend tell\nreturn f' % (komunikat, domyslny))
    r = subprocess.run([OSASCRIPT, "-e", skrypt], capture_output=True, text=True)
    if r.returncode != 0:
        return None
    sciezka = r.stdout.strip()
    return sciezka.rstrip("/") if len(sciezka) > 1 else sciezka


def wybierz_plik(komunikat, start=None):
    """Wybór jednego pliku (biblioteka Apple Music: XML). Windows: brak okna systemowego, ścieżkę podaje się w polu."""
    if WIN:
        return None
    domyslny = ""
    if start and os.path.isdir(start):
        domyslny = ' default location (POSIX file "%s" as alias)' % start.replace('"', "")
    skrypt = ('tell application "System Events"\n activate\n'
              ' set f to POSIX path of (choose file with prompt "%s" of type {"public.xml"}%s)\nend tell\nreturn f'
              % (komunikat, domyslny))
    r = subprocess.run([OSASCRIPT, "-e", skrypt], capture_output=True, text=True)
    if r.returncode != 0:
        return None
    return r.stdout.strip() or None


ROZSZERZENIA_AUDIO = (".mp3", ".m4a", ".aac", ".wav", ".aif", ".aiff")


def info_mp3(sciezka):
    """Liczy pliki audio; FLAC osobno (gra tylko z modem CDJ-2000), bo wlacza go opcja w interfejsie."""
    pliki, flac = [], []
    for dp, dn, fn in os.walk(sciezka):
        dn[:] = sorted(d for d in dn if not d.startswith(".") and d != "PIONEER")
        for nazwa in fn:
            pelna = os.path.join(dp, nazwa)
            if nazwa.startswith(".") or os.path.islink(pelna):
                continue
            if nazwa.lower().endswith(ROZSZERZENIA_AUDIO):
                pliki.append(os.path.relpath(pelna, sciezka))
            elif nazwa.lower().endswith(".flac"):
                flac.append(os.path.relpath(pelna, sciezka))
    pliki.sort()
    rozmiar = sum(os.path.getsize(os.path.join(sciezka, f)) for f in pliki)
    rozmiar_flac = sum(os.path.getsize(os.path.join(sciezka, f)) for f in flac)
    return {"sciezka": sciezka, "liczba": len(pliki), "rozmiar_mb": round(rozmiar / 1e6, 1),
            "flac": len(flac), "flac_mb": round(rozmiar_flac / 1e6, 1),
            "przyklady": pliki[:4]}


def info_pendrive(sciezka):
    du = shutil.disk_usage(sciezka)
    return {"sciezka": sciezka, "nazwa": os.path.basename(sciezka) or sciezka,
            "wolne_mb": round(du.free / 1e6), "ma_pioneer": os.path.isdir(os.path.join(sciezka, "PIONEER")),
            "na_dysku": jest_wolumin(sciezka)}


def _odczytaj_fragment(pliku, offset, limit):
    """Czyta wyznaczony fragment bez cache macOS, żeby pomiar dotyczył nośnika."""
    fd = os.open(pliku, os.O_RDONLY | getattr(os, 'O_BINARY', 0))
    try:
        if sys.platform == "darwin":
            try:
                fcntl.fcntl(fd, getattr(fcntl, "F_NOCACHE", 48), 1)
            except OSError:
                pass
        odczytano = 0
        while odczytano < limit:
            ile = min(1024 * 1024, limit - odczytano)
            if hasattr(os, "pread"):
                dane = os.pread(fd, ile, offset + odczytano)
            else:
                os.lseek(fd, offset + odczytano, os.SEEK_SET)
                dane = os.read(fd, ile)
            if not dane:
                break
            odczytano += len(dane)
        return odczytano
    finally:
        os.close(fd)


def _zapisz_fragment(pliku, offset, limit):
    """Zapisuje niezerowane bloki próbne na docelowym urządzeniu."""
    fd = os.open(pliku, os.O_WRONLY | getattr(os, 'O_BINARY', 0))
    dane = b"\0" * (1024 * 1024)
    try:
        if sys.platform == "darwin":
            try:
                fcntl.fcntl(fd, getattr(fcntl, "F_NOCACHE", 48), 1)
            except OSError:
                pass
        zapisano = 0
        while zapisano < limit:
            blok = dane[:min(len(dane), limit - zapisano)]
            if hasattr(os, "pwrite"):
                n = os.pwrite(fd, blok, offset + zapisano)
            else:
                os.lseek(fd, offset + zapisano, os.SEEK_SET)
                n = os.write(fd, blok)
            if not n:
                break
            zapisano += n
        return zapisano
    finally:
        os.close(fd)


def _kopiuj_fragment(wejscie, wyjscie, offset, limit):
    """Czyta próbkę z dysku źródłowego i równocześnie zapisuje ją na celu."""
    src = os.open(wejscie, os.O_RDONLY | getattr(os, 'O_BINARY', 0))
    dst = os.open(wyjscie, os.O_WRONLY | getattr(os, 'O_BINARY', 0))
    try:
        if sys.platform == "darwin":
            for fd in (src, dst):
                try:
                    fcntl.fcntl(fd, getattr(fcntl, "F_NOCACHE", 48), 1)
                except OSError:
                    pass
        pozycja = 0
        while pozycja < limit:
            ile = min(1024 * 1024, limit - pozycja)
            if hasattr(os, "pread"):
                dane = os.pread(src, ile, offset + pozycja)
            else:
                os.lseek(src, offset + pozycja, os.SEEK_SET)
                dane = os.read(src, ile)
            if not dane:
                break
            zapisano = 0
            while zapisano < len(dane):
                if hasattr(os, "pwrite"):
                    n = os.pwrite(dst, dane[zapisano:], offset + pozycja + zapisano)
                else:
                    os.lseek(dst, offset + pozycja + zapisano, os.SEEK_SET)
                    n = os.write(dst, dane[zapisano:])
                if not n:
                    break
                zapisano += n
            pozycja += zapisano
            if zapisano < len(dane):
                break
        return pozycja
    finally:
        os.close(src)
        os.close(dst)



POMIARY_DYSKOW = {}  # ostatni prawdziwy odczyt (MB/s) dla dysku, gdy kolejny pomiar trafi w pamiec systemu


def _wolumin_dla(sciezka):
    """'/Volumes/X' dla dysku zewnetrznego, '/' dla dysku systemowego."""
    czesci = sciezka.split(os.sep)
    return os.sep.join(czesci[:3]) if len(czesci) > 2 and czesci[1] == "Volumes" else os.sep


MAKS_ZADAN = 256  # twardy sufit liczby rownoleglych zadan (RAM i tak ogranicza bramka pamieci)


def ram_mb_app():
    """(calkowity, dostepny) RAM w MB; tylko do informacji w interfejsie."""
    if WIN:
        try:
            return winplat.ram_mb()
        except Exception:  # noqa: BLE001
            return 4096.0, 2048.0
    try:
        calk = os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES") / 1e6
        if sys.platform == "darwin":
            out = subprocess.run(["vm_stat"], capture_output=True, text=True, timeout=5).stdout
            m = re.search(r"page size of (\d+) bytes", out)
            ps = int(m.group(1)) if m else 16384
            def stron(n):
                mm = re.search(n + r":\s+(\d+)", out)
                return int(mm.group(1)) if mm else 0
            return calk, (stron("Pages free") + stron("Pages inactive") + stron("Pages speculative")
                          + stron("Pages purgeable")) * ps / 1e6
        return calk, calk * 0.5
    except Exception:  # noqa: BLE001
        return 4096.0, 2048.0


def _biblioteka(sciezka):
    """Czy to zrodlo biblioteki: plik XML z eksportu, pakiet biblioteki Muzyki (*.musiclibrary, katalog)
    albo biblioteka bez eksportu ("" albo "music", czytana prosto z aplikacji Muzyka).
    Sprawdzamy typ sciezki, nie tylko rozszerzenie: katalog o nazwie *.xml albo zwykly plik
    o nazwie *.musiclibrary to nie jest biblioteka."""
    p = str(sciezka or "").strip().rstrip("/")
    if p.lower() in ("", "music"):
        return True
    if p.lower().endswith(".xml"):
        return os.path.isfile(p)
    if p.lower().endswith(".musiclibrary"):
        return os.path.isdir(p)
    return False


def zmierz_predkosc(folder_mp3, pendrive, kopiuj_mp3):
    """Dobiera równoległość według przepływu właściwego dla wybranego trybu.
    folder_mp3 to folder z muzyką albo biblioteka (XML z eksportu lub pakiet Muzyki): wtedy mierzymy
    największy plik z biblioteki."""
    folder_real = os.path.realpath(folder_mp3)
    pendrive_real = os.path.realpath(pendrive)
    z_biblioteki = _biblioteka(folder_mp3)
    if not kopiuj_mp3 and not z_biblioteki:
        try:
            wspolny = os.path.commonpath([pendrive_real, folder_real])
        except ValueError:
            wspolny = ""
        if wspolny != pendrive_real:
            raise ValueError("Bez kopiowania folder MP3 musi znajdować się na wybranym pendrivie.")
    kandydaci = []
    if z_biblioteki:
        import biblioteka
        d = biblioteka.wczytaj(folder_mp3)
        for p in d["mapa"].values():
            if not os.path.isfile(p):
                continue
            try:
                kandydaci.append((os.path.getsize(p), p))
            except OSError:
                continue  # plik zniknal miedzy testem a odczytem: pomijamy go
    else:
        for dp, dn, fn in os.walk(folder_mp3):
            dn[:] = [d for d in dn if not d.startswith(".") and d != "PIONEER"]
            for nazwa in fn:
                if nazwa.lower().endswith(ROZSZERZENIA_AUDIO + (".flac",)) and not nazwa.startswith("."):
                    sciezka = os.path.join(dp, nazwa)
                    if os.path.isfile(sciezka) and not os.path.islink(sciezka):
                        try:
                            kandydaci.append((os.path.getsize(sciezka), sciezka))
                        except OSError:
                            continue  # plik zniknal miedzy testem a odczytem: pomijamy go
    if not kandydaci:
        raise ValueError("W wybranym folderze nie ma plików MP3 do pomiaru." if not z_biblioteki else
                         "Ta biblioteka nie ma plików audio na tym komputerze.")
    rozmiar, przyklad = max(kandydaci)
    # Pomiar dotyczy ODCZYTU folderu z MP3 (zrodlo), bez zapisu probnego na pendrive:
    # zapis na pendrive jest wolny i niestabilny, a MP3 kopiuje sie sekwencyjnie.
    # Liczbe rownoleglych utworow dobieramy tak, by laczny odczyt nie przekroczyl 80% zmierzonej
    # przepustowosci zrodla; RAM pilnuje osobno bramka pamieci w silniku.
    probka = min(rozmiar, 16 * 1024 * 1024)
    pomiary = []
    for _ in range(3):  # trzy krotkie proby, bierzemy najlepsza: wynik jest powtarzalny
        start = time.perf_counter()
        odczytane = _odczytaj_fragment(przyklad, 0, probka)
        dt = max(time.perf_counter() - start, 1e-6)
        pomiary.append(odczytane / dt / 1e6)
        if dt > 4:  # wolne zrodlo: nie meczymy go dluzej
            break
    maks = max(pomiary)
    # Ponad ok. 6 GB/s to juz pamiec systemu, nie dysk: pliki byly niedawno czytane (np. przez analize), a macOS
    # trzyma je w pamieci mimo F_NOCACHE. Pokazujemy wtedy poprzedni prawdziwy pomiar tego dysku, jesli byl.
    urz = os.path.splitdrive(folder_mp3)[0] or _wolumin_dla(os.path.realpath(przyklad) if z_biblioteki else folder_real)
    z_pamieci = maks > 6000
    if z_pamieci and urz in POMIARY_DYSKOW:
        maks = POMIARY_DYSKOW[urz]
    elif not z_pamieci:
        POMIARY_DYSKOW[urz] = maks
    cel = maks * 0.8
    rdzenie = os.cpu_count() or 4
    mb_s_na_watek = 5.0  # srednio tyle MB MP3 na sekunde zuzywa jedno zadanie (dekodowanie + analiza)
    workers = int(max(2, min(MAKS_ZADAN, cel / mb_s_na_watek)))
    ram_calk, ram_dost = ram_mb_app()
    budzet = max(300.0, min(ram_dost * 0.35, ram_calk * 0.5))
    return {"stan": "gotowe", "folder_mp3": folder_mp3, "pendrive": pendrive,
            "kopiuj_mp3": bool(kopiuj_mp3),
            "urzadzenie": os.path.splitdrive(folder_mp3)[0] or folder_mp3,
            "maks_mb_s": round(maks, 1), "cel_mb_s": round(cel, 1),
            "ram_budzet_mb": round(budzet), "ram_calk_mb": round(ram_calk), "rdzenie": rdzenie,
            "workers": workers, "pomiary": [
                {"workers": workers, "mb_s": round(maks, 1), "odczyt_mb_s": round(maks, 1), "zapis_mb_s": None}],
            "przykladowy_plik": os.path.basename(przyklad), "z_pamieci": z_pamieci}



# ------------------------------------------------------------ formatowanie --
def _plist(*args):
    r = subprocess.run(["diskutil", "info", "-plist", *args], capture_output=True)
    if r.returncode != 0:
        raise ValueError((r.stderr or r.stdout).decode("utf-8", "replace").strip() or "diskutil info nie powiodło się")
    return plistlib.loads(r.stdout)


def ocen_pendrive_do_formatu(info_wolumen, info_dysk, sciezka):
    """Czysta funkcja decyzyjna: zwraca opis dysku albo rzuca ValueError.
    Dopuszcza wyłącznie zewnętrzne, wymienne dyski do 2 TB; nigdy dysku systemowego."""
    if not sciezka.startswith("/Volumes/") or sciezka.rstrip("/") == "/Volumes":
        raise ValueError("To nie jest pendrive (brak w /Volumes).")
    if info_wolumen.get("MountPoint") == "/" or info_dysk.get("Internal") is True:
        raise ValueError("To dysk wewnętrzny lub systemowy. Formatowanie zablokowane.")
    zewnetrzny = info_dysk.get("RemovableMediaOrExternalDevice") or info_dysk.get("External") \
        or info_dysk.get("Removable") or info_dysk.get("Ejectable")
    if not zewnetrzny:
        raise ValueError("Nie rozpoznano zewnętrznego nośnika wymiennego. Formatowanie zablokowane.")
    rozmiar = int(info_dysk.get("TotalSize") or info_dysk.get("Size") or 0)
    if rozmiar <= 0:
        raise ValueError("Nie udało się odczytać rozmiaru dysku.")
    if rozmiar > 2 * 1024 ** 4:
        raise ValueError("Dysk większy niż 2 TB: FAT32 tego nie obsługuje.")
    dysk = info_dysk.get("DeviceIdentifier") or ""
    if not re.fullmatch(r"disk\d+", dysk):
        raise ValueError("Nieoczekiwany identyfikator dysku: %r" % dysk)
    return {"sciezka": sciezka, "nazwa": info_wolumen.get("VolumeName") or os.path.basename(sciezka),
            "dysk": dysk, "rozmiar_gb": round(rozmiar / 1e9, 1),
            "model": info_dysk.get("MediaName") or info_dysk.get("IORegistryEntryName") or "",
            "system_plikow": info_wolumen.get("FilesystemName") or ""}


def info_formatowania(sciezka):
    if WIN:
        return winplat.info_formatowania(sciezka)
    wol = _plist(sciezka)
    cały = wol.get("ParentWholeDisk") or wol.get("DeviceIdentifier")
    dysk = _plist(cały)
    return ocen_pendrive_do_formatu(wol, dysk, sciezka)


def formatuj_pendrive(sciezka, nowa_nazwa):
    """FAT32 + tablica MBR: układ, który czyta CDJ-2000. Kasuje CAŁY dysk."""
    if WIN:
        return winplat.formatuj_pendrive(sciezka, nowa_nazwa)
    opis = info_formatowania(sciezka)
    nazwa = re.sub(r"[^A-Z0-9_ -]", "", (nowa_nazwa or "CDJ").upper())[:11].strip() or "CDJ"
    r = subprocess.run(["diskutil", "eraseDisk", "FAT32", nazwa, "MBR", "/dev/" + opis["dysk"]],
                       capture_output=True, text=True, timeout=600)
    if r.returncode != 0:
        raise ValueError((r.stderr or r.stdout).strip() or "diskutil eraseDisk nie powiodło się")
    return {"ok": True, "sciezka": "/Volumes/" + nazwa, "nazwa": nazwa, "dysk": opis["dysk"]}



def wysun_pendrive(sciezka, uruchom=None, czekaj=time.sleep):
    """Wysuwa pendrive. Spotlight (mds) potrafi chwilę trzymać świeżo zapisany wolumin,
    więc: sync, kilka prób zwykłego wysunięcia, a na końcu odmontowanie wymuszone
    (po sync zapis jest już na nośniku)."""
    if WIN:
        return winplat.wysun_pendrive(sciezka, czekaj)
    uruchom = uruchom or (lambda *c: subprocess.run(list(c), capture_output=True, text=True))
    try:
        os.sync()
    except AttributeError:
        pass
    ostatni = ""
    for proba in range(4):
        r = uruchom("diskutil", "eject", sciezka)
        ostatni = (r.stdout + r.stderr).strip()
        if r.returncode == 0:
            return True, ostatni
        if "dissent" not in ostatni and "busy" not in ostatni.lower():
            break
        czekaj(3)
    r = uruchom("diskutil", "unmount", "force", sciezka)
    if r.returncode == 0:
        # po odmontowaniu wolumin nie jest już widoczny; wysuń cały dysk, jeśli się da
        info = ostatni
        try:
            dysk = None
            m = re.search(r"disk\d+", ostatni)
            if m:
                dysk = m.group(0)
            if dysk:
                uruchom("diskutil", "eject", dysk)
        except Exception:  # noqa: BLE001
            pass
        return True, "Pendrive odmontowany (wymuszone odmontowanie po zapisie wszystkich danych)."
    return False, ostatni + " " + (r.stdout + r.stderr).strip()


def start_pomiaru(folder_mp3, pendrive, kopiuj_mp3):
    with LOCK:
        if STAN["job"].get("stan") == "trwa" or STAN["benchmark"].get("stan") == "trwa":
            return False
        STAN["benchmark"] = {"stan": "trwa", "folder_mp3": folder_mp3,
                              "pendrive": pendrive, "kopiuj_mp3": bool(kopiuj_mp3)}
    def rob():
        try:
            wynik = zmierz_predkosc(folder_mp3, pendrive, kopiuj_mp3)
            with LOCK:
                STAN["benchmark"] = wynik
        except Exception as e:  # noqa: BLE001
            with LOCK:
                STAN["benchmark"] = {"stan": "blad", "folder_mp3": folder_mp3,
                                      "pendrive": pendrive, "kopiuj_mp3": bool(kopiuj_mp3),
                                      "blad": str(e)}
    threading.Thread(target=rob, daemon=True).start()
    return True


def start_klonu(zrodlo, cel, wyczysc_cel):
    """Kopia pendrive'a na drugi pendrive w tle (stan w STAN['klon'], odpytywany przez /api/status)."""
    with LOCK:
        if STAN["klon"].get("stan") == "trwa" or STAN["job"].get("stan") == "trwa" \
                or STAN["benchmark"].get("stan") == "trwa":
            return False
        STAN["klon"] = {"stan": "trwa", "faza": "przygotowanie", "zrobione": 0, "razem": 1, "plik": "",
                        "zrodlo": zrodlo, "cel": cel, "t0": time.time()}

    def postep(faza, zrobione, razem, plik):
        with LOCK:
            STAN["klon"].update(faza=faza, zrobione=zrobione, razem=max(1, razem), plik=plik)

    def rob():
        try:
            import klon
            if wyczysc_cel:
                with LOCK:
                    STAN["klon"]["faza"] = "czyszczenie"
                klon.wyczysc(cel)
            w = klon.kopiuj(zrodlo, cel, postep)
            with LOCK:
                STAN["klon"] = {"stan": "gotowe" if w["ok"] else "blad", "zrodlo": zrodlo, "cel": cel, **w}
        except Exception as e:  # noqa: BLE001
            with LOCK:
                STAN["klon"] = {"stan": "blad", "zrodlo": zrodlo, "cel": cel, "bledy": [], "blad": str(e)}
    threading.Thread(target=rob, daemon=True).start()
    return True


def start_raportu(pendrive):
    """Raport "przed graniem" w tle (stan w STAN['raport'], odpytywany przez /api/status)."""
    with LOCK:
        if STAN["raport"].get("stan") == "trwa" or STAN["job"].get("stan") == "trwa" \
                or STAN["klon"].get("stan") == "trwa":
            return False
        STAN["raport"] = {"stan": "trwa", "zrobione": 0, "razem": 1, "pendrive": pendrive}

    def postep(n, razem, nazwa):
        with LOCK:
            STAN["raport"].update(zrobione=n, razem=max(1, razem))

    def rob():
        try:
            import raport
            w = raport.sprawdz(pendrive, postep)
            with LOCK:
                STAN["raport"] = {"stan": "gotowe", "pendrive": pendrive, **w}
        except Exception as e:  # noqa: BLE001
            with LOCK:
                STAN["raport"] = {"stan": "blad", "pendrive": pendrive, "blad": str(e)}
    threading.Thread(target=rob, daemon=True).start()
    return True


# ------------------------------------------------------------ zadanie ------
def start_zadania(a):
    with LOCK:
        if STAN["job"].get("stan") == "trwa" or STAN["klon"].get("stan") == "trwa" or STAN["raport"].get("stan") == "trwa":
            return False
        PODGLADY.clear()
        STAN["job"] = {"stan": "trwa", "etap": "Start...", "postep": 0.0, "n": 0, "utwory": [], "sukcesy": 0,
                       "bledy": [], "bledow_razem": 0,
                       "log": [], "kopia": None, "stare_pliki": [], "blad": None, "kod": None,
                       "kopiuj": bool(a.get("kopiuj_mp3", True)), "t0": time.time()}
    threading.Thread(target=biegnie_zadanie, args=(a,), daemon=True).start()
    return True


def biegnie_zadanie(a):
    job = STAN["job"]
    env = dict(os.environ, CDJ_FFMPEG=FFMPEG["sciezka"], PYTHONDONTWRITEBYTECODE="1")
    # Nie dziedzicz ścieżek deweloperskich, które mogą wskazywać na źródła NumPy.
    env.pop("PYTHONPATH", None)
    if not BUNDLED:
        env.pop("PYTHONHOME", None)
    try:
        cmd = [python_roboczy()]
        if not BUNDLED:
            cmd.append("-I")
        cmd.extend([os.path.join(KAT, "worker.py"), json.dumps(a)])
        p = subprocess.Popen(cmd,
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1, env=env,
                             cwd=KAT, **({"encoding": "utf-8", "errors": "replace"} if WIN else {}))
        PROC["p"] = p

        def _takt():
            """Co 30 s jedna linia z etapem: na biezaco widac, ze eksport zyje."""
            while p.poll() is None:
                time.sleep(30)
                if p.poll() is not None:
                    break
                with LOCK:
                    etap = job.get("etap") or ""
                _dopisz_log("  ... " + etap)

        threading.Thread(target=_takt, daemon=True).start()
        for linia in p.stdout:
            linia = linia.rstrip("\n")
            if not linia.startswith("@@"):
                with LOCK:
                    dodaj_log(job["log"], linia)
                continue
            try:
                ev = json.loads(linia[2:])
            except ValueError:
                continue
            with LOCK:
                obsluz(job, ev)
        kod = p.wait()
        with LOCK:
            if job["stan"] == "trwa":
                job["stan"] = "blad"
                job["blad"] = job["blad"] or ("Proces zakonczyl sie nieoczekiwanie (kod %s)." % kod)
            koniec = job["stan"]
            blad = job.get("blad")
        _dopisz_log("=== Koniec: %s%s ===" % (koniec, (" - " + blad) if blad else ""))
    except Exception as e:  # noqa: BLE001
        with LOCK:
            job["stan"] = "blad"
            job["blad"] = str(e)
        _dopisz_log("=== Koniec: blad - %s ===" % e)


def _waga(job):
    """Udzial analizy w pasku postepu: z kopiowaniem MP3 to glownie kopiowanie."""
    return 0.2 if job.get("kopiuj", True) else 0.8


def szacuj_koniec(job):
    """(sekundy do konca, faza) albo (None, faza), gdy za wczesnie na oszacowanie."""
    if job.get("stan") != "trwa":
        return None, ""
    teraz = time.time()
    if job.get("kop_razem") is not None and job.get("t_kop"):
        dt = teraz - job["t_kop"]
        zr, razem = job.get("kop_zrobione", 0), job["kop_razem"]
        if razem <= 0 or zr >= razem:
            return 0, "zapis"
        if zr > 2e6 and dt > 2:
            return (razem - zr) / (zr / dt), "kopiowanie"
        return None, "kopiowanie"
    n, i = job.get("n") or 0, job.get("an_zrobione", 0)
    czasy = job.get("an_czasy") or []
    if len(czasy) >= 4 and n:
        # Tempo z ostatnich ukonczonych utworow. Liczenie od startu zawyzalo czas na starcie: pierwszy utwor
        # konczy sie po calym swoim czasie, choc kilka liczy sie naraz (2000 min zamiast 20 dla 3000 utworow).
        okno = czasy[-min(30, len(czasy)):]
        dt = okno[-1] - okno[0]
        if dt > 0:
            return max(0.0, (n - i) * dt / (len(okno) - 1)), "analiza"
    return None, "analiza"


def obsluz(job, ev):
    t = ev.get("typ")
    n = ev.get("n") or job.get("n") or 0
    if t == "start":
        job["n"] = ev["n"]
        _dopisz_log("=== Start eksportu: %d utworow, wersja %s ===" % (ev["n"], WERSJA))
    elif t == "analiza_start":
        job["etap"] = ev["tekst"]
        job["postep"] = 0.0
        job["t_an"] = time.time()
    elif t == "utwor_start":
        job["etap"] = "Analizuję %d z %d: %s" % (ev["i"], ev["n"], ev["nazwa"])
        job["postep"] = (ev["i"] - 1) / max(1, ev["n"]) * _waga(job)
    elif t == "utwor":
        job["sukcesy"] = job.get("sukcesy", 0) + 1
        if ev["i"] <= 50:
            podglad = ev.pop("podglad", None)
            if podglad is not None:
                PODGLADY[ev["i"]] = podglad
            job["utwory"].append(ev)
    elif t == "postep_analizy":
        job["etap"] = "Przeanalizowano %d z %d utworów..." % (ev["i"], ev["n"])
        if ev.get("w_tle") is not None:
            job["etap"] += " · skopiowano w tle: %d" % ev["w_tle"]
        job["postep"] = ev["i"] / max(1, ev["n"]) * _waga(job)
        job["an_zrobione"] = ev["i"]
        # czasy ukonczenia utworow: tempo liczymy z nich, bo na starcie kilka utworow liczy sie naraz
        czasy = job.setdefault("an_czasy", [])
        czasy.append(time.time())
        del czasy[:-60]
    elif t == "utwor_blad":
        job["bledow_razem"] = job.get("bledow_razem", 0) + 1
        if len(job["bledy"]) < 100:
            job["bledy"].append({"nazwa": ev["nazwa"], "tekst": ev["tekst"]})
    elif t == "log":
        dodaj_log(job["log"], ev["tekst"])
    elif t == "etap":
        job["etap"] = ev["tekst"]
        job["postep"] = max(job["postep"], _waga(job))
    elif t == "kopia":
        job["kopia"] = ev["sciezka"]
    elif t == "kopiuje":
        job["etap"] = "Kopiuję plik %d z %d..." % (ev["i"], ev["n"])
    elif t == "kopiuj_start":
        job["kop_razem"] = ev["razem"]
        job["kop_zrobione"] = 0
        job["t_kop"] = time.time()
        job["postep"] = max(job["postep"], _waga(job))
    elif t == "kopiuj_bajty":
        job["kop_razem"] = ev["razem"]
        job["kop_zrobione"] = ev["zrobione"]
        w = _waga(job)
        job["postep"] = max(job["postep"], w + (1 - w) * ev["zrobione"] / max(1, ev["razem"]) * 0.97)
    elif t == "koniec":
        job["stan"] = "gotowe"
        job["postep"] = 1.0
        job["etap"] = "Gotowe"
        job["stare_pliki"] = ev.get("stare_pliki", [])
        job["pendrive"] = ev.get("pendrive")
        job["podsumowanie"] = ev.get("podsumowanie")
    elif t == "ostrzezenie":
        job.setdefault("ostrzezenia", []).append(ev["tekst"])
    elif t == "blad":
        job["stan"] = "blad"
        job["blad"] = ev["tekst"]
        job["kod"] = ev.get("kod")


# ------------------------------------------------------------ serwer HTTP --
class Handler(http.server.BaseHTTPRequestHandler):
    server_version = "CDJTool"

    def log_message(self, fmt, *args):  # cisza w logu
        pass

    def _wyslij(self, kod, dane, typ="application/json; charset=utf-8"):
        cialo = dane if isinstance(dane, bytes) else json.dumps(dane, ensure_ascii=False).encode("utf-8")
        self.send_response(kod)
        self.send_header("Content-Type", typ)
        self.send_header("Content-Length", str(len(cialo)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(cialo)

    def _host_ok(self):
        return self.headers.get("Host", "") in ("127.0.0.1:%d" % PORT, "localhost:%d" % PORT)

    def _auth(self):
        return self._host_ok() and self.headers.get("X-Token") == TOKEN

    def do_GET(self):
        url = urllib.parse.urlparse(self.path)
        if not self._host_ok():
            return self._wyslij(403, {"blad": "zabronione"})
        if url.path == "/":
            html = open(os.path.join(KAT, "ui.html"), encoding="utf-8").read().replace("__TOKEN__", TOKEN)
            html = html.replace("__NATIVE__", "true" if NATIVE else "false").replace("__WERSJA__", WERSJA)
            html = html.replace("__USTAWIENIA__", json.dumps(wczytaj_ustawienia()).replace("<", "\\u003c"))
            return self._wyslij(200, html.encode("utf-8"), "text/html; charset=utf-8")
        if url.path == "/api/edytor/audio":  # odtwarzacz <audio> nie wysle naglowka: token w adresie
            q = urllib.parse.parse_qs(url.query)
            if q.get("t", [""])[0] != TOKEN:
                return self._wyslij(403, {"blad": "brak autoryzacji"})
            return self._wyslij_audio(q.get("p", [""])[0], q.get("f", [""])[0])
        if not self._auth():
            return self._wyslij(403, {"blad": "brak autoryzacji"})
        STAN["ostatnio"] = time.time()
        STAN["widziano"] = True
        if url.path == "/api/status":
            with LOCK:
                job = dict(STAN["job"])
                benchmark = dict(STAN["benchmark"])
                eta, faza = szacuj_koniec(job)
                job["eta_s"], job["eta_faza"] = eta, faza
                job["uplynelo_s"] = (time.time() - job["t0"]) if job.get("t0") and job.get("stan") == "trwa" else None
                if "utwory" in job:
                    job["utwory"] = list(job["utwory"])
                    job["log"] = list(job.get("log", []))[-200:]
                return self._wyslij(200, {"setup": STAN["setup"], "job": job, "benchmark": benchmark, "klon": dict(STAN["klon"]), "raport": dict(STAN["raport"]), "log_sciezka": LOG_SCIEZKA})
        if url.path == "/api/podglad":
            raw = urllib.parse.parse_qs(url.query).get("i", ["0"])[0]
            # Obsługa batch: "i=1,2,3" zwraca listę podglądów
            if "," in raw:
                ids = [int(x) for x in raw.split(",") if x.strip().isdigit()]
                wyniki = []
                for i in ids:
                    p = PODGLADY.get(i)
                    if p is not None:
                        wyniki.append(dict(p, i=i))
                return self._wyslij(200, wyniki)
            i = int(raw)
            p = PODGLADY.get(i)
            return self._wyslij(200, dict(p, i=i) if p else {})
        if url.path == "/api/log":
            # Eksport pliku dziennika (stderr backendu): pobieranie, nie JSON.
            if not os.path.isfile(LOG_SCIEZKA):
                return self._wyslij(404, {"blad": "brak pliku dziennika"})
            rozmiar = os.path.getsize(LOG_SCIEZKA)
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Disposition", 'attachment; filename="CDJ-Tool.log"')
            self.send_header("Content-Length", str(rozmiar))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            try:
                with open(LOG_SCIEZKA, "rb") as fh:
                    shutil.copyfileobj(fh, self.wfile)
            except (BrokenPipeError, ConnectionResetError):
                pass
            return
        return self._wyslij(404, {"blad": "nie znaleziono"})

    def _wyslij_audio(self, pendrive, plik):
        """Plik audio z pendrive'a dla edytora, z obsluga Range (przewijanie w odtwarzaczu)."""
        import edytor
        try:
            sciezka = edytor.plik_audio(pendrive, plik)
        except ValueError as e:
            return self._wyslij(404, {"blad": str(e)})
        rozmiar = os.path.getsize(sciezka)
        typ = {".mp3": "audio/mpeg", ".m4a": "audio/mp4", ".aac": "audio/aac", ".wav": "audio/wav",
               ".aif": "audio/aiff", ".aiff": "audio/aiff", ".flac": "audio/flac"}.get(
            os.path.splitext(sciezka)[1].lower(), "application/octet-stream")
        od, do = 0, rozmiar - 1
        m = re.match(r"bytes=(\d*)-(\d*)", self.headers.get("Range", ""))
        if m and (m.group(1) or m.group(2)):
            if m.group(1):
                od = int(m.group(1))
                do = min(int(m.group(2)), rozmiar - 1) if m.group(2) else rozmiar - 1
            else:
                od = max(0, rozmiar - int(m.group(2)))
            if od > do:
                self.send_response(416)
                self.send_header("Content-Range", "bytes */%d" % rozmiar)
                self.end_headers()
                return
            self.send_response(206)
            self.send_header("Content-Range", "bytes %d-%d/%d" % (od, do, rozmiar))
        else:
            self.send_response(200)
        self.send_header("Content-Type", typ)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(do - od + 1))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            with open(sciezka, "rb") as fh:
                fh.seek(od)
                zostalo = do - od + 1
                while zostalo > 0:
                    blok = fh.read(min(1 << 20, zostalo))
                    if not blok:
                        break
                    self.wfile.write(blok)
                    zostalo -= len(blok)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_POST(self):
        if not self._auth():
            return self._wyslij(403, {"blad": "brak autoryzacji"})
        STAN["ostatnio"] = time.time()
        dl = int(self.headers.get("Content-Length") or 0)
        try:
            dane = json.loads(self.rfile.read(dl) or b"{}")
        except ValueError:
            return self._wyslij(400, {"blad": "zly format"})
        sciezka = urllib.parse.urlparse(self.path).path
        try:
            if sciezka == "/api/wybierz":
                ustaw_jezyk(dane)
                if dane.get("co") == "kopia":  # folder na kopie utworow z edytora
                    p = dane.get("sciezka") if NATIVE else wybierz_folder(
                        _okno("kopia"), os.path.expanduser("~/Desktop"))
                    return self._wyslij(200, {"sciezka": p or None})
                if dane.get("co") == "mp3":
                    wklejona = str(dane.get("sciezka") or "").strip().strip('"')
                    if dane.get("bez_dialogu"):  # sciezka wklejona w oknie (Windows: bez okna wyboru)
                        if not os.path.isdir(wklejona):
                            return self._wyslij(400, {"blad": "Nie ma takiego folderu: %s" % wklejona[:200]})
                        return self._wyslij(200, info_mp3(os.path.abspath(wklejona)))
                    p = dane.get("sciezka") if NATIVE else wybierz_folder(
                        _okno("mp3"), os.path.expanduser("~/Music"))
                    return self._wyslij(200, {"sciezka": None} if not p else info_mp3(p))
                if dane.get("co") == "music":  # biblioteka Muzyki bezposrednio (bez eksportu XML)
                    import biblioteka
                    if sys.platform != "darwin":
                        # Windows (i Linux) nie ma aplikacji Muzyka: nie udawac, ze ja otworzymy.
                        return self._wyslij(400, {"blad": "Odczyt biblioteki prosto z aplikacji Muzyka działa tylko na macOS."})
                    podana = str(dane.get("sciezka") or "").strip()
                    pakiet = None if podana else biblioteka.biblioteka_music()
                    try:
                        # Brak pakietu pod ~/Music (biblioteka przeniesiona, dysk zewnetrzny) to nie
                        # powod do milczenia: czytamy aktywna biblioteke prosto z aplikacji Muzyka.
                        wynik = biblioteka.info(podana or pakiet or "music")
                    except ValueError as e:
                        return self._wyslij(400, {"blad": str(e)})
                    if not podana and not pakiet:
                        wynik["notatka"] = ("Nie znaleziono pakietu biblioteki w ~/Music — odczytuję aktywną "
                                            "bibliotekę z aplikacji Muzyka.")
                    return self._wyslij(200, wynik)
                if dane.get("co") == "biblioteka":  # biblioteka Apple Music / iTunes (XML z eksportu)
                    p = str(dane.get("sciezka") or "").strip().strip('"') or wybierz_plik(
                        _okno("biblioteka"), os.path.expanduser("~/Music"))
                    if not p:
                        if WIN:
                            # Okno wyboru pliku XML jest tylko na macOS; na Windows sciezke XML
                            # wkleja sie w pole pod przyciskami (bez_dialogu).
                            return self._wyslij(400, {"blad": "Wybór pliku XML działa tylko na macOS. Ścieżkę pliku XML wklej w pole powyżej (w Eksploratorze: Shift + prawy przycisk na pliku → Kopiuj jako ścieżkę)."})
                        return self._wyslij(200, {"sciezka": None})
                    if not os.path.isfile(p):
                        return self._wyslij(400, {"blad": "Nie ma takiego pliku: %s" % p[:200]})
                    try:
                        import biblioteka
                        return self._wyslij(200, biblioteka.info(p))
                    except ValueError as e:
                        return self._wyslij(400, {"blad": str(e)})
                if dane.get("bez_dialogu") and jest_wolumin(dane.get("sciezka", "")) \
                        and os.path.isdir(dane["sciezka"]):
                    p = dane["sciezka"]
                else:
                    p = dane.get("sciezka") if NATIVE else wybierz_folder(
                        _okno("pendrive"), "/Volumes")
                return self._wyslij(200, {"sciezka": None} if not p else info_pendrive(p))
            if sciezka == "/api/biblioteka":
                # Spis biblioteki (utwory i playlisty) do wyboru w oknie, przed analizą.
                import biblioteka
                p = str(dane.get("folder_mp3") or dane.get("sciezka") or "").strip()
                if not p:
                    return self._wyslij(400, {"blad": "Nie wybrano biblioteki Apple Music."})
                try:
                    return self._wyslij(200, biblioteka.spis(p))
                except ValueError as e:
                    return self._wyslij(400, {"blad": str(e)})
            if sciezka == "/api/start":
                a = {"folder_mp3": dane["folder_mp3"], "pendrive": dane["pendrive"],
                     "zrodlo": "biblioteka" if dane.get("zrodlo") == "biblioteka" else "folder",
                     "wybor": [str(x) for x in (dane.get("wybor") or []) if str(x).strip()][:200000],
                     "mp3_320": bool(dane.get("mp3_320", False)),
                     "ulubione": bool(dane.get("ulubione", False)),
                     "ulubione_nazwa": str(dane.get("ulubione_nazwa") or "Favorites")[:60],
                     "playlista": str(dane.get("playlista") or "Tracks")[:60],
                     "kopiuj_mp3": bool(dane.get("kopiuj_mp3", True)),
                     "zastap_pioneer": bool(dane.get("zastap_pioneer", False)),
                     "flac": bool(dane.get("flac", False)),
                     "kopiuj_w_tle": bool(dane.get("kopiuj_w_tle", True)),
                     "nie_usypiaj": bool(dane.get("nie_usypiaj", True)),
                     "tonacja": bool(dane.get("tonacja", False)),
                     "notacja": "camelot" if dane.get("notacja") == "camelot" else "klasyczna",
                     "tonacja_z_tagu": bool(dane.get("tonacja_z_tagu", True)),
                     "playlisty_z_folderow": bool(dane.get("playlisty_z_folderow", True)),
                     "sortuj_playlisty": dane.get("sortuj_playlisty") if dane.get("sortuj_playlisty") in ("bpm", "klucz") else None,
                     **_opcje_playlist(dane),
                     "autoload": bool(dane.get("autoload", False)),
                     "trzy_pasma": bool(dane.get("trzy_pasma", False)),
                     "okladki": bool(dane.get("okladki", True)),
                     "okladki_siec": bool(dane.get("okladki_siec", False)),
                     "dlugie": bool(dane.get("dlugie", True)),
                     "naprawa_tytulow": bool(dane.get("naprawa_tytulow", False)),
                     "pelna_moc": bool(dane.get("pelna_moc", True)),
                     "test_dysku": bool(dane.get("test_dysku", True)),
                     "import_cue": bool(dane.get("import_cue", True)),
                     "import_serato": bool(dane.get("import_serato", False)),
                     "nazwa_folderu": str(dane.get("nazwa_folderu") or "")[:60]}
                benchmark = STAN["benchmark"]
                if (benchmark.get("stan") != "gotowe" or
                        benchmark.get("folder_mp3") != str(dane.get("folder_pomiaru") or a["folder_mp3"]) or
                        benchmark.get("pendrive") != a["pendrive"] or
                        bool(benchmark.get("kopiuj_mp3")) != a["kopiuj_mp3"]):
                    return self._wyslij(409, {"blad": "Najpierw zmierz szybkość ponownie dla wybranego trybu kopiowania."})
                a["workers"] = benchmark["workers"]
                a["maks_mb_s"] = benchmark["maks_mb_s"]
                a["cel_mb_s"] = benchmark["cel_mb_s"]
                if STAN["setup"]["stan"] != "gotowe":
                    return self._wyslij(409, {"blad": "Skladniki jeszcze nie sa gotowe."})
                if a["zrodlo"] == "biblioteka":
                    # Pusta sciezka to nie biblioteka (wczesniej: "" przechodziloby przez _biblioteka,
                    # bo pusta sciezka oznacza biblioteke bez eksportu tylko w obrebie biblioteka.py).
                    if not str(a["folder_mp3"] or "").strip() or not _biblioteka(a["folder_mp3"]):
                        return self._wyslij(400, {"blad": "Nie znaleziono biblioteki Apple Music."})
                    a["kopiuj_mp3"] = True  # muzyka lezy na dysku komputera, wiec musi byc skopiowana
                elif not os.path.isdir(a["folder_mp3"]):
                    return self._wyslij(400, {"blad": "Nie znaleziono wybranych folderow."})
                if not os.path.isdir(a["pendrive"]):
                    return self._wyslij(400, {"blad": "Nie znaleziono wybranego pendrive'a."})
                return self._wyslij(200, {"ok": start_zadania(a)})
            if sciezka.startswith("/api/edytor/"):
                import edytor
                with LOCK:
                    if STAN["job"].get("stan") == "trwa":
                        return self._wyslij(409, {"blad": "Poczekaj, aż skończy się zapis pendrive'a."})
                root = os.path.abspath(dane.get("pendrive", ""))
                if not os.path.isfile(os.path.join(root, "PIONEER", "rekordbox", "export.pdb")):
                    return self._wyslij(400, {"blad": "Na tym pendrivie nie ma jeszcze biblioteki CDJ Tool."})
                if sciezka == "/api/edytor/lista":
                    return self._wyslij(200, {"utwory": edytor.lista(root)})
                if sciezka == "/api/edytor/utwor":
                    return self._wyslij(200, edytor.utwor(root, int(dane["id"])))
                if sciezka == "/api/edytor/zapisz":
                    return self._wyslij(200, edytor.zapisz(root, int(dane["id"]), dane["edycja"]))
                if sciezka == "/api/edytor/propozycje":
                    return self._wyslij(200, {"kandydaci": edytor.propozycje(root, int(dane["id"]))})
                if sciezka == "/api/edytor/kopia":
                    if not str(dane.get("cel") or "").strip():
                        return self._wyslij(400, {"blad": "Nie wybrano folderu kopii."})
                    return self._wyslij(200, edytor.kopia(root, int(dane["id"]), dane["edycja"], str(dane["cel"]).strip()))
                if sciezka == "/api/edytor/przekoduj":
                    # utwor, ktory zacina sie na CDJ: kopia WAV obok oryginalu na pendrive, wpis w bazie podmieniony
                    if STAN["setup"]["stan"] != "gotowe":
                        return self._wyslij(409, {"blad": "Składniki aplikacji nie są jeszcze gotowe."})
                    folder, nazwa = edytor.do_przekodowania(root, int(dane["id"]))
                    o = dane.get("opcje") or {}
                    a = {"folder_mp3": folder, "pendrive": root, "playlista": "Tracks", "kopiuj_mp3": False,
                         "zastap_pioneer": False, "tylko_pliki": [nazwa], "bez_playlisty": True,
                         "kopiuj_w_tle": False, "test_dysku": False, "workers": 1, "pelna_moc": False,
                         "flac": True, "dlugie": True,
                         "nie_usypiaj": bool(o.get("nie_usypiaj", True)),
                         "tonacja": bool(o.get("tonacja", False)),
                         "notacja": "camelot" if o.get("notacja") == "camelot" else "klasyczna",
                         "tonacja_z_tagu": bool(o.get("tonacja_z_tagu", True)),
                         "autoload": bool(o.get("autoload", False)),
                         "trzy_pasma": bool(o.get("trzy_pasma", False)),
                         "okladki": bool(o.get("okladki", True)), "okladki_siec": False,
                         "import_cue": bool(o.get("import_cue", True)),
                         "import_serato": bool(o.get("import_serato", False))}
                    return self._wyslij(200, {"ok": start_zadania(a)})
                if sciezka == "/api/edytor/zapomnij":
                    f, s = edytor._utwor(root, int(dane["id"]))
                    edytor.zapisz_korekte(edytor.klucz_korekty(s["file_path"], f["file_size"]), None)
                    return self._wyslij(200, {"ok": True})
                return self._wyslij(404, {"blad": "nie znaleziono"})
            if sciezka == "/api/przekodowane":
                import edytor
                if dane.get("wyczysc"):
                    edytor.ustaw_przekoduj(None, None)
                return self._wyslij(200, {"utwory": sorted(edytor.wczytaj_przekoduj().values())})
            if sciezka.startswith("/api/import/"):
                import importcue
                if sciezka == "/api/import/plik":
                    import io
                    tresc = dane.get("tresc") or ""
                    wynik = importcue.dodaj(io.BytesIO(tresc.encode("utf-8")), str(dane.get("nazwa") or ""))
                elif sciezka == "/api/import/traktor":
                    znalezione = importcue.kolekcje_traktora()
                    if not znalezione:
                        return self._wyslij(404, {"blad": "Nie znaleziono kolekcji Traktora na tym komputerze."})
                    wynik = importcue.dodaj(znalezione[0], znalezione[0])
                elif sciezka == "/api/import/usun":
                    importcue.usun()
                    wynik = {}
                else:
                    wynik = {}
                return self._wyslij(200, dict(wynik, zrodla=importcue.stan()))
            if sciezka == "/api/predkosc":
                # Puste sciezki odrzucamy PRZED abspath: abspath("") to katalog biezacy, ktory
                # przeszedlby isdir i pomiar mierzylby pliki aplikacji zamiast muzyki.
                zrodlo = str(dane.get("folder_mp3") or "").strip()
                cel = str(dane.get("pendrive") or "").strip()
                kopiuj_mp3 = bool(dane.get("kopiuj_mp3", True))
                if not zrodlo or not cel:
                    return self._wyslij(400, {"blad": "Najpierw wybierz folder MP3 (albo bibliotekę Apple Music) i pendrive."})
                folder = zrodlo if zrodlo == "music" else os.path.abspath(zrodlo)
                pendrive = os.path.abspath(cel)
                zrodlo_ok = os.path.isdir(folder) or _biblioteka(folder)
                if not zrodlo_ok or not os.path.isdir(pendrive):
                    return self._wyslij(400, {"blad": "Najpierw wybierz folder MP3 (albo bibliotekę Apple Music) i pendrive."})
                if STAN["setup"]["stan"] != "gotowe":
                    return self._wyslij(409, {"blad": "Składniki aplikacji nie są jeszcze gotowe."})
                return self._wyslij(200, {"ok": start_pomiaru(folder, pendrive, kopiuj_mp3)})
            if sciezka == "/api/anuluj":
                p = PROC["p"]
                if p and p.poll() is None:
                    p.terminate()
                    with LOCK:
                        STAN["job"]["stan"] = "anulowano"
                        STAN["job"]["etap"] = "Anulowano"
                return self._wyslij(200, {"ok": True})
            if sciezka == "/api/formatuj-info":
                return self._wyslij(200, info_formatowania(os.path.abspath(dane.get("sciezka", ""))))
            if sciezka == "/api/formatuj":
                if STAN["job"].get("stan") == "trwa":
                    return self._wyslij(409, {"blad": "Trwa zapis. Poczekaj na koniec."})
                p = os.path.abspath(dane.get("sciezka", ""))
                opis = info_formatowania(p)
                if str(dane.get("potwierdzenie", "")).strip() != opis["nazwa"]:
                    return self._wyslij(400, {"blad": "Wpisana nazwa nie zgadza się z nazwą pendrive'a."})
                return self._wyslij(200, formatuj_pendrive(p, dane.get("nowa_nazwa", "CDJ")))
            if sciezka == "/api/klonuj":
                import klon
                zr, cel = os.path.abspath(dane.get("zrodlo", "")), os.path.abspath(dane.get("cel", ""))
                if not (jest_wolumin(zr) and jest_wolumin(cel)):
                    return self._wyslij(400, {"blad": "Wybierz dwa pendrive'y."})
                try:
                    klon.sprawdz(zr, cel)
                except ValueError as e:
                    return self._wyslij(400, {"blad": str(e)})
                niepusty = not klon.cel_pusty(cel)
                if niepusty and str(dane.get("potwierdzenie", "")).strip() != os.path.basename(cel):
                    return self._wyslij(400, {"blad": "Pendrive docelowy nie jest pusty. Wpisz jego nazwę, aby go nadpisać.",
                                              "wymaga_potwierdzenia": True})
                if not start_klonu(zr, cel, niepusty):
                    return self._wyslij(409, {"blad": "Trwa inne zadanie. Poczekaj na koniec."})
                return self._wyslij(200, {"ok": True})
            if sciezka == "/api/raport":
                p = os.path.abspath(dane.get("pendrive", ""))
                if not jest_wolumin(p) or not os.path.isdir(p):
                    return self._wyslij(400, {"blad": "Wybierz pendrive."})
                if not start_raportu(p):
                    return self._wyslij(409, {"blad": "Trwa inne zadanie. Poczekaj na koniec."})
                return self._wyslij(200, {"ok": True})
            if sciezka == "/api/wysun":
                p = os.path.abspath(dane.get("sciezka", ""))
                if not jest_wolumin(p) or not os.path.isdir(p):
                    return self._wyslij(400, {"blad": "To nie jest pendrive (%s)." % (p or "brak ścieżki")})
                ok, tekst = wysun_pendrive(p)
                return self._wyslij(200, {"ok": ok, "tekst": tekst})
            if sciezka == "/api/ustawienia":
                zapisz_ustawienie(dane.get("klucz"), dane.get("wartosc"))
                return self._wyslij(200, {"ok": True})
            if sciezka == "/api/log/pokaz":
                # Pokaz plik dziennika w Finderze (macOS) albo Eksploratorze (Windows).
                if not os.path.isfile(LOG_SCIEZKA):
                    return self._wyslij(404, {"blad": "brak pliku dziennika"})
                if sys.platform == "darwin":
                    subprocess.run(["/usr/bin/open", "-R", LOG_SCIEZKA], check=True)
                elif sys.platform == "win32":
                    subprocess.run(["explorer", "/select," + LOG_SCIEZKA], check=False)
                else:
                    return self._wyslij(400, {"blad": "nieobsługiwany system"})
                return self._wyslij(200, {"ok": True})
            if sciezka == "/api/zakoncz":
                self._wyslij(200, {"ok": True})
                threading.Thread(target=lambda: (time.sleep(0.3), os._exit(0)), daemon=True).start()
                return
        except Exception as e:  # noqa: BLE001
            return self._wyslij(500, {"blad": str(e)})
        return self._wyslij(404, {"blad": "nie znaleziono"})


def port_zajety():
    with socket.socket() as s:
        s.settimeout(0.5)
        return s.connect_ex(("127.0.0.1", PORT)) == 0


def pilnuj():
    """Kończy program, gdy okno przeglądarki jest zamknięte (brak zapytań przez minutę).

    Po wybudzeniu komputera pierwsza kontrola może zobaczyć stare „ostatnio” sprzed uśpienia,
    dlatego wymagamy kilku kolejnych kontroli bez zapytań (okno zdąży się odezwać)."""
    if NATIVE:
        # W aplikacji na Macu/Windows o zamknieciu decyduje launcher (konczy ten proces przy wyjsciu).
        # Brak zapytan z okna nic tu nie znaczy: po uspieniu komputera WebKit wstrzymuje timery strony
        # i dawny watchdog zamykal serwer, a okno pokazywalo blad. Konczymy sie tylko, gdy launcher
        # zniknal bez sprzatania (proces osierocony).
        rodzic = os.getppid()
        while True:
            time.sleep(5)
            if os.getppid() != rodzic:
                os._exit(0)
    bezczynne = 0
    while True:
        time.sleep(5)
        with LOCK:
            zajety = STAN["job"].get("stan") == "trwa" or STAN["setup"]["stan"] == "instalacja"
        if STAN["widziano"] and not zajety and time.time() - STAN["ostatnio"] > 60:
            bezczynne += 1
            if bezczynne >= 4:
                os._exit(0)
        else:
            bezczynne = 0


def main():
    global PORT
    if not NATIVE and port_zajety():
        if not os.environ.get("CDJ_NO_BROWSER"):
            u = "http://127.0.0.1:%d/" % PORT
            if not (WIN and winplat.otworz_okno(u)):
                webbrowser.open(u)
        return
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    PORT = srv.server_address[1]
    url = "http://127.0.0.1:%d/" % PORT
    threading.Thread(target=przygotuj, daemon=True).start()
    threading.Thread(target=pilnuj, daemon=True).start()
    if NATIVE:
        print("CDJ_URL " + url, flush=True)
    elif os.environ.get("CDJ_NO_BROWSER"):
        print("TOKEN", TOKEN, flush=True)
    else:
        if WIN and os.environ.get("CDJ_WINDOW", "1") == "1" and winplat.otworz_okno(url):
            pass
        else:
            webbrowser.open(url)
    srv.serve_forever()


def _liczba_lub_none(x):
    try:
        return None if x in (None, "") else float(x)
    except (TypeError, ValueError):
        return None


def _tekst(x, n=80):
    return str(x or "").strip()[:n]


def _opcje_playlist(dane):
    """Inteligentne playlisty, podobne utwory i filtr kolekcji z UI (sprawdzone i ograniczone)."""
    reguly = []
    for r in (dane.get("inteligentne_playlisty") or [])[:20]:
        if not isinstance(r, dict):
            continue
        t = r.get("tonacja")
        tonacja_ok = (isinstance(t, (list, tuple)) and len(t) == 2 and isinstance(t[0], int)
                      and 1 <= t[0] <= 12 and t[1] in (0, 1))
        reguly.append({
            "nazwa": _tekst(r.get("nazwa"), 60) or "Inteligentna",
            "bpm_min": _liczba_lub_none(r.get("bpm_min")),
            "bpm_max": _liczba_lub_none(r.get("bpm_max")),
            "tonacja": (t[0], t[1]) if tonacja_ok else None,
            "sasiednie": bool(r.get("sasiednie")),
            "gatunek": _tekst(r.get("gatunek")),
            "artysta": _tekst(r.get("artysta")),
            "komentarz": _tekst(r.get("komentarz")),
        })
    p = dane.get("podobne") if isinstance(dane.get("podobne"), dict) else None
    podobne = None
    if p and _tekst(p.get("szukaj")):
        podobne = {"szukaj": _tekst(p.get("szukaj")), "nazwa": _tekst(p.get("nazwa"), 60) or "Podobne",
                   "procent": min(max(_liczba_lub_none(p.get("procent")) or 3.0, 0.5), 10.0)}
    f = dane.get("filtr") if isinstance(dane.get("filtr"), dict) else None
    filtr = None
    if f:
        filtr = {"data_od": int(_liczba_lub_none(f.get("data_od")) or 0) or None,
                 "data_do": int(_liczba_lub_none(f.get("data_do")) or 0) or None,
                 "bpm_min": _liczba_lub_none(f.get("bpm_min")), "bpm_max": _liczba_lub_none(f.get("bpm_max")),
                 "gatunek": _tekst(f.get("gatunek"))}
        if not any(v not in (None, "") for v in filtr.values()):
            filtr = None
    return {"inteligentne_playlisty": reguly, "podobne": podobne, "filtr": filtr}



if __name__ == "__main__":
    main()
