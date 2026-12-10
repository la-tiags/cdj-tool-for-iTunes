"""Cache 1.3.11: inwalidacja precyzyjna, klucz na zrodle, osobne limity, epinowanie,
bariera pamieci i spektrogram/logity raz na utwor."""
import importlib.util
import os
import shutil
import sys
import time

import numpy as np
import pytest

pytest.importorskip("numpy")
pytest.importorskip("scipy")

import gen_dat as g  # noqa: E402
import beatthis as BT  # noqa: E402
import mp3kod  # noqa: E402
import silnik  # noqa: E402
from test_engine import _click_track  # noqa: E402


# ------------------------------------------------- normalizacja zrodla funkcji ---

def _funkcja_z_pliku(tmp_path, nazwa, tresc):
    """Funkcja f z prawdziwego pliku (inspect.getsource wymaga pliku)."""
    sciezka = tmp_path / (nazwa + ".py")
    sciezka.write_text(tresc, encoding="utf-8")
    spec = importlib.util.spec_from_file_location("funkcja_" + nazwa, sciezka)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.f


def test_zrodlo_funkcji_pomija_komentarze_i_docstringi(tmp_path):
    f_a = _funkcja_z_pliku(tmp_path, "a", "def f(x):\n    # komentarz A\n    '''Docstring A.'''\n    return x + 1\n")
    f_b = _funkcja_z_pliku(tmp_path, "b", "def f(x):\n    return x + 1  # komentarz B\n")
    f_c = _funkcja_z_pliku(tmp_path, "c", "def f(x):\n    return x + 2\n")
    assert silnik._zrodlo_funkcji(f_a) == silnik._zrodlo_funkcji(f_b)
    assert silnik._zrodlo_funkcji(f_a) != silnik._zrodlo_funkcji(f_c)
    assert silnik._zrodlo_funkcji(f_a) is not None


def test_ms_calk_nie_wchodzi_do_wersji():
    nazwy = [n for _modul, nazwy in silnik._FUNKCJE_ANALIZY for n in nazwy]
    assert "_ms_calk" not in nazwy
    assert "analizuj" in nazwy and "_takt_z_sieci" in nazwy and "tag_pwv4" in nazwy


def test_wersja_nie_rośnie_po_zmianie_komentarza_w_gen_dat(tmp_path):
    """Kopia gen_dat.py z dopisanym komentarzem (i inna stala _ms_calk): zrodla funkcji
    liczonych do wersji sa identyczne jak w oryginale."""
    kat = os.path.dirname(os.path.abspath(g.__file__))
    kopia = tmp_path / "gen_dat.py"
    shutil.copy(os.path.join(kat, "gen_dat.py"), kopia)
    shutil.copy(os.path.join(kat, "config.json"), tmp_path / "config.json")
    tresc = kopia.read_text(encoding="utf-8")
    # dopisany komentarz + inna stala _ms_calk: zadne z nich nie zmienia wyniku funkcji liczonych
    tresc = tresc.replace("4294967295", "4294967294", 1)
    kopia.write_text(tresc + "\n# komentarz dopisany po fakcie: nie zmienia wyniku\n", encoding="utf-8")
    spec = importlib.util.spec_from_file_location("gen_dat_kopia", kopia)
    mod = importlib.util.module_from_spec(spec)
    sys.path.insert(0, str(tmp_path))
    try:
        spec.loader.exec_module(mod)
    finally:
        sys.path.remove(str(tmp_path))
    for nazwa in ("analizuj", "zbuduj_dat", "_takt_z_sieci", "tag_pwv4", "_cechy_koloru"):
        assert silnik._zrodlo_funkcji(getattr(mod, nazwa)) == silnik._zrodlo_funkcji(getattr(g, nazwa))
    assert silnik._zrodlo_funkcji(mod._ms_calk) != silnik._zrodlo_funkcji(g._ms_calk)


def test_wersja_zmienia_sie_przy_zmianie_funkcji(monkeypatch):
    monkeypatch.setitem(silnik._CACHE, "wersja", None)
    v1 = silnik._cache_wersja()
    assert v1
    # reczny wylacznik globalny dziala
    monkeypatch.setattr(silnik, "WERSJA_ANALIZY_SILNIKA", 2)
    monkeypatch.setitem(silnik._CACHE, "wersja", None)
    assert silnik._cache_wersja() != v1
    # zmiana kodu funkcji liczonej tez zmienia wersje
    monkeypatch.setattr(silnik, "WERSJA_ANALIZY_SILNIKA", 1)

    def analizuj(y):
        """Inna implementacja do testu."""
        return {"bpm": 1.0}

    monkeypatch.setattr(g, "analizuj", analizuj)
    monkeypatch.setitem(silnik._CACHE, "wersja", None)
    assert silnik._cache_wersja() != v1


# ------------------------------------------------- klucz na pliku zrodlowym ---

def _plik(tmp_path, nazwa, dane=b"12345678"):
    p = tmp_path / nazwa
    p.write_bytes(dane)
    return str(p)


def test_klucz_nie_zalezy_od_mtime_mp3(tmp_path):
    zrodlo = _plik(tmp_path, "org.wav")
    przekonwertowany = _plik(tmp_path, "org.mp3")
    meta = {"src_tagow": zrodlo, "przekodowany_mp3": True, "sr": 44100}
    k1 = silnik._cache_klucz(przekonwertowany, meta)
    os.utime(przekonwertowany, (1700000000, 1700000000))  # MP3 odtworzony: inny mtime
    assert silnik._cache_klucz(przekonwertowany, meta) == k1
    os.utime(zrodlo, (1700000100, 1700000100))  # ale zmiana zrodla zmienia klucz
    assert silnik._cache_klucz(przekonwertowany, meta) != k1


def test_klucz_bez_konwersji_i_z_konwersja_rozne(tmp_path):
    zrodlo = _plik(tmp_path, "org.wav")
    meta_mp3 = {"src_tagow": zrodlo, "przekodowany_mp3": True, "sr": 44100}
    assert silnik._cache_klucz(zrodlo, {}) != silnik._cache_klucz(zrodlo, meta_mp3)


# ------------------------------------------------- limity i epinowanie ---

def _ustaw_cache(tmp_path, monkeypatch):
    dom = tmp_path / "dom"
    cache = tmp_path / "cache"
    monkeypatch.setenv("HOME", str(dom))
    monkeypatch.setenv("XDG_CACHE_HOME", str(cache))
    monkeypatch.setitem(silnik._CACHE, "katalog", None)
    monkeypatch.setitem(silnik._CACHE, "wersja", None)
    monkeypatch.setitem(mp3kod._CACHE, "katalog", None)
    return dom, cache


def _wpisz(kat, nazwa, rozmiar, mtime):
    p = os.path.join(kat, nazwa)
    with open(p, "wb") as fh:
        fh.write(b"\x00" * rozmiar)
    os.utime(p, (mtime, mtime))
    return p


def test_osobne_limity_chronia_analizy(tmp_path, monkeypatch):
    _ustaw_cache(tmp_path, monkeypatch)
    monkeypatch.setattr(silnik, "CACHE_MAKS_ANALIZY_BAJTOW", 3000)
    monkeypatch.setattr(silnik, "CACHE_MAKS_MP3_BAJTOW", 3000)
    kat_a = silnik._cache_katalog()
    kat_m = mp3kod.katalog()
    dawno = time.time() - 600
    _wpisz(kat_a, "wazny.bin", 2500, dawno)
    _wpisz(kat_m, "duzy1.mp3", 2000, dawno)
    _wpisz(kat_m, "duzy2.mp3", 2000, dawno - 100)
    silnik._cache_przytnij()
    assert os.path.exists(os.path.join(kat_a, "wazny.bin"))  # MP3 nie wypycha analiz
    assert not os.path.exists(os.path.join(kat_m, "duzy2.mp3"))  # najstarszy MP3 usuniety
    assert os.path.exists(os.path.join(kat_m, "duzy1.mp3"))


def test_przytnij_nie_usuwa_plikow_biezacego_eksportu(tmp_path, monkeypatch):
    _ustaw_cache(tmp_path, monkeypatch)
    monkeypatch.setattr(silnik, "CACHE_MAKS_ANALIZY_BAJTOW", 3000)
    monkeypatch.setattr(silnik, "CACHE_MAKS_MP3_BAJTOW", 3000)
    kat_a = silnik._cache_katalog()
    kat_m = mp3kod.katalog()
    start = time.time() - 300  # eksport zaczal sie 5 min temu
    _wpisz(kat_a, "biezacy.bin", 2000, start + 100)  # z eksportu, ale starszy niz 120 s
    _wpisz(kat_a, "stary.bin", 2000, start - 100)
    _wpisz(kat_m, "biezacy.mp3", 2000, start + 100)
    _wpisz(kat_m, "stary.mp3", 2000, start - 100)
    silnik._cache_przytnij(start)
    assert os.path.exists(os.path.join(kat_a, "biezacy.bin"))
    assert os.path.exists(os.path.join(kat_m, "biezacy.mp3"))
    assert not os.path.exists(os.path.join(kat_a, "stary.bin"))
    assert not os.path.exists(os.path.join(kat_m, "stary.mp3"))


# ------------------------------------------------- bariera pamieci ---

def test_szacunek_uwzglednia_koszt_procesu():
    assert silnik.szacunek_bajtow(240) >= silnik.KOSZT_PROCESU_BAJTOW
    assert silnik.szacunek_bajtow(37 * 60) >= silnik.KOSZT_PROCESU_BAJTOW + 1100 * 1024 * 1024


def test_liczba_procesow_ograniczona_ramem():
    # duzo rdzeni i workerow, malo RAM: RAM decyduje
    assert silnik._liczba_procesow(10, True, 256, 100, 2800.0) == 2
    # RAM szeroko: rdzenie decyduja (10 rdzeni, pelna moc -> 8; 8400 MB / 1 GiB = 7, wiec 7)
    assert silnik._liczba_procesow(10, True, 256, 100, 8400.0) == 7
    # bez pelnej mocy: polowa rdzeni
    assert silnik._liczba_procesow(10, False, 256, 100, 8400.0) == 5
    # minimum 2 nawet przy bardzo malym budzecie
    assert silnik._liczba_procesow(10, True, 256, 100, 300.0) == 2


# ------------------------------------------------- spektrogram i logity ---

class _SesjaAtrapa:
    """Atrapa sesji ONNX: liczy wywolania i zwraca stale logity z pikiem na srodku okna."""

    def __init__(self):
        self.wywolania = 0

    def get_inputs(self):
        class _We:
            name = "spect"

        return [_We()]

    def run(self, _wyjscia, wejscie):
        self.wywolania += 1
        x = list(wejscie.values())[0]
        n = x.shape[0]
        wb = np.zeros((n, BT.OKNO), dtype=np.float32)
        wd = np.zeros((n, BT.OKNO), dtype=np.float32)
        wb[:, 750] = 5.0
        wd[:, 750] = 5.0
        return wb, wd


def test_logity_z_cache_licza_tylko_nowe_okna(monkeypatch):
    rng = np.random.default_rng(7)
    spekt = rng.random((6000, 128), dtype=np.float32)
    sesja = _SesjaAtrapa()
    monkeypatch.setitem(BT._STAN, "sess", sesja)
    cache = {}
    BT.analizuj(None, ile_okien=1, spekt=spekt, cache_logitow=cache)
    assert sesja.wywolania == 1
    assert len(cache) == 1
    r2 = BT.analizuj(None, ile_okien=2, spekt=spekt, cache_logitow=cache)
    assert sesja.wywolania == 2  # tylko jedno nowe okno
    assert len(cache) == 2
    # wynik identyczny jak bez cache
    sesja2 = _SesjaAtrapa()
    monkeypatch.setitem(BT._STAN, "sess", sesja2)
    r2_swieze = BT.analizuj(None, ile_okien=2, spekt=spekt)
    assert sesja2.wywolania == 2
    np.testing.assert_array_equal(r2["beaty"], r2_swieze["beaty"])
    np.testing.assert_array_equal(r2["takty"], r2_swieze["takty"])


def test_takt_z_sieci_liczy_spektrogram_raz(monkeypatch):
    y = np.zeros(22050 * 60, dtype=np.float32)
    spekt = np.zeros((3000, 128), dtype=np.float32)
    wywolania = {"spektrogram": 0, "analizuj": 0, "cache_id": set()}

    class _BT:
        @staticmethod
        def dostepny():
            return True

        @staticmethod
        def blad():
            return None

        @staticmethod
        def przygotuj_spektrogram(yy):
            wywolania["spektrogram"] += 1
            return spekt

        @staticmethod
        def analizuj(yy, ile_okien=None, spekt=None, cache_logitow=None):
            wywolania["analizuj"] += 1
            assert spekt is not None
            assert cache_logitow is not None
            wywolania["cache_id"].add(id(cache_logitow))
            bt = np.arange(0.5, 60.0, 0.5)
            if ile_okien == 1:
                # glosy rozproszone na resztach 0..3: eskalacja
                bd = np.array([0.5 + 2.0 * i + r * 0.5 for i in range(4) for r in range(4)])
                bd = np.sort(bd)
            else:
                # glosy skupione na reszcie 0: stop
                bd = np.arange(0.5, 60.0, 2.0)
            return {"beaty": bt, "takty": bd}

    monkeypatch.setitem(sys.modules, "beatthis", _BT)
    wynik = g._takt_z_sieci(y, 120.0, 0.25, None)
    assert wywolania["spektrogram"] == 1
    assert wywolania["analizuj"] == 2  # eskalacja 1 -> 2 okna, potem stop
    assert len(wywolania["cache_id"]) == 1  # ten sam cache na calej eskalacji
    assert wynik.get("takt_zrodlo") == "siec"


# ------------------------------------------------- e2e: eksmisja MP3 ---

def _z_pamieci(zdarzenia):
    return any(e.get("typ") == "utwor" and e.get("z_pamieci") for e in zdarzenia)


def test_eksmisja_mp3_nie_tracic_analizy(tmp_path, monkeypatch):
    if not mp3kod.ma_koder("ffmpeg")[0] and not mp3kod.znajdz_koder("ffmpeg"):
        pytest.skip("brak ffmpeg z libmp3lame w tym srodowisku")
    a, usb = tmp_path / "a", tmp_path / "usb"
    a.mkdir()
    usb.mkdir()
    _click_track(str(a / "org.wav"), seconds=12)
    _ustaw_cache(tmp_path, monkeypatch)
    args = {"folder_mp3": str(a), "pendrive": str(usb), "playlista": "Cache",
            "kopiuj_mp3": True, "mp3_320": True, "zastap_pioneer": True}
    zdarzenia = []
    silnik.przetworz(args, zdarzenia.append)
    assert any(e.get("typ") == "koniec" and e.get("ok") for e in zdarzenia)
    zdarzenia2 = []
    silnik.przetworz(args, zdarzenia2.append)
    assert _z_pamieci(zdarzenia2), zdarzenia2
    # usuwamy przekonwertowany MP3 z pamieci: analiza ma zostac
    kat_m = mp3kod.katalog()
    assert os.listdir(kat_m), "brak MP3 w cache po eksporcie"
    for f in os.listdir(kat_m):
        os.remove(os.path.join(kat_m, f))
    zdarzenia3 = []
    silnik.przetworz(args, zdarzenia3.append)
    assert _z_pamieci(zdarzenia3), zdarzenia3  # nadal z pamieci, mimo re-konwersji
    assert os.listdir(kat_m), "MP3 nie zostal przekonwertowany ponownie"
