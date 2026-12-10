"""Konwersja do MP3 320: ALAC, FLAC (opcja wylaczona), PCM 32 bit, wideo, tagi, kolizja C1, purge cache."""
import json
import os
import shutil
import subprocess

import pytest

np = pytest.importorskip("numpy")
pytest.importorskip("scipy")
FFMPEG = os.environ.get("CDJ_FFMPEG", "ffmpeg")
if shutil.which(FFMPEG) is None:
    pytest.skip("ffmpeg not available", allow_module_level=True)

import mp3kod  # noqa: E402
import silnik  # noqa: E402
from test_engine import _click_track  # noqa: E402


def _koduj(zrodlo, cel, *args):
    r = subprocess.run([FFMPEG, "-v", "error", "-y", "-i", zrodlo, *args, cel],
                       capture_output=True, timeout=120)
    if r.returncode != 0:
        pytest.skip("this ffmpeg cannot encode %s" % cel)
    return cel


def test_znajdz_koder_szuka_ffmpeg_z_libmp3lame(tmp_path, monkeypatch):
    """ffmpeg dolaczony do aplikacji nie koduje MP3: aplikacja ma sama znalezc systemowy z libmp3lame."""
    falszywy = tmp_path / "ffmpeg"
    falszywy.write_text("#!/bin/sh\necho ' A..... libmp3lame  libmp3lame MP3 (MPEG audio layer 3)'\n")
    falszywy.chmod(0o755)
    monkeypatch.setenv("CDJ_FFMPEG", str(falszywy))
    monkeypatch.setattr(mp3kod, "KANDYDACI_FFMPEG", ())
    monkeypatch.setattr(mp3kod.shutil, "which", lambda nazwa: None)
    mp3kod._CACHE["koder"].clear()
    assert mp3kod.znajdz_koder("/nie/ma/takiego/ffmpeg") == str(falszywy)
    mp3kod._CACHE["koder"].clear()
    monkeypatch.delenv("CDJ_FFMPEG")
    assert mp3kod.znajdz_koder("/nie/ma/takiego/ffmpeg") is None


def _tagi_mp3(sciezka):
    r = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format_tags", "-of", "json", sciezka],
                       capture_output=True, text=True, timeout=60)
    if r.returncode != 0:
        pytest.skip("ffprobe not available")
    return (json.loads(r.stdout or "{}").get("format") or {}).get("tags") or {}


def _jest_mp3(sciezka):
    with open(sciezka, "rb") as fh:
        glowa = fh.read(3)
    return glowa[:3] == b"ID3" or glowa[:2] == b"\xff\xfb"


def _przekoduj(tmp_path, nazwa, zrodlo):
    cel, nazwa_mp3, wzgl, meta = silnik._przekoduj_do_mp3(str(zrodlo), nazwa, nazwa)
    assert os.path.isfile(cel) and os.path.getsize(cel) > 1024 and _jest_mp3(cel)
    return cel, nazwa_mp3, wzgl, meta


def test_alac_konwertuje(tmp_path):
    wav = tmp_path / "src.wav"
    _click_track(str(wav), 128.0, seconds=4)
    m4a = _koduj(str(wav), str(tmp_path / "src.m4a"), "-c:a", "alac")
    _przekoduj(tmp_path, "src.m4a", m4a)


def test_flac_konwertuje_bez_opcji_flac(tmp_path, monkeypatch):
    monkeypatch.setitem(silnik.FLAC, "on", False)
    wav = tmp_path / "src.wav"
    _click_track(str(wav), 128.0, seconds=4)
    flac = _koduj(str(wav), str(tmp_path / "src.flac"), "-c:a", "flac")
    _przekoduj(tmp_path, "src.flac", flac)


def test_pcm32_konwertuje(tmp_path):
    wav = tmp_path / "src.wav"
    _click_track(str(wav), 128.0, seconds=4)
    f32 = _koduj(str(wav), str(tmp_path / "f32.wav"), "-c:a", "pcm_f32le")
    _przekoduj(tmp_path, "f32.wav", f32)


def test_wideo_m4a_konwertuje_sam_dzwiek(tmp_path):
    r = subprocess.run([FFMPEG, "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc=duration=2:size=64x64:rate=10",
                        "-f", "lavfi", "-i", "sine=frequency=440:duration=2",
                        "-c:v", "mpeg4", "-c:a", "aac", "-shortest", str(tmp_path / "vid.m4a")],
                       capture_output=True, timeout=120)
    if r.returncode != 0:
        pytest.skip("this ffmpeg cannot encode video m4a")
    cel, _, _, _ = _przekoduj(tmp_path, "vid.m4a", tmp_path / "vid.m4a")
    r = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=codec_type", "-of", "csv=p=0", cel],
                       capture_output=True, text=True, timeout=60)
    assert r.returncode == 0
    assert [l for l in r.stdout.splitlines() if l.strip()] == ["audio"]


def test_tagi_biala_lista_bez_smieci(tmp_path):
    wav = tmp_path / "src.wav"
    _click_track(str(wav), 128.0, seconds=4)
    m4a = _koduj(str(wav), str(tmp_path / "src.m4a"), "-c:a", "aac",
                 "-metadata", "title=Tytul test", "-metadata", "artist=Artysta test",
                 "-metadata", "major_brand=JUNK", "-metadata", "compatible_brands=JUNK")
    cel, _, _, _ = _przekoduj(tmp_path, "src.m4a", m4a)
    tagi = {k.lower(): v for k, v in _tagi_mp3(cel).items()}
    assert tagi.get("title") == "Tytul test"
    assert tagi.get("artist") == "Artysta test"
    assert "major_brand" not in tagi and "compatible_brands" not in tagi


def test_kolizja_c1_dwa_mp3_o_tej_samej_nazwie_docelowej(tmp_path, monkeypatch):
    """Dwa WAV-y o wspolnym 44-znakowym prefiksie: po konwersji musza trafic pod rozne sciezki."""
    monkeypatch.setitem(silnik.MP3_320, "on", True)
    nazwy = ["Artist - Very Long Track Title Here (Extended Mix).wav",
             "Artist - Very Long Track Title Here (Extended Dub Mix).wav"]
    sciezki = []
    for nazwa in nazwy:
        wav = tmp_path / nazwa
        _click_track(str(wav), 128.0, seconds=4)
        cel, _, wzgl, meta = _przekoduj(tmp_path, nazwa, wav)
        sciezki.append(silnik.sciezka_na_pendrive(meta, wzgl, meta.get("src_tagow") or cel))
    assert len(set(sciezki)) == 2
    assert all(s.endswith(".mp3") for s in sciezki)


def test_purge_cache_mp3_i_analiz(tmp_path, monkeypatch):
    """M7 / 1.3.11: _cache_przytnij trzyma OSOBNE limity katalogow; MP3 nie wypycha analiz."""
    dom = tmp_path / "dom"
    cache = tmp_path / "cache"
    monkeypatch.setenv("HOME", str(dom))
    monkeypatch.setenv("XDG_CACHE_HOME", str(cache))
    monkeypatch.setitem(silnik._CACHE, "katalog", None)
    monkeypatch.setitem(mp3kod._CACHE, "katalog", None)
    monkeypatch.setattr(silnik, "CACHE_MAKS_ANALIZY_BAJTOW", 3000)
    monkeypatch.setattr(silnik, "CACHE_MAKS_MP3_BAJTOW", 3000)
    try:
        kat_a = silnik._cache_katalog()
        kat_m = mp3kod.katalog()
        for kat, nazwa, rozmiar, wiek in ((kat_a, "stary.dat", 2000, 300),
                                          (kat_a, "swiezy.dat", 1500, 10),
                                          (kat_m, "stary.mp3", 2000, 200),
                                          (kat_m, "swiezy.mp3", 2000, 10)):
            p = os.path.join(kat, nazwa)
            with open(p, "wb") as fh:
                fh.write(b"\x00" * rozmiar)
            os.utime(p, (1700000000 - wiek, 1700000000 - wiek))
        silnik._cache_przytnij()
        # kazdy katalog trzyma swoj limit: analizy 3500 -> 1500, MP3 4000 -> 2000
        assert not os.path.exists(os.path.join(kat_a, "stary.dat"))  # najstarszy usuniety
        assert os.path.exists(os.path.join(kat_a, "swiezy.dat"))
        assert not os.path.exists(os.path.join(kat_m, "stary.mp3"))
        assert os.path.exists(os.path.join(kat_m, "swiezy.mp3"))
    finally:
        silnik._CACHE["katalog"] = None
        mp3kod._CACHE["katalog"] = None
