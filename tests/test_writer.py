"""Tests for writing coordinates into trip.yaml."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import stat

import pytest
import yaml

from custom_components.travelmap.writer import (
    NEW_FILE_MODE,
    TripFileError,
    reorder_places,
    update_trip_file,
    write_place_coordinates,
)

EXISTING = """\
# Metadata for one trip.
#   places   Coordinates per place folder.

title: Japan
start: 2026-04-01
places:
  tokyo:
    lat: 35.6762
    lon: 139.6503
    name: Tōkyō
  kyoto: just a note
"""


def test_update_keeps_the_rest(tmp_path: Path) -> None:
    """Only the coordinates of the one place change."""
    trip = tmp_path / "trip"
    trip.mkdir()
    (trip / "trip.yml").write_text(EXISTING, encoding="utf-8")

    path = write_place_coordinates(tmp_path, "trip", "tokyo", 35.5, 139.75)
    write_place_coordinates(tmp_path, "trip", "kyoto", 35.01160004, 135.7681)
    write_place_coordinates(tmp_path, "trip", "nara", 34.6851, 135.8048)

    assert path == trip / "trip.yml"
    assert not (trip / "trip.yaml").exists()
    text = path.read_text(encoding="utf-8")
    assert text.startswith(
        "# Metadata for one trip.\n#   places   Coordinates per place folder.\n\n"
    )
    data = yaml.safe_load(text)
    assert data["title"] == "Japan"
    assert str(data["start"]) == "2026-04-01"
    assert data["places"] == {
        "tokyo": {"lat": 35.5, "lon": 139.75, "name": "Tōkyō"},
        "kyoto": {"lat": 35.0116, "lon": 135.7681},
        "nara": {"lat": 34.6851, "lon": 135.8048},
    }
    # The order of the places is the order of the route: it is kept.
    assert list(data["places"]) == ["tokyo", "kyoto", "nara"]
    assert "Tōkyō" in text


def test_trip_folder_itself(tmp_path: Path) -> None:
    """Photos in the trip folder: the coordinates go at the top of the file."""
    trip = tmp_path / "Bali"
    trip.mkdir()
    path = write_place_coordinates(tmp_path, "Bali", "_", -8.409518, 115.188919)
    assert path.read_text(encoding="utf-8") == "lat: -8.409518\nlon: 115.188919\n"
    (trip / "trip.yaml").write_text("title: Bali 2018\nlat: 1\nlon: 2\n", encoding="utf-8")
    write_place_coordinates(tmp_path, "Bali", "_", -8.5, 115.25)
    assert yaml.safe_load(path.read_text(encoding="utf-8")) == {
        "title": "Bali 2018",
        "lat": -8.5,
        "lon": 115.25,
    }


@pytest.mark.parametrize("content", ["", "# only a comment\n", "title: T\n"])
def test_file_without_places(tmp_path: Path, content: str) -> None:
    """A file without places gets them added."""
    trip = tmp_path / "trip"
    trip.mkdir()
    (trip / "trip.yaml").write_text(content, encoding="utf-8")
    write_place_coordinates(tmp_path, "trip", "a", 1, 2)
    data = yaml.safe_load((trip / "trip.yaml").read_text(encoding="utf-8"))
    assert data["places"] == {"a": {"lat": 1.0, "lon": 2.0}}


@pytest.mark.parametrize("content", ["- a\n- b\n", "places: [a, b]\n", "a: [unclosed"])
def test_unsafe_files_are_left_alone(tmp_path: Path, content: str) -> None:
    """A file the writer does not understand is not overwritten."""
    trip = tmp_path / "trip"
    trip.mkdir()
    (trip / "trip.yaml").write_text(content, encoding="utf-8")
    with pytest.raises(TripFileError):
        write_place_coordinates(tmp_path, "trip", "a", 1, 2)
    assert (trip / "trip.yaml").read_text(encoding="utf-8") == content


def test_update_trip_fields(tmp_path: Path) -> None:
    """Trip fields go at the top; empty values remove a field."""
    trip = tmp_path / "Japan"
    trip.mkdir()
    path = update_trip_file(
        tmp_path, "Japan", {"title": "Japan", "year": 2026, "zoom": 9.0, "country": None}
    )
    assert yaml.safe_load(path.read_text()) == {"title": "Japan", "year": 2026, "zoom": 9.0}
    update_trip_file(
        tmp_path,
        "Japan",
        {"title": "", "zoom": None},
        "tokyo",
        {"name": "Tōkyō", "lat": 1.0, "lon": 2.0},
    )
    update_trip_file(tmp_path, "Japan", place="tokyo", place_fields={"name": None})
    assert yaml.safe_load(path.read_text(encoding="utf-8")) == {
        "year": 2026,
        "places": {"tokyo": {"lat": 1.0, "lon": 2.0}},
    }
    # The trip folder as its own place: a name is not a field of the trip.
    update_trip_file(tmp_path, "Japan", {"year": None}, "_", {"name": "x", "lat": 3.0, "lon": 4.0})
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert (data["lat"], data["lon"], "name" in data, "year" in data) == (3.0, 4.0, False, False)
    # Everything removed: an empty file, not the text "{}".
    empty = tmp_path / "Bali"
    empty.mkdir()
    assert update_trip_file(tmp_path, "Bali", {"title": None}).read_text() == ""


def test_reorder_places(tmp_path: Path) -> None:
    """The order of the places is the route; the rest of the file stays."""
    trip = tmp_path / "trip"
    trip.mkdir()
    (trip / "trip.yml").write_text(EXISTING, encoding="utf-8")
    path = reorder_places(tmp_path, "trip", ["nara", "kyoto"])
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert list(data["places"]) == ["nara", "kyoto", "tokyo"]
    assert data["places"]["nara"] == {}
    assert data["places"]["kyoto"] == {}
    assert data["places"]["tokyo"]["name"] == "Tōkyō"
    assert path.read_text(encoding="utf-8").startswith("# Metadata for one trip.")

    fresh = tmp_path / "fresh"
    fresh.mkdir()
    assert (
        reorder_places(tmp_path, "fresh", ["b", "a"]).read_text() == "places:\n  b: {}\n  a: {}\n"
    )
    (fresh / "trip.yaml").write_text("places: [a]\n", encoding="utf-8")
    with pytest.raises(TripFileError):
        reorder_places(tmp_path, "fresh", ["a"])


def test_two_writers_on_one_file_do_not_clash(tmp_path: Path) -> None:
    """Every write works in its own temporary file, so none takes another's."""
    (tmp_path / "trip").mkdir()

    def save(index: int) -> Path:
        return update_trip_file(tmp_path, "trip", {"title": f"Trip {index}"})

    with ThreadPoolExecutor(max_workers=2) as pool:
        paths = list(pool.map(save, range(2)))

    written = tmp_path / "trip" / "trip.yaml"
    assert set(paths) == {written}
    assert yaml.safe_load(written.read_text())["title"] in ("Trip 0", "Trip 1")
    assert [item.name for item in (tmp_path / "trip").iterdir()] == ["trip.yaml"]


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def test_permissions_of_the_file_are_kept(tmp_path: Path) -> None:
    """A save keeps the permissions the trip.yaml already had."""
    (tmp_path / "trip").mkdir()
    written = tmp_path / "trip" / "trip.yaml"
    written.write_text("title: Trip\n", encoding="utf-8")
    written.chmod(0o664)

    update_trip_file(tmp_path, "trip", {"year": 2024})

    assert _mode(written) == 0o664


def test_new_file_is_readable_for_others(tmp_path: Path) -> None:
    """A trip.yaml created by a save is not left readable by its owner only."""
    (tmp_path / "trip").mkdir()

    written = update_trip_file(tmp_path, "trip", {"title": "Trip"})

    assert _mode(written) == NEW_FILE_MODE


def test_save_goes_on_when_permissions_cannot_be_set(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A network share that refuses chmod does not stop the save."""
    (tmp_path / "trip").mkdir()

    def refuse(*_args: object, **_kwargs: object) -> None:
        raise PermissionError("no chmod on this share")

    monkeypatch.setattr(os, "chmod", refuse)
    written = update_trip_file(tmp_path, "trip", {"title": "Trip"})

    assert yaml.safe_load(written.read_text())["title"] == "Trip"
    assert [item.name for item in (tmp_path / "trip").iterdir()] == ["trip.yaml"]
