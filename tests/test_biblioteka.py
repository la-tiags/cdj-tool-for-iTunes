"""Biblioteka Apple Music (XML): ulubione, chmura, wideo, homonimy, playlisty, UNC, pakiet."""
import os
import plistlib
import urllib.parse
import wave

import pytest

import biblioteka


def _wav(sciezka, sekundy=0.2):
    with wave.open(str(sciezka), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(44100)
        w.writeframes(b"\x00\x00" * int(44100 * sekundy))


def _url(sciezka):
    return "file://" + urllib.parse.quote(str(sciezka))


def _xml(tmp_path, utworow, playlisty=()):
    """utworow: {id: dict z kluczami Location/Kind/Loved/Rating/Has Video}; playlisty: [(nazwa, [id])]."""
    dane = {"Tracks": {str(i): dict(t, **{"Track ID": i}) for i, t in utworow.items()},
            "Playlists": [{"Name": n, "Playlist Items": [{"Track ID": i} for i in ids]}
                          for n, ids in playlisty]}
    p = tmp_path / "Library.xml"
    with open(p, "wb") as fh:
        plistlib.dump(dane, fh)
    return p


def _utwory(tmp_path):
    """Sześć plików: kochany, 4★, 5★, 3★, FLAC i homonim w drugim folderze."""
    a = tmp_path / "a"
    b = tmp_path / "b"
    a.mkdir()
    b.mkdir()
    for d, n in ((a, "kochany.wav"), (a, "cztery.wav"), (a, "piec.wav"), (a, "trzy.wav"),
                 (a, "flaczek.flac"), (b, "kochany.wav")):
        _wav(d / n)
    return a, b


def test_ulubione_serduszko_i_gwiazdki(tmp_path):
    a, _ = _utwory(tmp_path)
    p = _xml(tmp_path, {
        1: {"Location": _url(a / "kochany.wav"), "Kind": "WAV audio file", "Loved": True},
        2: {"Location": _url(a / "cztery.wav"), "Kind": "WAV audio file", "Rating": 80},
        3: {"Location": _url(a / "piec.wav"), "Kind": "WAV audio file", "Rating": 100},
        4: {"Location": _url(a / "trzy.wav"), "Kind": "WAV audio file", "Rating": 60},
    })
    d = biblioteka.wczytaj(p)
    real = {os.path.realpath(a / n) for n in ("kochany.wav", "cztery.wav", "piec.wav")}
    assert set(d["ulubione"]) == real  # serduszko oraz 4-5 gwiazdek
    assert d["oceny"][os.path.realpath(a / "trzy.wav")] == 3  # 3 gwiazdki: ocena tak, ulubiony nie
    assert os.path.realpath(a / "trzy.wav") not in d["ulubione"]


def test_chmura_wideo_brak_i_nieobslugiwane(tmp_path):
    a, _ = _utwory(tmp_path)
    p = _xml(tmp_path, {
        1: {"Location": _url(a / "kochany.wav"), "Kind": "WAV audio file"},
        2: {"Kind": "AAC audio file", "Loved": True},  # chmura: bez Location
        3: {"Location": _url(a / "nie-ma.wav"), "Kind": "WAV audio file"},  # plik zniknal
        4: {"Location": _url(a / "cztery.wav"), "Kind": "MPEG-4 video file"},  # teledysk
        5: {"Location": _url(a / "cztery.wav"), "Kind": "AAC audio file", "Has Video": True},
        6: {"Location": _url(a / "piec.wav").replace(".wav", ".m4p"), "Kind": "Protected AAC audio file"},
    })
    d = biblioteka.wczytaj(p)
    assert d["liczba"] == 1 and d["pliki"] == ["kochany.wav"]
    assert d["brak"] == 2  # chmura i brakujacy plik
    assert d["nieobslugiwane"] == 1  # .m4p; wideo nie liczy sie ani tu, ani w "brak"


def test_flac_zalezny_od_opcji(tmp_path):
    a, _ = _utwory(tmp_path)
    p = _xml(tmp_path, {1: {"Location": _url(a / "flaczek.flac"), "Kind": "FLAC audio file"}})
    assert biblioteka.wczytaj(p, flac_wlaczony=False)["nieobslugiwane"] == 1
    assert biblioteka.wczytaj(p, flac_wlaczony=False)["pliki"] == []
    assert biblioteka.wczytaj(p, flac_wlaczony=True)["pliki"] == ["flaczek.flac"]


def test_homonimy_dostaja_unikalne_nazwy(tmp_path):
    a, b = _utwory(tmp_path)
    p = _xml(tmp_path, {
        1: {"Location": _url(a / "kochany.wav"), "Kind": "WAV audio file"},
        2: {"Location": _url(b / "kochany.wav"), "Kind": "WAV audio file"},
    })
    d = biblioteka.wczytaj(p)
    assert sorted(d["pliki"]) == ["kochany (2).wav", "kochany.wav"]
    assert len(set(d["mapa"].values())) == 2


def test_playlista_music_nie_duplikuje_a_nazwa_nie_decyduje(tmp_path):
    """Playlista ze wszystkimi utworami to duplikat glownej listy; nazwa "Movies" nie jest powodem
    do pominięcia - filtr systemowych playlist działa po typie (specialKind / Master), nie po nazwie."""
    a, _ = _utwory(tmp_path)
    p = _xml(tmp_path, {
        1: {"Location": _url(a / "kochany.wav"), "Kind": "WAV audio file"},
        2: {"Location": _url(a / "cztery.wav"), "Kind": "WAV audio file"},
        3: {"Location": _url(a / "piec.wav"), "Kind": "WAV audio file"},
    }, playlisty=[("Music", [1, 2, 3]), ("Moja", [1, 2]), ("Movies", [1])])
    d = biblioteka.wczytaj(p)
    assert [pl["nazwa"] for pl in d["playlisty"]] == ["Moja", "Movies"]


def test_playlista_biblioteki_master_z_xml_jest_pomijana(tmp_path):
    """Eksport XML oznacza glowna playliste biblioteki jako Master: nie trafia na pendrive."""
    a, _ = _utwory(tmp_path)
    dane = {
        "Tracks": {str(i): {"Track ID": i, "Location": _url(a / n), "Kind": "WAV audio file"}
                   for i, n in ((1, "kochany.wav"), (2, "cztery.wav"))},
        "Playlists": [
            {"Name": "Library", "Master": True, "Playlist Items": [{"Track ID": 1}, {"Track ID": 2}]},
            {"Name": "Moja", "Playlist Items": [{"Track ID": 1}]},
        ],
    }
    p = tmp_path / "Library.xml"
    with open(p, "wb") as fh:
        plistlib.dump(dane, fh)
    assert [pl["nazwa"] for pl in biblioteka.wczytaj(p)["playlisty"]] == ["Moja"]


def test_zly_xml_i_plik_bez_utworow(tmp_path):
    zly = tmp_path / "zly.xml"
    zly.write_bytes(b"<plist><dict><key>Tracks</key><string>nie")
    with pytest.raises(ValueError):
        biblioteka.wczytaj(zly)
    pusty = tmp_path / "pusty.xml"
    with open(pusty, "wb") as fh:
        plistlib.dump({"Major Version": 1}, fh)
    with pytest.raises(ValueError):
        biblioteka.wczytaj(pusty)


def test_unc_i_localhost():
    assert biblioteka.sciezka_z_url("file://serwer/udzial/x.mp3") == "//serwer/udzial/x.mp3"
    assert biblioteka.sciezka_z_url("file://localhost/Users/a/x.mp3") == "/Users/a/x.mp3"
    assert biblioteka.sciezka_z_url("file:///Users/a/Muzyka%20%26%20co.mp3") == "/Users/a/Muzyka & co.mp3"


def test_biblioteka_music_wybiera_najnowszy_pakiet(tmp_path, monkeypatch):
    dom = tmp_path / "dom"
    (dom / "Music").mkdir(parents=True)
    stary = dom / "Music" / "A.musiclibrary"
    nowy = dom / "Music" / "B.musiclibrary"
    stary.mkdir()
    nowy.mkdir()
    os.utime(stary, (1000000000, 1000000000))
    os.utime(nowy, (1700000000, 1700000000))
    monkeypatch.setenv("HOME", str(dom))
    assert biblioteka.biblioteka_music() == str(nowy)
    stary.rmdir()
    nowy.rmdir()
    assert biblioteka.biblioteka_music() is None
