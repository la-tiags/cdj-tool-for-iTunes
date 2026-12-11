"""DEVSETTING.DAT: tryb waveformu i suma kontrolna (wartosci z prawdziwych plikow rekordboxa)."""
import struct

import silnik


def _plik(nazwa, wersja, tryb):
    """140-bajtowy DEVSETTING.DAT w ukladzie z plikow rekordboxa (bez sumy kontrolnej)."""
    b = bytearray(140)
    struct.pack_into("<I", b, 0x00, 0x60)
    b[0x04:0x0D] = b"PIONEER DJ"
    b[0x24:0x24 + len(nazwa)] = nazwa.encode()
    b[0x44:0x44 + len(wersja)] = wersja.encode()
    struct.pack_into("<I", b, 0x64, 0x20)
    struct.pack_into("<I", b, 0x68, 0x12345678)
    b[0x6C:0x70] = b"\x01\x00\x00\x00"
    b[0x70:0x74] = bytes([1, 1, tryb, 1])
    b[0x74:0x79] = b"\x01\x01\x00\x02\x02"
    return bytes(b)


def _crc(b):
    return struct.unpack("<H", b[0x88:0x8A])[0]


def test_suma_zgadza_sie_z_plikiem_rekordboxa():
    """Układ i suma muszą wyjść jak w prawdziwym pliku rekordbox 7.3.0: bajt 0x72 = 4, CRC 0x7b22."""
    out = silnik.devsetting_waveform(_plik("rekordbox", "7.3.0", 4), 4)
    assert out[0x72] == 4
    assert _crc(out) == 0x7B22


def test_suma_zgadza_sie_z_plikiem_cdj():
    """Prawdziwy plik CDJ-3000 ma bajt 0x72 = 3 i CRC 0x6a0b; nasz układ musi dać to samo."""
    out = silnik.devsetting_waveform(_plik("CDJ-3000", "0.001", 3), 3)
    assert out[0x72] == 3
    assert _crc(out) == 0x6A0B


def test_waveform_z_niebieskiego_na_trzy_pasma():
    """Przy domyślnym trybie zmieniają się tylko bajt trybu i suma kontrolna."""
    cdj = silnik.devsetting_waveform(_plik("CDJ-3000", "0.001", 3), 3)
    out = silnik.devsetting_waveform(cdj)
    assert cdj[0x72] == 3 and out[0x72] == 4
    assert [i for i in range(len(cdj)) if cdj[i] != out[i]] == [0x72, 0x88, 0x89]


def test_krotki_plik_nie_wysypuje():
    assert silnik.devsetting_waveform(b"abc") == b"abc"
