#!/usr/bin/env python3
"""Pomiar CoreML dla sieci BeatThis (test, nie produkcja).

Uruchomic TYLKO na Macu (MacBook Air M5, Apple Silicon), w venv z ta sama wersja
onnxruntime co aplikacja (1.19.2) i z modelem z repozytorium. Na Linuksie CoreML
nie istnieje: skrypt wypisze wtedy tylko pomiar CPU.

Model: models/beat_this.onnx (190 MB) i models/mel-filterbank.bin — szukane w
CDJ_MODELS_DIR, potem w src/cdjtool/models/ i build/models/ wzgledem repozytorium.
Jesli ich nie ma: tools/fetch_models.sh.

Co mierzy (protokol z raportu, par. 2.6):
  1. dostepnosc CoreMLExecutionProvider w zainstalowanym wheelu onnxruntime,
  2. czas utworzenia sesji (1. uruchomienie = kompilacja CoreML, 2. = cieply cache),
  3. inferencje: 1 okno (1x1500x128) x5 po rozgrzewce (mediana) i 8 okien po kolei
     (model przyjmuje tylko batch 1, jak w BT._logity), dla CPU i trzech konfiguracji
     CoreML (MLProgram + ANE / GPU / ALL).
  4. opcjonalnie, jesli poda sie pliki audio: porownanie czasow beatow CPU vs CoreML
     (BT.analizuj na prawdziwych utworach).

Decyzja o przyjeciu CoreML (par. 2.6, pkt 6) — tylko gdy spelnione sa WSZYSTKIE:
  (a) inferencja szybsza o >= 30% (mediana),
  (b) czasy beatow zgadzaja sie do ~10 ms na >= 95% beatow,
  (c) zero awarii na 100 utworach. W przeciwnym razie zostaje CPU.

Uzycie:
  python3 tools/mesure_coreml.py
  python3 tools/mesure_coreml.py --powtorzenia 3 utwor1.mp3 utwor2.mp3
"""
import argparse
import os
import sys
import time

import numpy as np

TU = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(TU)
sys.path.insert(0, os.path.join(ROOT, "src", "cdjtool"))


def _katalog_modelu():
    """Katalog z modelem: CDJ_MODELS_DIR albo znane polozenia w repozytorium."""
    kandydaci = []
    if os.environ.get("CDJ_MODELS_DIR"):
        kandydaci.append(os.environ["CDJ_MODELS_DIR"])
    kandydaci += [
        os.path.join(ROOT, "src", "cdjtool", "models"),
        os.path.join(ROOT, "build", "models"),
        os.path.join(os.getcwd(), "models"),
    ]
    for kat in kandydaci:
        if os.path.isfile(os.path.join(kat, "beat_this.onnx")) and os.path.isfile(
            os.path.join(kat, "mel-filterbank.bin")
        ):
            return kat
    return None


def _pomiar(nazwa, dostawcy, model, x1, powtorzenia):
    """Tworzenie sesji + inferencja; zwraca (czas_utworzenia, mediana_1_okno, czas_8_okien).
    Model przyjmuje TYLKO batch 1 (wewnetrzny reshape na 1500x128): 8 okien to 8
    kolejnych wywolan po 1 oknie, dokladnie jak BT._logity w aplikacji — nie batch 8."""
    import onnxruntime as ort

    t0 = time.perf_counter()
    sesja = ort.InferenceSession(model, providers=dostawcy)
    t_utworzenia = time.perf_counter() - t0
    wejscie = sesja.get_inputs()[0].name
    for _ in range(2):
        sesja.run(None, {wejscie: x1})  # rozgrzewka
    czasy = []
    for _ in range(powtorzenia):
        t0 = time.perf_counter()
        sesja.run(None, {wejscie: x1})
        czasy.append(time.perf_counter() - t0)
    t0 = time.perf_counter()
    for _ in range(8):  # 8 okien po kolei, jak w aplikacji
        sesja.run(None, {wejscie: x1})
    t8 = time.perf_counter() - t0
    print(
        "%s: utworzenie=%.1fs  1 okno=%.0fms  8 okien (po kolei)=%.0fms"
        % (nazwa, t_utworzenia, float(np.median(czasy)) * 1000, t8 * 1000)
    )
    return t_utworzenia, float(np.median(czasy)), t8


def _porownaj_beaty(pliki, kat_modelu):
    """CPU vs CoreML na prawdziwych utworach: czasy beatow z BT.analizuj."""
    import beatthis as BT
    import gen_dat as g

    def _beaty(tryb):
        if tryb:
            os.environ["CDJ_BT_COREML"] = tryb
        else:
            os.environ.pop("CDJ_BT_COREML", None)
        for klucz in ("sess", "mel", "blad", "dostawcy", "uwaga"):
            BT._STAN[klucz] = None
        if not BT.dostepny():
            print("  %s: model niedostepny (%s)" % (tryb or "CPU", BT.blad()))
            return None
        print("  %s: dostawcy: %s" % (tryb or "CPU", ", ".join(BT.dostawcy() or [])))
        wyniki = {}
        for plik in pliki:
            try:
                y = g.wczytaj(plik)
            except Exception as e:  # noqa: BLE001
                print("  %s: nie udalo sie zdekodowac (%s)" % (os.path.basename(plik), e))
                continue
            wyniki[plik] = BT.analizuj(y)["beaty"]
        return wyniki

    print("Porownanie beatow (CPU vs CoreML ANE):")
    cpu = _beaty(None)
    ane = _beaty("ane")
    if not cpu or not ane:
        print("  pomijam: brak wynikow po jednej ze stron.")
        return
    for plik in pliki:
        if plik not in cpu or plik not in ane:
            continue
        b_cpu, b_ane = np.asarray(cpu[plik]), np.asarray(ane[plik])
        if len(b_cpu) == 0 or len(b_ane) == 0:
            print("  %s: brak beatow po jednej ze stron" % os.path.basename(plik))
            continue
        # kazdy beat CPU do najblizszego beatu CoreML
        roznice = np.abs(b_cpu[:, None] - b_ane[None, :]).min(axis=1) * 1000
        zgodne = float((roznice <= 10).mean() * 100)
        print(
            "  %s: beaty CPU=%d CoreML=%d, roznica medianowa=%.1fms, zgodne (<=10ms): %.1f%%"
            % (os.path.basename(plik), len(b_cpu), len(b_ane), float(np.median(roznice)), zgodne)
        )


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--powtorzenia", type=int, default=5, help="liczba powtorzen inferencji 1 okna")
    parser.add_argument("pliki", nargs="*", help="opcjonalne pliki audio do porownania beatow")
    args = parser.parse_args()

    import onnxruntime as ort

    print("onnxruntime:", ort.__version__)
    print("dostawcy:", ort.get_available_providers())
    if "CoreMLExecutionProvider" not in ort.get_available_providers():
        print(
            "UWAGA: ten wheel onnxruntime nie ma CoreMLExecutionProvider — "
            "pomiar CoreML niemozliwy (na Macu uzyj tego samego wheela co aplikacja, 1.19.2)."
        )

    kat = _katalog_modelu()
    if kat is None:
        print("Nie znaleziono modelu beat_this.onnx (szukano w CDJ_MODELS_DIR, src/cdjtool/models/, "
              "build/models/, ./models/). Uruchom tools/fetch_models.sh.")
        return 2
    os.environ["CDJ_MODELS_DIR"] = kat
    model = os.path.join(kat, "beat_this.onnx")
    print("model:", model)

    rng = np.random.default_rng(0)
    x1 = rng.random((1, 1500, 128), dtype=np.float32)  # 1 okno, jak BT._logity

    konfiguracje = [
        ("CPU", ["CPUExecutionProvider"]),
    ]
    if "CoreMLExecutionProvider" in ort.get_available_providers():
        konfiguracje += [
            ("CoreML MLProgram ANE", [("CoreMLExecutionProvider", {"ModelFormat": "MLProgram",
                                       "MLComputeUnits": "CPUAndNeuralEngine"}), "CPUExecutionProvider"]),
            ("CoreML MLProgram GPU", [("CoreMLExecutionProvider", {"ModelFormat": "MLProgram",
                                       "MLComputeUnits": "CPUAndGPU"}), "CPUExecutionProvider"]),
            ("CoreML MLProgram ALL", [("CoreMLExecutionProvider", {"ModelFormat": "MLProgram",
                                      "MLComputeUnits": "ALL"}), "CPUExecutionProvider"]),
        ]
    else:
        # Bez dostawcy CoreML onnxruntime i tak utworzylby sesje CPU i wypisal liczby
        # jak dla CoreML: pomijamy te konfiguracje, zeby nie wprowadzac w blad.
        print("Pomijam pomiary CoreML: brak CoreMLExecutionProvider w tym wheelu onnxruntime.")
    for proba in (1, 2):  # 1. przebieg = kompilacja CoreML, 2. = cieply cache CoreML
        print("--- przebieg %d (1 = kompilacja, 2 = cieply cache) ---" % proba)
        for nazwa, dostawcy in konfiguracje:
            try:
                _pomiar(nazwa, dostawcy, model, x1, args.powtorzenia)
            except Exception as e:  # noqa: BLE001
                print("%s: BLAD (%s: %s)" % (nazwa, type(e).__name__, e))

    if args.pliki:
        try:
            _porownaj_beaty(args.pliki, kat)
        except Exception as e:  # noqa: BLE001
            print("Porownanie beatow nie powiodlo sie (%s: %s)" % (type(e).__name__, e))

    print(
        "Kryteria przyjecia CoreML (par. 2.6): (a) inferencja >= 30% szybsza (mediana), "
        "(b) beaty zgodne do ~10 ms na >= 95% beatow, (c) zero awarii na 100 utworach."
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
