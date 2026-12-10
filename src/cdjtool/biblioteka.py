"""Biblioteka Apple Music (dawne iTunes) jako zrodlo utworow, zamiast folderu z plikami.

Dwa sposoby czytania, bez zadnego eksportu po stronie uzytkownika:

1. Aplikacja Muzyka (macOS): pytamy ja przez AppleScript (JXA) o utwory, sciezki, serduszka i playlisty.
   Nic nie trzeba eksportowac, a lista jest zawsze aktualna. Music musi byc zainstalowana (moze byc zamknieta:
   AppleScript ja uruchomi). macOS zapyta raz o zgode na sterowanie Muzyka.
2. Plik XML z eksportu (Music → Plik → Biblioteka → Eksportuj biblioteke...): dla starszych systemow,
   kopii biblioteki i komputerow, gdzie Muzyka nie ma.

Czego biblioteka NIE zawiera: siatki beatow, punktow cue i (w praktyce) tonacji. Tonacja jest liczona przez
analize albo brana z tagu pliku, a cue i siatke importer w `importcue.py` bierze z rekordboxa, Traktora lub Serato.

Czysty Python (plistlib, json, osascript), bez numpy: uzywa go tez okno (app.py) do policzenia utworow.
"""
import glob
import json
import os
import plistlib
import re
import subprocess
import unicodedata
import urllib.parse
import xml.parsers.expat

# formularze, ktore silnik umie zapisac lub przekodowac (patrz ROZSZERZENIA_AUDIO w silnik.py)
ROZSZERZENIA = (".mp3", ".m4a", ".aac", ".wav", ".aif", ".aiff", ".flac")

# playlisty systemowe Apple Music: nie trafiaja na pendrive (m.in. "Music" to cala biblioteka)
PLAYLISTY_SYSTEMOWE = frozenset({"music", "movies", "tv shows", "downloaded", "library",
                                 "purchased", "podcasts", "audiobooks", "music videos"})

# AppleScript (JavaScript for Automation): jedno zapytanie do Muzyki, wynik jako JSON.
# Wlasciwosci bierzemy hurtowo (kolekcja -> tablica), bo petla po utworach trwalaby minuty.
SKRYPT_MUSIC = r"""
const Music = Application("Music");
const out = {utwory: [], playlisty: [], blad: ""};
try {
  const t = Music.libraryPlaylists[0].tracks;
  const pid = t.persistentID(), rodzaje = t.kind(), fav = t.favorited(), oceny = t.rating();
  let sciezki = null, hurtowo = false;
  try { sciezki = t.location(); hurtowo = sciezki && sciezki.length === pid.length; } catch (e) { sciezki = null; }
  for (let i = 0; i < pid.length; i++) {
    let s = null;
    try { if (sciezki && sciezki[i]) s = sciezki[i].toString(); } catch (e) {}
    if (!s && !hurtowo) {  // odczyt hurtowy nie powiodl sie: doczytujemy sciezki po jednej (bledy po jednej ignorujemy)
      try { const loc = t[i].location(); if (loc) s = loc.toString(); } catch (e) {}
    }
    out.utwory.push({id: String(pid[i]), sciezka: s, kind: String(rodzaje[i] || ""),
                     fav: fav[i] === true, rating: Number(oceny[i]) || 0});
  }
} catch (e) { out.blad = String((e && e.message) || e); }
try {
  const zbierz = (lista, prefiks) => {
    for (let i = 0; i < lista.length; i++) {
      const p = lista[i];
      let rodzaj = "";
      try { rodzaj = String(p.specialKind()); } catch (e) {}
      const nazwa = String(p.name());
      if (rodzaj === "folder") {  // folder playlist: nazwa jako prefiks, jak w pliku XML
        let dzieci = [];
        try { dzieci = p.playlists(); } catch (e) {}
        zbierz(dzieci, prefiks + nazwa + " · ");
        continue;
      }
      // playlisty systemowe ("Music" to cala biblioteka): nie trafiaja na pendrive
      const systemowe = ["music", "movies", "tvshows", "musicvideos", "podcasts", "audiobooks",
                         "purchasedmusic", "purchased", "downloaded", "library", "genius"];
      const nazwySystemowe = ["music", "movies", "tv shows", "downloaded", "library",
                              "purchased", "podcasts", "audiobooks", "music videos"];
      if (systemowe.indexOf(rodzaj.toLowerCase()) !== -1) continue;
      if (nazwySystemowe.indexOf(nazwa.trim().toLowerCase()) !== -1) continue;
      let ids = [];
      try { ids = p.tracks.persistentID().map(String); } catch (e) {}
      if (nazwa && ids.length) out.playlisty.push({nazwa: (prefiks + nazwa).slice(0, 60), ids: ids});
    }
  };
  zbierz(Music.userPlaylists(), "");
} catch (e) { if (!out.blad) out.blad = String((e && e.message) || e); }
JSON.stringify(out);
"""


def sciezka_z_url(url):
    """Adres z biblioteki ("file:///Users/a/Music/x.aiff") na sciezke systemowa (zdekodowana, NFC)."""
    p = urllib.parse.unquote(str(url or ""))
    m = re.match(r"^file://([^/]*)", p)
    if m:
        host = m.group(1)
        reszta = p[m.end():]
        if host and host.lower() != "localhost":  # UNC: file://serwer/udzial/x.mp3 -> //serwer/udzial/x.mp3
            return unicodedata.normalize("NFC", "//" + host + reszta)
        p = reszta
    if re.match(r"^/[A-Za-z]:/", p):  # biblioteka przeniesiona z Windows
        p = p[1:]
    return unicodedata.normalize("NFC", p)


def _czysty_tekst(x):
    return unicodedata.normalize("NFC", str(x or "")).strip()


def biblioteka_music():
    """Sciezka pakietu biblioteki Muzyki (*.musiclibrary) albo None, gdy jej nie ma.

    Gdy pakietow jest kilka, wybieramy ostatnio zmieniany (aktywna biblioteka), nie pierwszy alfabetycznie.
    Pakiet sluzy tylko etykiecie: zawartosc zawsze czytamy z aplikacji Muzyka (patrz wczytaj).
    """
    wzory = ("~/Music/*/*.musiclibrary", "~/Music/*.musiclibrary", "~/Music/*/*/*.musiclibrary")
    kandydaci = []
    for wzor in wzory:
        for p in glob.glob(os.path.expanduser(wzor)):
            if os.path.isdir(p) and p not in kandydaci:
                kandydaci.append(p)
    if not kandydaci:
        return None

    def mtime(p):
        try:
            return os.path.getmtime(p)
        except OSError:
            return 0
    return max(kandydaci, key=mtime)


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
            out.append({"nazwa": nazwa, "ids": [str(i) for i in ids]})
    return out


def _z_music():
    """Pyta aplikacje Muzyka o biblioteke (bez eksportu). Zwraca {"utwory": [...], "playlisty": [...]}."""
    try:
        r = subprocess.run(["osascript", "-l", "JavaScript", "-e", SKRYPT_MUSIC],
                           capture_output=True, text=True, timeout=600)
    except (OSError, subprocess.TimeoutExpired):
        raise ValueError("Nie mogę odczytać biblioteki z aplikacji Muzyka. Otwórz Muzykę i spróbuj ponownie.")
    if r.returncode != 0:
        # najczestsza przyczyna: odmowa zgody na sterowanie Muzyka (Automatyzacja w macOS)
        raise ValueError("Nie mogę odczytać biblioteki z aplikacji Muzyka. Zezwól tej aplikacji na sterowanie "
                         "Muzyką: Ustawienia systemowe → Prywatność i bezpieczeństwo → Automatyzacja, "
                         "potem otwórz Muzykę i spróbuj ponownie.")
    try:
        dane = json.loads(r.stdout)
    except ValueError:
        raise ValueError("Muzyka nie zwróciła listy utworów. Spróbuj ponownie.")
    if dane.get("blad"):
        raise ValueError("Muzyka nie zwróciła biblioteki. Otwórz Muzykę i spróbuj ponownie.")
    return dane


def _zbuduj(utwory, playlisty, sciezka, zrodlo, flac_wlaczony=True):
    """Wspolna czesc dla obu zrodel: utwory z plikami, unikalne krotkie nazwy, playlisty, ulubione, oceny.

    Ulubione to serduszko LUB ocena 4-5 gwiazdek. "brak" liczy tylko utwory bez pliku na tym komputerze
    (chmura, dysk odlaczony); utwory w formacie nieobslugiwanym (.m4p, .ogg, FLAC przy wylaczonej opcji
    FLAC) liczy osobno "nieobslugiwane". Playlisty systemowe oraz playlista ze wszystkimi utworami
    (duplikat glownej listy) nie trafiaja na pendrive.
    """
    mapa, pliki, uzyte = {}, [], set()
    sciezki_znane = set()
    ulubione, oceny = [], {}
    brak = 0
    nieobslugiwane = 0
    id_plik = {}
    for t in utwory:
        kind = str(t.get("kind") or "")
        if t.get("video") or "vid" in kind.lower():  # teledyski: nie trafiaja na pendrive
            continue
        p = t.get("sciezka")
        if not p:  # utwor z chmury Apple Music: nie ma pliku na komputerze
            brak += 1
            continue
        p = _czysty_tekst(p)
        ext = os.path.splitext(p)[1].lower()
        if ext not in ROZSZERZENIA or (ext == ".flac" and not flac_wlaczony):
            nieobslugiwane += 1
            continue
        try:
            if not os.path.isfile(p):
                brak += 1
                continue
        except OSError:
            brak += 1
            continue
        real = os.path.realpath(p)
        id_plik[t.get("id")] = real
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
        # ocena (0-100 w Apple Music, 20 na gwiazdke) i serduszko
        try:
            gwiazdki = max(0, min(5, int(t.get("rating") or 0) // 20))
        except (TypeError, ValueError):
            gwiazdki = 0
        if gwiazdki:
            oceny[real] = gwiazdki
        if t.get("fav") is True or gwiazdki >= 4:  # serduszko albo 4-5 gwiazdek
            ulubione.append(real)

    playlisty_out = []
    for pl in playlisty or []:
        nazwa = pl.get("nazwa") or ""
        if nazwa.split(" · ")[-1].strip().lower() in PLAYLISTY_SYSTEMOWE:
            continue
        utwory_pl = []
        for tid in pl.get("ids") or []:
            p = id_plik.get(str(tid))
            if p:
                utwory_pl.append(p)
        if not utwory_pl:
            continue
        if set(utwory_pl) == sciezki_znane:  # playlista ze wszystkimi utworami: duplikat glownej listy
            continue
        playlisty_out.append({"nazwa": pl["nazwa"], "pliki": utwory_pl})

    rozmiar = 0
    for nazwa in pliki:
        try:
            rozmiar += os.path.getsize(mapa[nazwa])
        except OSError:
            pass
    return {"sciezka": sciezka, "zrodlo": zrodlo, "pliki": sorted(pliki), "mapa": mapa,
            "playlisty": playlisty_out, "liczba": len(pliki), "rozmiar_mb": round(rozmiar / 1e6, 1),
            "brak": brak, "nieobslugiwane": nieobslugiwane, "ulubione": ulubione, "oceny": oceny}


def wczytaj(sciezka, flac_wlaczony=True):
    """Czyta biblioteke: {"pliki": [nazwa], "mapa": {nazwa: sciezka}, "playlisty": [...], "brak": n, ...}.

    Zrodlo "bez eksportu" to ZAWSZE aktywna biblioteka aplikacji Muzyka, czytana przez AppleScript
    (_z_music): pusta sciezka (""), "music" oraz sciezka pakietu (*.musiclibrary) daja ten sam wynik.
    Pakietu nigdy nie otwieramy jako pliku: jego zawartosc (Music Library.musicdb) nie jest plikiem XML,
    a sciezka pakietu sluzy tylko etykiecie. Drugie zrodlo to plik XML z eksportu biblioteki
    (Music → Plik → Biblioteka → Eksportuj bibliotekę...).

    "nazwa" to krotka, unikalna nazwa utworu uzywany przez silnik jako sciezka wzgledna. Utwory bez pliku na
    tym komputerze (w chmurze, niepobrane, na odlaczonym dysku) sa liczone w "brak" i pomijane, a utwory
    w formacie nieobslugiwanym (m.in. .m4p, .ogg; FLAC przy flac_wlaczony=False) w "nieobslugiwane".
    """
    p = str(sciezka or "")
    if p in ("", "music") or p.rstrip("/").endswith(".musiclibrary"):
        dane = _z_music()
        utwory = [{"id": u["id"], "sciezka": u.get("sciezka"), "kind": u.get("kind"),
                   "fav": u.get("fav"), "rating": u.get("rating")} for u in dane.get("utwory") or []]
        return _zbuduj(utwory, dane.get("playlisty") or [], "music", "music", flac_wlaczony)

    try:
        with open(p, "rb") as fh:
            dane = plistlib.load(fh)
    except (OSError, plistlib.InvalidFileException, ValueError, xml.parsers.expat.ExpatError) as e:
        raise ValueError("Nie mogę odczytać pliku biblioteki (%s). Wybierz bibliotekę Muzyki albo plik XML "
                         "z eksportu: Plik → Biblioteka → Eksportuj bibliotekę..." % e) from e
    if not isinstance(dane, dict) or "Tracks" not in dane:
        raise ValueError("To nie jest biblioteka Apple Music ani iTunes: w pliku brakuje listy utworów. "
                         "Wybierz bibliotekę Muzyki albo plik XML z eksportu biblioteki.")

    utwory, playlisty = [], []
    for tid, t in (dane.get("Tracks") or {}).items():
        if not isinstance(t, dict):
            continue
        url = t.get("Location")
        utwory.append({"id": str(tid), "sciezka": sciezka_z_url(url) if url else None,
                       "kind": t.get("Kind") or "", "video": bool(t.get("Has Video")),
                       "fav": t.get("Loved") is True, "rating": t.get("Rating") or 0})
    for pl in _playlisty(dane.get("Playlists") or []):
        playlisty.append({"nazwa": pl["nazwa"], "ids": pl["ids"]})
    return _zbuduj(utwory, playlisty, p, "xml", flac_wlaczony)


def info(sciezka):
    """Krotki opis dla okna: liczba utworow, rozmiar, ile pominietych i ile playlist."""
    d = wczytaj(sciezka)
    if not d["liczba"]:
        raise ValueError("W tej bibliotece nie ma plikow audio na tym komputerze (utwory tylko w chmurze?). "
                         "Pobierz muzykę w Apple Music albo sprawdź, czy dysk z muzyką jest podłączony.")
    muzyka = d["zrodlo"] == "music"
    return {"sciezka": "music" if muzyka else d["sciezka"],
            "etykieta": "Apple Music" if muzyka else d["sciezka"],
            "zrodlo": d["zrodlo"], "liczba": d["liczba"], "rozmiar_mb": d["rozmiar_mb"], "brak": d["brak"],
            "nieobslugiwane": d["nieobslugiwane"],
            "playlisty": len(d["playlisty"]), "flac": sum(1 for n in d["pliki"] if n.lower().endswith(".flac")),
            "ulubione": len(d["ulubione"]), "przyklady": d["pliki"][:4]}
