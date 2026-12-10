"""1.3.3: kolizje nazw na pendrive, FLAC przy konwersji do MP3 320, oceny ulubionych, poprawki z edytora."""
import os


import silnik

NAZWA = "Bardzo Dlugi Tytul Utworu Do Testu Kolizji Nazw " * 2


def _dotknij(sciezka):
    with open(sciezka, "wb") as fh:
        fh.write(b"x")


def test_aiff_i_mp3_o_tej_samej_nazwie_maja_osobne_sciezki(tmp_path):
    """X.aiff (konwertowany do MP3) i prawdziwy X.mp3 to dwa utwory: dwie rozne sciezki na pendrive."""
    aiff, mp3 = tmp_path / (NAZWA + ".aiff"), tmp_path / (NAZWA + ".mp3")
    _dotknij(aiff)
    _dotknij(mp3)
    silnik.MP3_320["on"] = True
    try:
        z_aiff = silnik._stem_pend(NAZWA, ".mp3", str(aiff))
        z_mp3 = silnik._stem_pend(NAZWA, ".mp3", str(mp3))
    finally:
        silnik.MP3_320["on"] = False
    assert z_aiff != z_mp3
    assert len(z_aiff) == 44 and len(z_mp3) == 44


def test_kopia_robocza_wav_nie_jest_kolizja(tmp_path):
    """WAV z przekodowania lezy obok oryginalu i jest tym samym utworem: nazwa bez skrotu."""
    orig = tmp_path / (NAZWA + ".aiff")
    kopia = tmp_path / (NAZWA + ".wav")
    _dotknij(orig)
    _dotknij(kopia)
    assert silnik._stem_pend(NAZWA, ".wav", str(orig)) == NAZWA[:44]


def test_flac_w_folderze_jest_konwertowany_przy_mp3_320(tmp_path):
    """FLAC nie moze znikac bez komunikatu, gdy wlaczona jest konwersja do MP3 320."""
    _dotknij(tmp_path / "a.flac")
    _dotknij(tmp_path / "b.aiff")
    silnik.FLAC["on"] = False
    silnik.MP3_320["on"] = False
    try:
        assert silnik.pliki_mp3(str(tmp_path)) == ["b.aiff"]
        silnik.MP3_320["on"] = True
        assert silnik.pliki_mp3(str(tmp_path)) == ["a.flac", "b.aiff"]
    finally:
        silnik.MP3_320["on"] = False
        silnik.FLAC["on"] = False


def test_ujemny_czas_beatu_nie_wywalutworu():
    """Beat albo cue przed poczatkiem utworu dawal 'argument out of range' i caly utwor byl pomijany."""
    import numpy as np
    import gen_dat as g

    assert g.tag_pqtz(np.array([-0.4, 0.1, 0.6]), 128.0)
    assert g.tag_pcob(0, [(0, -5)])
    assert g.tag_pcob(1, [(1, -5)])


def test_ocena_ulubionego_zachowuje_cztery_gwiazdki():
    assert silnik._ocena_ulubionego(4) == 4
    assert silnik._ocena_ulubionego(2) == 2
    assert silnik._ocena_ulubionego(0) == 5  # samo serduszko: 5 gwiazdek


def test_reset_ulubionego_nie_rusza_oceny_uzytkownika():
    """Utwor przestal byc ulubiony: kolor znika, ale gwiazdki ustawionej recznie nie ruszamy."""
    wiersz = {"color": 1, "rating": 3}
    assert silnik._reset_ulubionego(wiersz, 5) is False
    assert wiersz == {"color": 0, "rating": 3}
    wiersz = {"color": 1, "rating": 5}
    assert silnik._reset_ulubionego(wiersz, 5) is True
    assert wiersz["rating"] == 0


def test_import_z_kolekcji_ma_to_samo_przesuniecie_co_analiza():
    """Siatka z rekordboxa na kluczu MP3 musi lezec tam, gdzie nasza wlasna siatka (CDJ czyta MP3 20 ms pozniej)."""
    import gen_dat as g

    assert silnik._przesun_import({"meta": {"typ_pliku": 1}}) == g.MP3_DEKODER_S
    assert silnik._przesun_import({"meta": {"typ_pliku": 12}}) == 0.0  # AIFF: bez przesuniecia
    assert silnik._przesun_import({"meta": {"typ_pliku": 1, "mp3_bez_gapless": True}}) == -g.MP3_BEZ_GAPLESS_S


def test_poprawka_dla_oryginalu_trafia_na_os_mp3():
    """Poprawka zrobiona przed konwersja lezy w osi oryginalu; na kluczu dostaje te same +20 ms co analiza."""
    import gen_dat as g

    ms = int(round(g.MP3_DEKODER_S * 1000))
    kor = {"beaty": [[0.5, 1, 128.0]], "hot": [[1, 1000]], "pamiec": [2000]}
    korekty = {"A/B/utwor.aiff|123": kor}
    utwor = {"pend": "A/B/utwor.mp3", "meta": {"typ_pliku": 1}}
    um = {"przekodowany_mp3": True, "przekodowany_mp3_z": ".aiff", "przekodowany_rozmiar": 123}
    wynik = silnik._korekta_oryginalu(korekty, utwor, um)
    assert abs(wynik["beaty"][0][0] - (0.5 + g.MP3_DEKODER_S)) < 1e-9
    assert wynik["hot"] == [[1, 1000 + ms]]
    assert wynik["pamiec"] == [2000 + ms]
    # bez konwersji nie ma czego przenosic
    assert silnik._korekta_oryginalu(korekty, {"pend": "A/B/utwor.aiff", "meta": {"typ_pliku": 12}}, {}) is None


def test_poprawka_z_mp3_na_kopie_wav():
    """Odwrotny przypadek: poprawka zrobiona na MP3 LAME, a na pendrive idzie kopia WAV (os ffmpeg) - 20 ms mniej."""
    import gen_dat as g

    assert silnik._przes_na_wav({"typ_pliku": 1}) == -g.MP3_DEKODER_S
    assert abs(silnik._przes_na_wav({"typ_pliku": 1, "mp3_bez_gapless": True}) - g.MP3_BEZ_GAPLESS_S) < 1e-12
    assert silnik._przes_na_wav({"typ_pliku": 12}) == 0.0

    kor = {"beaty": [[0.5, 1, 128.0]], "hot": [[1, 1000]], "pamiec": [2000]}
    korekty = {"A/B/utwor.mp3|123": kor}
    utwor = {"pend": "A/B/utwor.wav", "meta": {"typ_pliku": 12}}
    um = {"przekodowany_z": ".mp3", "przekodowany_rozmiar": 123,
          "przekodowany_przes": silnik._przes_na_wav({"typ_pliku": 1})}
    wynik = silnik._korekta_oryginalu(korekty, utwor, um)
    assert abs(wynik["beaty"][0][0] - (0.5 - g.MP3_DEKODER_S)) < 1e-9
    assert wynik["hot"] == [[1, 1000 - int(round(g.MP3_DEKODER_S * 1000))]]


def test_oceny_nadane_zapisane_i_wczytane(tmp_path, monkeypatch):
    monkeypatch.setitem(silnik._CACHE, "katalog", str(tmp_path / "cache"))
    assert silnik._oceny_wczytaj() == {}
    silnik._oceny_zapisz({os.path.realpath("/a/x.aiff"): 4})
    assert silnik._oceny_wczytaj() == {os.path.realpath("/a/x.aiff"): 4}
