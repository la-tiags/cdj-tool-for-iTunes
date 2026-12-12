"""Pula procesow analizy: serwer forkserver musi dzialac takze po starcie watkow.

Zakleszczenie z 1.3.16: eksport zamarzal po kilkunastu minutach (proces analizy 0% CPU
w srodku ONNX Runtime), bo serwer forkserver powstal, gdy w procesie dzialalo juz
kopiowanie w tle.
"""

import concurrent.futures
import multiprocessing
import threading


def test_forkserver_liczy_zadanie_po_starcie_watkow(monkeypatch):
    import silnik

    monkeypatch.delenv("CDJ_PROCESY", raising=False)
    silnik._przygotuj_forkserver()

    stop = threading.Event()
    watki = [threading.Thread(target=stop.wait, daemon=True) for _ in range(8)]
    for w in watki:
        w.start()
    try:
        ctx = multiprocessing.get_context("forkserver")
        with concurrent.futures.ProcessPoolExecutor(max_workers=1, mp_context=ctx) as pula:
            assert pula.submit(abs, -7).result(timeout=120) == 7
    finally:
        stop.set()


def test_przygotuj_forkserver_nie_startuje_gdy_procesy_wylaczone(monkeypatch):
    import silnik

    monkeypatch.setenv("CDJ_PROCESY", "0")

    def nie_wolno(*a, **k):
        raise AssertionError("CDJ_PROCESY=0 nie moze uruchamiac serwera procesow")

    monkeypatch.setattr(multiprocessing, "get_context", nie_wolno)
    silnik._przygotuj_forkserver()
