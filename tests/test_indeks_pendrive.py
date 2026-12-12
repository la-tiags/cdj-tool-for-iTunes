"""Wyniki analizy zapisane na pendrive (PIONEER/CDJTool/analizy.json).

Po wyczyszczeniu pamieci podrecznej komputera (tak robi macOS) drugi zapis na ten sam pendrive
bierze gotowe pliki analizy z nosnika: bez dekodowania i bez liczenia.
"""
import json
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
from test_engine import _click_track  # noqa: E402


@pytest.fixture
def srodowisko(tmp_path, monkeypatch):
    kat = tmp_path / "cache" / "analizy"
    kat.mkdir(parents=True)
    monkeypatch.setattr(silnik, "_cache_katalog", lambda: str(kat))
    monkeypatch.setenv("CDJ_PRZEKODUJ", str(tmp_path / "przekoduj.json"))
    monkeypatch.setenv("CDJ_KOREKTY", str(tmp_path / "korekty.json"))
    monkeypatch.setenv("CDJ_IMPORT", str(tmp_path / "import.json"))
    monkeypatch.setenv("CDJ_PROCESY", "0")  # bez puli procesow: test idzie szybciej i nie obciaza maszyny
    a, usb = tmp_path / "a", tmp_path / "usb"
    a.mkdir()
    usb.mkdir()
    return a, usb, kat


def _zapis(folder, usb, **opcje):
    ev = []
    silnik.przetworz(dict({"folder_mp3": str(folder), "pendrive": str(usb), "playlista": "T", "kopiuj_mp3": True,
                           "zastap_pioneer": False, "nie_usypiaj": False, "okladki": False, "import_cue": False},
                          **opcje), ev.append)
    koniec = [e for e in ev if e.get("typ") == "koniec"][0]
    assert koniec["ok"], ev[-3:]
    return ev, koniec


def _z_pendrive(ev):
    return [e for e in ev if e.get("typ") == "utwor" and e.get("z_pendrive")]


def _analizy(usb):
    lib = pw.czytaj_biblioteke((usb / "PIONEER" / "rekordbox" / "export.pdb").read_bytes())
    return {s["file_path"]: s["analyze_path"] for _, s in lib["utwory"]}


def test_drugi_zapis_bez_pamieci_podrecznej_bierze_z_pendrive(srodowisko):
    a, usb, kat = srodowisko
    _click_track(str(a / "one.wav"), 128.0, seconds=20)
    _click_track(str(a / "two.wav"), 124.0, seconds=20)
    ev1, k1 = _zapis(a, usb, nazwa_folderu="Muzyka")
    assert not _z_pendrive(ev1)  # pierwszy zapis: wszystkie utwory liczone
    assert not k1["podsumowanie"].get("z_pendrive")

    indeks = json.loads((usb / "PIONEER" / "CDJTool" / "analizy.json").read_text(encoding="utf-8"))
    assert len(indeks["utwory"]) == 2
    sciezki = _analizy(usb)
    przed = {p: (usb / p.lstrip("/")).read_bytes() for p in sciezki.values()}
    assert len(przed) == 2

    for f in kat.iterdir():  # czyszczenie pamieci podrecznej komputera (tak robi macOS)
        f.unlink()

    ev2, k2 = _zapis(a, usb, nazwa_folderu="Muzyka")
    assert len(_z_pendrive(ev2)) == 2
    assert k2["podsumowanie"]["z_pendrive"] == 2
    for p, bajty in przed.items():  # pliki na nosniku bez zmian
        assert (usb / p.lstrip("/")).read_bytes() == bajty


def test_zmieniony_plik_zrodlowy_jest_analizowany_od_nowa(srodowisko):
    a, usb, kat = srodowisko
    _click_track(str(a / "one.wav"), 128.0, seconds=20)
    _zapis(a, usb, nazwa_folderu="Muzyka")
    for f in kat.iterdir():
        f.unlink()
    os.utime(a / "one.wav", ns=(1, 1))  # plik zrodlowy zmieniony: wynik z nosnika nie pasuje
    ev, k = _zapis(a, usb, nazwa_folderu="Muzyka")
    assert not _z_pendrive(ev)
    assert not k["podsumowanie"].get("z_pendrive")


def test_uszkodzony_indeks_nie_przeszkadza(srodowisko):
    a, usb, kat = srodowisko
    _click_track(str(a / "one.wav"), 128.0, seconds=20)
    (usb / "PIONEER" / "CDJTool").mkdir(parents=True)
    (usb / "PIONEER" / "CDJTool" / "analizy.json").write_text("{to nie jest json", encoding="utf-8")
    ev, k = _zapis(a, usb, nazwa_folderu="Muzyka")
    assert not _z_pendrive(ev)  # uszkodzony indeks = zwykla analiza, bez bledu
    # po zapisie indeks jest poprawny i gotowy na nastepny raz
    assert json.loads((usb / "PIONEER" / "CDJTool" / "analizy.json").read_text(encoding="utf-8"))["utwory"]
