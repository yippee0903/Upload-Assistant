# A tracker torrent derived from another tracker's torrent must be private,
# even when the source torrent is not: one non-private site in the upload set
# must never enable DHT/PeX on a private tracker's torrent.

import asyncio
from pathlib import Path
from typing import Any

import pytest
from torf import Torrent

from src.trackers.COMMON import COMMON
from src.trackers.FRENCH import FrenchTrackerMixin

CONFIG: dict[str, Any] = {"TRACKERS": {"PRIV": {"announce_url": "https://private.example/announce"}}, "DEFAULT": {}}


class _PrivateTracker(FrenchTrackerMixin):
    tracker = "PRIV"
    source_flag = "PRIV"
    config = CONFIG


def _public_torrent(tmp_path: Path) -> tuple[dict[str, Any], Path, Path]:
    content = tmp_path / "Some.Movie.2024.1080p.WEB-GRP"
    content.mkdir()
    (content / "movie.mkv").write_bytes(b"x" * 40000)
    work_dir = tmp_path / "tmp" / "uuid"
    work_dir.mkdir(parents=True)
    torrent = Torrent(path=content, trackers=["https://public.example/announce"], private=False, piece_size=16384)
    torrent.generate()
    source = work_dir / "[PUB].torrent"
    torrent.write(source)
    return {"base_dir": str(tmp_path), "uuid": "uuid", "path": str(content)}, content, source


@pytest.mark.parametrize("source_name", ["[PUB]", "[PUB_cross]"])
def test_clone_of_a_public_torrent_is_private(tmp_path: Path, source_name: str) -> None:
    meta, _, source = _public_torrent(tmp_path)
    source = source.rename(source.with_name(f"{source_name}.torrent"))
    assert not Torrent.read(source).private

    asyncio.run(COMMON(CONFIG).create_torrent_for_upload(meta, "PRIV", "PRIV", torrent_filename=source_name))

    assert Torrent.read(source.with_name("[PRIV].torrent")).private is True


def test_nfo_torrent_picked_from_a_public_cross_seed_is_private(tmp_path: Path) -> None:
    """The real path: a private tracker clones the cross-seed torrent because it holds the NFO."""
    content = tmp_path / "release"
    content.mkdir()
    (content / "movie.mkv").write_bytes(b"x" * 40000)
    (content / "release.nfo").write_text("nfo")
    work_dir = tmp_path / "tmp" / "uuid"
    work_dir.mkdir(parents=True)
    torrent = Torrent(path=content, trackers=[["https://public.example/announce?passkey=secret"], ["udp://public.example:1337"]], private=False, piece_size=16384)
    torrent.generate()
    torrent.write(work_dir / "[PUB_cross].torrent")
    meta = {"base_dir": str(tmp_path), "uuid": "uuid", "path": str(content)}

    asyncio.run(_PrivateTracker()._recreated_torrent_if_nfo(meta, COMMON(CONFIG), CONFIG, "PRIV", "PRIV"))

    result = Torrent.read(work_dir / "[PRIV].torrent")
    assert result.private is True
    assert [list(tier) for tier in result.trackers] == [["https://private.example/announce"]]
    assert b"secret" not in result.dump()


def test_nfo_patch_of_a_public_torrent_is_private(tmp_path: Path) -> None:
    meta, content, source = _public_torrent(tmp_path)
    nfo = content / "release.nfo"
    nfo.write_text("nfo")

    patched = asyncio.run(_PrivateTracker()._patch_torrent_with_nfo(meta, str(source), [str(nfo)]))

    assert patched
    assert Torrent.read(patched).private is True
