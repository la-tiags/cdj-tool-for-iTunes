"""Konwersja audio do MP3 320 kbit/s przy zapisie na pendrive (AIFF/WAV/AAC/FLAC → MP3).

Do kodowania MP3 potrzebny jest ffmpeg z koderem libmp3lame. ffmpeg dolaczony do aplikacji jest zbudowany
z --disable-everything (same dekodery i wyjscie PCM), wiec nie koduje MP3. Gdy tak jest, aplikacja sama szuka
ffmpeg z tym koderem na komputerze (Homebrew: /opt/homebrew/bin/ffmpeg albo /usr/local/bin/ffmpeg, potem PATH)
i uzywa go do konwersji. Dopiero gdy zadnego nie ma, opcja jest wylaczana z jasnym komunikatem, a zapis idzie
dalej bez konwersji (mozna tez wskazac ffmpeg recznie przez CDJ_FFMPEG).

Gotowe pliki leza w pamieci podrecznej na komputerze (klucz: sciezka, rozmiar, data zmiany, bitrate, wersja
ffmpeg), wiec kolejny zapis tej samej biblioteki nie koduje ich ponownie. Wpis z pamieci jest uznawany za
swiezy tylko wtedy, gdy zaczyna sie naglowkiem MP3 (ID3 albo synchronizacja ramki).

Tagi: do MP3 trafia tylko biala lista metadanych muzycznych (tytul, artysta, album, rok, numer, dysk, gatunek,
komentarz, tonacja, okladka); smieci z kontenera (major_brand, compatible_brands...) nie sa kopiowane.
"""
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile

BITRATE = "320k"
WERSJA = 1  # podnies, gdy zmienia sie polecenie kodowania (uniewaznia pamiec podreczna)
_CACHE = {"katalog": None, "koder": {}, "ffprobe": {}, "ffmpeg_id": {}}

# biala lista metadanych muzycznych kopiowanych do MP3 (oklada to strumien wideo, nie tag)
DOZWOLONE_TAGI = ("title", "artist", "album", "album_artist", "date", "year", "track",
                  "disc", "genre", "comment", "composer", "TKEY", "initialkey", "key")


def katalog():
    """Katalog pamieci podrecznej przekodowanych plikow (obok pamieci analiz)."""
    if _CACHE["katalog"] is None:
        if sys.platform == "win32":
            baza = os.path.join(os.environ.get("LOCALAPPDATA") or os.path.expanduser("~"), "CDJ-Tool", "cache")
        elif sys.platform == "darwin":
            baza = os.path.expanduser("~/Library/Caches/CDJ-Tool")
        else:  # Linux: standard XDG
            baza = os.path.join(os.environ.get("XDG_CACHE_HOME") or os.path.expanduser("~/.cache"), "CDJ-Tool")
        kat = os.path.join(baza, "mp3-320")
        try:
            os.makedirs(kat, exist_ok=True)
        except OSError:
            kat = os.path.join(tempfile.gettempdir(), "cdj-tool-mp3-320")
            os.makedirs(kat, exist_ok=True)
        _CACHE["katalog"] = kat
    return _CACHE["katalog"]


KANDYDACI_FFMPEG = ("/opt/homebrew/bin/ffmpeg", "/usr/local/bin/ffmpeg")  # typowe miejsca Homebrew


def znajdz_koder(ffmpeg):
    """Sciezka do ffmpeg z koderem libmp3lame albo None. Podany ffmpeg ma pierwszenstwo, potem systemowy
    (PATH, Homebrew): dolaczony do aplikacji nie koduje MP3, a na komputerze zwykle jest taki, ktory koduje."""
    kandydaci = [ffmpeg]
    if os.environ.get("CDJ_FFMPEG"):
        kandydaci.append(os.environ["CDJ_FFMPEG"])
    systemowy = shutil.which("ffmpeg")
    if systemowy:
        kandydaci.append(systemowy)
    kandydaci += list(KANDYDACI_FFMPEG)
    widziane = set()
    for k in kandydaci:
        if not k or k in widziane:
            continue
        widziane.add(k)
        if ma_koder(k)[0]:
            return k
    return None


def ma_koder(ffmpeg):
    """(czy ten ffmpeg koduje MP3, powod gdy nie)."""
    if ffmpeg in _CACHE["koder"]:
        return _CACHE["koder"][ffmpeg]
    try:
        r = subprocess.run([ffmpeg, "-hide_banner", "-encoders"], capture_output=True, text=True, timeout=30)
        ok = "libmp3lame" in (r.stdout or "") + (r.stderr or "")
        powod = "" if ok else ("Ten ffmpeg nie ma kodera MP3 (libmp3lame), a na tym komputerze nie znalazłem "
                               "innego. Zainstaluj ffmpeg z tym koderem (brew install ffmpeg) i uruchom aplikację "
                               "ponownie.")
    except (OSError, subprocess.SubprocessError) as e:
        ok, powod = False, "Nie mogę uruchomić ffmpeg do konwersji MP3 (%s)." % e
    _CACHE["koder"][ffmpeg] = (ok, powod)
    return ok, powod


def _ffprobe(ffmpeg):
    """Sciezka do ffprobe obok ffmpeg (albo z PATH), None gdy go nie ma (np. ffmpeg dolaczony do aplikacji)."""
    if ffmpeg in _CACHE["ffprobe"]:
        return _CACHE["ffprobe"][ffmpeg]
    kandydaci = []
    kat = os.path.dirname(ffmpeg)
    if kat:
        kandydaci.append(os.path.join(kat, "ffprobe"))
    kandydaci.append("ffprobe")
    wynik = None
    for k in kandydaci:
        if shutil.which(k):
            wynik = k
            break
    _CACHE["ffprobe"][ffmpeg] = wynik
    return wynik


def _id_ffmpeg(ffmpeg):
    """Identyfikator ffmpeg do klucza pamieci: pierwsza linia "-version" (albo sciezka, gdy jej nie da sie odczytac)."""
    if ffmpeg in _CACHE["ffmpeg_id"]:
        return _CACHE["ffmpeg_id"][ffmpeg]
    ident = os.path.realpath(ffmpeg)
    try:
        r = subprocess.run([ffmpeg, "-version"], capture_output=True, text=True, timeout=30)
        linie = (r.stdout or "").splitlines()
        if r.returncode == 0 and linie:
            ident = linie[0].strip()
    except (OSError, subprocess.SubprocessError):
        pass
    _CACHE["ffmpeg_id"][ffmpeg] = ident
    return ident


def _klucz(sciezka, sr, ffmpeg=""):
    st = os.stat(sciezka)
    txt = "%s|%d|%d|%s|%s|%d|%s" % (os.path.realpath(sciezka), st.st_size, st.st_mtime_ns, BITRATE, sr,
                                   WERSJA, _id_ffmpeg(ffmpeg) if ffmpeg else "")
    return hashlib.sha1(txt.encode("utf-8", "surrogateescape")).hexdigest()


def _mp3_ok(cel):
    """Czy plik zaczyna sie naglowkiem MP3 (ID3 albo synchronizacja ramki 0xFF 0xFB)?"""
    try:
        with open(cel, "rb") as fh:
            glowa = fh.read(3)
    except OSError:
        return False
    return glowa[:3] == b"ID3" or glowa[:2] == b"\xff\xfb"


def w_cache(sciezka, ffmpeg, sr):
    """(sciezka pliku MP3 w pamieci podrecznej, czy jest gotowy)."""
    cel = os.path.join(katalog(), _klucz(sciezka, sr, ffmpeg) + ".mp3")
    swiezy = os.path.isfile(cel) and os.path.getsize(cel) > 1024 and _mp3_ok(cel)
    if swiezy:
        try:
            os.utime(cel, None)  # LRU: swiezo uzyty wpis
        except OSError:
            pass
    return cel, swiezy


def _tagi(zrodlo, ffmpeg):
    """Tagi muzyczne zrodla ({klucz malymi literami: wartosc}) albo None, gdy nie da sie ich odczytac.

    Najpierw ffprobe (dokladny), a bez niego parsowanie "ffmpeg -i" (metadane formatu). None oznacza:
    nie wiemy, jakie tagi ma zrodlo - wtedy przekoduj wraca do -map_metadata 0, zeby tagow nie stracic.
    """
    probe = _ffprobe(ffmpeg)
    if probe:
        try:
            r = subprocess.run([probe, "-v", "error", "-show_entries", "format_tags",
                                "-of", "json", zrodlo], capture_output=True, text=True, timeout=60)
            if r.returncode == 0:
                surowe = (json.loads(r.stdout or "{}").get("format") or {}).get("tags") or {}
                return {str(k).lower(): v for k, v in surowe.items() if isinstance(v, str)}
        except (OSError, subprocess.SubprocessError, ValueError):
            pass
    try:
        r = subprocess.run([ffmpeg, "-hide_banner", "-i", zrodlo], capture_output=True, text=True, timeout=60)
        tagi, w_bloku = {}, False
        for linia in ((r.stderr or "") + (r.stdout or "")).splitlines():
            if re.match(r"\s*Metadata:", linia):
                w_bloku = True
                continue
            if w_bloku:
                if re.match(r"\s*(Duration|Stream #)", linia):
                    break
                m = re.match(r"\s*([^:]+?)\s*:\s*(.*)$", linia)
                if m:
                    tagi[m.group(1).strip().lower()] = m.group(2).strip()
        if tagi:
            return tagi
    except (OSError, subprocess.SubprocessError):
        pass
    return None


def _ma_okladke(zrodlo, ffmpeg):
    """Czy zrodlo ma doczepiona okladke (strumien wideo attached_pic, mjpeg albo png)? Prawdziwa sciezka
    wideo to nie okladka: takiej nie mapujemy, zeby kodowanie nie padlo na kopiowaniu wideo do MP3."""
    probe = _ffprobe(ffmpeg)
    if probe:
        try:
            r = subprocess.run([probe, "-v", "error", "-select_streams", "v",
                                "-show_entries", "stream=codec_name",
                                "-show_entries", "stream_disposition=attached_pic",
                                "-of", "json", zrodlo],
                               capture_output=True, text=True, timeout=60)
            if r.returncode == 0:
                for s in (json.loads(r.stdout or "{}").get("streams") or []):
                    if (s.get("disposition") or {}).get("attached_pic") == 1 \
                            and s.get("codec_name") in ("mjpeg", "png"):
                        return True
                return False
        except (OSError, subprocess.SubprocessError, ValueError):
            pass
    try:  # rezerwa bez ffprobe: ffmpeg -i oznacza okladke jako "(attached pic)"
        r = subprocess.run([ffmpeg, "-hide_banner", "-i", zrodlo], capture_output=True, text=True, timeout=60)
        for linia in ((r.stderr or "") + (r.stdout or "")).splitlines():
            if "Video:" in linia and "(attached pic)" in linia and ("mjpeg" in linia or "png" in linia):
                return True
    except (OSError, subprocess.SubprocessError):
        pass
    return False


def przekoduj(zrodlo, cel, sr, ffmpeg):
    """Koduje plik do MP3 320 kbit/s, z tagami i okladka oryginalu, i zapisuje go pod `cel`.

    Wideo mapujemy tylko, gdy to doczepiona okladka; w przeciwnym razie kodujemy sam dzwiek. Gdyby
    ffmpeg mimo to padl na wideo, ponawiamy bez mapowania wideo, zanim sie poddamy.
    """
    os.makedirs(os.path.dirname(cel) or ".", exist_ok=True)
    tmp = cel + ".cdjpart"
    tagi = _tagi(zrodlo, ffmpeg)
    okladka = _ma_okladke(zrodlo, ffmpeg)

    def polecenie(bez_wideo):
        cmd = [ffmpeg, "-v", "error", "-y", "-i", zrodlo, "-map", "0:a:0"]
        if okladka and not bez_wideo:
            cmd += ["-map", "0:v?", "-c:v", "copy"]
        if tagi is None:
            cmd += ["-map_metadata", "0"]  # nie udalo sie odczytac tagow: stare zachowanie
        else:
            cmd += ["-map_metadata", "-1"]
            for klucz in DOZWOLONE_TAGI:
                wartosc = tagi.get(klucz.lower())
                if wartosc:
                    cmd += ["-metadata", "%s=%s" % (klucz, wartosc)]
        cmd += ["-c:a", "libmp3lame", "-b:a", BITRATE,
                "-id3v2_version", "3", "-write_id3v1", "0", "-f", "mp3"]
        if sr and sr not in (44100, 48000):  # CDJ czyta MP3 22,05/32/44,1/48 kHz; z 96/192 kHz robimy 44,1 kHz
            cmd += ["-ar", "44100"]
        cmd.append(tmp)
        return cmd

    ostatni = None
    try:
        for bez_wideo in ((False, True) if okladka else (False,)):
            ostatni = subprocess.run(polecenie(bez_wideo), capture_output=True, timeout=1800)
            if ostatni.returncode == 0 and os.path.isfile(tmp) and os.path.getsize(tmp) > 1024:
                os.replace(tmp, cel)
                return cel
        szczegoly = ((ostatni.stderr if ostatni is not None else None) or b"").decode("utf-8", "replace").strip().splitlines()
        raise ValueError("Nie udało się przekodować do MP3: %s" % (szczegoly[-1][:200] if szczegoly else "?"))
    finally:
        try:
            os.remove(tmp)
        except OSError:
            pass
