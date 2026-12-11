"""Wybór utworów z biblioteki Apple Music: spis dla okna i ograniczenie biblioteki do wyboru."""
import pathlib
import plistlib

import biblioteka


def _bib(tmp_path):
    pliki = []
    for nazwa in ("a.mp3", "b.mp3", "c.mp3"):
        p = tmp_path / nazwa
        p.write_bytes(b"x" * 100)
        pliki.append(p)
    dane = {
        "Tracks": {
            "1": {"Name": "Alpha", "Artist": "Art A", "Album": "Alb 1", "Total Time": 180000,
                  "Kind": "MPEG audio stream", "Location": pliki[0].as_uri()},
            "2": {"Name": "Beta", "Artist": "Art B", "Album": "Alb 1", "Total Time": 200000,
                  "Kind": "MPEG audio stream", "Location": pliki[1].as_uri()},
            "3": {"Name": "Gamma", "Artist": "Art A", "Album": "Alb 2", "Total Time": 240000,
                  "Kind": "MPEG audio stream", "Location": pliki[2].as_uri()},
        },
        "Playlists": [
            {"Name": "Set", "Playlist Items": [{"Track ID": 1}, {"Track ID": 2}]},
            {"Name": "Inne", "Playlist Items": [{"Track ID": 3}]},
        ],
    }
    p = tmp_path / "lib.xml"
    with open(p, "wb") as fh:
        plistlib.dump(dane, fh)
    return p, [str(x.resolve()) for x in pliki]


def test_spis_pokazuje_utwory_i_playlisty(tmp_path):
    xml, pliki = _bib(tmp_path)
    d = biblioteka.spis(str(xml))
    assert d["liczba"] == 3
    assert [u["tytul"] for u in d["utwory"]] == ["Alpha", "Gamma", "Beta"]
    assert d["utwory"][0]["artysta"] == "Art A"
    assert d["utwory"][0]["czas"] == 180
    assert {p["nazwa"] for p in d["playlisty"]} == {"Set", "Inne"}
    assert d["utwory"][0]["playlisty"] == ["Set"]
    assert set(d["playlisty"][0]["klucze"]) == {pliki[0], pliki[1]}


def test_wybor_ogranicza_utwory_i_playlisty(tmp_path):
    xml, pliki = _bib(tmp_path)
    d = biblioteka.wczytaj(str(xml), wybor=[pliki[0]])
    assert d["liczba"] == 1
    assert list(d["mapa"].values()) == [pliki[0]]
    assert [p["nazwa"] for p in d["playlisty"]] == ["Set"]
    assert d["playlisty"][0]["pliki"] == [pliki[0]]


def test_pusty_wybor_to_cala_biblioteka(tmp_path):
    xml, _ = _bib(tmp_path)
    assert biblioteka.wczytaj(str(xml), wybor=None)["liczba"] == 3
    assert biblioteka.wczytaj(str(xml), wybor=[])["liczba"] == 3


def test_playlista_w_folderze_zachowuje_folder(tmp_path):
    """Folder playlist z Apple Music ma byc folderem drzewa na pendrive, nie prefiksem w nazwie."""
    p, q = tmp_path / "a.mp3", tmp_path / "b.mp3"
    p.write_bytes(b"x" * 100)
    q.write_bytes(b"x" * 100)
    dane = {
        "Tracks": {"1": {"Name": "Alpha", "Kind": "MPEG audio stream", "Location": p.as_uri()},
                   "2": {"Name": "Beta", "Kind": "MPEG audio stream", "Location": q.as_uri()}},
        "Playlists": [{"Name": "Soirees", "Playlists": [
            {"Name": "Set", "Playlist Items": [{"Track ID": 1}]}]}],
    }
    xml = tmp_path / "lib2.xml"
    with open(xml, "wb") as fh:
        plistlib.dump(dane, fh)
    d = biblioteka.wczytaj(str(xml))
    assert d["playlisty"][0]["nazwa"] == "Set"
    assert d["playlisty"][0]["foldery"] == ["Soirees"]
    s = biblioteka.spis(str(xml))
    assert s["playlisty"][0]["nazwa"] == "Soirees · Set"
    assert s["playlisty"][0]["foldery"] == ["Soirees"]


def test_wybor_spoza_biblioteki_daje_blad(tmp_path):
    import pytest
    xml, _ = _bib(tmp_path)
    with pytest.raises(ValueError):
        biblioteka.wczytaj(str(xml), wybor=[str(tmp_path / "nie-ma.mp3")])
