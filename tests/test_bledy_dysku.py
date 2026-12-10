"""Bledy wejscia/wyjscia nosnika: jasny komunikat zamiast "Nieoczekiwany blad"; postep kopiowania w tle."""
import errno
import os
import threading
import time

import pytest

pytest.importorskip("numpy")
pytest.importorskip("scipy")

import silnik  # noqa: E402


def test_io_error_on_stick_gets_clear_message(tmp_path):
    usb, muz = tmp_path / "usb", tmp_path / "muz"
    usb.mkdir(); muz.mkdir()
    a = {"pendrive": str(usb), "folder_mp3": str(muz)}
    e = silnik.blad_nosnika(OSError(errno.EIO, "Input/output error", str(usb / "PIONEER" / "x")), a)
    assert e.code == "PENDRIVE_IO" and "usb" in e.user_message
    e = silnik.blad_nosnika(OSError(errno.EFAULT, "Bad address", str(usb / "PIONEER" / "USBANLZ")), a)
    assert e.code == "PENDRIVE_IO"
    e = silnik.blad_nosnika(OSError(errno.EIO, "Input/output error", str(muz / "a.mp3")), a)
    assert e.code == "DYSK_ZRODLO"
    assert silnik.blad_nosnika(OSError(errno.ENOSPC, "No space", str(usb / "a")), a).code == "PENDRIVE_PELNY"
    assert silnik.blad_nosnika(OSError(errno.EACCES, "Permission denied", str(usb / "a")), a) is None
    assert silnik.blad_nosnika(ValueError("x"), a) is None


def test_vanished_stick_is_reported_as_disconnected(tmp_path, monkeypatch):
    # proby przyspieszone: zachowanie to samo, tylko szybciej (domyslnie ok. 25 s snu)
    monkeypatch.setattr(silnik, "ODLACZONY_PROBY", 3)
    monkeypatch.setattr(silnik, "ODLACZONY_CZEKAJ_S", 0.05)
    muz = tmp_path / "muz"
    muz.mkdir()
    a = {"pendrive": str(tmp_path / "zniknal"), "folder_mp3": str(muz)}
    e = silnik.blad_nosnika(OSError(errno.ENOENT, "No such file", str(tmp_path / "zniknal" / "PIONEER")), a)
    assert e.code == "DYSK_ODLACZONY"


def test_odlaczony_czeka_na_powrot_dysku(tmp_path, monkeypatch):
    """Dysk uspiony przez macOS wraca po chwili: nie jest zglaszany jako odlaczony."""
    monkeypatch.setattr(silnik, "ODLACZONY_PROBY", 6)
    monkeypatch.setattr(silnik, "ODLACZONY_CZEKAJ_S", 0.2)
    zniknal = tmp_path / "usb"
    threading.Timer(0.5, zniknal.mkdir).start()
    assert silnik._odlaczony(str(zniknal)) is None


def test_odlaczony_zglasza_dysk_ktory_nie_wraca(tmp_path, monkeypatch):
    """Dysk, ktory nie wraca po wszystkich probach, jest zglaszany jako znikniety."""
    monkeypatch.setattr(silnik, "ODLACZONY_PROBY", 3)
    monkeypatch.setattr(silnik, "ODLACZONY_CZEKAJ_S", 0.05)
    assert silnik._odlaczony(str(tmp_path / "zniknal")) == str(tmp_path / "zniknal")
    assert silnik._odlaczony("/Volumes/MOJPENDRIVE") == "MOJPENDRIVE"


def test_odlaczony_nie_czeka_gdy_dysk_jest(tmp_path):
    """Dysk obecny przechodzi od razu, bez zadnego opoznienia."""
    usb = tmp_path / "usb"
    usb.mkdir()
    start = time.monotonic()
    assert silnik._odlaczony(str(usb)) is None
    assert time.monotonic() - start < 1.0


def test_budz_dysk_nie_rzuca(tmp_path):
    """Dotkniecie dysku nigdy nie psuje eksportu: ani obecny, ani znikniety."""
    usb = tmp_path / "usb"
    usb.mkdir()
    silnik._budz_dysk(str(usb))
    silnik._budz_dysk(str(tmp_path / "zniknal"))
    silnik._budz_dysk("")


def test_background_copy_reports_byte_progress(tmp_path):
    src = tmp_path / "a.bin"
    src.write_bytes(os.urandom(3 * 1024 * 1024))
    usb = tmp_path / "usb"
    usb.mkdir()
    k = silnik.KopiarkaTla(str(usb))
    k.dodaj({"src": str(src), "pend": "/muz/a.bin", "meta": {"rozmiar": src.stat().st_size}})
    widziane = []
    k.zakoncz(postep=lambda z, r: widziane.append((z, r)))
    if not widziane:  # watek skonczyl przed pierwszym odczytem postepu
        widziane.append((k.zapisane, k.w_kolejce))
    assert widziane[-1] == (src.stat().st_size, src.stat().st_size)
    assert (usb / "muz" / "a.bin").read_bytes() == src.read_bytes()
