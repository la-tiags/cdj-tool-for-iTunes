"""Biblioteka Apple Music a baza PDB: playlista Ulubione, zdjecie koloru/oceny, dziennik."""
import os
import shutil

import pytest

np = pytest.importorskip("numpy")
pytest.importorskip("scipy")
FFMPEG = os.environ.get("CDJ_FFMPEG", "ffmpeg")
if shutil.which(FFMPEG) is None:
    pytest.skip("ffmpeg not available", allow_module_level=True)

import pdb_writer as pw  # noqa: E402
import silnik  # noqa: E402
from test_biblioteka import _url, _xml  # noqa: E402
from test_engine import _click_track  # noqa: E402


def _zapis(xml, usb, **opcje):
    ev = []
    silnik.przetworz(dict({"folder_mp3": str(xml), "pendrive": str(usb), "playlista": "T", "kopiuj_mp3": True,
                           "zastap_pioneer": False, "nie_usypiaj": False, "okladki": False, "import_cue": False,
                           "zrodlo": "biblioteka", "ulubione": True, "ulubione_nazwa": "Favorites",
                           "nazwa_folderu": "Muzyka"}, **opcje), ev.append)
    assert [e for e in ev if e.get("typ") == "koniec"][0]["ok"]
    return ev


def _baza(usb):
    return pw.czytaj_biblioteke((usb / "PIONEER" / "rekordbox" / "export.pdb").read_bytes())


def _playlisty(usb):
    return {n for _, _, _, _, n in _baza(usb)["drzewo"]}


@pytest.fixture
def biblio(tmp_path, monkeypatch):
    monkeypatch.setenv("CDJ_PRZEKODUJ", str(tmp_path / "przekoduj.json"))
    monkeypatch.setenv("CDJ_KOREKTY", str(tmp_path / "korekty.json"))
    monkeypatch.setenv("CDJ_IMPORT", str(tmp_path / "import.json"))
    a, usb = tmp_path / "a", tmp_path / "usb"
    a.mkdir()
    usb.mkdir()
    _click_track(str(a / "one.wav"), 128.0, seconds=20)
    _click_track(str(a / "two.wav"), 120.0, seconds=20)
    return a, usb


def _xml_ulubione(tmp_path, a, kochany=True):
    return _xml(tmp_path, {
        1: {"Location": _url(a / "one.wav"), "Kind": "WAV audio file", "Loved": kochany},
        2: {"Location": _url(a / "two.wav"), "Kind": "WAV audio file"},
    })


def test_playlista_ulubione_a_bez_playlisty(tmp_path, biblio):
    """m1: opcja bez playlisty nie tworzy playlisty Ulubione; bez niej - tworzy."""
    a, usb = biblio
    xml = _xml_ulubione(tmp_path, a)
    _zapis(xml, usb, bez_playlisty=True)
    assert "Favorites" not in _playlisty(usb)
    _zapis(xml, usb)
    assert "Favorites" in _playlisty(usb)


def test_ulubiony_dostaje_kolor_i_gwiazdki(tmp_path, biblio):
    """M3 end-to-end: utwor z serduszkiem ma rozowy kolor i 5 gwiazdek w bazie."""
    a, usb = biblio
    xml = _xml_ulubione(tmp_path, a)
    _zapis(xml, usb)
    lib = _baza(usb)
    wiersze = {os.path.basename(s["file_path"]): f for f, s in lib["utwory"]}
    assert wiersze["one.wav"]["color"] == 1
    assert wiersze["one.wav"]["rating"] == 5
    assert wiersze["two.wav"]["color"] == 0
    assert wiersze["two.wav"]["rating"] == 0


def test_nie_ulubiony_traci_kolor_i_gwiazdki(tmp_path, biblio):
    """m5: gdy utwor przestaje byc ulubiony, kolor i gwiazdki znikaja z bazy."""
    a, usb = biblio
    _zapis(_xml_ulubione(tmp_path, a, kochany=True), usb)
    assert _baza(usb)["utwory"][0][0]["color"] == 1
    _zapis(_xml_ulubione(tmp_path, a, kochany=False), usb)
    lib = _baza(usb)
    wiersze = {os.path.basename(s["file_path"]): f for f, s in lib["utwory"]}
    assert wiersze["one.wav"]["color"] == 0
    assert wiersze["one.wav"]["rating"] == 0


def test_brak_logu_ulubionych_gdy_pusta(tmp_path, biblio):
    """m12: bez ulubionych w bibliotece dziennik nie chwali sie pusta playlista."""
    a, usb = biblio
    xml = _xml_ulubione(tmp_path, a, kochany=False)
    ev = _zapis(xml, usb)
    assert not any("Favorites" in e.get("tekst", "") for e in ev if e.get("typ") == "log")
