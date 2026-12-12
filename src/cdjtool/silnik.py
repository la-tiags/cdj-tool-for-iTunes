#!/usr/bin/env python3
"""Silnik: Analiza MP3 i zapis dla CDJ-2000 — WERSJA NAPRAWIONA."""

import datetime
import errno
import concurrent.futures
import hashlib
import json
import os
import queue
import time
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import unicodedata
import zlib
from typing import Dict, Tuple, Optional, List

import numpy as np
from scipy.signal import butter, filtfilt

KAT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, KAT)

import gen_dat as g
import pdb_writer as pw
import edytor
import okladki
import naprawa
import tonacja
import playlisty
import biblioteka
import mp3kod
from exceptions import (
    CDJError, FFmpegError, InvalidMP3Error, DiskSpaceError, PathTooLongError,
    ProcessTimeoutError, BPMConfidenceError, NoAudioFilesError
)

FFMPEG = os.environ.get("CDJ_FFMPEG", "ffmpeg")
WZORZEC = os.path.join(KAT, "wzorzec")

# Załaduj konfigurację
CONFIG_PATH = os.path.join(KAT, "config.json")
try:
    with open(CONFIG_PATH) as f:
        CONFIG = json.load(f)
except FileNotFoundError:
    CONFIG = {
        "limits": {"max_path_length": 255, "artist_max_chars": 60},
        "performance": {"max_workers": 8, "ffmpeg_timeout_sec": 300},
        "analysis": {"confidence_threshold": 0.1}
    }


# ================================================================ Utility ---
def bezpieczna_nazwa(s: str) -> str:
    """Bezpieczne nazwy folderow (jak w oryginale: bez ucinania)."""
    s = re.sub(r'[\\/:*?"<>|]', "_", s).strip()
    return s or "Unknown"


def _docelowe_rozszerzenie(ext):
    """Rozszerzenie, z jakim plik zrodlowy trafi na pendrive: przy wlaczonej konwersji do MP3 320
    kazdy plik audio inny niz MP3 staje sie .mp3; w przeciwnym razie zostaje wlasne."""
    e = ext.lower()
    if MP3_320["on"] and e != ".mp3" and e in ROZSZERZENIA_AUDIO + (ROZSZERZENIE_FLAC,):
        return ".mp3"
    return e


def _stem_pend(stem, ext, zrodlo=None):
    """Nazwa pliku na pendrive jest ucieta do 44 znakow. Gdy w tym samym folderze zrodlowym jest drugi plik
    o tym samym poczatku (np. "... (Remix)" i "... (Dub Remix)"), same uciecie dalo by jedna sciezke i drugi
    utwor nadpisalby pierwszy. Wtedy koncowke zastepuje krotki skrot calej nazwy (nadal 44 znaki).
    Porownywane jest rozszerzenie DOCELOWE (po konwersji do MP3, jesli wlaczona), a `zrodlo` musi byc
    sciezka ORYGINALU (nie plik z pamieci podrecznej ani kopia robocza), bo tylko jego folder zawiera
    pliki, z ktorymi moze dojsc do kolizji."""
    # znaki zakazane w nazwach FAT/exFAT (macOS zapisuje je w zastepczej postaci, a CDJ i baza moga ich nie zgadzac)
    czysty = lambda x: re.sub(r'[\\/:*?"<>|]', "_", x)  # noqa: E731
    stem = czysty(stem)
    if len(stem) <= 44:
        return stem
    krotka = stem[:44]
    if zrodlo:
        try:
            katalog = os.path.dirname(os.path.abspath(zrodlo))
            wlasna = unicodedata.normalize("NFC", os.path.basename(zrodlo))
            # Jedyna kopia robocza tego utworu to WAV obok oryginalu (przekodowanie do WAV): ten sam utwor,
            # nie kolizja. Inny plik o tej samej nazwie i rozszerzeniu docelowym (np. X.mp3 obok X.aiff
            # przy konwersji do MP3) to osobny utwor i musi zachowac wlasna sciezke.
            wlasna_kopia = (os.path.splitext(wlasna)[0] + ".wav") if ext.lower() == ".wav" else None
            for f in os.listdir(katalog):
                f = unicodedata.normalize("NFC", f)
                s2, e2 = os.path.splitext(f)
                if (f != wlasna and f != wlasna_kopia and czysty(s2)[:44] == krotka
                        and _docelowe_rozszerzenie(e2) == ext.lower()):
                    # skrot z nazwy I rozszerzenia ORYGINALU: X.aiff i X.mp3 maja ten sam rdzen,
                    # a po konwersji do MP3 ten sam rozszerzenie docelowe - rozroznia je rozszerzenie zrodla
                    odcisk = (stem + os.path.splitext(wlasna)[1].lower()).encode("utf-8")
                    return "%s~%04x" % (stem[:39], zlib.crc32(odcisk) & 0xFFFF)
        except OSError:
            pass
    return krotka


def sciezka_na_pendrive(meta: Dict, nazwa_pliku: str, zrodlo=None) -> str:
    """Sciezka MP3 na pendrive - dokladnie jak w oryginale (nazwa pliku ucieta do 44 ZNAKOW)."""
    # macOS zwraca nazwy plikow rozlozone (NFD: "n" + akcent), rekordbox zapisuje
    # zlozone (NFC). Bez normalizacji ucinanie do 44 znakow i hash sciezki sie rozjezdzaja.
    nazwa_pliku = unicodedata.normalize("NFC", nazwa_pliku)
    stem, ext = os.path.splitext(nazwa_pliku)
    artysta = unicodedata.normalize("NFC", meta["artysta"])
    album = unicodedata.normalize("NFC", meta["album"])
    return "/Contents/%s/%s/%s%s" % (bezpieczna_nazwa(artysta), bezpieczna_nazwa(album), _stem_pend(stem, ext, zrodlo), ext)


ZAREZERWOWANE_FOLDERY = {"contents", "pioneer", "system volume information", ".trashes", ".spotlight-v100", ".fseventsd"}


def sciezka_wg_folderow(nazwa_folderu: str, nazwa_wzgledna: str, zrodlo=None) -> str:
    """Sciezka na pendrive odwzorowujaca uklad folderow zrodlowych: /<folder>/<podfoldery>/<plik>.

    Folder jest na glownym poziomie pendrive'a, wiec CDJ pokazuje go w widoku FOLDER
    (CDJ ukrywa tam foldery Contents i PIONEER)."""
    nazwa_wzgledna = unicodedata.normalize("NFC", nazwa_wzgledna).replace(os.sep, "/")
    czesci = nazwa_wzgledna.split("/")
    stem, ext = os.path.splitext(czesci[-1])
    glowny = bezpieczna_nazwa(unicodedata.normalize("NFC", nazwa_folderu)).lstrip(".") or "Tracks"
    if glowny.lower() in ZAREZERWOWANE_FOLDERY:
        glowny += " (muzyka)"
    katalogi = [glowny] + [bezpieczna_nazwa(c) for c in czesci[:-1]]
    return "/%s/%s%s" % ("/".join(katalogi), _stem_pend(stem, ext, zrodlo), ext)


def sciezka_analizy(sciezka_utworu: str, przesuniecie: int = 0) -> str:
    """Hash ścieżki jak robi to Pioneer CDJ. przesuniecie > 0 daje kolejny wolny katalog (gdy dwa utwory trafią do tego samego)."""
    h = 0
    raw = sciezka_utworu.encode("utf-16-be")
    for i in range(0, len(raw), 2):
        c = int.from_bytes(raw[i:i + 2], "big")
        tmp = (h * 0x5BC9 + c) & 0xFFFFFFFF
        h = (tmp * 0x93B5 + c) & 0xFFFFFFFF
    h = (h % 200003 + przesuniecie) % 200003
    p = 0
    for out_bit, source_bit in enumerate((0, 2, 6, 7, 9, 13, 16)):
        p |= ((h >> source_bit) & 1) << out_bit
    return f"/PIONEER/USBANLZ/P{p:03X}/{h:08X}/ANLZ0000.DAT"


# Formaty odtwarzane przez zwykle CDJ-2000: MP3, AAC (m4a), WAV, AIFF (ALAC - nie).
# FLAC gra tylko CDJ-2000 z modem rafttone.com/cdj2000 (stereo, 16/24 bit, 44,1/48 kHz), wiec jest opcjonalny.
ROZSZERZENIA_AUDIO = (".mp3", ".m4a", ".aac", ".wav", ".aif", ".aiff")
ROZSZERZENIE_FLAC = ".flac"
FLAC = {"on": os.environ.get("CDJ_FLAC") == "1"}  # ustawiane z opcji w interfejsie (przetworz)
# Konwersja do MP3 320 kbit/s (opcja w interfejsie). "on" wylaczone takze wtedy, gdy ffmpeg nie ma libmp3lame.
MP3_320 = {"on": False, "brak": ""}
# Ulubione z Apple Music (serduszko / ocena): playlista, rozowy kolor (id 1 w tabeli kolorow) i 5 gwiazdek.
ULUBIONE = {"on": False, "sciezki": set(), "oceny": {}, "nazwa": "Favorites", "kolor": 1}
# Zrodlo inne niz folder (biblioteka Apple Music): {krotka nazwa utworu: pelna sciezka}. None = zwykly folder.
ZRODLA = {"mapa": None}


def rozszerzenia():
    """Formaty plikow zrodla z folderu. FLAC dolacza takze przy konwersji do MP3 320: plik zrodlowy
    moze byc FLAC, bo na pendrive trafia zwykly MP3 (ten sam warunek co dla biblioteki)."""
    return ROZSZERZENIA_AUDIO + ((ROZSZERZENIE_FLAC,) if (FLAC["on"] or MP3_320["on"]) else ())


RODZINA_ROZSZERZEN = {".mp3": "mp3", ".m4a": "aac", ".aac": "aac", ".wav": "pcm", ".aif": "pcm", ".aiff": "pcm",
                      ".flac": "flac"}
KODEKI_PCM = {"pcm_s16le": 16, "pcm_s16be": 16, "pcm_s24le": 24, "pcm_s24be": 24}
# wartosc pola "file type" w wierszu utworu rekordboxa (pdb): 1 MP3, 4 M4A, 5 FLAC, 11 WAV, 12 AIFF
TYP_PLIKU = {".mp3": 1, ".m4a": 4, ".aac": 4, ".flac": 5, ".wav": 11, ".aif": 12, ".aiff": 12}


def _plik_zrodla(folder, nazwa_wzgledna):
    """Pelna sciezka pliku zrodlowego. Biblioteka Apple Music rozrzuca pliki po dysku, wiec silnik dostaje
    krotkie nazwy i pelne sciezki w ZRODLA["mapa"]; zwykly folder liczy sciezke jak dotad."""
    mapa = ZRODLA.get("mapa")
    if mapa:
        pelna = mapa.get(nazwa_wzgledna)
        if pelna:
            return pelna
    return os.path.join(folder, nazwa_wzgledna)


def _sciezka_oryginalu(u):
    """Plik zrodlowy utworu (przed konwersja do MP3/WAV): po nim poznajemy go w bibliotece i w imporcie.
    realpath, bo macOS zwraca /var/... albo /private/var/... dla tej samej sciezki."""
    return os.path.realpath(u["meta"].get("src_tagow") or u["src"])


def _oceny_plik():
    """Plik z ocenami, ktore narzedzie samo wpisalo do bazy (gwiazdki ulubionych). Po nim odroznia swoja
    ocene od oceny ustawionej recznie w rekordboxie."""
    kc = _cache_katalog()
    return os.path.join(os.path.dirname(kc), "oceny-nadane.json") if kc else None


def _oceny_wczytaj():
    """{sciezka oryginalu: ocena wpisana przez narzedzie} z poprzednich zapisow."""
    p = _oceny_plik()
    if not p:
        return {}
    try:
        with open(p, "r", encoding="utf-8") as fh:
            dane = json.load(fh)
    except (OSError, ValueError):
        return {}
    if not isinstance(dane, dict):
        return {}
    out = {}
    for k, v in dane.items():
        try:
            out[str(k)] = int(v)
        except (TypeError, ValueError):
            continue
    return out


def _oceny_zapisz(dane):
    p = _oceny_plik()
    if not p:
        return
    try:
        os.makedirs(os.path.dirname(p), exist_ok=True)
        tmp = p + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(dane, fh)
        os.replace(tmp, p)
    except OSError:
        pass


def _ocena_ulubionego(gwiazdki):
    """Ocena w wierszu bazy dla ulubionego: gwiazdki z Apple Music bez zmian (4 zostaje 4),
    a samo serduszko bez oceny daje 5 gwiazdek."""
    return gwiazdki if gwiazdki else 5


def _reset_ulubionego(wiersz, nadana):
    """Utwor nie jest juz ulubiony: zdejmuje kolor nadany przez narzedzie. Gwiazdki zdejmuje tylko wtedy,
    gdy to narzedzie je wpisalo (`nadana`) i nikt ich potem nie zmienil - ocena ustawiona recznie
    w rekordboxie zostaje. Zwraca True, gdy gwiazdki zostaly zdjete."""
    wiersz["color"] = 0
    if nadana is not None and nadana == wiersz.get("rating"):
        wiersz["rating"] = 0
        return True
    return False


def pliki_mp3(folder: str) -> List[str]:
    """Zwróć pliki audio (MP3/AAC/WAV/AIFF) z podfolderów (sorted, pominąć metadata)."""
    pliki = []
    for dp, dn, fn in os.walk(folder):
        dn[:] = sorted(d for d in dn if not d.startswith(".") and d != "PIONEER")
        for nazwa in fn:
            pelna = os.path.join(dp, nazwa)
            if (nazwa.lower().endswith(rozszerzenia()) and not nazwa.startswith(".")
                and not os.path.islink(pelna)):
                pliki.append(os.path.relpath(pelna, folder))
    return sorted(pliki)


# ============================================================ Pamiec RAM ---
import threading

SPOOL = {"katalog": None}
BRAMKA = {"obj": None}
MAKS_MIN_UTWORU = 45          # bez opcji dlugich utworow dluzsze pomijamy
MAKS_MIN_DLUGIEGO = 180       # z opcja: sety i miksy do 3 h, analizowane odcinkami (gen_dat.analizuj_dlugi)
DLUGIE = {"on": True}         # ustawiane z opcji w interfejsie (przetworz)
NAPRAWA = {"on": False}       # naprawa tytulow/artystow w bazie na pendrive (naprawa.py), opcja w interfejsie
BAJTOW_NA_PROBKE = 4 * 16     # float32 x ~16 (zmierzony szczyt analizy ~14.7x dlugosci audio)


def _na_wolumenie(root):
    """Czy katalog jest na pendrive (macOS: /Volumes/..., Windows: litera dysku wymiennego)."""
    if sys.platform == "win32":
        import winplat
        return winplat.jest_pendrive(os.path.splitdrive(os.path.abspath(root))[0] + "\\")
    return root.startswith("/Volumes/")


def ram_mb():
    """(calkowity, dostepny) RAM w MB; dostepny = wolny + do odzyskania. Bez zaleznosci zewnetrznych."""
    try:
        if sys.platform == "win32":
            import winplat
            return winplat.ram_mb()
        if sys.platform == "darwin":
            calk = os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES") / 1e6
            out = subprocess.run(["vm_stat"], capture_output=True, text=True, timeout=5).stdout
            m = re.search(r"page size of (\d+) bytes", out)
            ps = int(m.group(1)) if m else 16384
            def stron(nazwa):
                mm = re.search(nazwa + r":\s+(\d+)", out)
                return int(mm.group(1)) if mm else 0
            dost = (stron("Pages free") + stron("Pages inactive") + stron("Pages speculative")
                    + stron("Pages purgeable")) * ps / 1e6
            return calk, dost
        with open("/proc/meminfo") as f:
            t = {l.split(":")[0]: int(l.split()[1]) for l in f if ":" in l}
        return t["MemTotal"] / 1e3, t.get("MemAvailable", t["MemFree"]) / 1e3
    except Exception:  # noqa: BLE001
        return 4096.0, 2048.0


def budzet_ram_mb(procent=None):
    """Ile RAM wolno zajac analizie: ulamek dostepnej pamieci, nie wiecej niz polowa calkowitej."""
    procent = procent if procent is not None else CONFIG.get("performance", {}).get("ram_procent", 35)
    calk, dost = ram_mb()
    return max(300.0, min(dost * procent / 100.0, calk * 0.5))


class BramkaPamieci:
    """Wpuszcza zadania, dopoki suma ich szacunkowej pamieci miesci sie w budzecie."""

    def __init__(self, budzet_bajtow):
        self.budzet = int(budzet_bajtow)
        self.uzyte = 0
        self.szczyt = 0
        self.rownolegle = 0
        self.szczyt_rownolegle = 0
        self.cv = threading.Condition()

    def zajmij(self, bajty):
        with self.cv:
            while self.uzyte > 0 and self.uzyte + bajty > self.budzet:
                self.cv.wait()
            self.uzyte += bajty
            self.rownolegle += 1
            self.szczyt = max(self.szczyt, self.uzyte)
            self.szczyt_rownolegle = max(self.szczyt_rownolegle, self.rownolegle)

    def zwolnij(self, bajty):
        with self.cv:
            self.uzyte -= bajty
            self.rownolegle -= 1
            self.cv.notify_all()


# Staly koszt jednego procesu roboczego: model Beat This! (190 MB) + areny ONNX + bufory numpy/scipy.
# Zmierzony RSS procesu analizujacego jeden utwor: ok. 1150 MB (samo audio to ~60 MB); bez tego kosztu
# bramka pamieci przepuszczala 8 procesow na ~9 GB przy budzecie 8,4 GB (swap, niestabilnosc maszyny).
KOSZT_PROCESU_BAJTOW = 1024 * 1024 * 1024


def szacunek_audio_bajtow(czas_s):
    """Pamiec na same dane audio utworu (bez kosztu procesu): decyduje, czy pojedynczy utwor
    w ogole miesci sie w budzecie."""
    if czas_s > g.DLUGI_PROG_S:  # odcinkami: caly dzwiek (float32) z zapasem + staly szczyt odcinka i kawalka
        return int(czas_s * g.SR * 8) + 1100 * 1024 * 1024  # zmierzone: set 37 min = +1,2 GB
    return int(czas_s * g.SR * BAJTOW_NA_PROBKE) + 20 * 1024 * 1024


def szacunek_bajtow(czas_s):
    """Szacunek pamieci na utwor dla bramki rownoleglosci: audio + staly koszt procesu roboczego."""
    return szacunek_audio_bajtow(czas_s) + KOSZT_PROCESU_BAJTOW


def _limit_dlugosci(nazwa, czas_s):
    maks = MAKS_MIN_DLUGIEGO if DLUGIE["on"] else MAKS_MIN_UTWORU
    if czas_s > maks * 60:
        powod = ("utwór dłuższy niż %d min jest pomijany" % maks) + (
            "" if DLUGIE["on"] else " (włącz opcję długich utworów, by analizować sety do %d min)" % MAKS_MIN_DLUGIEGO)
        raise InvalidMP3Error(nazwa, powod)


# ================================================================ Metadane ---
def _uzupelnij_z_nazw(sciezka, tytul, artysta, album):
    """Brakujace tagi z nazwy pliku ("Wykonawca - Tytul.mp3") i folderu ("Wykonawca - Album 2011").
    Istniejace tagi zostaja bez zmian."""
    tytul, artysta, album = (tytul or "").strip(), (artysta or "").strip(), (album or "").strip()
    rok = 0
    if not artysta:
        z = okladki.z_nazwy_pliku((tytul + ".x") if " - " in tytul else sciezka)
        if z:
            artysta = z[0]
            if not tytul or " - " in tytul:
                tytul = z[1]
    if not album and artysta:
        folder = unicodedata.normalize("NFC", os.path.basename(os.path.dirname(os.path.abspath(sciezka))))
        if " - " in folder:
            fa, fal = (c.strip() for c in folder.split(" - ", 1))
            if okladki._norm(fa) == okladki._norm(artysta) and fal:
                m = re.match(r"^(.*?)[\s\(\[]*((?:19|20)\d\d)[\)\]]?$", fal)
                if m and m.group(1).strip():
                    fal, rok = m.group(1).strip(" -"), int(m.group(2))
                album = fal
    nfc = lambda x: unicodedata.normalize("NFC", x)  # noqa: E731  # macOS zapisuje nazwy plikow w NFD
    return {"tytul": nfc(tytul), "artysta": nfc(artysta), "album": nfc(album), "rok": rok}



def metadane(sciezka: str, tylko_tagi: bool = False) -> Dict[str, any]:
    """Ekstrahuj metadata MP3 (bezpiecznie z timeoutem). tylko_tagi=True: bez walidacji formatu CDJ, dla pliku,
    ktory sami przekodujemy (np. ALAC), bo potrzebne sa tylko tagi, sample rate i czas."""
    try:
        ffmpeg_timeout = CONFIG.get("performance", {}).get("ffmpeg_timeout_sec", 300)
        
        with tempfile.TemporaryDirectory(prefix="cdj-tags-") as temp_dir:
            tagi_path = os.path.join(temp_dir, "tags.ffmeta")
            
            # Uruchom FFmpeg z timeout
            try:
                r = subprocess.run(
                    [FFMPEG, "-hide_banner", "-v", "info", "-i", sciezka,
                     "-map_metadata", "0", "-f", "ffmetadata", tagi_path],
                    capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=ffmpeg_timeout
                )
            except subprocess.TimeoutExpired:
                raise ProcessTimeoutError("FFmpeg", ffmpeg_timeout)
            except FileNotFoundError:
                raise FFmpegError(f"FFmpeg nie znaleziony: {FFMPEG}")
            
            # Czytaj tagi
            try:
                with open(tagi_path, "rb") as f:
                    surowe = f.read()
                try:
                    wyjscie_tagi = surowe.decode("utf-8")
                except UnicodeDecodeError:
                    # tagi WAV/AIFF bywaja zapisane w stronie kodowej systemu (np. polskie znaki w cp1250)
                    wyjscie_tagi = surowe.decode("cp1250", "replace")
            except OSError:
                wyjscie_tagi = ""
            
            tagi = {}
            for linia in wyjscie_tagi.splitlines()[1:]:
                if linia.startswith("["):
                    break
                if linia.startswith(";") or "=" not in linia:
                    continue
                k, v = re.split(r"(?<!\\)=", linia, maxsplit=1) if re.search(r"(?<!\\)=", linia) else (linia, "")
                # format ffmetadata poprzedza znaki = ; # \ ukosnikiem (np. "F\#m", "Track \#1")
                odslon = lambda x: re.sub(r"\\(.)", r"\1", x)
                tagi.setdefault(odslon(k).lower(), odslon(v).strip())
        
        # Parsuj stderr
        i = r.stderr
        m = re.search(r"Duration:\s*(\d+):(\d+):([\d.]+)", i)
        if not m:
            if sciezka.lower().endswith(ROZSZERZENIE_FLAC):
                raise InvalidMP3Error(os.path.basename(sciezka), "ten ffmpeg nie obsługuje FLAC (zbuduj go ponownie: tools/build_ffmpeg.sh)")
            raise InvalidMP3Error(os.path.basename(sciezka), "Nie można odczytać czasu trwania")
        
        dur = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))
        ms = re.search(r"Duration:[^\n]*?start:\s*(-?[\d.]+)", i)
        start_s = float(ms.group(1)) if ms else 0.0
        
        # Parsuj audio info
        linia_audio = next((l for l in i.splitlines() if "Audio:" in l), "")
        kodek = re.search(r"Audio:\s*(\w+)", linia_audio)
        sr = re.search(r"(\d+)\s*Hz", linia_audio)
        br = re.search(r"(\d+)\s*kb/s", linia_audio)
        if not br:
            br = re.search(r"bitrate:\s*(\d+)\s*kb/s", i)
        
        kodek = kodek.group(1) if kodek else ""
        sr = int(sr.group(1)) if sr else 44100
        br = int(br.group(1)) if br else 0
        
        # Walidacja formatu (CDJ-2000: MP3, AAC, WAV, AIFF)
        nazwa_pliku = os.path.basename(sciezka)
        ext = os.path.splitext(nazwa_pliku)[1].lower()
        rodzina = RODZINA_ROZSZERZEN.get(ext)
        if tylko_tagi:
            # tylko tagi, czas i sample rate: bez walidacji formatu CDJ. Konwersja do MP3 320
            # przyjmuje ALAC, FLAC (takze bez opcji FLAC), PCM 32 bit / float i inne kodeki,
            # ktore ffmpeg potrafi odczytac — walidacja CDJ dotyczy pliku DOCELOWEGO, nie zrodla.
            kodek_rodzina, bity = "mp3", 16  # nieistotne: wynik sluzy tylko tagom, sample rate i czasowi
        else:
            if kodek == "alac":
                raise InvalidMP3Error(nazwa_pliku, "ALAC nie jest obsługiwany przez CDJ-2000 (użyj MP3, AAC, WAV lub AIFF)")
            if kodek == "flac" and not (FLAC["on"] or MP3_320["on"]):
                raise InvalidMP3Error(nazwa_pliku, "FLAC gra tylko CDJ-2000 z modem (rafttone.com/cdj2000); włącz opcję FLAC albo użyj MP3, AAC, WAV lub AIFF")
            if kodek == "flac":
                kodek_rodzina = "flac"
                if "stereo" not in linia_audio:
                    raise InvalidMP3Error(nazwa_pliku, "FLAC w modzie CDJ-2000: tylko stereo")
                if re.search(r"\bs32 \(24 bit\)", linia_audio):
                    bity = 24
                elif re.search(r"\bs16\b", linia_audio):
                    bity = 16
                else:
                    raise InvalidMP3Error(nazwa_pliku, "FLAC w modzie CDJ-2000: tylko 16 lub 24 bity")
            elif kodek == "mp3":
                kodek_rodzina, bity = "mp3", 16
            elif kodek == "aac":
                kodek_rodzina, bity = "aac", 16
            elif kodek in KODEKI_PCM:
                kodek_rodzina, bity = "pcm", KODEKI_PCM[kodek]
            elif kodek.startswith("pcm_"):
                raise InvalidMP3Error(nazwa_pliku, f"Format {kodek} nie jest obsługiwany (CDJ-2000: WAV/AIFF 16 lub 24 bity)")
            else:
                raise InvalidMP3Error(nazwa_pliku, f"Format: {kodek} nie jest obsługiwany przez CDJ-2000")
            if rodzina != kodek_rodzina:
                raise InvalidMP3Error(nazwa_pliku, f"Rozszerzenie {ext} nie pasuje do zawartości ({kodek})")
            dozwolone_sr = (44100, 48000, 32000, 22050) if kodek_rodzina == "mp3" else (44100, 48000)
            if sr not in dozwolone_sr:
                raise InvalidMP3Error(
                    nazwa_pliku,
                    f"Sample rate {sr} Hz nie obsługiwany"
                )
        
        # Rozmiar i ID3
        rozmiar = os.path.getsize(sciezka)
        with open(sciezka, "rb") as f:
            glowa = f.read(10)
            id3 = 0
            if glowa[:3] == b"ID3":
                s = glowa[6:10]
                id3 = ((s[0] & 0x7F) << 21) | ((s[1] & 0x7F) << 14) | \
                      ((s[2] & 0x7F) << 7) | (s[3] & 0x7F)
                id3 += 10
            f.seek(max(0, rozmiar - 128))
            id3v1 = 128 if f.read(3) == b"TAG" else 0
        
        # Frame count
        if kodek == "mp3" and br and sr:
            ramki = int((rozmiar - id3 - id3v1) / (144.0 * br * 1000 / sr))
            total_probek = ramki * 1152
        else:
            total_probek = int(round(dur * sr))
        if not br and dur > 0:
            br = int(rozmiar * 8 / dur / 1000)
        
        def liczba(klucz):
            mm = re.match(r"(\d+)", tagi.get(klucz, "") or "")
            return int(mm.group(1)) if mm else 0
        
        ton_tag = tonacja.z_tagu(tagi.get("tkey") or tagi.get("initialkey") or tagi.get("key"))
        uzup = _uzupelnij_z_nazw(sciezka, tagi.get("title"), tagi.get("artist"), tagi.get("album"))
        tytul_b = uzup["tytul"] or os.path.splitext(os.path.basename(sciezka))[0]
        artysta_b = uzup["artysta"] or "Unknown Artist"
        zmiany_naprawy = []
        if NAPRAWA["on"]:  # tylko baza na pendrive; tagi pliku zostaja
            tytul_b, artysta_b, zmiany_naprawy = naprawa.napraw(tytul_b, artysta_b)
        return {
            "naprawa": zmiany_naprawy,
            "tonacja_tag": [ton_tag[0], ton_tag[1]] if ton_tag else None,
            "tytul": tytul_b,
            "artysta": artysta_b,
            "album": uzup["album"] or "Unknown Album",
            "rok": liczba("date") or liczba("year") or uzup["rok"],
            "z_nazwy": [k for k, tag in (("wykonawca", "artist"), ("tytuł", "title"), ("album", "album"))
                        if not tagi.get(tag) and uzup[{"wykonawca": "artysta", "tytuł": "tytul", "album": "album"}[k]]],
            "nr": liczba("track"),
            "gatunek": unicodedata.normalize("NFC", tagi.get("genre", "").strip()),
            "komentarz": unicodedata.normalize("NFC", tagi.get("comment", "").strip()),
            "data_pliku": int(os.path.getmtime(sciezka)),
            "dysk": liczba("disc"),
            "sr": sr,
            "bitrate": br,
            "czas": dur,
            "rozmiar": rozmiar,
            "total_probek": total_probek,
            "bity": bity,
            "typ_pliku": TYP_PLIKU[ext],
            "kodek": kodek,
            # MP3 bez danych gapless (naglowek LAME): ffmpeg niczego nie obcina, a CDJ/rekordbox tak (patrz _analizuj_licz)
            "mp3_bez_gapless": TYP_PLIKU[ext] == 1 and start_s <= 0.0
        }
    
    except (InvalidMP3Error, FFmpegError, PathTooLongError, ProcessTimeoutError):
        raise
    except Exception as e:
        raise InvalidMP3Error(os.path.basename(sciezka), str(e))


# ================================================================ Szablony ---
def szablon_utworu(pdb):
    """Odczytaj template trackowy z PDB."""
    w = pw.Wzorzec(pdb)
    p = w.page(w.chain(0)[-1])
    n, offs = pw.czytaj_wiersze(p)
    gr = sorted(set(offs)) + [struct.unpack("<H", p[30:32])[0]]
    o = offs[0]
    nxt = [b for b in gr if b > o][0]
    return pw.parse_track_row(p[pw.HDR + o:pw.HDR + nxt])


def podglad(y, czasy_audio, wys):
    """Dane do rysowania w oknie: 6 s z siatką beatów i waveformem."""
    sr = g.SR
    seg = y[:int(6 * sr)]
    b, a = butter(4, 150 / (sr / 2), btype="low")
    low = filtfilt(b, a, seg) if len(seg) > 30 else seg
    bins = 600
    w = max(1, len(seg) // bins)
    n = len(seg) // w
    env = np.abs(seg[:n * w]).reshape(n, w).max(axis=1)
    envl = np.abs(low[:n * w]).reshape(n, w).max(axis=1)
    return {
        "env": [round(float(x), 3) for x in env],
        "low": [round(float(x), 3) for x in envl],
        "krok": w / sr,
        "beats": [round(float(t), 4) for t in czasy_audio if 0 <= t < 6.0],
        "pwav": [int(h) for h in wys]
    }


def kopia_zapasowa_pdb(sciezka_pdb, korzen):
    """Kopia samego export.pdb (maly plik) przed dopisaniem nowych utworow."""
    dzis = datetime.datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
    nazwa = re.sub(r'[/\\]', "_", os.path.basename(korzen.rstrip("/")) or "pendrive")
    cel = os.path.join(os.path.expanduser("~"), "Documents", "CDJ-Tool-kopie", f"{nazwa}_{dzis}_baza")
    os.makedirs(cel, exist_ok=True)
    shutil.copy2(sciezka_pdb, os.path.join(cel, "export.pdb"))
    return cel


def kopia_zapasowa(pioneer, korzen, pominiete=None, postep=None):
    """Kopia zapasowa starego folderu PIONEER (w Dokumenty/CDJ-Tool-kopie). Pojedyncze pliki, ktorych nie da sie
    odczytac (np. uszkodzony plik analizy), sa pomijane i dopisywane do listy `pominiete`; przerywa tylko wtedy,
    gdy nie da sie skopiowac samej bazy (export.pdb) albo zapisac kopii na komputerze."""
    dzis = datetime.datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
    nazwa = re.sub(r'[/\\]', "_", os.path.basename(korzen.rstrip("/")) or "pendrive")
    cel = os.path.join(os.path.expanduser("~"), "Documents", "CDJ-Tool-kopie", f"{nazwa}_{dzis}")
    pominiete = pominiete if pominiete is not None else []
    try:
        os.makedirs(cel, exist_ok=True)
    except OSError as e:
        raise CDJError("backup dir failed: %s" % e, code="BACKUP_FAILED", user_message=(
            "Nie mogę utworzyć kopii zapasowej w folderze Dokumenty (%s). Sprawdź wolne miejsce na dysku komputera "
            "i czy aplikacja ma dostęp do folderu Dokumenty (Ustawienia systemowe → Prywatność i ochrona → Pliki "
            "i foldery). Nic nie zostało zmienione na pendrivie." % (e.strerror or e))) from e

    razem = 0
    if postep:
        for _k, _d, pliki_k in os.walk(pioneer):
            razem += sum(1 for f in pliki_k if not f.startswith("._") and f != ".DS_Store")
    licznik = [0]

    def kopiuj(src, dst):
        licznik[0] += 1
        if postep and razem and (licznik[0] % 25 == 0 or licznik[0] == razem):
            postep(licznik[0], razem)
        try:
            return shutil.copy2(src, dst)
        except OSError as e:
            if os.path.basename(src).startswith("._"):
                return dst
            pominiete.append((os.path.relpath(src, pioneer), e.strerror or str(e)))
            return dst

    try:
        shutil.copytree(pioneer, os.path.join(cel, "PIONEER"), ignore=shutil.ignore_patterns("._*", ".DS_Store"),
                        copy_function=kopiuj)
    except (shutil.Error, OSError) as e:
        # copytree zbiera bledy katalogow (np. nieczytelny podfolder); pliki zgubione w ten sposob tez pomijamy
        if isinstance(e, shutil.Error) and e.args and isinstance(e.args[0], list):
            for src, _dst, why in e.args[0][:50]:
                pominiete.append((os.path.relpath(str(src), pioneer), str(why)[:120]))
        else:
            pominiete.append((".", str(e)[:200]))
    baza = os.path.join(cel, "PIONEER", "rekordbox", "export.pdb")
    if os.path.isfile(os.path.join(pioneer, "rekordbox", "export.pdb")) and not os.path.isfile(baza):
        szczeg = "; ".join("%s: %s" % p for p in pominiete[:3])
        raise CDJError(
            "backup failed: %s" % szczeg[:300], code="BACKUP_FAILED",
            user_message=("Nie mogę skopiować bazy (export.pdb) z pendrive'a do kopii zapasowej (%s). Pendrive może "
                          "mieć uszkodzony system plików, np. po wyjęciu bez wysunięcia: napraw go w Narzędziu dyskowym "
                          "(Pierwsza pomoc) i spróbuj ponownie. Uwaga: formatowanie usunęłoby też muzykę zapisaną na tym "
                          "dysku. Nic nie zostało zmienione na pendrivie." % (szczeg[:200] or "nieznany błąd")))
    return cel
    return cel


_T0 = time.time()


def _t():
    """Znacznik czasu od startu zadania (do diagnozy wolnego zapisu)."""
    return "  [+%d s]" % (time.time() - _T0)


# ================================================================ Analiza ---
def _poczatek_dzwieku_ms(y, sr, prog_db=-60.0, okno_s=0.005):
    """Pierwszy moment, w ktorym dzwiek przekracza prog (jak Auto Cue w CDJ, domyslnie -60 dB); ms lub None."""
    import numpy as np
    n = max(1, int(sr * okno_s))
    y = y[: int(sr * 300)]  # poczatek dzwieku szukamy w pierwszych 5 min (bez kopii calego seta)
    ile = len(y) // n
    if ile < 2:
        return None
    rms = np.sqrt(np.mean(np.square(y[: ile * n].reshape(ile, n)), axis=1))
    idx = np.nonzero(rms > 10 ** (prog_db / 20.0))[0]
    return int(idx[0] * n * 1000.0 / sr) if len(idx) else None


def _cue_od_dzwieku(cue, y, g):
    """Glowny CUE (hot A i pamiec 'Start') ustawiony na poczatku dzwieku, tam gdzie sam staje CDJ (Auto Cue):
    inaczej odtwarzacz po zaladowaniu skacze do hot cue, a potem wraca na poczatek dzwieku."""
    if not cue:
        return cue
    ms = _poczatek_dzwieku_ms(y, g.SR)
    if ms is None:
        return cue
    ms += int(round(g.OFFSET_REKORDBOX_S * 1000))
    ms = max(0, ms)
    for klucz in ("hot", "pamiec"):
        lista = cue.get(klucz) or []
        if lista and lista[0][1] == "Start" and ms < lista[0][0]:
            lista[0] = (ms, "Start")
    return cue


# ------------------------------------------------- przekodowanie do WAV ---
# Pliki, ktore zacinaja sie na CDJ (uzytkownik oznacza je w edytorze przyciskiem "Przekoduj"), ida na pendrive jako
# WAV PCM 16 bit: dekodowanie ffmpeg, zapis wlasny (dolaczony ffmpeg nie ma kodera MP3 ani AAC). Oryginal zostaje.
PRZEKODUJ = {"klucze": set()}


def _przekoduj_do_wav(zrodlo, cel, sr):
    import wave
    os.makedirs(os.path.dirname(cel), exist_ok=True)
    tmp = cel + ".cdjpart"
    # Dekodowanie do pliku tymczasowego na komputerze, nie przez potok: dolaczony ffmpeg ma tylko protokol "file"
    # (wyjscie "-" konczy sie bledem), tak samo dekoduje analiza.
    surowe = tempfile.NamedTemporaryFile(prefix="cdj-wav-", suffix=".f32le", delete=False,
                                         dir=SPOOL["katalog"] or None)
    surowe.close()
    ramek = 0
    try:
        r = subprocess.run([FFMPEG, "-v", "error", "-y", "-threads", "1", "-i", zrodlo, "-map", "0:a:0", "-ac", "2",
                            "-ar", str(sr), "-f", "f32le", surowe.name],
                           capture_output=True, timeout=CONFIG.get("performance", {}).get("ffmpeg_timeout_sec", 300))
        if r.returncode != 0 or os.path.getsize(surowe.name) < 8:
            szczegoly = (r.stderr or b"").decode("utf-8", "replace").strip().splitlines()
            raise InvalidMP3Error(os.path.basename(zrodlo), "nie udało się przekodować pliku do WAV"
                                  + (" (%s)" % szczegoly[-1][:160] if szczegoly else ""))
        with open(surowe.name, "rb") as fin, wave.open(tmp, "wb") as w:
            w.setnchannels(2)
            w.setsampwidth(2)
            w.setframerate(sr)
            while True:
                blok = fin.read(8 << 20)  # wielokrotnosc 8 bajtow (ramka stereo float32)
                n = len(blok) - len(blok) % 8
                if n == 0:
                    break
                x = np.frombuffer(blok[:n], dtype="<f4")
                w.writeframes(np.round(np.clip(x, -1.0, 1.0) * 32767.0).astype("<i2").tobytes())
                ramek += n // 8
        if ramek == 0:
            raise InvalidMP3Error(os.path.basename(zrodlo), "nie udało się przekodować pliku do WAV")
        os.replace(tmp, cel)
    except subprocess.TimeoutExpired:
        raise InvalidMP3Error(os.path.basename(zrodlo), "nie udało się przekodować pliku do WAV")
    finally:
        for p_ in (surowe.name, tmp):
            try:
                os.remove(p_)
            except OSError:
                pass


def _filtr_przed_analiza(folder, pliki, filtr):
    """Wstepny filtr kolekcji: data pliku i gatunek (tagi) sprawdzane przed analiza. BPM zostaje po analizie.
    Plik, ktorego tagow nie da sie odczytac, zostaje, zeby analiza zglosila blad tak jak dotad."""
    wynik = []
    for rel in pliki:
        sciezka = _plik_zrodla(folder, rel)
        try:
            data = int(os.path.getmtime(sciezka))
            if filtr.get("data_od") and data < filtr["data_od"]:
                continue
            if filtr.get("data_do") and data > filtr["data_do"]:
                continue
            if filtr.get("gatunek") and not playlisty._tekst_pasuje(
                    filtr.get("gatunek"), metadane(sciezka).get("gatunek", "")):
                continue
        except Exception:  # noqa: BLE001  # nieczytelny plik zostaje dla analizy (zglosi blad)
            pass
        wynik.append(rel)
    return wynik


def _przekoduj_do_mp3(sciezka, nazwa, nazwa_wzgledna):
    """AIFF/WAV/AAC/ALAC/FLAC → MP3 320 kbit/s (plik w pamieci podrecznej na komputerze), z tagami oryginalu.
    Na pendrive idzie maly plik MP3, a analiza liczy sie juz z niego, wiec siatka i cue pasuja do nagrania."""
    stem, ext = os.path.splitext(nazwa)
    try:
        meta = metadane(sciezka)
    except InvalidMP3Error:
        meta = metadane(sciezka, tylko_tagi=True)  # np. ALAC: tagi i sample rate bez walidacji formatu
    _limit_dlugosci(nazwa, meta["czas"])
    cel, swiezy = mp3kod.w_cache(sciezka, FFMPEG, meta["sr"])
    if not swiezy:
        mp3kod.przekoduj(sciezka, cel, meta["sr"], FFMPEG)
    m2 = metadane(cel)
    for k in ("tytul", "artysta", "album", "rok", "nr", "dysk", "tonacja_tag", "z_nazwy", "gatunek",
              "komentarz", "data_pliku"):
        m2[k] = meta.get(k, m2.get(k))  # tagi (m.in. TKEY) i data pliku zawsze z oryginalu
    m2.update(src_tagow=sciezka, przekodowany_mp3=True, przekodowany_mp3_z=ext, przekodowany_rozmiar=meta["rozmiar"])
    return cel, stem + ".mp3", os.path.splitext(nazwa_wzgledna)[0] + ".mp3", m2


def _zrodlo_utworu(folder, root, nazwa_wzgledna, kopiuj_mp3):
    """(sciezka, nazwa, nazwa_wzgledna, meta) pliku do analizy. Opcja MP3 320 zamienia plik na MP3, plik oznaczony
    do przekodowania zastepuje jego kopia WAV (w katalogu tymczasowym; bez kopiowania: obok oryginalu na pendrive)
    z tagami oryginalu."""
    sciezka = _plik_zrodla(folder, nazwa_wzgledna)
    nazwa = os.path.basename(nazwa_wzgledna)
    stem, ext = os.path.splitext(nazwa)
    if MP3_320["on"] and ext.lower() != ".mp3":
        # Utwor oznaczony w edytorze do przekodowania do WAV (bo zacina sie na CDJ) zostaje
        # przekodowany do WAV, a nie do MP3: reczne przekodowanie ma pierwszenstwo przed konwersja.
        do_wav = False
        if PRZEKODUJ["klucze"]:
            try:
                do_wav = edytor.klucz_przekoduj(nazwa, os.path.getsize(sciezka)) in PRZEKODUJ["klucze"]
            except OSError:
                do_wav = False
        if not do_wav:
            return _przekoduj_do_mp3(sciezka, nazwa, nazwa_wzgledna)
    meta = metadane(sciezka)
    if (not PRZEKODUJ["klucze"] or ext.lower() == ".wav"
            or edytor.klucz_przekoduj(nazwa, meta["rozmiar"]) not in PRZEKODUJ["klucze"]):
        return sciezka, nazwa, nazwa_wzgledna, meta
    _limit_dlugosci(nazwa, meta["czas"])
    if kopiuj_mp3:
        cel = os.path.join(SPOOL["katalog"] or tempfile.gettempdir(), "przekodowane",
                           "%08x" % (zlib.crc32(sciezka.encode("utf-8")) & 0xFFFFFFFF), stem + ".wav")
    else:
        cel = os.path.splitext(sciezka)[0] + ".wav"
    swiezy = (os.path.isfile(cel) and os.path.getsize(cel) > 44
              and os.path.getmtime(cel) >= os.path.getmtime(sciezka))
    if not swiezy:
        _przekoduj_do_wav(sciezka, cel, meta["sr"] if meta["sr"] in (44100, 48000) else 44100)
    m2 = metadane(cel)
    for k in ("tytul", "artysta", "album", "rok", "nr", "dysk", "tonacja_tag", "z_nazwy"):
        m2[k] = meta[k]
    m2.update(src_tagow=sciezka, przekodowany_z=ext, przekodowany_rozmiar=meta["rozmiar"],
              przekodowany_przes=_przes_na_wav(meta))
    return cel, stem + ".wav", os.path.splitext(nazwa_wzgledna)[0] + ".wav", m2


def _przesun_korekte(kor, d):
    """Poprawka z edytora zrobiona dla oryginalu, przeniesiona na os czasu jego kopii WAV."""
    return {"beaty": [[b[0] + d, b[1], b[2]] for b in kor["beaty"]],
            "hot": [[n, int(round(ms + d * 1000))] for n, ms in kor.get("hot", [])],
            "pamiec": [int(round(ms + d * 1000)) for ms in kor.get("pamiec", [])]}


def _korekta_oryginalu(korekty, utwor, um):
    """Poprawka z edytora zrobiona dla oryginalu (przed konwersja), przeniesiona na os czasu pliku, ktory idzie
    na pendrive. Poprawka jest w osi czasu oryginalu; plik na pendrive moze miec inna os (MP3: dekoder CDJ)."""
    if not korekty:
        return None
    if um.get("przekodowany_z"):  # kopia WAV: os czasu WAV jest osia ffmpeg
        kor = korekty.get(edytor.klucz_korekty(
            os.path.splitext(utwor["pend"])[0] + um["przekodowany_z"], um["przekodowany_rozmiar"]))
        return _przesun_korekte(kor, um.get("przekodowany_przes", 0.0)) if kor else None
    if um.get("przekodowany_mp3"):  # MP3 320: analiza liczy sie z MP3, ktory dostaje przesuniecie dekodera CDJ
        kor = korekty.get(edytor.klucz_korekty(
            os.path.splitext(utwor["pend"])[0] + um["przekodowany_mp3_z"], um["przekodowany_rozmiar"]))
        return _przesun_korekte(kor, _przesun_import(utwor)) if kor else None
    return None


def _analizuj_jeden(folder, root, nr, nazwa_wzgledna, kopiuj_mp3, dzis, nazwa_folderu=None):
    """Analizuje pojedynczy utwór; uruchamiany równolegle w wątku roboczym."""
    sciezka = _plik_zrodla(folder, nazwa_wzgledna)
    nazwa = os.path.basename(nazwa_wzgledna)
    try:
        sciezka, nazwa, nazwa_wzgledna, meta = _zrodlo_utworu(folder, root, nazwa_wzgledna, kopiuj_mp3)
        _limit_dlugosci(nazwa, meta["czas"])
        bramka = BRAMKA["obj"]
        szac = szacunek_bajtow(meta["czas"])
        # odrzucenie za dlugiego utworu patrzy tylko na audio: staly koszt procesu
        # (model + areny ONNX) nie rosnie z dlugoscia utworu i nie moze go odrzucic
        if bramka is not None and szacunek_audio_bajtow(meta["czas"]) > bramka.budzet * 0.9:
            raise InvalidMP3Error(nazwa, "za długi dla dostępnej pamięci RAM (zwolnij pamięć lub skróć utwór)")
        if bramka is not None:
            bramka.zajmij(szac)
        try:
            return _analizuj_zajety(sciezka, nazwa, nazwa_wzgledna, meta, root, nr, kopiuj_mp3, dzis, nazwa_folderu)
        finally:
            if bramka is not None:
                bramka.zwolnij(szac)
    except CDJError:
        raise
    except Exception as e:
        raise InvalidMP3Error(nazwa, str(e))


def _init_proces(spool):
    """Inicjalizacja procesu roboczego analizy (osobny proces zamiast watku: omija blokade GIL)."""
    # Kazdy proces liczy jeden utwor naraz — ONNX nie potrzebuje wielowatkowosci wewnetrznej
    os.environ["CDJ_BT_WATKI"] = "1"
    os.environ["CDJ_BT_PAR"] = "1"
    # Ogranicz watki wewnetrzne numpy/scipy/ONNX do 1: wiele procesow rownoleglych jest lepsze niz
    # jeden proces wielowatkowy z GIL-em
    os.environ.setdefault("OMP_NUM_THREADS", "1")
    os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")
    os.environ.setdefault("MKL_NUM_THREADS", "1")
    os.environ.setdefault("NUMEXPR_NUM_THREADS", "1")
    SPOOL["katalog"] = spool
    BRAMKA["obj"] = None


def _zadanie_proc(sciezka, nazwa, nazwa_wzgledna, meta, root, nr, kopiuj_mp3, dzis, nazwa_folderu):
    """Uruchamiane w procesie roboczym; zwraca krotke (zawsze serializowalna), bez wyjatkow wlasnych."""
    try:
        u, ev = _analizuj_zajety(sciezka, nazwa, nazwa_wzgledna, meta, root, nr, kopiuj_mp3, dzis, nazwa_folderu)
        return ("ok", u, ev)
    except CDJError as e:
        return ("blad", e.user_message, e.code)
    except Exception as e:  # noqa: BLE001
        return ("blad", str(e) or e.__class__.__name__, None)
    finally:
        _oddaj_pamiec()


def _oddaj_pamiec():
    """Po kazdym utworze proces roboczy oddaje systemowi zwolniona pamiec. Bez tego kazdy z kilku procesow
    trzymal ok. 0,8-1 GB po najwiekszym utworze i na Macu z 16 GB system zaczynal uzywac pliku wymiany
    (zmierzone 2026-11-08: 7 procesow, 6 GB wymiany, 25% czasu procesora na obsluge pamieci)."""
    import gc
    gc.collect()
    if sys.platform == "darwin":
        try:
            import ctypes
            libc = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
            libc.malloc_zone_pressure_relief.restype = ctypes.c_size_t
            libc.malloc_zone_pressure_relief(None, ctypes.c_size_t(0))
        except Exception:  # noqa: BLE001
            pass
    elif sys.platform.startswith("linux"):
        try:
            import ctypes
            ctypes.CDLL("libc.so.6").malloc_trim(0)
        except Exception:  # noqa: BLE001
            pass


def _analizuj_jeden_proc(pula_proc, folder, root, nr, nazwa_wzgledna, kopiuj_mp3, dzis, nazwa_folderu=None):
    """Jak _analizuj_jeden, ale obliczenia ida do puli procesow; pamiec nadal pilnuje bramka w procesie glownym."""
    sciezka = _plik_zrodla(folder, nazwa_wzgledna)
    nazwa = os.path.basename(nazwa_wzgledna)
    try:
        sciezka, nazwa, nazwa_wzgledna, meta = _zrodlo_utworu(folder, root, nazwa_wzgledna, kopiuj_mp3)
        _limit_dlugosci(nazwa, meta["czas"])
        bramka = BRAMKA["obj"]
        szac = szacunek_bajtow(meta["czas"])
        # odrzucenie za dlugiego utworu patrzy tylko na audio: staly koszt procesu
        # (model + areny ONNX) nie rosnie z dlugoscia utworu i nie moze go odrzucic
        if bramka is not None and szacunek_audio_bajtow(meta["czas"]) > bramka.budzet * 0.9:
            raise InvalidMP3Error(nazwa, "za długi dla dostępnej pamięci RAM (zwolnij pamięć lub skróć utwór)")
        if bramka is not None:
            bramka.zajmij(szac)
        try:
            try:
                wynik = pula_proc.submit(_zadanie_proc, sciezka, nazwa, nazwa_wzgledna, meta, root, nr,
                                         kopiuj_mp3, dzis, nazwa_folderu).result()
            except concurrent.futures.process.BrokenProcessPool:
                # pula procesow padla (np. brak pamieci): ten utwor liczymy zwyklym watkiem
                return _analizuj_zajety(sciezka, nazwa, nazwa_wzgledna, meta, root, nr, kopiuj_mp3, dzis, nazwa_folderu)
            if wynik[0] == "ok":
                return wynik[1], wynik[2]
            raise CDJError(wynik[1], user_message=wynik[1], code=wynik[2])
        finally:
            if bramka is not None:
                bramka.zwolnij(szac)
    except CDJError:
        raise
    except Exception as e:
        raise InvalidMP3Error(nazwa, str(e))


# ------------------------------------------------- pamiec podreczna analiz ---
# Utwor juz przeanalizowany (ten sam plik: sciezka, rozmiar, data zmiany; ta sama wersja analizy) nie jest liczony
# drugi raz: gotowe DAT/EXT ida z dysku, podmieniana jest tylko sciezka na pendrive (tag PPTH).
# Podnies, gdy zmienia sie cos w silniku, co wplywa na wynik analizy poza funkcjami hashowanymi w _cache_wersja
# (np. metadane: wykrywanie MP3 bez naglowka LAME, ktore przycina poczatek dzwieku).
WERSJA_ANALIZY_SILNIKA = 1
_CACHE = {"katalog": None, "wersja": None}
# Dwa osobne limity (wczesniej jeden wspolny 2 GB): wpisy analiz to ok. 31 KB, przekonwertowane MP3 to
# ok. 10 MB — przy wspolnym limicie jeden MP3 wypychal ~300 wpisow analiz. CDJ_CACHE_MB zostaje jako
# rezerwowa wartosc dla obu, gdy zmienne osobne nie sa ustawione.
CACHE_MAKS_ANALIZY_BAJTOW = int(os.environ.get("CDJ_CACHE_ANALIZY_MB",
                                              os.environ.get("CDJ_CACHE_MB", "512"))) * 1024 * 1024
CACHE_MAKS_MP3_BAJTOW = int(os.environ.get("CDJ_CACHE_MP3_MB",
                                          os.environ.get("CDJ_CACHE_MB", "2048"))) * 1024 * 1024
CACHE_MAKS_BAJTOW = CACHE_MAKS_MP3_BAJTOW  # zgodnosc wsteczna (stara nazwa = limit MP3)


def _cache_katalog():
    if os.environ.get("CDJ_CACHE", "1") == "0":
        return None
    if _CACHE["katalog"] is None:
        if sys.platform == "win32":
            baza = os.path.join(os.environ.get("LOCALAPPDATA") or os.path.expanduser("~"), "CDJ-Tool", "cache")
        else:
            baza = os.path.expanduser("~/Library/Caches/CDJ-Tool")
        kat = os.path.join(baza, "analizy")
        try:
            os.makedirs(kat, exist_ok=True)
        except OSError:
            return None
        _CACHE["katalog"] = kat
    return _CACHE["katalog"]


def _zrodlo_funkcji(fn):
    """Znormalizowane zrodlo funkcji do hasha wersji: bez komentarzy i docstringow.
    Zmiana komentarza albo docstringu nie zmienia wyniku analizy, wiec nie moze uniewaznic cache.
    Zwraca None, gdy zrodla nie da sie odczytac."""
    import ast
    import inspect
    try:
        zrodlo = inspect.getsource(fn)
    except (OSError, TypeError):
        return None
    try:
        drzewo = ast.parse(zrodlo)
    except SyntaxError:
        return zrodlo
    for wezel in ast.walk(drzewo):
        if isinstance(wezel, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Module)):
            if (wezel.body and isinstance(wezel.body[0], ast.Expr)
                    and isinstance(wezel.body[0].value, ast.Constant)
                    and isinstance(wezel.body[0].value.value, str)):
                del wezel.body[0]
    return ast.dump(drzewo, include_attributes=False)


# Funkcje, ktore licza zapamietywany wynik analizy (siatka, BPM, tonalnosc, cue, waveformy, DAT/EXT).
# Wersja cache zalezy TYLKO od nich: zmiana komentarza w pliku, stalej formatu albo _ms_calk (plafon
# 32-bitowy czasu beatu — format, nie obliczenie) nie uniewaznia analiz. Gdy funkcji brakuje
# (refaktoryzacja), _cache_wersja wraca do hasha calych plikow — bezpiecznie, choc zgrubnie.
_FUNKCJE_ANALIZY = (
    ("gen_dat", ("wczytaj", "_licz_bledy_dekodowania", "_bledy_w_ogonie", "_srednia_ruchoma",
                "_analizuj_wstepna", "_obwiednia_kicka", "_cache", "_profil", "_zlozony_profil",
                "_kick120", "_poczatek_kicka", "analizuj", "analizuj_dlugi", "beaty_sieci_dlugie",
                "_polowa_tempa", "_takt_z_sieci", "_glosowanie_sieci", "_skupienie_beatow",
                "wykryj_takt", "siatka_ms", "siatka_dynamiczna", "zmienne_tempo", "_trafienia",
                "_sily_basu", "_oceniacz", "_najlepszy_podzial", "_fragmenty_stale", "_te_same_tempo",
                "_prosta_beatow", "_zgodnosc_prostej", "_Siatka", "_bpm100_beatow",
                "tag_pqt2", "tag_pqtz", "tag_pwav", "tag_pwv2", "_okna_150", "_rms_okien", "tag_pwv3",
                "_cechy_koloru", "tag_pwv5", "tag_pwv4", "_pcpt", "tag_pcob", "_pcp2", "tag_pco2",
                "tagi_anlz", "hot_z_pliku", "listy_cue", "trzy_pasma", "tag_pwv7", "tag_pwv6",
                "tag_pwvc", "zbuduj_2ex", "zbuduj_ext", "zbuduj_dat")),
    ("cue", ("_energie_taktow", "wyznacz", "_uzupelnij_hot", "_wyznacz")),
    ("takt", ("_pasma", "cechy", "glosy", "wykryj_takt", "start_bitu")),
    ("beatthis", ("spektrogram", "_wybierz_okna", "_logity", "_szczyty", "analizuj")),
    ("tonacja", ("_macierz_chroma", "chroma", "_korelacja", "tonacja_z_chroma", "wykryj")),
    ("silnik", ("_analizuj_licz", "_cue_od_dzwieku", "_poczatek_dzwieku_ms", "podglad",
                "_wyczysc_nieskonczone")),
)


def _hash_funkcji(h, nazwa_modulu, nazwy):
    """Dopisz do hasha znormalizowane zrodla funkcji; False, gdy ktorejs brakuje."""
    import importlib
    try:
        modul = importlib.import_module(nazwa_modulu)
    except ImportError:
        return False
    for nazwa in nazwy:
        fn = getattr(modul, nazwa, None)
        if fn is None:
            return False
        zrodlo = _zrodlo_funkcji(fn)
        if zrodlo is None:
            return False
        h.update(nazwa_modulu.encode("utf-8"))
        h.update(b"|")
        h.update(nazwa.encode("utf-8"))
        h.update(b"\0")
        h.update(zrodlo.encode("utf-8"))
        h.update(b"\0")
    return True


def _cache_wersja():
    """Skrot kodu analizy: zmienia sie tylko, gdy zmienia sie obliczenie wyniku.
    Hashowane sa znormalizowane (bez komentarzy i docstringow) zrodla funkcji z _FUNKCJE_ANALIZY
    oraz parametry audio/analizy z config.json — nie cale pliki. WERSJA_ANALIZY_SILNIKA to reczny
    wylacznik globalny (np. zmiana w metadane, ktora wplywa na wynik)."""
    if _CACHE["wersja"] is None:
        import hashlib
        h = hashlib.sha1()
        h.update(("wersja-analizy-%d" % WERSJA_ANALIZY_SILNIKA).encode())
        ok = all(_hash_funkcji(h, modul, nazwy) for modul, nazwy in _FUNKCJE_ANALIZY)
        if not ok:
            # bezpieczenstwo: brakujaca funkcja po refaktoryzacji -> hash calych plikow, jak dawniej
            tu = os.path.dirname(os.path.abspath(__file__))
            for plik in ("gen_dat.py", "cue.py", "takt.py", "beatthis.py", "tonacja.py", "config.json"):
                try:
                    with open(os.path.join(tu, plik), "rb") as fh:
                        h.update(fh.read())
                except OSError:
                    pass
        # config.json: tylko parametry wplywajace na wynik (audio, analysis); performance/limits nie
        try:
            import json
            h.update(json.dumps({"audio": g.CONFIG.get("audio", {}),
                                 "analysis": g.CONFIG.get("analysis", {})},
                                sort_keys=True).encode("utf-8"))
        except Exception:  # noqa: BLE001
            pass
        _CACHE["wersja"] = h.hexdigest()[:16]
    return _CACHE["wersja"]


def _klucz_konwersji(meta):
    """Opis konwersji wplywajacy na wynik analizy (czesc klucza cache). Bez konwersji: 'org'.
    MP3: bitrate, wersja polecenia kodowania i id ffmpeg; WAV: format zrodlowy i czestotliwosc."""
    if not meta:
        return "org"
    if meta.get("przekodowany_mp3"):
        try:
            return "mp3|%s|%d|%s" % (mp3kod.BITRATE, mp3kod.WERSJA, mp3kod._id_ffmpeg(FFMPEG))
        except Exception:  # noqa: BLE001
            return "mp3|%s|%d|" % (mp3kod.BITRATE, mp3kod.WERSJA)
    if meta.get("przekodowany_z"):
        return "wav|%s|%s" % (meta.get("przekodowany_z"), meta.get("sr", ""))
    return "org"


def _cache_klucz(sciezka, meta=None):
    """Klucz wpisu analizy: plik ZRODLOWY (sciezka, rozmiar, data zmiany) + opis konwersji + wersja.
    Klucz nie zalezy od mtime przekonwertowanego MP3: po jego usunieciu z pamieci i ponownej konwersji
    (ten sam plik, ten sam ffmpeg) analiza jest nadal w pamieci — MP3 jest bit-identyczny.
    Stare wpisy (klucz na pliku przekonwertowanym) nie beda znalezione: jedna re-analiza po aktualizacji."""
    import hashlib
    zrodlo = (meta or {}).get("src_tagow") or sciezka
    st = os.stat(zrodlo)
    txt = "%s|%d|%d|%s|%s" % (os.path.realpath(zrodlo), st.st_size, st.st_mtime_ns,
                             _klucz_konwersji(meta), _cache_wersja())
    return hashlib.sha1(txt.encode("utf-8", "surrogateescape")).hexdigest()


def _zgodny_mp3(info, sciezka, meta):
    """Czy wpis analizy pasuje do obecnej konfiguracji konwersji MP3? Wpisy sprzed tej zmiany
    (bez mp3_klucz) sa uznawane za zgodne — klucz analizy i tak je odrzuca po migracji."""
    if not (meta or {}).get("przekodowany_mp3"):
        return True
    zapisany = (info or {}).get("mp3_klucz")
    if not zapisany:
        return True
    try:
        return zapisany == mp3kod._klucz((meta.get("src_tagow") or sciezka), meta["sr"], FFMPEG)
    except Exception:  # noqa: BLE001
        return True


def _podmien_ppth(dane, pend):
    """Podmienia sciezke w tagu PPTH (pierwszy tag po naglowku PMAI) i poprawia dlugosc pliku."""
    dl_nagl = struct.unpack(">I", dane[4:8])[0]
    assert dane[dl_nagl:dl_nagl + 4] == b"PPTH"
    dl_tagu = struct.unpack(">I", dane[dl_nagl + 8:dl_nagl + 12])[0]
    raw = (pend + "\x00").encode("utf-16-be")
    ppth = b"PPTH" + struct.pack(">III", 16, 16 + len(raw), len(raw)) + raw
    calosc = dane[:dl_nagl] + ppth + dane[dl_nagl + dl_tagu:]
    return calosc[:8] + struct.pack(">I", len(calosc)) + calosc[12:]


def _cache_czytaj(klucz):
    kat = _cache_katalog()
    if not kat:
        return None
    plik = os.path.join(kat, klucz + ".bin")
    try:
        with open(plik, "rb") as fh:
            surowe = fh.read()
        n = struct.unpack(">I", surowe[:4])[0]
        info = json.loads(surowe[4:4 + n].decode("utf-8"))
        reszta = zlib.decompress(surowe[4 + n:])
        dl_dat = info["dat_len"]
        dl_ext = info.get("ext_len", len(reszta) - dl_dat)
        dat, ext, ex2 = reszta[:dl_dat], reszta[dl_dat:dl_dat + dl_ext], reszta[dl_dat + dl_ext:]
        os.utime(plik, None)  # LRU: swiezo uzyty wpis
        return info, dat, ext, ex2
    except (OSError, ValueError, KeyError, zlib.error, struct.error):
        return None


def _cache_zapisz(klucz, info, dat, ext, ex2=b""):
    kat = _cache_katalog()
    if not kat:
        return
    try:
        info = dict(info, dat_len=len(dat), ext_len=len(ext))
        js = json.dumps(info).encode("utf-8")
        tmp = os.path.join(kat, klucz + ".tmp%d" % threading.get_ident())
        with open(tmp, "wb") as fh:
            fh.write(struct.pack(">I", len(js)) + js + zlib.compress(dat + ext + ex2, 6))
        os.replace(tmp, os.path.join(kat, klucz + ".bin"))
    except OSError:
        pass


def _cache_przytnij(od_czasu=None):
    """Trzyma kazdy katalog pamieci w swoim limicie (analizy: CDJ_CACHE_ANALIZY_MB, domyslnie 512 MB;
    MP3: CDJ_CACHE_MP3_MB, domyslnie 2048 MB), usuwajac najdawniej uzywane wpisy.
    Plikow zapisanych po od_czasu (poczatek biezacego eksportu) nigdy nie usuwamy: eksport wciaz
    ich potrzebuje (wczesniej chronila je tylko 120-sekundowa gwardia, a eksport trwa godziny)."""
    katy = ((_cache_katalog(), CACHE_MAKS_ANALIZY_BAJTOW), (mp3kod.katalog(), CACHE_MAKS_MP3_BAJTOW))
    for kat, limit in katy:
        if not kat:
            continue
        try:
            wpisy = []
            for e in os.scandir(kat):
                if e.is_file():
                    st = e.stat()
                    wpisy.append((st.st_mtime, st.st_size, e.path))
            suma = sum(w[1] for w in wpisy)
            swieze = time.time() - 120  # plik zapisany przed chwila moze byc jeszcze w uzyciu: nie ruszamy go
            for mtime, rozm, sc in sorted(wpisy):
                if suma <= limit:
                    break
                if mtime > swieze:
                    continue
                if od_czasu is not None and mtime > od_czasu:
                    continue  # plik z biezacego eksportu: nie ruszamy go
                try:
                    os.remove(sc)
                    suma -= rozm
                except OSError:
                    pass
        except OSError:
            pass


def devsetting_waveform(bajty, tryb=4):
    """DEVSETTING.DAT z trybem wyswietlania waveformu: 4 = trzy pasma (domyslnie), 3 = niebieski.

    Bajt trybu lezy pod 0x72; pod 0x88 jest suma CRC16/XMODEM (wielomian 0x1021, start 0) z bajtow
    0x68..0x87, wiec po zmianie trzeba ja policzyc od nowa. Wartosci sprawdzone na plikach rekordboxa:
    7.3.0 z trzema pasmami (0x7222) i CDJ-3000 z niebieskim waveformem (0x0b6a).
    """
    b = bytearray(bajty)
    if len(b) < 0x8A:
        return bytes(b)
    b[0x72] = tryb & 0xFF
    crc = 0
    for x in b[0x68:0x88]:
        crc ^= x << 8
        for _ in range(8):
            crc = ((crc << 1) ^ 0x1021) & 0xFFFF if crc & 0x8000 else (crc << 1) & 0xFFFF
    b[0x88:0x8A] = crc.to_bytes(2, "little")
    return bytes(b)


def _bajty_pliku(plik, bajty):
    """Zawartosc pliku tymczasowego albo gotowe bajty (analiza moze byc na dysku albo w pamieci)."""
    if plik:
        with open(plik, "rb") as fh:
            return fh.read()
    return bajty or b""


# --------------------------------------------------- co jest juz na pendrive --
# Sumy kontrolne plikow analizy ostatniego zapisu, osobno dla kazdego pendrive'a. Pozwalaja pominac zapis plikow,
# ktore sie nie zmienily (analiza z pamieci daje te same bajty), zamiast nadpisywac setki megabajtow na nosniku.
def _manifest_plik(root):
    kc = _cache_katalog()
    if not kc:
        return None
    kat = os.path.join(os.path.dirname(kc), "zapis")
    try:
        os.makedirs(kat, exist_ok=True)
    except OSError:
        return None
    nazwa = hashlib.sha1(("v1|" + os.path.realpath(root)).encode("utf-8", "surrogateescape")).hexdigest()[:20]
    return os.path.join(kat, nazwa + ".json")


def _manifest_wczytaj(root):
    p = _manifest_plik(root)
    if not p:
        return {}
    try:
        with open(p, encoding="utf-8") as fh:
            d = json.load(fh)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _manifest_zapisz(root, dane):
    p = _manifest_plik(root)
    if not p:
        return
    try:
        tmp = p + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(dane, fh, separators=(",", ":"))
        os.replace(tmp, p)
    except OSError:
        pass


# ------------------------------------------- wyniki analizy zapisane na pendrive ---
# Pamiec podreczna komputera (~/Library/Caches) bywa czyszczona przez macOS (malo miejsca, programy
# czyszczace), a wtedy cala biblioteka jest liczona od nowa. Ten sam wynik lezy jednak na pendrivie,
# obok utworu (pliki ANLZ). PIONEER/CDJTool/analizy.json to maly indeks (ok. 0,4 KB na utwor):
# sciezka utworu na pendrive -> odcisk pliku zrodlowego (ten sam, co klucz pamieci podrecznej),
# katalog analizy na nosniku i wynik (BPM, siatka, tonacja). Utwor z pasujacym wpisem idzie z nosnika:
# bez dekodowania, bez sieci i bez liczenia.
PENDRIVE_INDEKS = {"wersja": 1, "root": None, "dane": None, "nowe": {}}


def _indeks_plik(root):
    return os.path.join(root, "PIONEER", "CDJTool", "analizy.json") if root else None


def _indeks_wczytaj(root):
    """Wpisy indeksu z nosnika ({sciezka na pendrive: wpis}); pusty slownik, gdy indeksu nie ma."""
    if PENDRIVE_INDEKS["root"] != root:
        PENDRIVE_INDEKS["root"], PENDRIVE_INDEKS["dane"], PENDRIVE_INDEKS["nowe"] = root, None, {}
    if PENDRIVE_INDEKS["dane"] is None:
        dane = {}
        try:
            with open(_indeks_plik(root), encoding="utf-8") as fh:
                d = json.load(fh)
            if (isinstance(d, dict) and d.get("wersja") == PENDRIVE_INDEKS["wersja"]
                    and isinstance(d.get("utwory"), dict)):
                dane = d["utwory"]
        except (OSError, ValueError, TypeError):
            dane = {}
        PENDRIVE_INDEKS["dane"] = dane
    return PENDRIVE_INDEKS["dane"]


def _zapamietaj_pendrive(root, pend, klucz, info):
    """Wpis do indeksu na nosniku (sam plik powstaje po analizie, raz na zapis)."""
    if not (root and pend and klucz and info):
        return
    if PENDRIVE_INDEKS["root"] is None:
        PENDRIVE_INDEKS["root"] = root
    if PENDRIVE_INDEKS["root"] == root:
        PENDRIVE_INDEKS["nowe"][pend] = {"k": klucz, "info": info}


def _indeks_zapisz(root, utwory):
    """Indeks na nosniku: tylko utwory z tego zapisu (wpisy usunietych utworow nie rosna)."""
    plik = _indeks_plik(root)
    if not plik:
        return
    nowe = PENDRIVE_INDEKS["nowe"]
    dane = {}
    for u in utwory:
        w = nowe.get(u["pend"])
        if w:
            dane[u["pend"]] = {"k": w["k"], "a": u["analiza"], "info": w["info"]}
    if not dane:
        return
    try:
        os.makedirs(os.path.dirname(plik), exist_ok=True)
        tmp = plik + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({"wersja": PENDRIVE_INDEKS["wersja"], "utwory": dane}, fh,
                      separators=(",", ":"), ensure_ascii=False)
        os.replace(tmp, plik)
    except OSError:
        pass


def _pend_utworu(sciezka, nazwa, nazwa_wzgledna, meta, root, kopiuj_mp3, nazwa_folderu):
    """Sciezka utworu na pendrive: ta sama przy analizie i przy odczycie wynikow z nosnika."""
    if kopiuj_mp3:
        # sciezka moze wskazywac plik z pamieci podrecznej albo kopie robocza: do wykrywania
        # kolizji nazw (44 znaki) liczy sie folder ORYGINALU (meta["src_tagow"])
        zrodlo_org = meta.get("src_tagow") or sciezka
        return (sciezka_wg_folderow(nazwa_folderu, nazwa_wzgledna, zrodlo_org) if nazwa_folderu
                else sciezka_na_pendrive(meta, nazwa, zrodlo_org))
    return "/" + os.path.relpath(sciezka, root).replace(os.sep, "/")


def _z_pendrive(root, klucz, sciezka, nazwa, nazwa_wzgledna, meta, nr, kopiuj_mp3, nazwa_folderu):
    """Utwor przeanalizowany przy poprzednim zapisie na ten pendrive: bierze gotowe pliki z nosnika.

    Wpis pasuje tylko wtedy, gdy odcisk pliku zrodlowego (sciezka, rozmiar, data zmiany, konwersja,
    wersja analizy) jest ten sam co przy zapisie. Inny plik, inna konwersja albo nowa wersja analizy
    znacza analize od nowa.
    """
    dane = _indeks_wczytaj(root)
    if not dane or not klucz:
        return None
    pend = _pend_utworu(sciezka, nazwa, nazwa_wzgledna, meta, root, kopiuj_mp3, nazwa_folderu)
    wpis = dane.get(pend)
    if not isinstance(wpis, dict) or wpis.get("k") != klucz or not wpis.get("a"):
        return None
    baza = os.path.splitext(os.path.join(root, str(wpis["a"]).lstrip("/")))[0]
    try:
        with open(baza + ".DAT", "rb") as fh:
            dat = fh.read()
        with open(baza + ".EXT", "rb") as fh:
            ext = fh.read()
    except OSError:
        return None
    if not dat.startswith(b"PMAI") or not ext.startswith(b"PMAI"):
        return None
    try:
        with open(baza + ".2EX", "rb") as fh:
            ex2 = fh.read()
    except OSError:
        ex2 = b""
    info = dict(wpis.get("info") or {})
    info["pend"] = pend
    info.setdefault("bpm", 0.0)
    info.setdefault("confidence", 0.0)
    info.setdefault("reliable", False)
    info.setdefault("pierwszy_ms", 0)
    info.setdefault("beatow", 0)
    info.setdefault("czas", int(meta.get("czas") or 0))
    return _z_cache((info, dat, ext, ex2), sciezka, nazwa, nazwa_wzgledna, meta, root, nr,
                    kopiuj_mp3, nazwa_folderu, klucz=klucz, z_pendrive=True)


def _analizuj_zajety(sciezka, nazwa, nazwa_wzgledna, meta, root, nr, kopiuj_mp3, dzis, nazwa_folderu=None):
    """Analiza z pamiecia podreczna: trafienie = bez dekodowania i bez sieci."""
    try:
        klucz = _cache_klucz(sciezka, meta)
    except OSError:
        klucz = None
    if klucz:
        traf = _cache_czytaj(klucz)
        if traf is not None and not _zgodny_mp3(traf[0], sciezka, meta):
            traf = None  # konfiguracja konwersji zmienila sie od zapisania wpisu: liczymy od nowa
        if traf is not None:
            try:
                return _z_cache(traf, sciezka, nazwa, nazwa_wzgledna, meta, root, nr, kopiuj_mp3,
                                nazwa_folderu, klucz=klucz)
            except Exception:  # noqa: BLE001  # uszkodzony wpis: liczymy od nowa
                pass
        try:  # brak wpisu na komputerze (np. czyszczenie pamieci podrecznej): wynik moze byc na pendrivie
            z_nosnika = _z_pendrive(root, klucz, sciezka, nazwa, nazwa_wzgledna, meta, nr,
                                    kopiuj_mp3, nazwa_folderu)
        except Exception:  # noqa: BLE001
            z_nosnika = None
        if z_nosnika is not None:
            return z_nosnika
    u, ev = _analizuj_licz(sciezka, nazwa, nazwa_wzgledna, meta, root, nr, kopiuj_mp3, dzis, nazwa_folderu)
    if klucz:
        try:
            dat, ext = _czytaj_analize(u)
            ex2 = _czytaj_2ex(u)
            info = {"pend": u["pend"], "bpm": u["bpm"], "confidence": u["confidence"], "reliable": u["reliable"],
                    "pierwszy_ms": ev["pierwszy_ms"], "beatow": ev["beatow"], "czas": ev["czas"],
                    "podglad": ev.get("podglad"), "tonacja": u.get("tonacja_analiza"), "dlugi": ev.get("dlugi"),
                    "zmienne": ev.get("zmienne"), "uszkodzony": ev.get("uszkodzony"),
                    "niekonczone": ev.get("niekonczone")}
            if meta.get("przekodowany_mp3"):
                # klucz MP3 do weryfikacji spojnosci przy odczycie (czy konwersja sie nie zmienila)
                try:
                    info["mp3_klucz"] = mp3kod._klucz((meta.get("src_tagow") or sciezka), meta["sr"], FFMPEG)
                except Exception:  # noqa: BLE001
                    pass
            _cache_zapisz(klucz, info, dat, ext, ex2)
            _zapamietaj_pendrive(root, u["pend"], klucz, info)
        except Exception:  # noqa: BLE001  # pamiec podreczna jest dodatkiem
            pass
    return u, ev


def _z_cache(traf, sciezka, nazwa, nazwa_wzgledna, meta, root, nr, kopiuj_mp3, nazwa_folderu,
             klucz=None, z_pendrive=False):
    info, dat, ext, ex2 = traf
    pend = _pend_utworu(sciezka, nazwa, nazwa_wzgledna, meta, root, kopiuj_mp3, nazwa_folderu)
    if pend != info["pend"]:
        dat, ext = _podmien_ppth(dat, pend), _podmien_ppth(ext, pend)
        if ex2:
            ex2 = _podmien_ppth(ex2, pend)
    analiza = sciezka_analizy(pend)
    crc = zlib.crc32(pend.encode("utf-8")) & 0xFFFFFFFF
    kat = SPOOL["katalog"]
    plik_dat = plik_ext = plik_ex2 = None
    dat_len, ext_len, ex2_len = len(dat), len(ext), len(ex2)
    if kat:
        plik_dat = os.path.join(kat, "%d.dat" % nr)
        plik_ext = os.path.join(kat, "%d.ext" % nr)
        plik_ex2 = os.path.join(kat, "%d.2ex" % nr)
        for p, b in ((plik_dat, dat), (plik_ext, ext), (plik_ex2, ex2)):
            with open(p, "wb") as fh:
                fh.write(b)
        dat = ext = ex2 = None
    u = {"nazwa": nazwa, "meta": meta, "bpm": info["bpm"], "pend": pend, "analiza": analiza,
         "dat": dat, "ext": ext, "dat_plik": plik_dat, "ext_plik": plik_ext, "dat_len": dat_len, "ext_len": ext_len,
         "ex2": ex2, "ex2_plik": plik_ex2, "ex2_len": ex2_len,
         "crc": crc, "src": sciezka, "confidence": info["confidence"], "reliable": info["reliable"],
         "tonacja": _wybierz_tonacje(meta, info.get("tonacja")), "tonacja_analiza": info.get("tonacja")}
    ev = {"typ": "utwor", "i": nr, "n": 0, "nazwa": nazwa_wzgledna.replace(os.sep, "/"),
          "tytul": meta["tytul"], "artysta": meta["artysta"], "bpm": round(info["bpm"], 2),
          "confidence": round(info["confidence"], 3), "pierwszy_ms": info["pierwszy_ms"],
          "beatow": info["beatow"], "czas": info["czas"], "z_pamieci": True,
          **({"z_pendrive": True} if z_pendrive else {})}
    if u["tonacja"]:
        ev["tonacja"] = _opis_tonacji(u["tonacja"])
    if info.get("podglad") is not None and nr <= 50:
        ev["podglad"] = info["podglad"]
    if info.get("dlugi"):
        ev["dlugi"] = info["dlugi"]
    if info.get("zmienne"):
        ev["zmienne"] = info["zmienne"]
    if info.get("uszkodzony"):
        ev["uszkodzony"] = info["uszkodzony"]
    if info.get("niekonczone"):
        ev["niekonczone"] = info["niekonczone"]
    if klucz is None:
        try:
            klucz = _cache_klucz(sciezka, meta)
        except OSError:
            klucz = None
    _zapamietaj_pendrive(root, pend, klucz, info)
    return u, ev


TONACJA_Z_TAGU = {"on": True}  # ustawiane z opcji w oknie (przetworz)


def _wybierz_tonacje(meta, wykryta):
    """[tonika, molowa, pewnosc, zrodlo]: tag pliku (gdy jest i opcja wlaczona), inaczej wlasna analiza."""
    tag = meta.get("tonacja_tag")
    if TONACJA_Z_TAGU["on"] and tag:
        return [int(tag[0]), bool(tag[1]), 1.0, "tag"]
    if wykryta:
        return [int(wykryta[0]), bool(wykryta[1]), float(wykryta[2]), "analiza"]
    return None


SYSTEMY_PLIKOW_CDJ = ("msdos", "fat", "fat32", "fat16", "hfs")  # CDJ-2000 czyta FAT, FAT32 i HFS+


def system_plikow(root):
    """Typ systemu plikow dysku (np. "msdos", "exfat", "hfs", "apfs", "ntfs") albo "" gdy nie da sie ustalic."""
    try:
        if sys.platform == "darwin":
            import plistlib
            r = subprocess.run(["/usr/sbin/diskutil", "info", "-plist", root], capture_output=True, timeout=10)
            if r.returncode == 0:
                return str(plistlib.loads(r.stdout).get("FilesystemType") or "").lower()
        elif sys.platform == "win32":
            import ctypes
            buf = ctypes.create_unicode_buffer(64)
            dysk = os.path.splitdrive(os.path.abspath(root))[0] + "\\"
            if ctypes.windll.kernel32.GetVolumeInformationW(dysk, None, 0, None, None, None, buf, 64):
                return buf.value.lower()
    except Exception:  # noqa: BLE001
        pass
    return ""


def test_dysku(root, folder, pliki, rozmiar=8 * 1024 * 1024):
    """Krotki test przed dluga analiza: zapis i odczyt probki na pendrive, odczyt kilku plikow zrodlowych, format.
    Zwraca {"zapis_mb_s", "fs", "ostrzezenia": [...]}; rzuca CDJError, gdy dysk nie nadaje sie do pracy."""
    wynik = {"zapis_mb_s": None, "fs": system_plikow(root), "ostrzezenia": []}
    probka = os.urandom(1024 * 1024) * max(1, rozmiar // (1024 * 1024))
    tmp = os.path.join(root, ".cdj-tool-test.tmp")
    try:
        t = time.time()
        with open(tmp, "wb") as fh:
            fh.write(probka)
            fh.flush()
            os.fsync(fh.fileno())
        dt = max(time.time() - t, 1e-3)
        with open(tmp, "rb") as fh:
            zgodne = fh.read() == probka
        wynik["zapis_mb_s"] = round(len(probka) / 1e6 / dt, 1)
    except OSError as e:
        raise CDJError("disk write test failed: %s" % e, code="DYSK_TEST", user_message=(
            "Test zapisu na pendrive nie powiódł się (%s). Sprawdź, czy dysk nie jest zablokowany do zapisu, czy ma "
            "wolne miejsce i czy jest dobrze podłączony. Nic nie zostało zmienione." % (e.strerror or e))) from e
    finally:
        try:
            os.remove(tmp)
        except OSError:
            pass
    if not zgodne:
        raise CDJError("disk verify failed", code="DYSK_TEST", user_message=(
            "Pendrive zapisuje dane z błędami: próbka odczytana po zapisie różni się od zapisanej. Taki nośnik zgubi "
            "utwory albo bazę. Użyj innego pendrive'a."))
    # odczyt zrodla: poczatek pierwszego, srodkowego i ostatniego pliku
    for rel in {pliki[0], pliki[len(pliki) // 2], pliki[-1]}:
        try:
            with open(_plik_zrodla(folder, rel), "rb") as fh:
                fh.read(1024 * 1024)
        except OSError as e:
            raise CDJError("source read test failed: %s" % e, code="DYSK_TEST", user_message=(
                "Nie mogę odczytać pliku %s (%s). Sprawdź dysk z muzyką (kabel, Pierwsza pomoc w Narzędziu dyskowym)."
                % (os.path.basename(rel), e.strerror or e))) from e
    fs = wynik["fs"]
    if fs and fs not in SYSTEMY_PLIKOW_CDJ:
        wynik["ostrzezenia"].append(
            "Dysk ma format %s. CDJ-2000 czyta tylko FAT32 (i HFS+): odtwarzacz może nie zobaczyć tego nośnika. "
            "Sformatuj go w kroku 2 (to usuwa wszystkie pliki z dysku)." % fs.upper())
    if wynik["zapis_mb_s"] is not None and wynik["zapis_mb_s"] < 3:
        wynik["ostrzezenia"].append(
            "Bardzo wolny zapis na pendrive (%.1f MB/s): kopiowanie muzyki potrwa długo." % wynik["zapis_mb_s"])
    return wynik


# bledy systemu przy odlaczonym albo wadliwym nosniku (macOS przy zniknietym FAT32 zwraca tez EFAULT "Bad address")
BLEDY_NOSNIKA = {errno.EIO, errno.EFAULT, errno.ENXIO, errno.ENODEV, errno.EROFS, errno.ENOSPC}

# Sprawdzanie, czy dysk zniknal: macOS usypia dysk zewnetrzny, ktory dlugo nic nie robi
# (np. podczas dlugiej analizy pendrive lezy bezczynnie, a Mac liczy), i wolumen znika
# wtedy na chwile z /Volumes. Jedno sprawdzenie isdir uznaloby go za odlaczony i przerwalo
# caly eksport, wiec sprawdzamy kilka razy, z przerwa, zanim sie poddamy.
ODLACZONY_PROBY = 6        # ile razy sprawdzamy, zanim uznam dysk za znikniety
ODLACZONY_CZEKAJ_S = 5.0   # przerwa miedzy sprawdzeniami (razem ok. 30 s)
# Jak czesto podczas analizy dotykac dysku, zeby nie zasnal (tylko odczyt).
BUDZ_DYSK_CO_S = 60.0


def blad_nosnika(e, a):
    """Jasny komunikat (CDJError) dla bledu wejscia/wyjscia pendrive'a albo dysku z muzyka; None dla innych bledow."""
    if not isinstance(e, OSError):
        return None
    root = os.path.abspath(a.get("pendrive") or "")
    folder = os.path.abspath(a.get("folder_mp3") or "")
    zniknal = _odlaczony(root) if a.get("pendrive") else None
    zniknal_zrodlo = _odlaczony(folder) if a.get("folder_mp3") else None
    if e.errno not in BLEDY_NOSNIKA and not zniknal and not zniknal_zrodlo:
        return None
    plik = os.path.abspath(str(e.filename)) if e.filename else ""
    w_zrodle = bool(plik) and plik.startswith(folder + os.sep) and not plik.startswith(root + os.sep)
    nazwa = os.path.basename(root.rstrip(os.sep)) or root
    opis = e.strerror or str(e)
    if zniknal_zrodlo or (w_zrodle and not zniknal):
        return CDJError("source disk error: %s" % e, code="DYSK_ZRODLO", user_message=(
            "Błąd odczytu dysku z muzyką (%s). Dysk odłączył się albo jest uszkodzony. Podłącz go ponownie, sprawdź go "
            "w Narzędziu dyskowym (Pierwsza pomoc) i uruchom zapis jeszcze raz: przeanalizowane utwory wezmę z pamięci "
            "podręcznej." % opis))
    if e.errno == errno.ENOSPC and not zniknal:
        return CDJError("stick full: %s" % e, code="PENDRIVE_PELNY", user_message=(
            "Na pendrive %s skończyło się miejsce. Zwolnij miejsce albo użyj większego pendrive'a i uruchom zapis "
            "jeszcze raz." % nazwa))
    if zniknal:
        return CDJError("stick gone: %s" % e, code="DYSK_ODLACZONY", user_message=(
            "Pendrive %s odłączył się w trakcie zapisu. Zapis jest niekompletny. Podłącz go ponownie i uruchom zapis "
            "jeszcze raz: przeanalizowane utwory wezmę z pamięci podręcznej. Jeśli to się powtarza, podłącz pendrive "
            "bezpośrednio do komputera (bez rozgałęźnika) albo użyj innego." % nazwa))
    return CDJError("stick io error: %s" % e, code="PENDRIVE_IO", user_message=(
        "Błąd zapisu na pendrive %s (%s). Pendrive mógł się na chwilę odłączyć albo jest uszkodzony, a zapis jest "
        "niekompletny. Wysuń go, podłącz ponownie, sprawdź w Narzędziu dyskowym (Pierwsza pomoc) i uruchom zapis "
        "jeszcze raz: przeanalizowane utwory wezmę z pamięci podręcznej. Jeśli błąd wróci, użyj innego pendrive'a."
        % (nazwa, opis)))


def _odlaczony(*sciezki):
    """Nazwa dysku (wolumenu), ktory zniknal, gdy ktoras ze sciezek nie istnieje; inaczej None.

    Jedno sprawdzenie to za malo: uspiony przez macOS wolumen znika na chwile z /Volumes,
    wiec sprawdzamy kilka razy, z przerwa (ODLACZONY_PROBY x ODLACZONY_CZEKAJ_S). Dysk
    obecny przechodzi od razu, bez zadnego opoznienia.
    """
    for p in sciezki:
        if not p:
            continue
        for proba in range(ODLACZONY_PROBY):
            if os.path.isdir(p):
                break
            if proba < ODLACZONY_PROBY - 1:
                time.sleep(ODLACZONY_CZEKAJ_S)
        else:
            if p.startswith("/Volumes/"):
                return p.split("/")[2]
            return p
    return None


def _budz_dysk(sciezka):
    """Lekkie dotkniecie dysku (tylko odczyt, bez zapisu): macOS usypia dysk zewnetrzny,
    gdy dlugo nic na nim nie robi, a uspiony wolumen znika z /Volumes. Niepowodzenie
    nie jest bledem: dysk naprawde odlaczony zglosi sie sam przy nastepnym odczycie."""
    if not sciezka:
        return
    try:
        os.stat(sciezka)
    except OSError:
        pass


def _zastosuj_korekte(u, kor):
    """Siatka i cue z edytora w plikach analizy utworu (w pamieci albo w plikach tymczasowych)."""
    def czytaj(klucz):
        if u.get(klucz + "_plik"):
            with open(u[klucz + "_plik"], "rb") as fh:
                return fh.read()
        return u[klucz]
    dat, ext = edytor.zbuduj_pliki(czytaj("dat"), czytaj("ext"), kor)
    for klucz, bajty in (("dat", dat), ("ext", ext)):
        if u.get(klucz + "_plik"):
            with open(u[klucz + "_plik"], "wb") as fh:
                fh.write(bajty)
        else:
            u[klucz] = bajty
        u[klucz + "_len"] = len(bajty)
    u["bpm"] = edytor.bpm_utworu(kor)


def _przes_na_wav(meta):
    """O ile przesunac poprawke z edytora zrobiona dla oryginalu, gdy na pendrive idzie kopia WAV:
    poprawka jest w osi CDJ oryginalu, a WAV ma os ffmpeg (MP3 dostawal +20 ms, MP3 bez LAME -6,7 ms)."""
    return -_przesun_import({"meta": meta})


def _przesun_import(u):
    """Taka sama korekta osi czasu, jaka dostaje nasza analiza pliku, ktory idzie na pendrive: CDJ dekoduje
    MP3 ok. 20 ms pozniej niz plik AIFF/WAV, a MP3 bez naglowka LAME jest przycinany. Bez tego siatka
    z kolekcji rekordboxa (czasy w osi pliku zrodlowego) lezy 20 ms przed nasza siatka na tym samym kluczu."""
    m = u["meta"]
    if m.get("mp3_bez_gapless"):
        return -g.MP3_BEZ_GAPLESS_S
    if m.get("typ_pliku") == 1:
        return g.MP3_DEKODER_S
    return 0.0


def _zastosuj_import(u, wpis, sciezka):
    """Siatka i cue z innego programu DJ-skiego w plikach analizy utworu (jak poprawka z edytora)."""
    import importcue
    dat, ext = _czytaj_analize(u)
    hot, pam, _ = edytor.czytaj_cue(ext)
    _zastosuj_korekte(u, importcue.edycja(wpis, edytor.czytaj_siatke(dat, ext), hot, pam, float(u["meta"]["czas"]),
                                          importcue.przesuniecie_s(wpis, sciezka) + _przesun_import(u)))


def _opis_utworu(ev, u):
    """Jedna linia dziennika o utworze: co znalezlismy i skad."""
    m = u["meta"]
    cz = ["%.2f BPM" % ev["bpm"]]
    ton = ev.get("tonacja")
    if ton:
        cz.append("%s / %s (%s)" % (ton["klasyczna"], ton["camelot"], "z tagu" if ton.get("zrodlo") == "tag" else "analiza"))
    if m.get("z_nazwy"):
        cz.append("tagi z nazwy: " + ", ".join(m["z_nazwy"]))
    if ev.get("z_pendrive"):
        cz.append("z pendrive'a, bez analizy")
    elif ev.get("z_pamieci"):
        cz.append("z pamięci podręcznej")
    if ev.get("dlugi"):
        cz.append("długi utwór, %d odcinków" % ev["dlugi"]["odcinkow"])
    if ev.get("zmienne"):
        cz.append("zmienne tempo: " + " → ".join("%.2f" % t for t in ev["zmienne"]["tempa"]))
    if ev.get("uszkodzony"):
        cz.append("⚠ uszkodzony plik (błędy dekodowania: %d), może zacinać się na CDJ" % ev["uszkodzony"])
    return "✓ %s — %s: %s" % (m["artysta"], m["tytul"], ", ".join(cz))


def _opis_tonacji(ton):
    """Tonacja do pokazania w oknie: obie notacje, pewnosc i zrodlo (tag pliku albo analiza)."""
    return {"klasyczna": tonacja.nazwa(ton[0], ton[1]), "camelot": tonacja.nazwa(ton[0], ton[1], "camelot"),
            "pewnosc": round(float(ton[2]), 2), "zrodlo": ton[3] if len(ton) > 3 else "analiza"}


def _wyczysc_nieskonczone(y):
    """Zamienia nieskonczone/NaN probki audio na cisze; zwraca (y, liczba wyczyszczonych probek).

    Dekoder (ffmpeg) czasem zwraca probki inf/NaN z uszkodzonego pliku; bez czyszczenia
    trafiaja one do macierzy koloru i chromy, dajac inf/NaN i ostrzezenia numpy, a w efekcie
    zly podglad koloru i zla tonacje. Dla zdrowego audio (same wartosci skonczone) nic sie nie zmienia.
    """
    if y is None or len(y) == 0:
        return y, 0
    zle = ~np.isfinite(y)
    n = int(zle.sum())
    if n:
        y = y.copy()
        y[zle] = 0.0
    return y, n


def _analizuj_licz(sciezka, nazwa, nazwa_wzgledna, meta, root, nr, kopiuj_mp3, dzis, nazwa_folderu=None):
    """Wlasciwa analiza utworu; wywolywana po zajeciu miejsca w bramce pamieci."""
    try:
        y = g.wczytaj(sciezka)
        y, niekonczone = _wyczysc_nieskonczone(y)
        uszkodzony = int(getattr(g, "BLEDY_DEKODOWANIA", 0) or 0)
        if meta.get("mp3_bez_gapless"):
            # Na wzorcu rekordboxa (10 plikow MP3 z naglowkiem Info bez LAME) cala os czasu CDJ jest o ok. 46,7 ms
            # wczesniej niz dzwiek z ffmpeg; pliki z naglowkiem LAME zgadzaja sie co do 1-2 ms. Przycinamy poczatek,
            # wiec siatka, waveformy i cue przesuwaja sie razem.
            y = y[int(round(g.MP3_BEZ_GAPLESS_S * g.SR)):]
        elif meta.get("typ_pliku") == 1:
            # MP3 z naglowkiem: CDJ dekoduje ok. 20 ms pozniej niz ffmpeg, wiec cala os czasu przesuwamy o tyle w prawo
            y = np.concatenate([np.zeros(int(round(g.MP3_DEKODER_S * g.SR)), dtype=y.dtype), y])
        dl = len(y) / g.SR
        dlugi = dl > g.DLUGI_PROG_S
        analysis = g.analizuj_dlugi(y) if dlugi else g.analizuj(y)
        zmienne = None
        if not dlugi:  # zwykly utwor, w ktorym tempo sie zmienia (np. edit przejsciowy): siatka dynamiczna
            try:
                zmienne = g.zmienne_tempo(y, analysis)
            except Exception:  # noqa: BLE001  # zostaje zwykla siatka o stalym tempie
                zmienne = None
            if zmienne:
                analysis = zmienne
        
        bpm = analysis["bpm"]
        pierwszy = analysis["pierwszy"]
        confidence = analysis["confidence"]
        reliable = analysis["reliable"]
        
        # Niska pewnosc BPM nie odrzuca utworu (oryginal tez nic nie odrzucal);
        # informacja trafia do zdarzenia w polu "reliable".
        
        if dlugi or zmienne:  # set/miks albo zmienne tempo: siatka dynamiczna
            czasy = analysis["czasy"]
        else:
            czasy = g.siatka_ms(bpm, pierwszy, dl, analysis.get("takt", 0))
        
        if kopiuj_mp3:
            # sciezka moze wskazywac plik z pamieci podrecznej albo kopie robocza: do wykrywania
            # kolizji nazw (44 znaki) liczy sie folder ORYGINALU (meta["src_tagow"])
            zrodlo_org = meta.get("src_tagow") or sciezka
            pend = sciezka_wg_folderow(nazwa_folderu, nazwa_wzgledna, zrodlo_org) if nazwa_folderu else sciezka_na_pendrive(meta, nazwa, zrodlo_org)
        else:
            rel = os.path.relpath(sciezka, root).replace(os.sep, "/")
            pend = "/" + rel
        
        analiza = sciezka_analizy(pend)
        crc = zlib.crc32(pend.encode("utf-8")) & 0xFFFFFFFF
        pwav_wynik = g.tag_pwav(y, dl)
        cechy_koloru, cue = None, None
        try:
            cechy_koloru = g._cechy_koloru(y, dl)
            import cue as cue_mod
            cue = cue_mod.wyznacz(cechy_koloru, czasy, czasy.numery, dl)
            cue = _cue_od_dzwieku(cue, y, g)
        except Exception:  # noqa: BLE001  # cue i kolor sa dodatkami: bez nich zostaje podstawowy eksport
            pass
        dat = g.zbuduj_dat(pend, bpm, czasy, y, dl, meta["total_probek"], pwav_wynik=pwav_wynik, cue=cue)
        ext = g.zbuduj_ext(pend, y, dl, czasy, bpm, cechy=cechy_koloru, cue=cue)
        try:  # waveform 3-pasmowy (.2EX) liczony zawsze, zapisywany na pendrive tylko z opcja
            ex2 = g.zbuduj_2ex(pend, cechy_koloru) if cechy_koloru is not None else b""
        except Exception:  # noqa: BLE001
            ex2 = b""
        pod = podglad(y, czasy - g.OFFSET_REKORDBOX_S, pwav_wynik[1]) if nr <= 50 else None
        try:  # tonacja jest dodatkiem: blad tutaj nie moze zatrzymac eksportu utworu
            if dlugi:  # set ma wiele tonacji; zostaje tylko tonacja z tagu
                raise ValueError("dlugi")
            ton_analiza = tonacja.wykryj(y, g.SR)
            ton_analiza = [int(ton_analiza[0]), bool(ton_analiza[1]), float(ton_analiza[2])] if ton_analiza else None
        except Exception:  # noqa: BLE001
            ton_analiza = None
        ton = _wybierz_tonacje(meta, ton_analiza)
        kat = SPOOL["katalog"]
        if kat:  # wyniki ida na dysk lokalny, zeby pamiec nie rosla z liczba utworow
            plik_dat = os.path.join(kat, "%d.dat" % nr)
            plik_ext = os.path.join(kat, "%d.ext" % nr)
            with open(plik_dat, "wb") as fh:
                fh.write(dat)
            with open(plik_ext, "wb") as fh:
                fh.write(ext)
            plik_ex2 = os.path.join(kat, "%d.2ex" % nr)
            with open(plik_ex2, "wb") as fh:
                fh.write(ex2)
            dat_len, ext_len, ex2_len = len(dat), len(ext), len(ex2)
            dat = ext = ex2 = None
        else:
            plik_dat = plik_ext = plik_ex2 = None
            dat_len, ext_len, ex2_len = len(dat), len(ext), len(ex2)
        
        u = {
            "nazwa": nazwa,
            "meta": meta,
            "bpm": bpm,
            "pend": pend,
            "analiza": analiza,
            "dat": dat,
            "ext": ext,
            "dat_plik": plik_dat,
            "ext_plik": plik_ext,
            "dat_len": dat_len,
            "ext_len": ext_len,
            "ex2": ex2,
            "ex2_plik": plik_ex2,
            "ex2_len": ex2_len,
            "crc": crc,
            "src": sciezka,
            "confidence": confidence,
            "reliable": reliable,
            "tonacja": ton,
            "tonacja_analiza": ton_analiza
        }
        
        ev = {
            "typ": "utwor",
            "i": nr,
            "n": 0,
            "nazwa": nazwa_wzgledna.replace(os.sep, "/"),
            "tytul": meta["tytul"],
            "artysta": meta["artysta"],
            "bpm": round(bpm, 2),
            "confidence": round(confidence, 3),
            "pierwszy_ms": int(round(czasy[0] * 1000)),
            "beatow": len(czasy),
            "czas": round(dl, 1)
        }
        if dlugi:
            ev["dlugi"] = {"odcinkow": analysis["odcinkow"], "tempa": analysis["tempa_serii"][:40]}
        if zmienne:
            ev["zmienne"] = {"tempa": analysis["tempa_serii"][:12]}
        if uszkodzony:
            ev["uszkodzony"] = uszkodzony
        if niekonczone:
            ev["niekonczone"] = niekonczone
        
        if pod is not None:
            ev["podglad"] = pod
        if ton:
            ev["tonacja"] = _opis_tonacji(ton)

        # Dostawcy sieci BeatThis faktycznie uzyci w tym procesie (CoreML/CPU): petla glowna
        # wypisze je raz w dzienniku, przy pierwszym utworze policzonym siecia. Sesja powstaje
        # leniwie w procesie roboczym, wiec odczytujemy ja tutaj, a nie w procesie glownym.
        try:
            import beatthis as _bt
            dost = _bt.dostawcy()
            if dost:
                ev["dostawcy_sieci"] = list(dost)
                jedn = _bt.jednostki_coreml()
                if jedn:
                    ev["jednostki_coreml"] = jedn
            uw = _bt.uwaga()
            if uw:
                ev["uwaga_sieci"] = uw
        except Exception:  # noqa: BLE001  # diagnostyka nie moze zatrzymac eksportu utworu
            pass

        return u, ev
    
    except CDJError:
        raise
    except Exception as e:
        raise InvalidMP3Error(nazwa, str(e))


# ================================================================ Main ---
def _niski_priorytet():
    """Analiza ustepuje innym programom (nice 10): komputer zostaje plynny, a wolna moc i tak idzie na analize."""
    try:
        if hasattr(os, "setpriority") and not os.environ.get("CDJ_NICE") == "0":
            obecny = os.getpriority(os.PRIO_PROCESS, 0)
            cel = int(os.environ.get("CDJ_NICE", "10"))
            if obecny < cel:
                os.setpriority(os.PRIO_PROCESS, 0, cel)
    except (OSError, ValueError):
        pass


def _nie_usypiaj():
    """Nie pozwala komputerowi zasnąć, dopóki działa ten proces; jego koniec (także przerwanie) zdejmuje blokadę."""
    try:
        if sys.platform == "darwin":
            # -i: bez uśpienia przy bezczynności, -m: dysk nie zasypia, -s: system nie zasypia na zasilaczu;
            # -w: caffeinate kończy się razem z tym procesem
            subprocess.Popen(["/usr/bin/caffeinate", "-ims", "-w", str(os.getpid())],
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return True
        if sys.platform == "win32":
            import ctypes
            ES_CONTINUOUS, ES_SYSTEM_REQUIRED = 0x80000000, 0x00000001
            return bool(ctypes.windll.kernel32.SetThreadExecutionState(ES_CONTINUOUS | ES_SYSTEM_REQUIRED))
    except Exception:  # noqa: BLE001  # to dodatek: bez niego analiza działa jak dawniej
        pass
    return False


class OkladkiTla:
    """Okladki szukane w tle, gdy kolejne utwory koncza analize: z tagow pliku, a gdy ich brak i opcja jest
    wlaczona, z sieci. Przy duzej bibliotece wyszukiwanie w sieci szlo wczesniej dopiero po analizie
    (276 utworow = kilka minut czekania); teraz konczy sie razem z nia."""

    def __init__(self, z_sieci, emit=None):
        self.emit = emit
        self.pula = concurrent.futures.ThreadPoolExecutor(max_workers=4)
        self.fut = {}
        self.siec = None
        if z_sieci:
            kc = _cache_katalog()
            self.siec = okladki.Siec(os.path.join(os.path.dirname(kc), "okladki-siec") if kc else None)
        self.szukano = 0
        self.z_sieci = 0
        self._lock = threading.Lock()

    def _jedna(self, u):
        zrodlo = u["meta"].get("src_tagow") or u["src"]  # przekodowany utwor: okladka z oryginalu
        ob = okladki.wyciagnij(zrodlo)
        if not ob and self.siec is not None:
            m = u["meta"]
            with self._lock:
                self.szukano += 1
            ob = self.siec.szukaj(m["artysta"], m["tytul"], m["album"], os.path.basename(zrodlo))
            if ob:
                with self._lock:
                    self.z_sieci += 1
            if self.emit:
                self.emit({"typ": "log", "tekst": "%s okładka %s: %s — %s" % (
                    "✓" if ob else "·", "z sieci" if ob else "nie znaleziona w sieci", m["artysta"], m["tytul"])})
        elif not ob and self.emit:
            m = u["meta"]
            self.emit({"typ": "log", "tekst": "· brak okładki w pliku: %s — %s" % (m["artysta"], m["tytul"])})
        return (okladki.skrot(ob), ob) if ob else None

    def dodaj(self, i, u):
        self.fut[i] = self.pula.submit(self._jedna, u)

    def wynik(self, i, u):
        f = self.fut.get(i)
        try:
            return f.result() if f is not None else self._jedna(u)
        except Exception:  # noqa: BLE001  # okladka jest dodatkiem
            return None

    def zakoncz(self):
        self.pula.shutdown(wait=True)

    def przerwij(self):
        for f in self.fut.values():
            f.cancel()
        self.pula.shutdown(wait=False)


class KopiarkaTla:
    """Kopiuje pliki audio przeanalizowanych już utworów na pendrive, gdy analiza kolejnych trwa dalej.

    Jeden wątek, pliki po kolei (pendrive najlepiej znosi zapis sekwencyjny). Plik powstaje pod nazwą
    tymczasową i dopiero kompletny zastępuje docelowy, więc przerwanie nie zostawia uciętego pliku pod
    ścieżką, którą zna dotychczasowa biblioteka. Etap zapisu po analizie pomija pliki, które już są na
    miejscu (ten sam rozmiar), i dokopiowuje resztę. Baza export.pdb nadal powstaje na samym końcu."""

    def __init__(self, root):
        self.root = root
        self.kolejka = queue.Queue()
        self.stop = threading.Event()
        self.plikow = 0
        self.bajtow = 0
        self.w_kolejce = 0   # bajty wszystkich plikow przekazanych do skopiowania
        self.zapisane = 0    # bajty juz na pendrive (z pominietymi, bo byly na miejscu)
        self.blad = None
        self.watek = threading.Thread(target=self._praca, name="kopiarka-tla", daemon=True)
        self.watek.start()

    def dodaj(self, u):
        self.w_kolejce += u["meta"]["rozmiar"]
        self.kolejka.put(u)

    def _praca(self):
        while True:
            u = self.kolejka.get()
            if u is None or self.stop.is_set():
                return
            try:
                self._kopiuj(u)
            except Exception as e:  # noqa: BLE001  # etap zapisu spróbuje jeszcze raz i wtedy zgłosi błąd
                self.blad = e
                return

    def _kopiuj(self, u):
        cel = os.path.join(self.root, u["pend"].lstrip("/"))
        rozmiar = u["meta"]["rozmiar"]
        if os.path.exists(cel) and os.path.getsize(cel) == rozmiar:
            self.zapisane += rozmiar
            return
        os.makedirs(os.path.dirname(cel), exist_ok=True)
        tmp = cel + ".cdjpart"
        try:
            with open(u["src"], "rb") as fin, open(tmp, "wb") as fout:
                while True:
                    if self.stop.is_set():
                        raise InterruptedError("kopiowanie w tle przerwane")
                    blok = fin.read(4 * 1024 * 1024)
                    if not blok:
                        break
                    fout.write(blok)
                    self.zapisane += len(blok)
            os.replace(tmp, cel)
        except BaseException:
            try:
                os.remove(tmp)
            except OSError:
                pass
            raise
        self.plikow += 1
        self.bajtow += rozmiar

    def zakoncz(self, przerwij=False, postep=None):
        if przerwij:
            self.stop.set()
        self.kolejka.put(None)
        while self.watek.is_alive():
            self.watek.join(0.4)
            if postep is not None:
                postep(self.zapisane, self.w_kolejce)


# Pliki, ktore na pendrive zapisuje mod RaftTone v1.1 (siatka poprawiona na decku, bank hot cue D-F).
# Wpisy sa przypisane do numeru katalogu analizy utworu (USBANLZ/Pxxx/<numer>), ktory zalezy tylko od sciezki
# pliku na pendrive, wiec zostaja wazne po ponownym zapisie. CDJ Tool ich nie zmienia, takze przy zastapieniu PIONEER.
PLIKI_MODA = ("MODGRID.BIN", "MODHCUE.BIN")


def _czytaj_analize(u):
    if u["dat_plik"]:
        with open(u["dat_plik"], "rb") as fh:
            dat = fh.read()
        with open(u["ext_plik"], "rb") as fh:
            ext = fh.read()
        return dat, ext
    return u["dat"], u["ext"]


def _czytaj_2ex(u):
    if u.get("ex2_plik"):
        with open(u["ex2_plik"], "rb") as fh:
            return fh.read()
    return u.get("ex2") or b""


def _nic():
    """Puste zadanie: uruchamia serwer procesow bez pracy."""


def _przygotuj_forkserver():
    """Uruchamia serwer procesow analizy, zanim powstaną watki zadania.

    Serwer forkserver rozwidla sie z procesu w chwili startu. Gdy dziala juz kopiowanie w tle
    (kilkadziesiat watkow, procesy ffmpeg), dzieci dziedzicza zamki zajete przez watki, ktorych
    w dziecku nie ma — analiza staje wtedy na zawsze w srodku ONNX Runtime (proces ma 0% CPU,
    a eksport wyglada na zawieszony). Start serwera na poczatku, gdy proces ma jeden watek,
    usuwa przyczyne. Bez serwera pula procesow uzyje spawn, wiec bledny start nic nie psuje."""
    if os.environ.get("CDJ_PROCESY", "1") != "1":
        return
    try:
        import multiprocessing
        ctx = multiprocessing.get_context("forkserver")
        p = ctx.Process(target=_nic)
        p.start()
        p.join(30)
        if p.exitcode != 0:
            raise RuntimeError("forkserver: kod %s" % p.exitcode)
    except Exception:  # noqa: BLE001 - brak forkserver to nie blad: pula uzyje spawn
        pass


def przetworz(a, emit):
    """Punkt wejscia: sprzata katalog tymczasowy z wynikami analizy po zakonczeniu (takze po bledzie)."""
    _przygotuj_forkserver()
    _niski_priorytet()
    TONACJA_Z_TAGU["on"] = bool(a.get("tonacja_z_tagu", True))
    if a.get("nie_usypiaj", True):
        _nie_usypiaj()
    blokada = threading.Lock()
    emit_surowy = emit

    def emit(ev):  # zdarzenia wysylaja tez watki w tle (okladki, kopiowanie): po jednej linii naraz
        with blokada:
            emit_surowy(ev)
    try:
        _przetworz(a, emit)
    finally:
        _cache_przytnij()
        kat = SPOOL.get("katalog")
        SPOOL["katalog"] = None
        BRAMKA["obj"] = None
        ZRODLA["mapa"] = None
        if kat:
            shutil.rmtree(kat, ignore_errors=True)


def _liczba_procesow(rdz, pelna_moc, workers, n_plikow, budzet_mb):
    """Ile procesow analizy: ograniczone rdzeniami, ustawieniem, liczba utworow i pamiecia.
    Kazdy proces trzyma model (190 MB) i areny ONNX — ok. 1 GB na proces, wiec budzet RAM
    tez limituje liczbe procesow, nie tylko rdzenie."""
    z_ram = max(1, int(budzet_mb * 1e6 // KOSZT_PROCESU_BAJTOW))
    return max(2, min(rdz - 2 if pelna_moc else rdz // 2, 12 if pelna_moc else 6,
                      workers, n_plikow, z_ram))


def _przetworz(a, emit):
    """a: slownik z folder_mp3, pendrive, playlista, kopiuj_mp3, zastap_pioneer, flac (opcjonalnie)."""
    global _T0, FFMPEG
    _T0 = time.time()  # znaczniki [+N s] i czasy w dzienniku od startu tego zadania
    PENDRIVE_INDEKS["root"], PENDRIVE_INDEKS["dane"], PENDRIVE_INDEKS["nowe"] = None, None, {}
    FLAC["on"] = bool(a.get("flac"))
    DLUGIE["on"] = bool(a.get("dlugie", True))
    NAPRAWA["on"] = bool(a.get("naprawa_tytulow", False))
    os.environ["CDJ_FLAC"] = "1" if FLAC["on"] else "0"  # dziedziczone przez procesy robocze
    # "music" to wartownik biblioteki bez eksportu (bez pakietu pod ~/Music): nie realpath,
    # bo realpath("music") wskazalby katalog ./music zamiast aplikacji Muzyka (patrz N7).
    folder = (a["folder_mp3"] if str(a.get("folder_mp3") or "").strip().lower() == "music"
              else os.path.realpath(a["folder_mp3"]))
    nazwa_folderu = str(a.get("nazwa_folderu") or os.path.basename(folder.rstrip("/")) or "Tracks")[:60]
    root = os.path.realpath(os.path.abspath(a["pendrive"]))
    kopiuj_mp3 = bool(a.get("kopiuj_mp3", True))

    # Konwersja do MP3 320 kbit/s: bez kodera libmp3lame w ffmpeg nie ma czym kodowac, wiec zapis idzie dalej
    # bez konwersji (i mowi o tym w dzienniku), a nie przerywa sie w polowie biblioteki.
    MP3_320["on"] = bool(a.get("mp3_320"))
    MP3_320["brak"] = ""
    if MP3_320["on"]:
        ok, powod = mp3kod.ma_koder(FFMPEG)
        if not ok:
            # ffmpeg dolaczony do aplikacji nie koduje MP3: szukamy tego z komputera (Homebrew, PATH)
            lepszy = mp3kod.znajdz_koder(FFMPEG)
            if lepszy:
                FFMPEG = lepszy
                ok, powod = True, ""
        if not ok:
            MP3_320["on"], MP3_320["brak"] = False, powod
            emit({"typ": "log", "tekst": "Konwersja do MP3 320 kbit/s wyłączona: %s" % powod})
            emit({"typ": "ostrzezenie", "tekst": "Konwersja do MP3 320 kbit/s wyłączona: %s" % powod})
        else:
            if FFMPEG != os.environ.get("CDJ_FFMPEG", FFMPEG):
                emit({"typ": "log", "tekst": "Konwersja do MP3 320 kbit/s: używam ffmpeg z koderem MP3 (%s)."
                      % FFMPEG})
            emit({"typ": "log", "tekst": "Konwersja do MP3 320 kbit/s: pliki AIFF, WAV, AAC, ALAC i FLAC będą "
                  "kodowane podczas zapisu (gotowe pliki zostają w pamięci podręcznej)."})

    # Zrodlo: biblioteka Apple Music (XML) albo folder. Biblioteka rozrzuca pliki po dysku, wiec silnik dostaje
    # krotkie nazwy, a pelne sciezki ida do ZRODLA. Muzyka zawsze jest kopiowana na pendrive.
    # FLAC liczy sie jako obslugiwany tylko z opcja FLAC albo z konwersja do MP3 (wtedy wynik jest zwyklym MP3).
    bib = biblioteka.wczytaj(folder, flac_wlaczony=bool(FLAC["on"] or MP3_320["on"]),
                             wybor=a.get("wybor")) if a.get("zrodlo") == "biblioteka" else None
    ZRODLA["mapa"] = bib["mapa"] if bib else None
    ULUBIONE["on"] = bool(a.get("ulubione")) and bib is not None
    ULUBIONE["sciezki"] = {os.path.realpath(p) for p in (bib["ulubione"] if bib else [])}
    ULUBIONE["oceny"] = {os.path.realpath(p): int(n) for p, n in (bib["oceny"] if bib else {}).items()}
    ULUBIONE["nazwa"] = str(a.get("ulubione_nazwa") or "Favorites")[:60]
    if ULUBIONE["on"] and not ULUBIONE["sciezki"]:
        emit({"typ": "log", "tekst": "· W bibliotece nie ma utworów oznaczonych jako ulubione (serduszko albo ocena)."})
    if bib:
        # FLAC tylko z modem albo gdy konwertujemy do MP3 (wtedy wynik jest zwyklym MP3)
        dozwolone = rozszerzenia()
        pliki = [n for n in bib["pliki"] if n.lower().endswith(dozwolone)]
        nazwa_folderu = None
        kopiuj_mp3 = True
        emit({"typ": "log", "tekst": "Biblioteka Apple Music: %d utworów, %s MB, %d playlist." % (
            bib["liczba"], bib["rozmiar_mb"], len(bib["playlisty"]))})
        if bib["brak"]:
            emit({"typ": "log", "tekst": "· %d utworów biblioteki pominięto: pliku nie ma na tym komputerze "
                  "(muzyka z chmury albo dysk odłączony)." % bib["brak"]})
        if bib.get("nieobslugiwane"):
            emit({"typ": "log", "tekst": "· %d utworów biblioteki pominięto: format nieobsługiwany "
                  "(np. FLAC bez opcji FLAC albo plik chroniony)." % bib["nieobslugiwane"]})
    else:
        pliki = pliki_mp3(folder)

    if not kopiuj_mp3:
        try:
            wspolny = os.path.commonpath([root, folder])
        except ValueError:
            wspolny = ""
        if wspolny != root:
            raise ValueError("Tryb bez kopiowania wymaga, aby folder z MP3 znajdował się na wybranym pendrivie.")
        
        pioneer = os.path.join(root, "PIONEER")
        try:
            w_pioneer = os.path.commonpath([os.path.realpath(pioneer), folder]) == os.path.realpath(pioneer)
        except ValueError:
            w_pioneer = False
        if w_pioneer:
            raise ValueError("W trybie bez kopiowania wybierz folder z MP3 poza folderem PIONEER.")
    
    if a.get("tylko_pliki"):  # zadanie dla wybranych plikow (przekodowanie utworu z edytora)
        pliki = [p for p in a["tylko_pliki"] if os.path.isfile(_plik_zrodla(folder, p))]
    PRZEKODUJ["klucze"] = set(edytor.wczytaj_przekoduj())
    if PRZEKODUJ["klucze"]:  # kopia WAV lezaca obok oznaczonego oryginalu (muzyka na pendrive) nie jest osobnym utworem
        kopie = set()
        for rel in pliki:
            try:
                if (not rel.lower().endswith(".wav") and edytor.klucz_przekoduj(
                        os.path.basename(rel), os.path.getsize(_plik_zrodla(folder, rel))) in PRZEKODUJ["klucze"]):
                    kopie.add(os.path.splitext(rel)[0] + ".wav")
            except OSError:
                pass
        pliki = [p for p in pliki if p not in kopie]
    filtr = a.get("filtr") or {}
    if filtr and (filtr.get("data_od") or filtr.get("data_do") or filtr.get("gatunek")):
        # filtr kolekcji przed analiza: utwory, ktore odpadna, nie sa analizowane
        przed = len(pliki)
        pliki = _filtr_przed_analiza(folder, pliki, filtr)
        emit({"typ": "log", "tekst": "Filtr kolekcji (przed analizą): %d z %d plików." % (len(pliki), przed)})
        if not pliki:
            raise ValueError("Filtr kolekcji nie zostawił żadnego utworu.")
    if not pliki:
        if bib:
            raise ValueError("W tej bibliotece nie ma plików audio na tym komputerze (utwory tylko w chmurze?). "
                             "Pobierz muzykę w Apple Music albo sprawdź, czy dysk z muzyką jest podłączony.")
        tylko_flac = not FLAC["on"] and any(
            n.lower().endswith(ROZSZERZENIE_FLAC) and not n.startswith(".")
            for _, _, fn in os.walk(folder) for n in fn)
        raise NoAudioFilesError(folder, tylko_flac)
    if not os.path.isdir(root):
        raise ValueError("Nie znaleziono wybranego pendrive'a.")
    
    emit({"typ": "start", "n": len(pliki)})

    # krotki test dysku: klopot z nosnikiem ma wyjsc w kilka sekund, a nie po godzinie analizy
    podsum = {"ostrzezenia": []}
    if _na_wolumenie(root) and a.get("test_dysku", True):
        emit({"typ": "etap", "tekst": "Sprawdzam dysk..."})
        td = test_dysku(root, folder, pliki)
        podsum.update(zapis_mb_s=td["zapis_mb_s"], fs=td["fs"], ostrzezenia=list(td["ostrzezenia"]))
        emit({"typ": "log", "tekst": "Test dysku: zapis %s MB/s, odczyt i weryfikacja OK, format %s." % (
            td["zapis_mb_s"], (td["fs"] or "nieznany").upper())})
        for o in td["ostrzezenia"]:
            emit({"typ": "log", "tekst": "⚠ " + o})
            emit({"typ": "ostrzezenie", "tekst": o})

    # Limit pamieci: analiza zajmie najwyzej ulamek dostepnego RAM (domyslnie 35%).
    pelna_moc = bool(a.get("pelna_moc", True))
    # pelna moc: wiecej procesow analizy i wiekszy udzial wolnej pamieci (procesy zyja krotko)
    budzet_mb = float(a.get("ram_limit_mb") or budzet_ram_mb(55 if pelna_moc else None))
    BRAMKA["obj"] = BramkaPamieci(budzet_mb * 1e6)
    SPOOL["katalog"] = tempfile.mkdtemp(prefix="cdj-spool-")
    potrzeba_spool = len(pliki) * 120 * 1024
    wolne_spool = shutil.disk_usage(SPOOL["katalog"]).free
    if potrzeba_spool > wolne_spool * 0.9:
        raise ValueError("Za mało miejsca na dysku komputera na wyniki tymczasowe: potrzeba ok. %.0f MB, wolne %.0f MB."
                         % (potrzeba_spool / 1e6, wolne_spool / 1e6))

    pdb_wzor = open(os.path.join(WZORZEC, "export.pdb"), "rb").read()
    f_szablon, s_szablon = szablon_utworu(pdb_wzor)
    dzis = datetime.date.today().isoformat()

    utwory_wg_indeksu = {}
    workers = max(1, int(a.get("workers", 1)))
    cel_mb_s = float(a.get("cel_mb_s", 0) or 0)
    opis = f"Analizuję {len(pliki)} utworów równolegle (do {workers} naraz, limit pamięci RAM ok. {budzet_mb:.0f} MB)"
    if cel_mb_s:
        opis += f" — cel 80%% przepustowości odczytu: {cel_mb_s:.1f} MB/s"
    emit({"typ": "analiza_start", "tekst": opis + "..."})
    
    zakonczone = 0
    errors = []
    ostatnie_budzenie = 0.0  # dotkniecie dysku (tylko odczyt), zeby macOS go nie uspil w trakcie analizy

    kopiarka = None
    if kopiuj_mp3 and a.get("kopiuj_w_tle", True):
        try:
            potrzeba = sum(os.path.getsize(_plik_zrodla(folder, p)) for p in pliki)
            # tylko gdy na pendrive na pewno zmieszczą się wszystkie pliki z zapasem; inaczej zostaje
            # dotychczasowa kolejność, w której brak miejsca jest wykrywany przed zapisem czegokolwiek
            if shutil.disk_usage(root).free > potrzeba * 1.05 + 256 * 1024 * 1024:
                kopiarka = KopiarkaTla(root)
        except OSError:
            kopiarka = None

    # poprawki siatki i cue zrobione w edytorze: zastepuja automatyczne przy kazdym kolejnym zapisie
    korekty = edytor.wczytaj_korekty()
    # siatki i cue z innych programow (rekordbox XML, Traktor, Serato): uzywane, gdy utwor nie ma poprawki z edytora
    imp = None
    if a.get("import_cue", True):
        try:
            import importcue
            imp = importcue.Import(serato=bool(a.get("import_serato", False)))
            if not imp:
                imp = None
        except Exception:  # noqa: BLE001  # import jest dodatkiem
            imp = None

    # okladki szukane w tle w trakcie analizy (z tagow i opcjonalnie z sieci), a nie dopiero po niej
    zapisz_okladki = bool(a.get("okladki", True))
    okl_tlo = OkladkiTla(bool(a.get("okladki_siec")), emit) if zapisz_okladki else None
    
    pula_proc = None
    if len(pliki) >= 4 and os.environ.get("CDJ_PROCESY", "1") == "1":
        try:
            import multiprocessing
            # Ogranicz do max polowy rdzeni zeby nie przegrzewac
            rdz = os.cpu_count() or 4
            n_proc = _liczba_procesow(rdz, pelna_moc, workers, len(pliki), budzet_mb)
            # numpy/Accelerate/ONNX w procesach roboczych po 1 watku (procesy dziedzicza srodowisko przy starcie):
            # wiele procesow po 1 watku jest szybsze niz kilka wielowatkowych walczacych o rdzenie
            for zm in ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS", "VECLIB_MAXIMUM_THREADS",
                       "NUMEXPR_NUM_THREADS"):
                os.environ.setdefault(zm, "1")
            # forkserver jest szybszy niz spawn na macOS: serwer startuje raz, kolejne procesy sa
            # klonowane z gotowej kopii z zaladowanym Pythonem/numpy — eliminuje wielosekundowe
            # opoznienie przy uruchamianiu kazdego zadania.
            try:
                ctx = multiprocessing.get_context("forkserver")
            except Exception:
                ctx = multiprocessing.get_context("spawn")
            pula_proc = concurrent.futures.ProcessPoolExecutor(
                max_workers=n_proc, mp_context=ctx,
                initializer=_init_proces, initargs=(SPOOL["katalog"],))
            emit({"typ": "etap", "tekst": "Analiza w %d procesach (szybsza dla dużych bibliotek)" % n_proc})
        except Exception:  # noqa: BLE001
            pula_proc = None

    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pula:
            fn_an = (lambda *x: _analizuj_jeden_proc(pula_proc, *x)) if pula_proc is not None else _analizuj_jeden
            nazwa_fut = {}
            for nr, rel in enumerate(pliki, 1):
                nazwa_fut[pula.submit(fn_an, folder, root, nr, rel, kopiuj_mp3, dzis, nazwa_folderu)] = rel
            futures = list(nazwa_fut)
            for future in concurrent.futures.as_completed(futures):
                try:
                    utwor, ev = future.result()
                    ev["n"] = len(pliki)
                    if utwor:
                        # zrodlo tonacji wybierane tutaj (procesy analizy nie znaja opcji z okna)
                        utwor["tonacja"] = _wybierz_tonacje(utwor["meta"], utwor.get("tonacja_analiza"))
                        if utwor["tonacja"]:
                            ev["tonacja"] = _opis_tonacji(utwor["tonacja"])
                        else:
                            ev.pop("tonacja", None)
                        utwory_wg_indeksu[ev["i"]] = utwor
                        kor = korekty.get(edytor.klucz_korekty(utwor["pend"], utwor["meta"]["rozmiar"])) if korekty else None
                        um = utwor["meta"]
                        if um.get("przekodowany_mp3"):
                            emit({"typ": "log", "tekst": "♪ %s: przekodowany do MP3 320 kbit/s." % ev["nazwa"]})
                            podsum["mp3_320"] = podsum.get("mp3_320", 0) + 1
                        if um.get("przekodowany_z"):
                            emit({"typ": "log", "tekst": "♻ %s: przekodowany do WAV." % ev["nazwa"]})
                            podsum["przekodowane"] = podsum.get("przekodowane", 0) + 1
                        if not kor:  # poprawka zrobiona jeszcze dla oryginalu
                            kor = _korekta_oryginalu(korekty, utwor, um)
                        if not kor and imp is not None:
                            try:
                                zrodlo_imp = um.get("src_tagow") or utwor["src"]
                                wpis = imp.dla(zrodlo_imp)
                                if wpis:
                                    _zastosuj_import(utwor, wpis, zrodlo_imp)
                                    ev["bpm"] = utwor["bpm"]
                                    podsum["import"] = podsum.get("import", 0) + 1
                                    emit({"typ": "log", "tekst": "⇣ %s: siatka i cue z programu %s." % (
                                        ev["nazwa"], importcue.NAZWY.get(wpis.get("zrodlo"), "?"))})
                            except Exception as e:  # noqa: BLE001
                                emit({"typ": "log", "tekst": "⚠ %s: nie udało się zastosować importu (%s)." % (ev["nazwa"], e)})
                        if kor:
                            try:
                                _zastosuj_korekte(utwor, kor)
                                ev["bpm"] = utwor["bpm"]
                                podsum["korekty"] = podsum.get("korekty", 0) + 1
                                emit({"typ": "log", "tekst": "✎ %s: Twoja poprawka siatki i cue z edytora." % ev["nazwa"]})
                            except Exception as e:  # noqa: BLE001
                                emit({"typ": "log", "tekst": "⚠ %s: nie udało się zastosować poprawki z edytora (%s)." % (ev["nazwa"], e)})
                        podsum["z_pamieci"] = podsum.get("z_pamieci", 0) + (1 if ev.get("z_pamieci") else 0)
                        podsum["z_pendrive"] = podsum.get("z_pendrive", 0) + (1 if ev.get("z_pendrive") else 0)
                        podsum["tagi_z_nazw"] = podsum.get("tagi_z_nazw", 0) + (1 if utwor["meta"].get("z_nazwy") else 0)
                        podsum["dlugie"] = podsum.get("dlugie", 0) + (1 if ev.get("dlugi") else 0)
                        if ev.get("uszkodzony"):
                            podsum["uszkodzone"] = podsum.get("uszkodzone", 0) + 1
                            podsum["ostrzezenia"] = [o for o in podsum["ostrzezenia"] if not o.startswith("Uszkodzone pliki audio")] + [
                                "Uszkodzone pliki audio: %d. Mogą zacinać się na CDJ. Lista jest w dzienniku; naprawa: „Przekoduj do WAV” w edytorze." % podsum["uszkodzone"]]
                        if ev.get("niekonczone"):
                            # Probki niekonczone to osobny problem niz bledy dekodowania (uszkodzony):
                            # tam plik moze zacinac sie na CDJ i pomaga przekodowanie do WAV, tu audio
                            # zostalo wyczyszczone (cisza zamiast inf/NaN) i utwor zapisuje sie normalnie.
                            podsum["niekonczone"] = podsum.get("niekonczone", 0) + 1
                            emit({"typ": "log", "tekst": "⚠ %s: %d próbek niekończących (inf/NaN) w audio — wyczyszczone (zastąpione ciszą)." % (ev["nazwa"], ev["niekonczone"])})
                            podsum["ostrzezenia"] = [o for o in podsum["ostrzezenia"] if not o.startswith("Próbki niekończące")] + [
                                "Próbki niekończące (inf/NaN) wyczyszczone: %d utworów. Szczegóły w dzienniku." % podsum["niekonczone"]]
                        if ev.get("dostawcy_sieci") and not podsum.get("dostawcy_sieci"):
                            # Dostawcy sieci BeatThis: raz na eksport, przy pierwszym utworze
                            # policzonym siecia (sesja powstaje leniwie w procesie roboczym).
                            podsum["dostawcy_sieci"] = ev["dostawcy_sieci"]
                            if "CoreMLExecutionProvider" in ev["dostawcy_sieci"]:
                                emit({"typ": "log", "tekst": "Sieć BeatThis: CoreML (MLProgram, %s) + CPU." % (ev.get("jednostki_coreml") or "?")})
                            else:
                                emit({"typ": "log", "tekst": "Sieć BeatThis: tylko CPU."})
                        if ev.get("uwaga_sieci") and not podsum.get("uwaga_sieci"):
                            podsum["uwaga_sieci"] = ev["uwaga_sieci"]
                            emit({"typ": "log", "tekst": "⚠ %s" % ev["uwaga_sieci"]})
                        if kopiarka is not None:
                            kopiarka.dodaj(utwor)
                        if okl_tlo is not None:
                            okl_tlo.dodaj(ev["i"], utwor)
                    emit(ev)
                    if utwor:
                        emit({"typ": "log", "tekst": _opis_utworu(ev, utwor)})
                    if ev.get("dlugi"):
                        tem = ev["dlugi"]["tempa"]
                        emit({"typ": "log", "tekst": "Długi utwór %s: %d min, analiza w %d odcinkach, %s." % (
                            ev["nazwa"], round(ev["czas"] / 60), ev["dlugi"]["odcinkow"],
                            "stałe tempo %.2f BPM" % tem[0] if len(tem) == 1 else
                            "siatka dynamiczna, tempa: " + ", ".join("%.2f" % t for t in tem[:12])
                            + (" …" if len(tem) > 12 else ""))})
                except Exception as e:  # noqa: BLE001
                    brak = _odlaczony(folder, root)
                    if brak:  # dysk zniknal w trakcie: nie oznaczamy reszty utworow jako "zle MP3"
                        for f in futures:
                            f.cancel()
                        raise CDJError("volume gone: %s" % brak, code="DYSK_ODLACZONY", user_message=(
                            "Dysk %s został odłączony w trakcie pracy (przeanalizowano %d z %d utworów). Na pendrive nic "
                            "nie zostało zapisane. Podłącz go ponownie i uruchom zapis jeszcze raz: przeanalizowane już "
                            "utwory wezmę z pamięci podręcznej. Jeśli dysk odłącza się często, sprawdź kabel, użyj "
                            "portu bez rozgałęźnika (dysk na USB może potrzebować więcej prądu) i wyłącz w Ustawieniach "
                            "systemowych → Bateria/Energia usypianie dysków." % (brak, zakonczone, len(pliki))))
                    emit({"typ": "utwor_blad", "nazwa": nazwa_fut.get(future, "?").replace(os.sep, "/"),
                          "tekst": e.user_message if isinstance(e, CDJError) else str(e),
                          **({"kod": e.code} if isinstance(e, CDJError) else {})})
                    errors.append(e)
            
                zakonczone += 1
                if zakonczone % 20 == 0:  # limit pamieci podrecznej takze w trakcie eksportu (nie tylko na koncu)
                    _cache_przytnij(_T0)  # plikow z tego eksportu nie ruszamy: sa jeszcze potrzebne
                if time.time() - ostatnie_budzenie >= BUDZ_DYSK_CO_S:
                    # pendrive (i dysk z muzyka, gdy to inny dysk) spi, gdy dlugo nic na nim nie robi;
                    # dotkniecie tylko do odczytu, bez zapisu, wiec nie przeszkadza kopiarce w tle
                    _budz_dysk(root)
                    _budz_dysk(folder)
                    ostatnie_budzenie = time.time()
                emit({"typ": "postep_analizy", "i": zakonczone, "n": len(pliki),
                      "w_tle": kopiarka.plikow if kopiarka is not None else None})
    except BaseException:
        if kopiarka is not None:
            kopiarka.zakoncz(przerwij=True)
        if okl_tlo is not None:
            okl_tlo.przerwij()
        if pula_proc is not None:
            pula_proc.shutdown(wait=False)
        raise
    if pula_proc is not None:
        pula_proc.shutdown(wait=True)
    t_analiza = time.time() - _T0
    podsum.update(pominiete=len(errors), analiza_s=round(t_analiza), s_na_utwor=round(t_analiza / max(1, zakonczone), 2))
    emit({"typ": "log", "tekst": "Analiza: %d utworów w %.1f min (%.1f s na utwór)." % (
        zakonczone, t_analiza / 60, t_analiza / max(1, zakonczone))})
    if podsum.get("z_pendrive"):
        emit({"typ": "log", "tekst": "Bez analizy, proste z pendrive'a: %d utworów (wynik z poprzedniego "
              "zapisu na ten nosnik)." % podsum["z_pendrive"]})
    if kopiarka is not None:
        emit({"typ": "etap", "tekst": "Kończę kopiowanie w tle..." + _t()})
        t_k = time.time()
        # pasek i czas do konca: bajty, ktore zostaly do skopiowania po analizie
        od, pozostalo = kopiarka.zapisane, max(0, kopiarka.w_kolejce - kopiarka.zapisane)
        emit({"typ": "kopiuj_start", "razem": pozostalo, "n": kopiarka.plikow})
        kopiarka.zakoncz(postep=lambda z, r: emit({"typ": "kopiuj_bajty", "zrobione": min(pozostalo, max(0, z - od)),
                                                    "razem": pozostalo}))
        if kopiarka.bajtow:
            emit({"typ": "log", "tekst": "Po analizie czekanie na kopiowanie: %.1f min." % ((time.time() - t_k) / 60)})
        emit({"typ": "log", "tekst": "W tle skopiowano %d plików (%.0f MB)%s." % (
            kopiarka.plikow, kopiarka.bajtow / 1e6,
            "; reszta zostanie skopiowana teraz (%s)" % kopiarka.blad if kopiarka.blad else "")})
    
    utwory = [utwory_wg_indeksu[i] for i in sorted(utwory_wg_indeksu)]
    if a.get("filtr"):  # filtr kolekcji: tylko utwory spelniajace kryteria trafia na pendrive
        przed = len(utwory)
        utwory = playlisty.filtr_kolekcji(utwory, a["filtr"])
        emit({"typ": "log", "tekst": "Filtr kolekcji: %d z %d utworów." % (len(utwory), przed)})
        if not utwory:
            raise ValueError("Filtr kolekcji nie zostawił żadnego utworu.")
    if not utwory:
        msg = "Żaden utwór nie został przeanalizowany."
        if errors:
            msg += f" Błędy: {errors[0].user_message if hasattr(errors[0], 'user_message') else str(errors[0])}"
        raise ValueError(msg)

    emit({"typ": "etap", "tekst": "Przygotowuję bazę danych..." + _t()})
    pioneer = os.path.join(root, "PIONEER")
    stary_pdb_sciezka = os.path.join(pioneer, "rekordbox", "export.pdb")
    scalaj = (not a.get("zastap_pioneer", False)) and os.path.isfile(stary_pdb_sciezka)
    lib = {"utwory": [], "artysci": [], "albumy": [], "drzewo": [], "wpisy": []}
    if scalaj:
        try:
            stary_pdb = open(stary_pdb_sciezka, "rb").read()
            lib = pw.czytaj_biblioteke(stary_pdb)
        except Exception as e:
            raise ValueError("Nie mogę bezpiecznie odczytać biblioteki zapisanej już na pendrive (%s). "
                             "Nic nie zostało zmienione. Wybierz opcję zastąpienia zawartości (zrobię kopię zapasową) "
                             "albo użyj innego pendrive'a." % e)
        pdb_wzor = stary_pdb
        if _na_wolumenie(root):
            try:
                kopia_pdb = kopia_zapasowa_pdb(stary_pdb_sciezka, root)
                emit({"typ": "kopia", "sciezka": kopia_pdb})
            except OSError:
                pass

    artysci = {n: aid for aid, n in lib["artysci"]}
    artysci_nast = max([aid for aid, _ in lib["artysci"]] + [0]) + 1
    albumy = {n: alid for alid, _, n in lib["albumy"]}
    albumy_nast = max([alid for alid, _, _ in lib["albumy"]] + [0]) + 1
    for u in utwory:
        if u["meta"]["artysta"] not in artysci:
            artysci[u["meta"]["artysta"]] = artysci_nast
            artysci_nast += 1
        if u["meta"]["album"] not in albumy:
            albumy[u["meta"]["album"]] = albumy_nast
            albumy_nast += 1

    # Dwa rozne utwory moga dac ten sam hash katalogu analizy (200003 mozliwych wartosci); CDJ czyta sciezke
    # z bazy, wiec kolizje rozwiazujemy przez wybranie kolejnego wolnego katalogu.
    nowe_sciezki = {u["pend"] for u in utwory}
    zajete = {s["analyze_path"] for _, s in lib["utwory"] if s["file_path"] not in nowe_sciezki}
    for u in utwory:
        k = 0
        analiza = u["analiza"]
        while analiza in zajete:
            k += 1
            analiza = sciezka_analizy(u["pend"], k)
        u["analiza"] = analiza
        zajete.add(analiza)

    # Hot cue: w DAT tylko A-C (tyle zna firmware CDJ-2000; deck nadpisujac DAT psul dalsze wpisy), w EXT do 6.
    # Mod RaftTone v1.1 bierze bank D-F z EXT (sprawdzone na decku 2026-11-04).

    # tonacje: tabela kluczy (typ 5) wspolna dla calej biblioteki; istniejace wpisy zachowujemy
    zapisz_tonacje = bool(a.get("tonacja", False))
    notacja = "camelot" if a.get("notacja") == "camelot" else "klasyczna"
    klucze = {n: kid for kid, n in lib.get("klucze", [])}
    klucze_nast = max(list(klucze.values()) + [0]) + 1
    zmiana_kluczy = False

    def id_klucza(u):
        nonlocal klucze_nast, zmiana_kluczy
        if not zapisz_tonacje or not u.get("tonacja"):
            return None
        nm = tonacja.nazwa(u["tonacja"][0], u["tonacja"][1], notacja)
        if nm not in klucze:
            klucze[nm] = klucze_nast
            klucze_nast += 1
            zmiana_kluczy = True
        return klucze[nm]

    # okladki z tagow plikow: miniatury 80/240 px w PIONEER/Artwork/00001, tabela 13 jak w rekordboxie
    art_dla, art_pliki, art_wiersze = {}, [], []
    if zapisz_okladki:
        emit({"typ": "etap", "tekst": "Okładki albumów..." + _t()})
        obrazy = [okl_tlo.wynik(i, utwory_wg_indeksu[i]) for i in sorted(utwory_wg_indeksu)]
        okl_tlo.zakoncz()
        podsum.update(okladki=sum(1 for r in obrazy if r), okladki_z_sieci=okl_tlo.z_sieci,
                      bez_okladki=sum(1 for r in obrazy if not r))
        if okl_tlo.siec is not None and okl_tlo.szukano:
            emit({"typ": "log", "tekst": "Okładki z sieci (Deezer, iTunes): znaleziono %d z %d%s." % (
                okl_tlo.z_sieci, okl_tlo.szukano,
                "; brak połączenia z siecią, pominięto resztę" if okl_tlo.siec.wylaczone else "")})
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pula:
            unikalne = {}
            for r in obrazy:
                if r:
                    unikalne.setdefault(r[0], r[1])
            mini = dict(zip(unikalne, pula.map(lambda ob: okladki.miniatury(ob, FFMPEG), unikalne.values())))
        stare_art = {s["file_path"]: f["artwork"] for f, s in lib["utwory"]}
        uzywane = {f["artwork"] for f, s in lib["utwory"] if s["file_path"] not in nowe_sciezki and f["artwork"]}
        nast_art = max(list(uzywane) + [0]) + 1
        id_obrazu = {}
        for u, r in zip(utwory, obrazy):
            if not r or not mini.get(r[0]):
                continue
            if r[0] not in id_obrazu:
                stary = stare_art.get(u["pend"], 0)
                if stary and stary not in uzywane and stary not in id_obrazu.values():
                    id_obrazu[r[0]] = stary  # ten sam utwor ponownie: ta sama nazwa pliku okladki
                else:
                    while nast_art in id_obrazu.values():
                        nast_art += 1
                    id_obrazu[r[0]] = nast_art
                    nast_art += 1
            art_dla[u["pend"]] = id_obrazu[r[0]]
        for h, aid in id_obrazu.items():
            sciezka_bazy, mala, duza = okladki.sciezki(aid)
            art_pliki.append((mala, mini[h][0]))
            art_pliki.append((duza, mini[h][1]))
        art_wiersze = sorted([(aid, pth) for aid, pth in lib.get("okladki", []) if aid in uzywane]
                             + [(aid, okladki.sciezki(aid)[0]) for aid in id_obrazu.values()])
        bez = sum(1 for r in obrazy if not r)
        emit({"typ": "log", "tekst": "Okładki: %d utworów z okładką (%d różnych obrazów), %d bez okładki."
              % (len(art_dla), len(id_obrazu), bez)})

    kodowane = [(f, s) for f, s in lib["utwory"]]
    wg_sciezki = {s["file_path"]: i for i, (f, s) in enumerate(kodowane)}
    nast_id = max([f["id"] for f, _ in kodowane] + [0]) + 1
    id_nowych = []
    nadane = _oceny_wczytaj()      # oceny, ktore narzedzie samo wpisalo poprzednio
    nadane_teraz = {}
    zdjete = set()
    for u in utwory:
        m = u["meta"]
        pola = dict(
            artist=artysci[m["artysta"]], album=albumy[m["album"]],
            sample_rate=m["sr"], file_size=m["rozmiar"],
            bitrate=m["bitrate"], track_no=m["nr"], tempo=int(round(u["bpm"] * 100)), year=m["rok"],
            duration=int(m["czas"]), depth=m["bity"], unk90=m["typ_pliku"], disc=m["dysk"], unk20=u["crc"]
        )
        klucz_oceny = _sciezka_oryginalu(u)
        if ULUBIONE["on"] and klucz_oceny in ULUBIONE["sciezki"]:
            u["ulubiony"] = True
            pola["color"] = ULUBIONE["kolor"]  # 1 = rozowy, jak w rekordboxie (0 = bez koloru)
            # 0-5 gwiazdek, jak w bazie rekordboxa: ocena z Apple Music bez zmian, serduszko bez oceny = 5
            pola["rating"] = _ocena_ulubionego(ULUBIONE["oceny"].get(klucz_oceny) or 0)
            nadane_teraz[klucz_oceny] = pola["rating"]
        kid = id_klucza(u)
        if kid is not None:
            pola["key"] = kid
        if zapisz_okladki:
            pola["artwork"] = art_dla.get(u["pend"], 0)
        napisy = dict(
            title=m["tytul"], filename=os.path.basename(u["pend"]), file_path=u["pend"],
            analyze_path=u["analiza"], analyze_date=dzis,
            comment=m.get("komentarz", ""),
            s4="",  # jak w eksporcie Rekordboxa (szablon mial "1")
            # Hot Cue Auto Load: domyslnie wylaczone (hot cue tylko zaznaczone, ladowane recznie przez CALL);
            # "ON" jak w Rekordboksie, gdy odtwarzacz ma w UTILITY ustawienie rekordbox SETTING
            autoload="ON" if a.get("autoload") else "",
        )
        if m.get("przekodowany_z"):
            stara = os.path.splitext(u["pend"])[0] + m["przekodowany_z"]  # kopia WAV zamiast oryginalu
        elif m.get("przekodowany_mp3"):
            stara = os.path.splitext(u["pend"])[0] + m["przekodowany_mp3_z"]  # MP3 320 zamiast oryginalu
        else:
            stara = None
        if stara and u["pend"] not in wg_sciezki and stara in wg_sciezki:  # kopia zamiast oryginalu
            wg_sciezki[u["pend"]] = wg_sciezki.pop(stara)
        if u["pend"] in wg_sciezki:  # ten sam plik analizowany ponownie: zachowaj id, gatunek, ocene, odtworzenia
            i = wg_sciezki[u["pend"]]
            f, s = dict(kodowane[i][0]), dict(kodowane[i][1])
            f.update(pola); s.update(napisy)
            if ULUBIONE["on"] and not u.get("ulubiony") and f.get("color") == ULUBIONE["kolor"]:
                # wczesniej ulubiony (rozowy kolor z poprzedniego eksportu), teraz juz nie: zdejmujemy kolor,
                # a gwiazdki tylko wtedy, gdy wpisalo je narzedzie i nikt ich nie zmienil (patrz _reset_ulubionego)
                if _reset_ulubionego(f, nadane.get(klucz_oceny)):
                    zdjete.add(klucz_oceny)
            kodowane[i] = (f, s)
            id_nowych.append(f["id"])
        else:
            f = dict(f_szablon)
            f.update(key=0)
            f.update(artwork=0)
            f.update(pola, id=nast_id, label=0, composer=0, orig_artist=0,
                     remixer=0, plays=0)
            s = dict(s_szablon)
            s.update(napisy, date_added=dzis, lyricist="", release_date="", mix_name="")
            wg_sciezki[u["pend"]] = len(kodowane)
            kodowane.append((f, s))
            id_nowych.append(nast_id)
            nast_id += 1

    if ULUBIONE["on"]:  # zapamietujemy wlasne oceny, zeby odroznic je od ocen ustawionych w rekordboxie
        nowe = dict(nadane)
        for k in zdjete:
            nowe.pop(k, None)
        nowe.update(nadane_teraz)
        _oceny_zapisz(nowe)

    def zgrupowane(budowniki):
        """Wiersze z poprawnym przesunieciem (0x20 * numer w obrebie strony)."""
        sztuki = pw.rows_per_pages([b(0) for b in budowniki])
        out, k = [], 0
        for grupa in sztuki:
            for j in range(len(grupa)):
                out.append(budowniki[k](0x20 * j))
                k += 1
        return out

    nazwa_pl = a.get("playlista") or "Tracks"
    drzewo = list(lib["drzewo"])
    wpisy = list(lib["wpisy"])

    def wezel(rodzic, nazwa, folder):
        """Istniejacy wezel drzewa playlist (rodzic, nazwa, typ) albo nowy na koncu listy rodzica."""
        for par, srt, pid, fold, n in drzewo:
            if par == rodzic and bool(fold) == folder and n == nazwa:
                return pid
        pid = max([p for _, _, p, _, _ in drzewo] + [0]) + 1
        srt = max([s for par, s, _, _, _ in drzewo if par == rodzic] + [-1]) + 1
        drzewo.append((rodzic, srt, pid, folder, nazwa))
        return pid

    dotkniete = set()  # playlisty, do ktorych cos dopisano (do ewentualnego sortowania)

    def dodaj_do(pl_id, tidy):
        dotkniete.add(pl_id)
        juz = {tid for _, tid, pid in wpisy if pid == pl_id}
        idx = max([e for e, _, pid in wpisy if pid == pl_id] + [0])
        for tid in tidy:
            if tid not in juz:
                idx += 1
                wpisy.append((idx, tid, pl_id))
                juz.add(tid)

    # podfoldery zrodla -> foldery playlist (widok Playlist odwzorowuje uklad folderow; w widoku Folder
    # CDJ-2000 nie pokazuje BPM z bazy, a w widoku Playlist tak)
    def katalog(u):
        if bib:  # biblioteka: playlisty biora sie z Apple Music, nie z folderow
            return ()
        rel = os.path.relpath(u["meta"].get("src_tagow") or u["src"], folder).replace(os.sep, "/")
        return tuple(unicodedata.normalize("NFC", c)[:60] for c in rel.split("/")[:-1])

    kat_utworow = [katalog(u) for u in utwory]
    if a.get("bez_playlisty"):  # przekodowanie utworu z edytora: zostaje w swoich playlistach
        pass
    elif a.get("playlisty_z_folderow", True) and any(kat_utworow):
        z_podfolderami = {p[:k] for p in kat_utworow for k in range(len(p))}

        def folder_id(prefix):
            pid = wezel(0, nazwa_pl, True)
            for nazwa in prefix:
                pid = wezel(pid, nazwa, True)
            return pid

        grupy = {}
        for p, tid in zip(kat_utworow, id_nowych):
            if p in z_podfolderami or not p:  # katalog z podkatalogami: jego pliki w playliscie wewnatrz
                pl = wezel(folder_id(p), p[-1] if p else nazwa_pl, False)
            else:
                pl = wezel(folder_id(p[:-1]), p[-1], False)
            grupy.setdefault(pl, []).append(tid)
        for pl, tidy in grupy.items():
            dodaj_do(pl, tidy)
    else:
        dodaj_do(wezel(0, nazwa_pl, False), id_nowych)

    # biblioteka Apple Music: kazda playlista z Apple Music staje sie playlista na pendrive (kolejnosc wpisow
    # jak w Apple Music; utwory pominiete przy analizie po prostu nie trafiaja do playlisty)
    if bib and not a.get("bez_playlisty"):
        tid_sciezki = {}
        for u, tid in zip(utwory, id_nowych):
            tid_sciezki[os.path.normpath(u["meta"].get("src_tagow") or u["src"])] = tid
        for pl_bib in bib["playlisty"]:
            tidy = [tid_sciezki[p] for p in (os.path.normpath(x) for x in pl_bib["pliki"]) if p in tid_sciezki]
            if tidy:
                # foldery z Apple Music sa odtwarzane jako foldery drzewa playlist (nie prefiks w nazwie)
                pid = 0
                for nazwa_folderu in pl_bib.get("foldery") or []:
                    pid = wezel(pid, nazwa_folderu, True)
                dodaj_do(wezel(pid, pl_bib["nazwa"], False), tidy)
                emit({"typ": "log", "tekst": "Playlista „%s” (Apple Music): %d utworów." % (
                    " · ".join(list(pl_bib.get("foldery") or []) + [pl_bib["nazwa"]]), len(tidy))})

    # ulubione z Apple Music: wlasna playlista (kolor i gwiazdki wpisane wyzej w wierszach bazy)
    if ULUBIONE["on"] and not a.get("bez_playlisty"):
        tidy = [tid for u, tid in zip(utwory, id_nowych) if u.get("ulubiony")]
        if tidy:
            dodaj_do(wezel(0, ULUBIONE["nazwa"], False), tidy)
            emit({"typ": "log", "tekst": "Playlista „%s” (ulubione z Apple Music): %d utworów (kolor różowy, gwiazdki z oceny)."
                  % (ULUBIONE["nazwa"], len(tidy))})

    # inteligentne playlisty (reguly BPM / Camelot / gatunek / artysta / komentarz) i podobne utwory:
    # dzialaja na utworach z tej analizy (te, ktore juz sa na pendrive, nie biora udzialu)
    for regula in a.get("inteligentne_playlisty") or []:
        tidy = [tid for u, tid in zip(utwory, id_nowych) if playlisty.pasuje(u, regula)]
        nazwa_r = regula.get("nazwa") or "Inteligentna"
        if tidy:
            dodaj_do(wezel(0, nazwa_r, False), tidy)
        emit({"typ": "log", "tekst": "Playlista „%s”: %d utworów." % (nazwa_r, len(tidy))})
    if a.get("podobne"):
        p = a["podobne"]
        szukaj = (p.get("szukaj") or "").strip().lower()
        seedy = [u for u in utwory if szukaj and szukaj in os.path.basename(u["pend"]).lower()]
        if not seedy:
            emit({"typ": "log", "tekst": "Podobne utwory: nie znaleziono utworu „%s”." % p.get("szukaj", "")})
        else:
            seed = seedy[0]
            tidy = [tid for u, tid in zip(utwory, id_nowych) if u is seed or playlisty.podobne(seed, u, float(p.get("procent", 3)))]
            nazwa_p = p.get("nazwa") or "Podobne"
            if tidy:
                dodaj_do(wezel(0, nazwa_p, False), tidy)
            emit({"typ": "log", "tekst": "Playlista „%s” (od: %s): %d utworów." % (nazwa_p, os.path.basename(seed["pend"]), len(tidy))})

    # sortowanie playlist: CDJ pokazuje utwory w kolejnosci wpisow, wiec przestawiamy wpisy w bazie
    # (stare i nowe razem); BPM i tonacja z analizy nowych utworow, a z bazy dla tych, ktore juz tam sa
    tryb_sort = a.get("sortuj_playlisty")
    if tryb_sort in ("bpm", "klucz") and dotkniete:
        nazwy_kluczy = {kid: n for kid, n in lib.get("klucze", [])}
        pozycje = {}  # id utworu -> (pozycja tonacji albo None, BPM)
        for f, _s in lib["utwory"]:
            nazwa_k = nazwy_kluczy.get(f.get("key"))
            pozycje[f["id"]] = (tonacja.pozycja_nazwy(nazwa_k), f["tempo"] / 100.0)
        for u, tid in zip(utwory, id_nowych):
            poz = tonacja.pozycja_tonacji(u["tonacja"][0], u["tonacja"][1]) if u.get("tonacja") else None
            pozycje[tid] = (poz, u["bpm"])
        for pl_id in dotkniete:
            czesc = [w for w in wpisy if w[2] == pl_id]
            reszta = [w for w in wpisy if w[2] != pl_id]
            czesc.sort(key=lambda w: tonacja.klucz_kolejnosci(tryb_sort, *pozycje.get(w[1], (None, 0.0))))
            wpisy[:] = reszta + [(i + 1, tid, pl_id) for i, (_, tid, _) in enumerate(czesc)]

    tabele = {
        0: zgrupowane([(lambda sh, f=f, s=s: pw.track_row(sh, f, s)) for f, s in kodowane]),
        2: zgrupowane([(lambda sh, aid=aid, n=n: pw.artist_row(sh, aid, n)) for n, aid in artysci.items()]),
        3: zgrupowane([(lambda sh, alid=alid, n=n, ar=ar: pw.album_row(sh, alid, ar, n))
                       for n, alid, ar in ((n, alid, dict((x[0], x[1]) for x in lib["albumy"]).get(alid, 0))
                                           for n, alid in albumy.items())]),
        7: [pw.playlist_tree_row(par, srt, pid, fold, n) for par, srt, pid, fold, n in drzewo],
        8: [pw.playlist_entry_row(e, tid, pid) for e, tid, pid in wpisy],
    }
    if zmiana_kluczy:  # nowe nazwy tonacji: tabela kluczy od nowa (stare wpisy zachowuja swoje id)
        tabele[pw.TYPE_KEYS] = [pw.key_row(kid, n) for n, kid in sorted(klucze.items(), key=lambda x: x[1])]
    if art_wiersze:  # wiersze uzywanych okladek (bez pustych wpisow wzorca)
        tabele[pw.TYPE_ARTWORK] = [pw.art_row(aid, pth) for aid, pth in art_wiersze]
    pdb = pw.zbuduj_pdb(pdb_wzor, tabele)

    pioneer = os.path.join(root, "PIONEER")
    zapisz_2ex = bool(a.get("trzy_pasma", False))
    dat_bajty = sum(u["dat_len"] + u["ext_len"] + (u.get("ex2_len", 0) if zapisz_2ex else 0) for u in utwory)
    dane_bajty = dat_bajty + len(pdb) + sum(len(b) for _, b in art_pliki)
    stat = os.path.join(WZORZEC, "PIONEER")
    
    szablony = []
    for dp, _, fn in os.walk(stat):
        for nm in fn:
            src = os.path.join(dp, nm)
            rel = os.path.relpath(src, stat)
            szablony.append((src, os.path.join(pioneer, rel), os.path.getsize(src)))
    
    def _juz_na_miejscu(u):
        try:
            return os.path.getsize(os.path.join(root, u["pend"].lstrip("/"))) == u["meta"]["rozmiar"]
        except OSError:
            return False

    wolne = shutil.disk_usage(root).free
    do_zapisu = dane_bajty + sum(rozmiar for _, dst, rozmiar in szablony
                                 if a.get("zastap_pioneer", False) or not os.path.exists(dst))
    do_zapisu += sum(u["meta"]["rozmiar"] for u in utwory if not _juz_na_miejscu(u)) if kopiuj_mp3 else 0
    
    odzysk = 0
    if a.get("zastap_pioneer", False) and os.path.isdir(pioneer):
        for dp, _, fn in os.walk(pioneer):
            for nm in fn:
                try:
                    odzysk += os.path.getsize(os.path.join(dp, nm))
                except OSError:
                    pass
    else:
        docelowe = [os.path.join(pioneer, "rekordbox", "export.pdb")]
        docelowe.extend(os.path.join(root, u["analiza"].lstrip("/")) for u in utwory)
        if kopiuj_mp3:
            docelowe.extend(os.path.join(root, u["pend"].lstrip("/")) for u in utwory if not _juz_na_miejscu(u))
        for p in docelowe:
            try:
                odzysk += os.path.getsize(p)
            except OSError:
                pass
    
    if do_zapisu > wolne + odzysk + 1024 * 1024:
        raise DiskSpaceError(
            dane_bajty / 1e6,
            (wolne + odzysk) / 1e6
        )
    
    # Podsumowanie przed zapisem: ile utworow dojdzie, ile zostanie zaktualizowanych, ile zostanie bez zmian.
    if not a.get("zastap_pioneer", False):
        do_dopisania = sum(1 for u in utwory if u["pend"] not in wg_sciezki)
        zaktualizowane = len(utwory) - do_dopisania
        bez_zmian = len(kodowane) - zaktualizowane
        emit({"typ": "log", "tekst": "Plan zapisu: dodam %d nowych, zaktualizuję %d, zostawię %d bez zmian." % (
            do_dopisania, zaktualizowane, bez_zmian)})
    emit({
        "typ": "etap",
        "tekst": f"Waveformy i baza CDJ: {dane_bajty/1e6:.2f} MB"
                 + (f"; MP3 do skopiowania: {sum(u['meta']['rozmiar'] for u in utwory)/1e6:.2f} MB" if kopiuj_mp3 else "")
                 + ". Zapisuję pliki..."
    })

    na_dysku = _na_wolumenie(root)
    if a.get("zastap_pioneer", False) and os.path.isdir(pioneer):
        if na_dysku:
            emit({"typ": "etap", "tekst": "Robię kopię zapasową dotychczasowego folderu PIONEER..."})
            pominiete = []
            cel = kopia_zapasowa(pioneer, root, pominiete, lambda i, n: emit(
                {"typ": "etap", "tekst": "Robię kopię zapasową dotychczasowego folderu PIONEER... (%d/%d)" % (i, n)}))
            emit({"typ": "kopia", "sciezka": cel})
            if pominiete:
                emit({"typ": "log", "tekst": "Kopia zapasowa: pominięto %d nieczytelnych plików (zostaną zapisane od "
                      "nowa), np. %s" % (len(pominiete), "; ".join("%s (%s)" % p for p in pominiete[:3]))})
            pliki_moda = {}
            for nm in PLIKI_MODA:
                try:
                    with open(os.path.join(pioneer, nm), "rb") as fh:
                        pliki_moda[nm] = fh.read()
                except OSError:
                    pass
            
            def pomin_znikniety_sidecar(func, sciezka, exc_info):
                blad = exc_info[1]
                if isinstance(blad, FileNotFoundError) and os.path.basename(sciezka).startswith("._"):
                    return
                raise blad

            shutil.rmtree(pioneer, onerror=pomin_znikniety_sidecar)
            if pliki_moda:
                os.makedirs(pioneer, exist_ok=True)
                for nm, bajty in pliki_moda.items():
                    with open(os.path.join(pioneer, nm), "wb") as fh:
                        fh.write(bajty)
                emit({"typ": "log", "tekst": "Zachowano pliki moda RaftTone (%s): siatka i hot cue poprawione na decku."
                      % ", ".join(sorted(pliki_moda))})
        else:
            emit({"typ": "etap", "tekst": "Wybrany katalog nie jest pendrive'em, nie usuwam starego folderu PIONEER."})

    emit({"typ": "etap", "tekst": "Zapisuję pliki na pendrive..." + _t()})
    if _na_wolumenie(root):
        # Spotlight nie ma indeksować pendrive'a: indeksowanie blokuje później jego wysunięcie
        for znacznik in (".metadata_never_index",):
            try:
                open(os.path.join(root, znacznik), "a").close()
            except OSError:
                pass
    for dp, dn, fn in os.walk(stat):
        rel = os.path.relpath(dp, stat)
        for nm in fn:
            dst = os.path.join(pioneer, rel, nm)
            if not os.path.exists(dst):
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                if nm == "DEVSETTING.DAT" and rel == ".":  # domyslny tryb waveform: trzy pasma
                    with open(os.path.join(dp, nm), "rb") as fh, open(dst, "wb") as out:
                        out.write(devsetting_waveform(fh.read()))
                else:
                    shutil.copy2(os.path.join(dp, nm), dst)
    
    os.makedirs(os.path.join(pioneer, "rekordbox"), exist_ok=True)
    
    # Pliki analizy: zapisujemy tylko te, ktore zmienily sie od poprzedniego zapisu na ten sam pendrive.
    # W pamieci podrecznej na komputerze jest suma kontrolna i stan pliku po naszym zapisie; plik nietkniety
    # (ten sam rozmiar i data) nie jest czytany ani nadpisywany. Deck (mod) albo rekordbox, ktory zmienil plik,
    # ma inna date, wiec jego plik jest zapisywany od nowa - tak jak dotad.
    man = _manifest_wczytaj(root) if not a.get("zastap_pioneer", False) else {}
    man_nowy = dict(man)
    bez_zmian = 0
    for u in utwory:
        dst = os.path.join(root, u["analiza"].lstrip("/"))
        cel_2ex = os.path.splitext(dst)[0] + ".2EX"
        dane = {"d": _bajty_pliku(u["dat_plik"], u["dat"]), "e": _bajty_pliku(u["ext_plik"], u["ext"])}
        cele = {"d": dst, "e": os.path.splitext(dst)[0] + ".EXT"}
        if zapisz_2ex and u.get("ex2_len"):
            dane["x"] = _bajty_pliku(u.get("ex2_plik"), u.get("ex2") or b"")
            cele["x"] = cel_2ex
        stary = man.get(u["analiza"]) or {}
        wpis, zgodny = {}, True
        for klucz, bajty in dane.items():
            try:
                st = os.stat(cele[klucz])
            except OSError:
                zgodny = False
                wpis[klucz] = [len(bajty), hashlib.sha1(bajty).hexdigest(), None]
                continue
            wpis[klucz] = [len(bajty), hashlib.sha1(bajty).hexdigest(), [st.st_size, st.st_mtime_ns]]
            if not (stary.get(klucz) and stary[klucz][:2] == wpis[klucz][:2]
                    and stary[klucz][2] == wpis[klucz][2]):
                zgodny = False
        if zgodny and stary:
            bez_zmian += 1
        else:
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            for klucz, cel_pliku in cele.items():
                with open(cel_pliku, "wb") as fh:
                    fh.write(dane[klucz])
            for klucz in dane:  # stan po naszym zapisie (tego szukamy przy nastepnym razie)
                st = os.stat(cele[klucz])
                wpis[klucz][2] = [st.st_size, st.st_mtime_ns]
        man_nowy[u["analiza"]] = wpis
        if not (zapisz_2ex and u.get("ex2_len")) and os.path.exists(cel_2ex):
            try:  # bez opcji nie zostawiamy starego .2EX obok nowych DAT/EXT
                os.remove(cel_2ex)
            except OSError:
                pass
    # manifest trzyma tylko utwory z biezacego eksportu: wpisy usunietych utworow nie rosna w nieskonczonosc
    man_nowy = {k: v for k, v in man_nowy.items() if k in {u["analiza"] for u in utwory}}
    _manifest_zapisz(root, man_nowy)
    # indeks wynikow analizy na nosniku: kolejny zapis na ten sam pendrive nie liczy tych utworow od nowa
    _indeks_zapisz(root, utwory)
    if bez_zmian:
        emit({"typ": "log", "tekst": "Pliki analizy bez zmian: %d (nie zapisywałem ich ponownie)." % bez_zmian})
        podsum["bez_zmian"] = bez_zmian
    
    for rel, bajty in art_pliki:
        cel_art = os.path.join(root, rel.lstrip("/"))
        os.makedirs(os.path.dirname(cel_art), exist_ok=True)
        with open(cel_art, "wb") as fh:
            fh.write(bajty)

    if kopiuj_mp3:
        do_skopiowania = []
        for u in utwory:
            cel = os.path.join(root, u["pend"].lstrip("/"))
            istnieje = os.path.exists(cel) and os.path.getsize(cel) == u["meta"]["rozmiar"]
            do_skopiowania.append((u, cel, istnieje))
        razem = sum(u["meta"]["rozmiar"] for u, _, ist in do_skopiowania if not ist)
        emit({"typ": "kopiuj_start", "razem": razem, "n": len(utwory)})
        zrobione = 0
        ostatni_emit = 0.0
        for i, (u, cel, istnieje) in enumerate(do_skopiowania, 1):
            emit({"typ": "kopiuje", "i": i, "n": len(utwory), "nazwa": u["nazwa"]})
            os.makedirs(os.path.dirname(cel), exist_ok=True)
            if istnieje:
                continue
            with open(u["src"], "rb") as fin, open(cel, "wb") as fout:
                while True:
                    blok = fin.read(4 * 1024 * 1024)
                    if not blok:
                        break
                    fout.write(blok)
                    zrobione += len(blok)
                    teraz = time.monotonic()
                    if teraz - ostatni_emit >= 0.4:
                        ostatni_emit = teraz
                        emit({"typ": "kopiuj_bajty", "zrobione": zrobione, "razem": razem})
        emit({"typ": "kopiuj_bajty", "zrobione": zrobione, "razem": razem})

    # baza zapisywana na samym koncu (atomowo): do tej chwili stara biblioteka na pendrive dziala bez zmian
    tmp_pdb = os.path.join(pioneer, "rekordbox", "export.pdb.tmp")
    with open(tmp_pdb, "wb") as fh:
        fh.write(pdb)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp_pdb, os.path.join(pioneer, "rekordbox", "export.pdb"))

    emit({"typ": "etap", "tekst": "Kończę zapis (opróżniam bufory pendrive'a)..." + _t()})
    # os.sync() oproznia bufory WSZYSTKICH dyskow: zawieszony inny nosnik (np. wadliwy pendrive) blokowalby go bez
    # konca. Baza jest juz zapisana z fsync; na reszte czekamy najwyzej minute i konczymy.
    if hasattr(os, "sync"):
        w = threading.Thread(target=os.sync, name="sync", daemon=True)
        w.start()
        w.join(60)

    stare = [n for n in ("exportExt.pdb", "exportLibrary.db")
             if os.path.exists(os.path.join(pioneer, "rekordbox", n))]
    
    emit({"typ": "etap", "tekst": "Koniec zapisu" + _t()})
    podsum.update(utwory=len(utwory), czas_s=round(time.time() - _T0))
    emit({"typ": "koniec", "ok": True, "liczba": len(utwory), "pendrive": root, "stare_pliki": stare,
          "podsumowanie": podsum})
