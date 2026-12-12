"""Nieskonczone probki audio (inf/NaN): czyszczenie po dekodowaniu, brak ostrzezen numpy
w kolorze i tonacji, dziennik z nazwa utworu i eksport pliku dziennika (/api/log)."""
import http.server
import json
import os
import shutil
import threading
import urllib.error
import urllib.request
import warnings
import wave

import pytest

np = pytest.importorskip("numpy")
pytest.importorskip("scipy")
if shutil.which(os.environ.get("CDJ_FFMPEG", "ffmpeg")) is None:
    pytest.skip("ffmpeg not available", allow_module_level=True)

import gen_dat as g  # noqa: E402
import silnik  # noqa: E402
import tonacja  # noqa: E402


def test_wyczysc_nieskonczone_zastepuje_inf_i_nan_cisza():
    y = np.array([0.5, float("inf"), -0.25, float("nan"), float("-inf"), 0.0], dtype=np.float32)
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        czyste, n = silnik._wyczysc_nieskonczone(y)
    assert n == 3
    assert np.array_equal(czyste, np.array([0.5, 0.0, -0.25, 0.0, 0.0, 0.0], dtype=np.float32))
    assert np.isfinite(czyste).all()
    # Oryginal nie jest zmieniany: czyszczenie robi kopie.
    assert not np.isfinite(y).all()


def test_zdrowe_audio_nie_daje_ostrzezen_przy_macierzach():
    """numpy 2.0 z BLAS-em Apple zglasza przy matmul falszywe ostrzezenia (FP); wynik jest poprawny,
    ale dziennik musi byc czysty takze na zdrowym audio."""
    sr = g.SR
    t = np.arange(sr * 20) / sr
    y = (np.sin(2 * np.pi * 440 * t) * 0.8).astype(np.float32)
    with warnings.catch_warnings(record=True) as zebrane:
        warnings.simplefilter("always")
        cechy = g._cechy_koloru(y, 20.0)
        g.tag_pwv4(cechy)
        tonacja.chroma(y, sr)
    assert [str(w.message) for w in zebrane if issubclass(w.category, RuntimeWarning)] == []


def test_wyczysc_nieskonczone_nie_rusza_zdrowego_audio():
    y = np.linspace(-1.0, 1.0, 1000, dtype=np.float32)
    czyste, n = silnik._wyczysc_nieskonczone(y)
    assert n == 0
    assert np.array_equal(czyste, y)
    assert czyste is y
    puste, n2 = silnik._wyczysc_nieskonczone(np.array([], dtype=np.float32))
    assert n2 == 0 and len(puste) == 0


def test_tag_pwv4_bez_ostrzezen_dla_nieskonczonych_cech():
    rng = np.random.default_rng(7)
    cechy = rng.random((1500, 4)).astype(np.float64)
    cechy[10, 0] = np.inf
    cechy[20, 3] = np.nan
    cechy[30, 1] = -np.inf
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        wynik = g.tag_pwv4(cechy)
        wynik_czysty = g.tag_pwv4(np.nan_to_num(cechy, nan=0.0, posinf=0.0, neginf=0.0))
    assert wynik == wynik_czysty
    assert wynik.startswith(b"PWV4")


def test_chroma_bez_ostrzezen_dla_nieskonczonego_audio():
    sr = tonacja.SR_ANALIZY
    t = np.arange(sr * 3) / sr
    y = (0.5 * np.sin(2 * np.pi * 440 * t)).astype(np.float32)
    y[1000] = np.inf
    y[2000] = np.nan
    y[3000] = -np.inf
    y_czyste = np.nan_to_num(y, nan=0.0, posinf=0.0, neginf=0.0)
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        wynik = tonacja.chroma(y, sr)
        wynik_czysty = tonacja.chroma(y_czyste, sr)
    assert wynik is not None and wynik_czysty is not None
    assert np.isfinite(wynik).all()
    assert np.allclose(wynik, wynik_czysty)


def _click_track(sciezka, bpm=128.0, seconds=20, sr=44100):
    """Click track jak w test_engine (int16 WAV, format obslugiwany przez CDJ)."""
    t = np.arange(int(seconds * sr)) / sr
    y = np.zeros_like(t)
    okres = 60.0 / bpm
    for k in range(int(seconds / okres)):
        i0 = int((0.3 + k * okres) * sr)
        n = int(0.12 * sr)
        tt = np.arange(n) / sr
        y[i0:i0 + n] += np.sin(2 * np.pi * (110 - 400 * tt) * tt) * np.exp(-tt * 25)
    pcm = (np.clip(y, -1, 1) * 30000).astype("<i2")
    with wave.open(sciezka, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(pcm.tobytes())


def test_analiza_brudnego_utworu_nazywa_go_w_dzienniku(tmp_path, monkeypatch):
    a, usb = tmp_path / "a", tmp_path / "usb"
    a.mkdir()
    usb.mkdir()
    _click_track(str(a / "brudny.wav"))
    # Float WAV (pcm_f32le) nie jest formatem CDJ, wiec brudne probki wstrzykujemy
    # w miejscu dekodowania: udajemy, ze ffmpeg zwrocil audio z inf/NaN (uszkodzony plik).
    prawdziwe_wczytaj = g.wczytaj

    def brudne_wczytaj(sciezka):
        y = prawdziwe_wczytaj(sciezka).copy()
        y[1000] = np.inf
        y[5000] = np.nan
        y[9000] = -np.inf
        return y

    monkeypatch.setattr(g, "wczytaj", brudne_wczytaj)
    monkeypatch.setenv("CDJ_CACHE", "0")
    zdarzenia = []
    silnik.przetworz({"folder_mp3": str(a), "pendrive": str(usb), "playlista": "Brudny",
                      "kopiuj_mp3": True, "zastap_pioneer": True}, zdarzenia.append)
    assert any(e.get("typ") == "koniec" and e.get("ok") for e in zdarzenia)
    ostrz = [e for e in zdarzenia if e.get("typ") == "log" and "niekończących" in e.get("tekst", "")]
    assert len(ostrz) == 1, zdarzenia
    assert "brudny.wav" in ostrz[0]["tekst"] and "3 próbek" in ostrz[0]["tekst"]
    koniec = [e for e in zdarzenia if e.get("typ") == "koniec"][0]
    assert koniec["podsumowanie"]["niekonczone"] == 1
    assert any(o.startswith("Próbki niekończące") for o in koniec["podsumowanie"]["ostrzezenia"])
    # Utwor mimo to zapisany: siatka i pliki analizy istnieja.
    assert (usb / "PIONEER").exists()


# ------------------------------------------------------------- /api/log ---

def _serwer(monkeypatch, tmp_path, z_logiem=True):
    import app
    if z_logiem:
        log = tmp_path / "CDJ-Tool.log"
        log.write_bytes(b"linia pierwsza\nlinia druga\n")
        monkeypatch.setattr(app, "LOG_SCIEZKA", str(log))
    else:
        monkeypatch.setattr(app, "LOG_SCIEZKA", str(tmp_path / "brak.log"))
    serwer = http.server.ThreadingHTTPServer(("127.0.0.1", 0), app.Handler)
    monkeypatch.setattr(app, "PORT", serwer.server_address[1])
    watek = threading.Thread(target=serwer.serve_forever, daemon=True)
    watek.start()
    return app, serwer


def _get(app, serwer, sciezka):
    port = serwer.server_address[1]
    req = urllib.request.Request("http://127.0.0.1:%d%s" % (port, sciezka),
                                 headers={"X-Token": app.TOKEN})
    return urllib.request.urlopen(req, timeout=10)


def _post(app, serwer, sciezka):
    port = serwer.server_address[1]
    req = urllib.request.Request("http://127.0.0.1:%d%s" % (port, sciezka), data=b"{}",
                                 headers={"X-Token": app.TOKEN, "Content-Type": "application/json"},
                                 method="POST")
    return urllib.request.urlopen(req, timeout=10)


def test_api_log_serwuje_plik_jako_pobieranie(tmp_path, monkeypatch):
    app, serwer = _serwer(monkeypatch, tmp_path)
    try:
        r = _get(app, serwer, "/api/log")
        assert r.status == 200
        assert r.headers.get("Content-Disposition") == 'attachment; filename="CDJ-Tool.log"'
        assert r.read() == b"linia pierwsza\nlinia druga\n"
    finally:
        serwer.shutdown()
        serwer.server_close()


def test_api_log_404_gdy_brak_pliku(tmp_path, monkeypatch):
    app, serwer = _serwer(monkeypatch, tmp_path, z_logiem=False)
    try:
        with pytest.raises(urllib.error.HTTPError) as info:
            _get(app, serwer, "/api/log")
        assert info.value.code == 404
        assert json.loads(info.value.read())["blad"] == "brak pliku dziennika"
    finally:
        serwer.shutdown()
        serwer.server_close()


def test_api_log_pokaz_404_gdy_brak_pliku(tmp_path, monkeypatch):
    app, serwer = _serwer(monkeypatch, tmp_path, z_logiem=False)
    try:
        with pytest.raises(urllib.error.HTTPError) as info:
            _post(app, serwer, "/api/log/pokaz")
        assert info.value.code == 404
    finally:
        serwer.shutdown()
        serwer.server_close()


def test_api_log_pokaz_wywoluje_open_na_macos(tmp_path, monkeypatch):
    app, serwer = _serwer(monkeypatch, tmp_path)
    wywolania = []
    monkeypatch.setattr(app.subprocess, "run", lambda *a, **k: wywolania.append(a[0]))
    monkeypatch.setattr("sys.platform", "darwin")
    try:
        r = _post(app, serwer, "/api/log/pokaz")
        assert r.status == 200
        assert json.loads(r.read())["ok"] is True
        assert wywolania == [["/usr/bin/open", "-R", app.LOG_SCIEZKA]]
    finally:
        serwer.shutdown()
        serwer.server_close()


def test_dodaj_log_pisze_do_pliku_od_razu(tmp_path, monkeypatch):
    """Linie eksportu trafiaja do pliku dziennika na biezaco, nie tylko do okna."""
    import app
    log = tmp_path / "CDJ-Tool.log"
    monkeypatch.setattr(app, "LOG_SCIEZKA", str(log))
    monkeypatch.setattr(app, "_LOG", {"fh": None, "zle": False})
    lista = []
    app.dodaj_log(lista, "✓ Utwor: 128.00 BPM")
    app.dodaj_log(lista, "♪ plik.mp3: przekodowany do MP3 320 kbit/s.")
    tekst = log.read_text(encoding="utf-8").splitlines()
    assert len(tekst) == 2
    assert tekst[0].endswith(" ✓ Utwor: 128.00 BPM")
    assert tekst[1].endswith(" ♪ plik.mp3: przekodowany do MP3 320 kbit/s.")
    assert lista == ["✓ Utwor: 128.00 BPM", "♪ plik.mp3: przekodowany do MP3 320 kbit/s."]
    app._LOG["fh"].close()
