"""CoreML (test, opt-in) dla sieci BeatThis: wybor dostawcow, repli na CPU, brak regresji.

CoreML nie istnieje na Linuksie, wiec sciezka CoreML jest testowana na atrapach
(platforma udawana jako Darwin/arm64, atrapa onnxruntime); na tej platformie
sprawdzamy, ze zachowanie jest dokladnie takie jak przed zmiana (tylko CPU).
"""
import os
import sys

import numpy as np
import pytest

import beatthis as BT  # noqa: E402


class _Platforma:
    """Atrapa modulu platform: system() i machine() zwracaja zadane wartosci."""

    def __init__(self, system, maszyna):
        self._system = system
        self._maszyna = maszyna

    def system(self):
        return self._system

    def machine(self):
        return self._maszyna


class _OpcjeSesji:
    def __init__(self):
        self.intra_op_num_threads = 1
        self.log_severity_level = 3


class _Sesja:
    """Atrapa InferenceSession: zapisuje dostawcow, zwraca ustalone logity."""

    def __init__(self, dostawcy, logity=None):
        self.dostawcy = dostawcy
        self._logity = logity

    def get_inputs(self):
        class _Wejscie:
            name = "spect"

        return [_Wejscie()]

    def get_providers(self):
        return [d[0] if isinstance(d, tuple) else d for d in self.dostawcy]

    def run(self, _wyjscia, _wejscia):
        if self._logity is not None:
            return self._logity
        return (np.zeros((1, BT.OKNO), np.float32), np.zeros((1, BT.OKNO), np.float32))


class _Ort:
    """Atrapa onnxruntime: odrzuca CoreML, gdy tak kazano (symulacja wheela bez CoreML)."""

    def __init__(self, odrzuc_coreml=False):
        self.odrzuc_coreml = odrzuc_coreml
        self.wywolania = []  # listy dostawcow z kolejnych prob utworzenia sesji
        self.SessionOptions = _OpcjeSesji

    def InferenceSession(self, _model, _opcje, providers=None):
        self.wywolania.append(list(providers or []))
        if self.odrzuc_coreml and any(isinstance(d, tuple) for d in (providers or [])):
            raise RuntimeError("No provider 'CoreMLExecutionProvider' found")
        return _Sesja(providers or [])


@pytest.fixture(autouse=True)
def _czysty_stan(monkeypatch):
    for klucz in ("sess", "mel", "blad", "dostawcy", "uwaga"):
        BT._STAN[klucz] = None
    monkeypatch.delenv("CDJ_BT_COREML", raising=False)
    yield
    for klucz in ("sess", "mel", "blad", "dostawcy", "uwaga"):
        BT._STAN[klucz] = None


def _modele(tmp_path):
    """Katalog z atrapami plikow modelu (dostepny() wymaga, by istnialy)."""
    (tmp_path / "beat_this.onnx").write_bytes(b"model")
    (tmp_path / "mel-filterbank.bin").write_bytes(
        np.zeros((BT.N_FFT // 2 + 1) * 128, dtype="<f4").tobytes())
    return str(tmp_path)


def _macos_arm64(monkeypatch):
    monkeypatch.setattr(BT, "platform", _Platforma("Darwin", "arm64"))


# ---------------------------------------------------------- wybor dostawcow ---

@pytest.mark.parametrize(
    "wartosc, jednostki",
    [("1", "CPUAndNeuralEngine"), ("ane", "CPUAndNeuralEngine"), ("ANE", "CPUAndNeuralEngine"),
     ("gpu", "CPUAndGPU"), ("all", "ALL"), ("0", None), ("", None), ("nieznane", None)],
)
def test_jednostki_coreml_zmienna(monkeypatch, wartosc, jednostki):
    _macos_arm64(monkeypatch)
    monkeypatch.setenv("CDJ_BT_COREML", wartosc)
    assert BT.jednostki_coreml() == jednostki


def test_jednostki_coreml_tylko_macos_arm64(monkeypatch):
    monkeypatch.setenv("CDJ_BT_COREML", "ane")
    # test musi dzialac tez na prawdziwym Macu z Apple Silicon: najpierw inny system
    monkeypatch.setattr(BT, "platform", _Platforma("Linux", "x86_64"))
    assert BT.jednostki_coreml() is None
    monkeypatch.setattr(BT, "platform", _Platforma("Darwin", "x86_64"))
    assert BT.jednostki_coreml() is None
    monkeypatch.setattr(BT, "platform", _Platforma("Linux", "arm64"))
    assert BT.jednostki_coreml() is None


def test_dostawcy_coreml_mlprogram_i_repli_cpu(monkeypatch):
    _macos_arm64(monkeypatch)
    monkeypatch.setenv("CDJ_BT_COREML", "ane")
    dostawcy = BT._dostawcy()
    assert dostawcy[0] == ("CoreMLExecutionProvider",
                           {"ModelFormat": "MLProgram", "MLComputeUnits": "CPUAndNeuralEngine"})
    assert dostawcy[1] == "CPUExecutionProvider"


def test_dostawcy_cpu_gdy_brak_zmiennej(monkeypatch):
    _macos_arm64(monkeypatch)
    assert BT._dostawcy() == ["CPUExecutionProvider"]
    monkeypatch.setenv("CDJ_BT_COREML", "gpu")
    assert BT._dostawcy()[0][1]["MLComputeUnits"] == "CPUAndGPU"


# ------------------------------------------------------------- tworzenie sesji ---

def test_dostepny_coreml_niedostepny_wraca_na_cpu(monkeypatch, tmp_path):
    _macos_arm64(monkeypatch)
    monkeypatch.setenv("CDJ_BT_COREML", "ane")
    monkeypatch.setenv("CDJ_MODELS_DIR", _modele(tmp_path))
    atrapa = _Ort(odrzuc_coreml=True)
    monkeypatch.setitem(sys.modules, "onnxruntime", atrapa)
    assert BT.dostepny() is True  # eksport nie pada: repli na CPU
    assert BT.dostawcy() == ["CPUExecutionProvider"]
    assert BT.uwaga() is not None and "CoreML" in BT.uwaga()
    assert len(atrapa.wywolania) == 2  # 1. proba CoreML, 2. proba CPU
    assert atrapa.wywolania[1] == ["CPUExecutionProvider"]


def test_dostepny_coreml_udany(monkeypatch, tmp_path):
    _macos_arm64(monkeypatch)
    monkeypatch.setenv("CDJ_BT_COREML", "gpu")
    monkeypatch.setenv("CDJ_MODELS_DIR", _modele(tmp_path))
    atrapa = _Ort()
    monkeypatch.setitem(sys.modules, "onnxruntime", atrapa)
    assert BT.dostepny() is True
    assert BT.dostawcy() == ["CoreMLExecutionProvider", "CPUExecutionProvider"]
    assert BT.uwaga() is None
    assert len(atrapa.wywolania) == 1
    assert atrapa.wywolania[0][0] == ("CoreMLExecutionProvider",
                                      {"ModelFormat": "MLProgram", "MLComputeUnits": "CPUAndGPU"})


def test_dostepny_cpu_domyslnie_bez_zmian(monkeypatch, tmp_path):
    # Bez zmiennej: dokladnie jak przed zmiana — tylko CPU, nawet na macOS.
    _macos_arm64(monkeypatch)
    monkeypatch.setenv("CDJ_MODELS_DIR", _modele(tmp_path))
    atrapa = _Ort()
    monkeypatch.setitem(sys.modules, "onnxruntime", atrapa)
    assert BT.dostepny() is True
    assert atrapa.wywolania == [["CPUExecutionProvider"]]
    assert BT.dostawcy() == ["CPUExecutionProvider"]
    assert BT.uwaga() is None


def test_dostepny_bez_modelu_nadal_false(monkeypatch, tmp_path):
    monkeypatch.setenv("CDJ_MODELS_DIR", str(tmp_path))  # pusty katalog
    monkeypatch.setitem(sys.modules, "onnxruntime", _Ort())
    assert BT.dostepny() is False
    assert BT.blad() is not None


# ------------------------------------------------------------- brak regresji ---

def _logity_z_pikami(piki_beat, piki_down):
    wb = np.zeros((1, BT.OKNO), np.float32)
    wd = np.zeros((1, BT.OKNO), np.float32)
    for p in piki_beat:
        wb[0, p] = 1.0
    for p in piki_down:
        wd[0, p] = 1.0
    return wb, wd


def test_analizuj_cpu_takie_same_wyniki_jak_przed_zmiana(monkeypatch):
    """Sciezka CPU nie rusza analizy: ustalone logity daja te same beaty i takty."""
    spekt = np.zeros((BT.OKNO, 128), np.float32)
    # _logity odcina BRZEG (6) pierwszych ramek okna: pik w logicie 106 laduje w ramce 100.
    sesja = _Sesja(["CPUExecutionProvider"], _logity_z_pikami([106, 206, 306], [106]))
    monkeypatch.setitem(BT._STAN, "sess", sesja)
    monkeypatch.setitem(BT._STAN, "mel", np.zeros((BT.N_FFT // 2 + 1, 128), np.float32))
    wynik = BT.analizuj(None, ile_okien=1, spekt=spekt)
    assert list(np.round(wynik["beaty"], 4)) == [2.0, 4.0, 6.0]  # ramki 100/200/300 przy 50 ramek/s
    assert list(np.round(wynik["takty"], 4)) == [2.0]


# --------------------------------------------- dziennik (end-to-end, prawdziwy model) ---

def test_dziennik_wymienia_dostawcow_sieci(tmp_path, monkeypatch):
    """Prawdziwy eksport z prawdziwa sesja: dziennik dostaje raz linie o dostawcach sieci.
    Pomijany bez ffmpeg z libmp3lame albo bez prawdziwego modelu (CDJ_MODELS_DIR)."""
    import shutil

    import silnik
    import mp3kod
    from test_engine import _click_track

    if not mp3kod.ma_koder("ffmpeg")[0] and not mp3kod.znajdz_koder("ffmpeg"):
        pytest.skip("brak ffmpeg z libmp3lame w tym srodowisku")
    if not shutil.which("ffmpeg"):
        pytest.skip("brak ffmpeg w tym srodowisku")
    kat_modelu = os.environ.get("CDJ_MODELS_DIR") or os.path.join(
        os.path.dirname(BT.__file__), "models")
    if not (os.path.isfile(os.path.join(kat_modelu, "beat_this.onnx")) and
            os.path.isfile(os.path.join(kat_modelu, "mel-filterbank.bin"))):
        pytest.skip("brak prawdziwego modelu BeatThis (CDJ_MODELS_DIR)")
    a, usb = tmp_path / "a", tmp_path / "usb"
    a.mkdir()
    usb.mkdir()
    _click_track(str(a / "org.wav"), seconds=12)
    dom = tmp_path / "dom"
    cache = tmp_path / "cache"
    monkeypatch.setenv("HOME", str(dom))
    monkeypatch.setenv("XDG_CACHE_HOME", str(cache))
    monkeypatch.setitem(silnik._CACHE, "katalog", None)
    monkeypatch.setitem(silnik._CACHE, "wersja", None)
    monkeypatch.setitem(mp3kod._CACHE, "katalog", None)
    args = {"folder_mp3": str(a), "pendrive": str(usb), "playlista": "CoreML",
            "kopiuj_mp3": True, "mp3_320": True, "zastap_pioneer": True}
    zdarzenia = []
    silnik.przetworz(args, zdarzenia.append)
    assert any(e.get("typ") == "koniec" and e.get("ok") for e in zdarzenia)
    linie = [e["tekst"] for e in zdarzenia
             if e.get("typ") == "log" and "Sieć BeatThis:" in e.get("tekst", "")]
    assert linie == ["Sieć BeatThis: tylko CPU."]  # tu: Linux, wiec CPU
