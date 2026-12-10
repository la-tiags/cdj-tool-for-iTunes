"""Biblioteka Apple Music (dawne iTunes) jako zrodlo utworow, zamiast folderu z plikami.

Apple Music na macOS nie zapisuje juz pliku XML sam z siebie (od macOS 10.15). Uzytkownik eksportuje go raz:
Music → Plik → Biblioteka → Eksportuj biblioteke... Plik ma ten sam format plist, ktory zapisywal iTunes:
utwory z adresem "Location" (file:///...), playlisty z numerami utworow i informacje o brakujacych plikach.

Czego w tym pliku NIE ma: siatki beatow, punktow cue i tonacji. Tonacja jest liczona przez analize (albo brana
z tagu pliku), a cue i siatke importer w `importcue.py` bierze z rekordboxa, Traktora lub Serato.

Czysty Python (plistlib), bez numpy: uzywa go tez okno (app.py) do policzenia utworow.
"""
import os
import plistlib
import re
import unicodedata
import urllib.parse

# formularze, ktore silnik umie zapisac lub przekodowac (patrz ROZSZERZENIA_AUDIO w silnik.py)
ROZSZERZENIA = (".mp3", ".m4a", ".aac", ".wav", ".aif", ".aiff", ".flac")


def sciezka_z_url(url):
    """Adres z biblioteki ("file:///Users/a/Music/x.aiff") na sciezke systemowa (zdekodowana, NFC)."""
    p = urllib.parse.unquote(str(url or ""))
    p = re.sub(r"^file://(localhost)?", "", p)
    if re.match(r"^/[A-Za-z]:/", p):  # biblioteka przeniesiona z Windows
        p = p[1:]
    return unicodedata.normalize("NFC", p)


def _czysty_tekst(x):
    return unicodedata.normalize("NFC", str(x or "")).strip()


def _playlisty(wezly, prefiks=""):
    """Plaskie playlisty z drzewa biblioteki; folder w nazwie playlisty daje prefiks."""
    out = []
    for pl in wezly or []:
        if not isinstance(pl, dict):
            continue
        nazwa = (prefiks + _czysty_tekst(pl.get("Name")))[:60]
        dzieci = pl.get("Playlists") or []
        if dzieci:  # folder playlist: jego nazwa jest prefiksem playlist w środku
            out.extend(_playlisty(dzieci, (nazwa + " · ") if nazwa else prefiks))
            continue
        ids = [it.get("Track ID") for it in (pl.get("Playlist Items") or []) if isinstance(it, dict)]
        if nazwa and ids:
            out.append({"nazwa": nazwa, "ids": ids})
    return out


def wczytaj(sciezka):
    """Czyta biblioteke: {"pliki": [nazwa], "mapa": {nazwa: sciezka}, "playlisty": [...], "brak": n, ...}.

    "nazwa" to krotka, unikalna nazwa utworu uzywana przez silnik jako sciezka wzgledna. Utwory bez pliku na
    tym komputerze (w chmurze, niepobrane, na odlaczonym dysku) sa liczone w "brak" i pomijane.
    """
    try:
        with open(sciezka, "rb") as fh:
            dane = plistlib.load(fh)
    except (OSError, plistlib.InvalidFileException, ValueError) as e:
        raise ValueError("Nie mogę odczytać pliku biblioteki (%s). Wybierz plik XML wyeksportowany z Apple "
                         "Music: Plik → Biblioteka → Eksportuj bibliotekę..." % e) from e
    if not isinstance(dane, dict) or "Tracks" not in dane:
        raise ValueError("To nie jest biblioteka Apple Music ani iTunes: w pliku brakuje listy utworów. "
                         "Wybierz plik XML z eksportu biblioteki (Plik → Biblioteka → Eksportuj bibliotekę...).")

    mapa, pliki, uzyte = {}, [], set()
    sciezki_znane = set()
    ulubione, oceny = [], {}
    brak = 0
    for _tid, t in (dane.get("Tracks") or {}).items():
        if not isinstance(t, dict):
            continue
        if t.get("Has Video") or "video" in str(t.get("Kind") or "").lower():
            continue
        url = t.get("Location")
        if not url:  # utwor z chmury Apple Music: nie ma pliku
            brak += 1
            continue
        p = sciezka_z_url(url)
        if os.path.splitext(p)[1].lower() not in ROZSZERZENIA:
            continue
        try:
            if not os.path.isfile(p):
                brak += 1
                continue
        except OSError:
            brak += 1
            continue
        real = os.path.realpath(p)
        if real in sciezki_znane:  # ten sam plik wpisany dwa razy
            continue
        sciezki_znane.add(real)
        nazwa = os.path.basename(p)
        if nazwa in uzyte:  # dwie rozne sciezki o tej samej nazwie
            stem, ext = os.path.splitext(nazwa)
            k = 2
            while "%s (%d)%s" % (stem, k, ext) in uzyte:
                k += 1
            nazwa = "%s (%d)%s" % (stem, k, ext)
        uzyte.add(nazwa)
        mapa[nazwa] = p
        pliki.append(nazwa)
        # ocena (0-100 w Apple Music, 20 na gwiazdke) i serduszko (Loved)
        try:
            gwiazdki = max(0, min(5, int(t.get("Rating") or 0) // 20))
        except (TypeError, ValueError):
            gwiazdki = 0
        if gwiazdki:
            oceny[real] = gwiazdki
        if t.get("Loved") is True:
            ulubione.append(real)

    znane = set(mapa.values())
    playlisty = []
    for pl in _playlisty(dane.get("Playlists") or []):
        utwory = []
        for tid in pl["ids"]:
            t = (dane.get("Tracks") or {}).get(str(tid))
            if not isinstance(t, dict) or not t.get("Location"):
                continue
            p = sciezka_z_url(t.get("Location"))
            if p in znane:
                utwory.append(p)
        if utwory:
            playlisty.append({"nazwa": pl["nazwa"], "pliki": utwory})

    rozmiar = 0
    for nazwa in pliki:
        try:
            rozmiar += os.path.getsize(mapa[nazwa])
        except OSError:
            pass
    return {"sciezka": sciezka, "pliki": sorted(pliki), "mapa": mapa, "playlisty": playlisty,
            "liczba": len(pliki), "rozmiar_mb": round(rozmiar / 1e6, 1), "brak": brak,
            "ulubione": ulubione, "oceny": oceny}



def info(sciezka):
    """Krotki opis dla okna: liczba utworow, rozmiar, ile pominietych i ile playlist."""
    d = wczytaj(sciezka)
    if not d["liczba"]:
        raise ValueError("W tej bibliotece nie ma plikow audio na tym komputerze (utwory tylko w chmurze?). "
                         "Pobierz muzykę w Apple Music albo sprawdź, czy dysk z muzyką jest podłączony.")
    return {"sciezka": sciezka, "liczba": d["liczba"], "rozmiar_mb": d["rozmiar_mb"], "brak": d["brak"],
            "playlisty": len(d["playlisty"]), "flac": sum(1 for n in d["pliki"] if n.lower().endswith(".flac")),
            "ulubione": len(d["ulubione"]), "przyklady": d["pliki"][:4]}
