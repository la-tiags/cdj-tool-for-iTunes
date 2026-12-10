"""Konwersja audio do MP3 320 kbit/s przy zapisie na pendrive (AIFF/WAV/AAC/FLAC → MP3).

Do kodowania MP3 potrzebny jest ffmpeg z koderem libmp3lame. ffmpeg dolaczony do aplikacji jest zbudowany
z --disable-everything (same dekodery i wyjscie PCM), wiec nie koduje MP3: wtedy opcja jest wylaczana z jasnym
komunikatem, a zapis idzie dalej bez konwersji. Wystarczy dowolny ffmpeg z libmp3lame
(Homebrew: brew install ffmpeg; potem CDJ_FFMPEG=/opt/homebrew/bin/ffmpeg).

Gotowe pliki leza w pamieci podrecznej na komputerze (klucz: sciezka, rozmiar, data zmiany, bitrate), wiec
kolejny zapis tej samej biblioteki nie koduje ich ponownie.
"""
import hashlib
import os
import subprocess
import sys
import tempfile

BITRATE = "320k"
WERSJA = 1  # podnies, gdy zmienia sie polecenie kodowania (uniewaznia pamiec podreczna)
_CACHE = {"katalog": None, "koder": {}}


def katalog():
    """Katalog pamieci podrecznej przekodowanych plikow (obok pamieci analiz)."""
    if _CACHE["katalog"] is None:
        if sys.platform == "win32":
            baza = os.path.join(os.environ.get("LOCALAPPDATA") or os.path.expanduser("~"), "CDJ-Tool", "cache")
        else:
            baza = os.path.expanduser("~/Library/Caches/CDJ-Tool")
        kat = os.path.join(baza, "mp3-320")
        try:
            os.makedirs(kat, exist_ok=True)
        except OSError:
            kat = os.path.join(tempfile.gettempdir(), "cdj-tool-mp3-320")
            os.makedirs(kat, exist_ok=True)
        _CACHE["katalog"] = kat
    return _CACHE["katalog"]


def ma_koder(ffmpeg):
    """(czy ten ffmpeg koduje MP3, powod gdy nie)."""
    if ffmpeg in _CACHE["koder"]:
        return _CACHE["koder"][ffmpeg]
    try:
        r = subprocess.run([ffmpeg, "-hide_banner", "-encoders"], capture_output=True, text=True, timeout=30)
        ok = "libmp3lame" in (r.stdout or "") + (r.stderr or "")
        powod = "" if ok else ("Ten ffmpeg nie ma kodera MP3 (libmp3lame). Zainstaluj ffmpeg z tym koderem "
                               "(brew install ffmpeg) i wskaż go przez CDJ_FFMPEG.")
    except (OSError, subprocess.SubprocessError) as e:
        ok, powod = False, "Nie mogę uruchomić ffmpeg do konwersji MP3 (%s)." % e
    _CACHE["koder"][ffmpeg] = (ok, powod)
    return ok, powod


def _klucz(sciezka, sr):
    st = os.stat(sciezka)
    txt = "%s|%d|%d|%s|%s|%d" % (os.path.realpath(sciezka), st.st_size, st.st_mtime_ns, BITRATE, sr, WERSJA)
    return hashlib.sha1(txt.encode("utf-8", "surrogateescape")).hexdigest()


def w_cache(sciezka, ffmpeg, sr):
    """(sciezka pliku MP3 w pamieci podrecznej, czy jest gotowy)."""
    cel = os.path.join(katalog(), _klucz(sciezka, sr) + ".mp3")
    swiezy = os.path.isfile(cel) and os.path.getsize(cel) > 1024
    if swiezy:
        try:
            os.utime(cel, None)  # LRU: swiezo uzyty wpis
        except OSError:
            pass
    return cel, swiezy


def przekoduj(zrodlo, cel, sr, ffmpeg):
    """Koduje plik do MP3 320 kbit/s, z tagami i okladka oryginalu, i zapisuje go pod `cel`."""
    os.makedirs(os.path.dirname(cel), exist_ok=True)
    tmp = cel + ".cdjpart"
    cmd = [ffmpeg, "-v", "error", "-y", "-i", zrodlo, "-map", "0:a:0", "-map", "0:v?", "-c:v", "copy",
           "-map_metadata", "0", "-c:a", "libmp3lame", "-b:a", BITRATE,
           "-id3v2_version", "3", "-write_id3v1", "0", "-f", "mp3"]
    if sr and sr not in (44100, 48000):  # CDJ czyta MP3 22,05/32/44,1/48 kHz; z 96/192 kHz robimy 44,1 kHz
        cmd += ["-ar", "44100"]
    cmd.append(tmp)
    try:
        r = subprocess.run(cmd, capture_output=True, timeout=1800)
        if r.returncode != 0 or not os.path.isfile(tmp) or os.path.getsize(tmp) <= 1024:
            szczegoly = (r.stderr or b"").decode("utf-8", "replace").strip().splitlines()
            raise ValueError("Nie udało się przekodować do MP3: %s" % (szczegoly[-1][:200] if szczegoly else "?"))
        os.replace(tmp, cel)
    finally:
        try:
            os.remove(tmp)
        except OSError:
            pass
    return cel
