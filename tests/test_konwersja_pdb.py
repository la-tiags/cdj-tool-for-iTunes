"""Konwersja MP3 320 a baza PDB i manifest: historia id, poprawki edytora, purge manifestu."""
import os
import shutil

import pytest

np = pytest.importorskip("numpy")
pytest.importorskip("scipy")
FFMPEG = os.environ.get("CDJ_FFMPEG", "ffmpeg")
if shutil.which(FFMPEG) is None:
    pytest.skip("ffmpeg not available", allow_module_level=True)

import edytor  # noqa: E402
import mp3kod  # noqa: E402
import pdb_writer as pw  # noqa: E402
import silnik  # noqa: E402
from test_engine import _click_track  # noqa: E402

if not mp3kod.ma_koder(FFMPEG)[0]:
    pytest.skip("no libmp3lame encoder", allow_module_level=True)


def _zapis(folder, usb, **opcje):
    ev = []
    silnik.przetworz(dict({"folder_mp3": str(folder), "pendrive": str(usb), "playlista": "T", "kopiuj_mp3": True,
                           "zastap_pioneer": False, "nie_usypiaj": False, "okladki": False, "import_cue": False},
                          **opcje), ev.append)
    assert [e for e in ev if e.get("typ") == "koniec"][0]["ok"]
    return ev


def _baza(usb):
    return pw.czytaj_biblioteke((usb / "PIONEER" / "rekordbox" / "export.pdb").read_bytes())


@pytest.fixture
def srodowisko(tmp_path, monkeypatch):
    monkeypatch.setenv("CDJ_PRZEKODUJ", str(tmp_path / "przekoduj.json"))
    monkeypatch.setenv("CDJ_KOREKTY", str(tmp_path / "korekty.json"))
    monkeypatch.setenv("CDJ_IMPORT", str(tmp_path / "import.json"))
    a, usb = tmp_path / "a", tmp_path / "usb"
    a.mkdir()
    usb.mkdir()
    return a, usb


def test_id_stabilne_po_konwersji_do_mp3(srodowisko):
    """M4: utwor przekonwertowany do MP3 zachowuje id z poprzedniego eksportu."""
    a, usb = srodowisko
    _click_track(str(a / "one.wav"), 128.0, seconds=20)
    _zapis(a, usb, nazwa_folderu="Muzyka", mp3_320=True)
    lib = _baza(usb)
    assert [s["file_path"] for _, s in lib["utwory"]] == ["/Muzyka/one.mp3"]
    stare_id = lib["utwory"][0][0]["id"]
    _zapis(a, usb, nazwa_folderu="Muzyka", mp3_320=True)
    lib = _baza(usb)
    assert len(lib["utwory"]) == 1
    assert lib["utwory"][0][0]["id"] == stare_id
    assert lib["utwory"][0][1]["file_path"] == "/Muzyka/one.mp3"


def test_korekta_edytora_przetrwa_konwersje(srodowisko):
    """M5: poprawka siatki zrobiona dla WAV-a dziala po konwersji do MP3."""
    a, usb = srodowisko
    _click_track(str(a / "one.wav"), 128.0, seconds=20)
    _zapis(a, usb, nazwa_folderu="Muzyka")
    lib = _baza(usb)
    tid = lib["utwory"][0][0]["id"]
    t = edytor.utwor(str(usb), tid)
    pierwszy = t["beaty"][0][0]
    edycja = {"beaty": [[b[0] + 0.5, b[1], b[2]] for b in t["beaty"]],
              "hot": t["hot"], "pamiec": t["pamiec"]}
    edytor.zapisz(str(usb), tid, edycja)
    _zapis(a, usb, nazwa_folderu="Muzyka", mp3_320=True)
    t2 = edytor.utwor(str(usb), tid)
    assert abs(t2["beaty"][0][0] - (pierwszy + 0.5)) < 0.15


def test_manifest_bez_usunietych_utworow(srodowisko):
    """m6: manifest po ponownym eksporcie nie trzyma wpisu usunietego utworu."""
    a, usb = srodowisko
    _click_track(str(a / "one.wav"), 128.0, seconds=20)
    _click_track(str(a / "two.wav"), 120.0, seconds=20)
    _zapis(a, usb, nazwa_folderu="Muzyka")
    man1 = silnik._manifest_wczytaj(str(usb))
    klucz_one = silnik.sciezka_analizy("/Muzyka/one.wav")
    klucz_two = silnik.sciezka_analizy("/Muzyka/two.wav")
    assert set(man1) == {klucz_one, klucz_two}
    os.remove(a / "two.wav")
    _zapis(a, usb, nazwa_folderu="Muzyka")
    man2 = silnik._manifest_wczytaj(str(usb))
    assert set(man2) == {klucz_one}
