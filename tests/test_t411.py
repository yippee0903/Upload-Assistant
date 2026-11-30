# T411 (t411.org) — custom-API French tracker. Covers the category names, the
# torznab dupe search, and the upload: a non-private torrent goes out, and
# only a matching personal torrent from the site is kept for seeding.

import asyncio
import base64
from pathlib import Path
from typing import Any

import httpx
import pytest
from torf import Torrent

import src.trackers.T411 as t411_module
from src.trackers.T411 import T411

PASSKEY = "secret-passkey"
NAME = "Some.Movie.2024.MULTi.VFF.1080p.WEB.H264-GRP"


FR_DATA: dict[str, Any] = {
    "poster_path": "/fr.jpg",
    "overview": "Un <b>synopsis</b> & une suite.\nDeuxième ligne.",
    "genres": [{"name": "Drame"}],
    "release_date": "2024-05-01",
    "runtime": 95,
    "credits": {"crew": [{"job": "Director", "name": "Jane Doe"}], "cast": [{"name": "John Doe"}]},
}


def _tracker() -> T411:
    tracker = T411({"TRACKERS": {"T411": {"passkey": PASSKEY}}, "DEFAULT": {"tmdb_api": "fake"}})

    async def localized(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        return FR_DATA

    async def fr_title(_meta: Any) -> str:
        return "Un Film"

    tracker.tmdb_manager.get_tmdb_localized_data = localized  # type: ignore[method-assign]
    tracker._get_french_title = fr_title  # type: ignore[method-assign]
    return tracker


def _feed(*names: str, start: int = 1) -> str:
    items = "".join(
        f"<item><title><![CDATA[{name}]]></title><guid>https://t411.org/details.php?id={i}</guid><size>1000</size></item>" for i, name in enumerate(names, start)
    )
    return f'<?xml version="1.0"?><rss><channel>{items}</channel></rss>'


def _mock_http(monkeypatch: Any, handler: Any) -> None:
    real_client = httpx.AsyncClient
    monkeypatch.setattr(t411_module.httpx, "AsyncClient", lambda **kwargs: real_client(transport=httpx.MockTransport(handler), **kwargs))


@pytest.mark.parametrize(
    ("meta", "expected"),
    [
        ({"category": "MOVIE", "resolution": "2160p", "genres": "Animation"}, ("Films", "4K UHD")),
        ({"category": "MOVIE", "resolution": "1080p"}, ("Films", "1080p HD")),
        ({"category": "MOVIE", "resolution": "576p"}, ("Films", "Longs-métrages / Cinéma")),
        ({"category": "MOVIE", "resolution": "576p", "genres": "Animation"}, ("Films", "Films d'Animation & OAV")),
        ({"category": "MOVIE", "resolution": "576p", "genres": "Documentary"}, ("Films", "Documentaires & Reportages")),
        ({"category": "TV", "resolution": "1080p", "tv_pack": 0, "anime": True}, ("Séries", "Épisodes Individuels")),
        ({"category": "TV", "resolution": "1080p", "tv_pack": 1, "anime": True}, ("Animes & Mangas", "Anime Saisons Complètes")),
        ({"category": "TV", "resolution": "1080p", "tv_pack": 1}, ("Séries", "Saisons Complètes (4K / 8K / 1080p)")),
        ({"category": "TV", "resolution": "720p", "tv_pack": 1}, ("Séries", "Saisons Complètes (HD 720p / WEB)")),
    ],
)
def test_categories(meta: dict[str, Any], expected: tuple[str, str]) -> None:
    assert _tracker()._get_categories(meta) == expected


class TestSearchExisting:
    def _search(self, monkeypatch: Any, handler: Any, **overrides: Any) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        tracker = _tracker()
        _mock_http(monkeypatch, handler)

        async def checks(_meta: Any) -> bool:
            return True

        async def audio(_meta: Any) -> str:
            return "MULTI.VFF"

        monkeypatch.setattr(tracker, "get_additional_checks", checks)
        monkeypatch.setattr(tracker, "_build_audio_string", audio)
        meta = {"category": "MOVIE", "title": "Some Movie", "frtitle": "Un Film", "year": "2024", "tag": "-GRP", "imdb_id": 1234567, **overrides}
        return asyncio.run(tracker.search_existing(meta)), meta

    def test_queries_every_title_form_without_the_passkey(self, monkeypatch: Any) -> None:
        params: list[dict[str, str]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            params.append(dict(request.url.params))
            return httpx.Response(200, text=_feed())

        self._search(monkeypatch, handler)
        assert params[0]["imdbid"] == "tt1234567"
        assert [p["q"] for p in params[1:]] == ["Some Movie", "Some.Movie", "Un Film", "Un.Film"]
        assert PASSKEY not in str(params)

    def test_filters_and_merges_results(self, monkeypatch: Any) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            if "imdbid" in request.url.params:
                return httpx.Response(200, text=_feed("Titre alternatif MULTi VFF 1080p-GRP"))
            return httpx.Response(
                200, text=_feed(NAME, NAME.replace("2024", "1999"), NAME.replace("GRP", "OTHER"), "Unrelated.2024.MULTi.VFF.1080p-GRP", start=2)
            )

        dupes, _ = self._search(monkeypatch, handler)
        assert dupes == [
            {"name": "Titre alternatif MULTi VFF 1080p-GRP", "size": 1000, "link": "https://t411.org/details.php?id=1", "id": "1", "download": "https://t411.org/download.php?id=1"},
            {"name": NAME, "size": 1000, "link": "https://t411.org/details.php?id=2", "id": "2", "download": "https://t411.org/download.php?id=2"},
        ]

    @pytest.mark.parametrize(
        ("name", "overrides", "kept"),
        [
            ("Some.Movie.2024.MULTi.1080p.WEB.H264-GRP", {}, True),
            ("Un Film (2024) MULTi VFF 1080p BluRay x264 - GRP.mkv", {}, True),
            # The title inside a longer one: another work.
            ("Story.of.Some.Movie.2024.MULTi.1080p.WEB.H264-GRP", {}, False),
            ("Some.Movie.Returns.2024.MULTi.1080p.WEB.H264-GRP", {}, False),
            # A year inside the title.
            ("Some.Movie.2049.2024.MULTi.1080p.WEB.H264-GRP", {"title": "Some Movie 2049"}, True),
            ("2024.2024.MULTi.1080p.WEB.H264-GRP", {"title": "2024"}, True),
            # The title of our own file counts too.
            ("Working.Title.2024.MULTi.1080p.WEB.H264-GRP", {"uuid": "Working.Title.2024.1080p.WEB.H264-GRP.mkv"}, True),
            ("Some.Movie.And.Co.2024.MULTi.1080p.WEB.H264-GRP", {"title": "Some Movie & Co"}, True),
            # Series, with or without a year.
            ("Some.Movie.S01.MULTi.1080p.WEB.H264-GRP", {"category": "TV"}, True),
            ("Some.Movie.2020.S01E02.MULTi.1080p.WEB.H264-GRP", {"category": "TV"}, True),
            ("Some.Movie.Stories.S01.MULTi.1080p.WEB.H264-GRP", {"category": "TV"}, False),
            # Codec families: spellings agree, an unknown one is kept.
            ("Some.Movie.2024.MULTi.1080p.WEB.x264-GRP", {"video_encode": "H.264"}, True),
            ("Some.Movie.2024.MULTi.1080p.WEB.AV1-GRP", {"video_encode": "H.264"}, False),
            ("Some.Movie.2024.MULTi.1080p.WEB.HEVC-GRP", {"video_encode": "x265"}, True),
            ("Some.Movie.2024.MULTi.1080p.WEB-GRP", {"video_encode": "H.264"}, True),
            # The group is a whole word.
            ("Some.Movie.2024.MULTi.1080p.WEB.H264-GRPX", {}, False),
            # ... at the end of the name, whatever its case, not in the title.
            ("Some.Movie.2024.MULTi.1080p.WEB.H264-FraMe", {"tag": "-FRAME"}, True),
            ("The.Frame.2024.MULTi.1080p.WEB.H264-GRP", {"title": "The Frame", "tag": "-FraMe"}, False),
            ("Some Movie (2024) MULTi 1080p x264-GRP (The Frame)", {"tag": "-FraMe"}, False),
            ("Some.Movie.2024.MULTi.1080p.WEB.H264-Two-Words", {"tag": "-Two-Words"}, True),
            # Endings found on the site.
            ("Some Movie (2024) MULTi 1080p x264 - GRP (Other Title)", {}, True),
            ("Some Movie (2024) MULTi 1080p x264-GRP (Other Title)-NoTag", {}, True),
            ("Some.Movie.2024.MULTi.1080p.WEB.H264-[GRP]", {}, True),
            ("Some Movie 2024 MULTi 1080p x264 ac3 GRP.mkv", {}, True),
            ("Some.Movie.2024.MULTi.1080p.WEB.x264.GRP", {}, True),
            ("Some.Movie.2024.MULTi.1080p.WEB.H264-GRP-NoTag", {}, True),
            ("Some Movie 2024 MULTi 1080p x264-GRP .mkv", {}, True),
            ("Some.Movie.2024.MULTi.1080p.WEB.H264-GRP\u2122", {}, True),
        ],
    )
    def test_match_precision(self, monkeypatch: Any, name: str, overrides: dict[str, Any], kept: bool) -> None:
        dupes, _ = self._search(monkeypatch, lambda _request: httpx.Response(200, text=_feed(name)), **{"imdb_id": 0, **overrides})
        assert [d["name"] for d in dupes] == ([name] if kept else [])

    def test_codec_also_applies_to_imdb_results(self, monkeypatch: Any) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, text=_feed("Autre.Titre.2024.MULTi.1080p.WEB.AV1-GRP") if "imdbid" in request.url.params else _feed())

        assert self._search(monkeypatch, handler, video_encode="H.264")[0] == []

    def test_reads_every_page(self, monkeypatch: Any) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.params["offset"] == "0":
                return httpx.Response(200, text=_feed(*["Unrelated"] * 100))
            return httpx.Response(200, text=_feed(NAME, start=101))

        dupes, _ = self._search(monkeypatch, handler, imdb_id=0)
        assert [d["id"] for d in dupes] == ["101"]

    @pytest.mark.parametrize("response", [(500, ""), (200, "<html><br></html>"), (200, '<error code="100"/>')])
    def test_unreadable_feed_skips_the_tracker(self, monkeypatch: Any, response: tuple[int, str]) -> None:
        dupes, meta = self._search(monkeypatch, lambda _request: httpx.Response(response[0], text=response[1]))
        assert dupes == []
        assert meta["skipping"] == "T411"


class TestCrossSeed:
    def test_search_results_never_hold_the_passkey(self, monkeypatch: Any) -> None:
        _mock_http(monkeypatch, lambda _request: httpx.Response(200, text=_feed(NAME)))
        items = asyncio.run(_tracker()._search_torznab({"t": "search", "q": "x"}))
        assert items and items[0]["download"] == "https://t411.org/download.php?id=1"
        assert PASSKEY not in str(items)

    def test_no_download_link_without_a_passkey(self, monkeypatch: Any) -> None:
        tracker = T411({"TRACKERS": {"T411": {}}, "DEFAULT": {"tmdb_api": "fake"}})
        _mock_http(monkeypatch, lambda _request: httpx.Response(200, text=_feed(NAME)))
        items = asyncio.run(tracker._search_torznab({"t": "search", "q": "x"}))
        assert items and "download" not in items[0]

    def test_passkey_is_encoded_and_added_to_the_site_url(self) -> None:
        tracker = _tracker()
        tracker.passkey = "a+b&c"
        assert tracker.cross_seed_url("https://t411.org/download.php?id=1") == "https://t411.org/download.php?id=1&passkey=a%2Bb%26c"

    @pytest.mark.parametrize(
        "url", ["http://t411.org/download.php?id=1", "https://t411.org.example/download.php?id=1", "https://example.org/?u=https://t411.org/", "https://t411.org@example.org/x?id=1"]
    )
    def test_passkey_never_goes_to_another_origin(self, url: str) -> None:
        assert _tracker().cross_seed_url(url) == url


class TestUpload:
    def _upload(self, monkeypatch: Any, tmp_path: Path, handler: Any, debug: bool = False, nfo: str = "") -> tuple[bool, dict[str, Any], Path]:
        tracker = _tracker()
        _mock_http(monkeypatch, handler)
        work_dir = tmp_path / "tmp" / "uuid"
        work_dir.mkdir(parents=True)
        video = tmp_path / "movie.mkv"
        video.write_bytes(b"x" * 40000)
        if nfo:
            video.with_suffix(".nfo").write_text(nfo)
            # A single-file release with an NFO would need a full rehash.
            monkeypatch.setattr(tracker, "_recreated_torrent_if_nfo", lambda meta, common, *_args: common.create_torrent_for_upload(meta, "T411", "T411"))
        base = Torrent(path=video, trackers=["https://fake.tracker"], private=True, piece_size=16384)
        base.generate()
        base.write(work_dir / "BASE.torrent")
        (work_dir / "MEDIAINFO_CLEANPATH.txt").write_text("General\nComplete name : movie.mkv\n\nVideo\nFormat : AVC\n\nText\nLanguage : French\n")

        async def get_name(_meta: Any) -> dict[str, str]:
            return {"name": NAME}

        monkeypatch.setattr(tracker, "get_name", get_name)
        meta = {
            "base_dir": str(tmp_path),
            "uuid": "uuid",
            "path": str(video),
            "category": "MOVIE",
            "resolution": "1080p",
            "imdb_id": 1234567,
            "tmdb": 42,
            "poster": "https://image.example/p.jpg",
            "debug": debug,
            "tracker_status": {"T411": {}},
        }
        uploaded = asyncio.run(tracker.upload(meta, ""))
        return uploaded, meta["tracker_status"]["T411"], work_dir / "[T411].torrent"

    @staticmethod
    def _site_copy(work_dir: Path, name: str = "") -> str:
        torrent = Torrent.read(work_dir / "[T411].torrent")
        torrent.metainfo["announce"] = f"https://t411.org/announce.php?passkey={PASSKEY}"
        if name:
            torrent.metainfo["info"]["name"] = name
        return base64.b64encode(torrent.dump()).decode()

    def test_sends_a_public_torrent_and_keeps_the_site_copy(self, monkeypatch: Any, tmp_path: Path) -> None:
        bodies: list[bytes] = []
        sent: list[Torrent] = []

        def handler(request: httpx.Request) -> httpx.Response:
            bodies.append(request.read())
            sent.append(Torrent.read(tmp_path / "tmp" / "uuid" / "[T411].torrent"))
            return httpx.Response(200, json={"success": True, "id": 42, "torrent_base64": self._site_copy(tmp_path / "tmp" / "uuid")})

        uploaded, status, torrent_path = self._upload(monkeypatch, tmp_path, handler)

        assert uploaded is True
        assert status == {"torrent_id": "42", "status_message": "Uploaded"}
        for value in (PASSKEY, NAME, "Films", "1080p HD", "tt1234567", "https://image.example/p.jpg", 'name="torrent_file"'):
            assert value.encode() in bodies[0]
        assert sent[0].dump() in bodies[0]
        assert "private" not in sent[0].metainfo["info"]
        assert sent[0].source == "T411"
        assert sent[0].metainfo["announce"] == "https://t411.org/announce.php"
        assert PASSKEY in Torrent.read(torrent_path).metainfo["announce"]
        # The shared base torrent stays private.
        assert Torrent.read(torrent_path.with_name("BASE.torrent")).private is True

    @pytest.mark.parametrize("returned", ["missing", "invalid", "other"])
    def test_unusable_site_torrent_is_not_seeded(self, monkeypatch: Any, tmp_path: Path, returned: str) -> None:
        def handler(_request: httpx.Request) -> httpx.Response:
            encoded = {"missing": None, "invalid": "bm90IGEgdG9ycmVudA==", "other": self._site_copy(tmp_path / "tmp" / "uuid", "other.mkv")}[returned]
            return httpx.Response(200, json={"success": True, "id": 42, "torrent_base64": encoded})

        uploaded, status, torrent_path = self._upload(monkeypatch, tmp_path, handler)
        assert uploaded is True
        assert status["torrent_id"] == "42"
        assert not torrent_path.exists()

    def _sent_nfo(self, monkeypatch: Any, tmp_path: Path, nfo: str = "") -> str:
        bodies: list[bytes] = []

        def handler(request: httpx.Request) -> httpx.Response:
            bodies.append(request.read())
            return httpx.Response(200, json={"success": True, "id": 42})

        assert self._upload(monkeypatch, tmp_path, handler, nfo=nfo)[0] is True
        return bodies[0].split(b'name="nfo_text"\r\n\r\n')[1].split(b"\r\n--")[0].decode()

    @pytest.mark.parametrize("release_nfo", ["", "original release nfo"])
    def test_nfo_is_always_the_site_template_with_the_full_mediainfo(self, monkeypatch: Any, tmp_path: Path, release_nfo: str) -> None:
        sent = self._sent_nfo(monkeypatch, tmp_path, nfo=release_nfo)
        assert "original release nfo" not in sent
        header, technical = sent.split("INFORMATIONS TECHNIQUES")
        assert f"RELEASE       : {NAME}\n" in header
        assert "CATÉGORIE     : Films (1080p HD)\n" in header
        assert "TAILLE TOTALE : 39.1 Ko\n  FICHIERS      : 1 fichier(s)\n" in header
        assert "UPLOADER" not in header
        assert PASSKEY not in sent
        assert f"General\nComplete name : {NAME}.mkv\n\nVideo\nFormat : AVC\n\nText\nLanguage : French\n" in technical
        assert "Bon seed à tous !" in technical

    @pytest.mark.parametrize("base_has_nfo", [False, True])
    def test_release_nfo_is_in_the_torrent_sent(self, monkeypatch: Any, tmp_path: Path, base_has_nfo: bool) -> None:
        tracker = _tracker()
        work_dir = tmp_path / "tmp" / "uuid"
        work_dir.mkdir(parents=True)
        (work_dir / "MEDIAINFO_CLEANPATH.txt").write_text("General\nComplete name : movie.mkv\n")
        release = tmp_path / "release"
        release.mkdir()
        (release / "movie.mkv").write_bytes(b"x" * 40000)
        if base_has_nfo:
            (release / "release.nfo").write_text("original release nfo")
        base = Torrent(path=release, trackers=["https://fake.tracker"], private=True, piece_size=16384)
        base.generate()
        base.write(work_dir / "BASE.torrent")
        (release / "release.nfo").write_text("original release nfo")
        bodies: list[bytes] = []
        sent: list[Torrent] = []

        def handler(request: httpx.Request) -> httpx.Response:
            bodies.append(request.read())
            sent.append(Torrent.read(work_dir / "[T411].torrent"))
            return httpx.Response(200, json={"success": True, "id": 42, "torrent_base64": self._site_copy(work_dir)})

        async def get_name(_meta: Any) -> dict[str, str]:
            return {"name": NAME}

        _mock_http(monkeypatch, handler)
        monkeypatch.setattr(tracker, "get_name", get_name)
        meta = {"base_dir": str(tmp_path), "uuid": "uuid", "path": str(release), "category": "MOVIE", "resolution": "1080p", "tmdb": 42, "tracker_status": {"T411": {}}}
        assert asyncio.run(tracker.upload(meta, "")) is True

        assert sent[0].dump() in bodies[0]
        assert {f.name for f in sent[0].files} == {"movie.mkv", "release.nfo"}
        assert sent[0].verify(release)
        assert "private" not in sent[0].metainfo["info"]
        assert "FICHIERS      : 2 fichier(s)" in bodies[0].decode(errors="ignore")
        assert b"original release nfo" not in bodies[0]
        assert {f.name for f in Torrent.read(work_dir / "[T411].torrent").files} == {"movie.mkv", "release.nfo"}

    def test_description_is_sent_and_saved(self, monkeypatch: Any, tmp_path: Path) -> None:
        bodies: list[bytes] = []

        def handler(request: httpx.Request) -> httpx.Response:
            bodies.append(request.read())
            return httpx.Response(200, json={"success": True, "id": 42})

        self._upload(monkeypatch, tmp_path, handler)
        sent = bodies[0].split(b'name="synopsis"\r\n\r\n')[1].split(b"\r\n--")[0].decode()
        assert "Un &lt;b&gt;synopsis" in sent
        assert (tmp_path / "tmp" / "uuid" / "[T411]DESCRIPTION.txt").read_text(encoding="utf-8") == sent

    def test_site_error_is_reported_without_the_response(self, monkeypatch: Any, tmp_path: Path) -> None:
        payload = {"success": False, "error": "Doublon", "torrent_base64": PASSKEY}
        uploaded, status, _ = self._upload(monkeypatch, tmp_path, lambda _request: httpx.Response(409, json=payload))
        assert uploaded is False
        assert status["status_message"] == "data error: HTTP 409: Doublon"

    def test_timeout_is_not_retried(self, monkeypatch: Any, tmp_path: Path) -> None:
        calls: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append(request)
            raise httpx.ReadTimeout("timeout")

        uploaded, status, _ = self._upload(monkeypatch, tmp_path, handler)
        assert uploaded is False
        assert len(calls) == 1
        assert "check the site" in status["status_message"]

    def test_debug_does_not_post(self, monkeypatch: Any, tmp_path: Path) -> None:
        def handler(_request: httpx.Request) -> httpx.Response:
            raise AssertionError("debug mode must not send anything")

        uploaded, _, torrent_path = self._upload(monkeypatch, tmp_path, handler, debug=True)
        assert uploaded is True
        assert not Torrent.read(torrent_path).private


class TestDescription:
    META: dict[str, Any] = {
        "category": "MOVIE",
        "title": "Some Movie",
        "year": "2024",
        "tmdb": 42,
        "tmdb_id": 42,
        "imdb_id": 1234567,
        "type": "WEBDL",
        "resolution": "1080p",
        "video_encode": "H.264",
        "base_dir": "/nonexistent",
        "uuid": "uuid",
    }

    def test_french_fiche(self) -> None:
        description = asyncio.run(_tracker()._build_description(dict(self.META)))
        for value in (
            "Un Film (2024)",
            "[img]https://image.tmdb.org/t/p/w500/fr.jpg[/img]",
            "Drame",
            "1h35",
            "Jane Doe",
            "John Doe",
            "[url=https://www.imdb.com/title/tt1234567/]IMDb[/url]",
            "[url=https://www.themoviedb.org/movie/42]TMDB[/url]",
            "1080p",
            "H264",
        ):
            assert value in description, value

    def test_line_breaks_are_explicit_and_text_is_escaped(self) -> None:
        # The site stops converting newlines once [center] or [img] is used,
        # and renders raw HTML.
        description = asyncio.run(_tracker()._build_description(dict(self.META)))
        assert "Un &lt;b&gt;synopsis&lt;/b&gt; &amp; une suite.<br>\nDeuxième ligne." in description
        assert "<" not in description.replace("<br>\n", "")

    def test_bbcode_in_external_values_stays_text(self, monkeypatch: Any) -> None:
        tag = '[i]x[/i]"'
        escaped = "&#91;i&#93;x&#91;/i&#93;&quot;"
        people = {"crew": [{"job": "Director", "name": f"crew {tag}"}], "cast": [{"name": f"cast {tag}"}]}
        monkeypatch.setitem(globals(), "FR_DATA", {"overview": f"overview {tag}", "genres": [{"name": f"genre {tag}"}], "credits": people})
        tracker = _tracker()

        async def fr_title(_meta: Any) -> str:
            return f"title {tag}"

        monkeypatch.setattr(tracker, "_get_french_title", fr_title)
        monkeypatch.setattr(tracker, "_format_audio_bbcode", lambda *_args: [f"audio {tag}", "Français [5.1]"])
        monkeypatch.setattr(tracker, "_format_subtitle_bbcode", lambda *_args: [f"subtitle {tag}"])
        description = asyncio.run(tracker._build_description({**self.META, "original_title": f"original {tag}", "service": f"service {tag}"}))
        for label in ("title", "original", "genre", "crew", "cast", "overview", "service", "audio", "subtitle"):
            assert f"{label} {escaped}" in description, label
        assert tag not in description
        assert "Français &#91;5.1&#93;" in description

    @pytest.mark.parametrize("poster", ["javascript:x", "https://image.example/a.jpg[/img]", 'https://image.example/a.jpg"x', "https://image.example/a b.jpg"])
    def test_unsafe_poster_url_is_left_out(self, monkeypatch: Any, poster: str) -> None:
        monkeypatch.setitem(globals(), "FR_DATA", {"overview": "Un synopsis."})
        assert "[img]" not in asyncio.run(_tracker()._build_description({**self.META, "poster": poster}))

    @staticmethod
    def _image(n: int, query: str = "") -> dict[str, str]:
        return {"img_url": f"https://img.example/t{n}.png{query}", "raw_url": f"https://img.example/{n}.png", "web_url": f"https://img.example/view/{n}{query}"}

    @staticmethod
    def _thumb(n: int, query: str = "") -> str:
        return (
            f'<a href="https://img.example/view/{n}{query}" target="_blank" rel="noopener noreferrer">'
            f'<img src="https://img.example/t{n}.png{query}" alt="Capture" style="width: 45%; max-width: 350px;"></a>'
        )

    def test_screenshots_are_opt_in(self) -> None:
        description = asyncio.run(_tracker()._build_description({**self.META, "image_list": [self._image(1)]}))
        assert "Captures d'écran" not in description
        assert "img.example" not in description

    def test_screenshots_are_linked_thumbnails_two_per_row(self) -> None:
        tracker = _tracker()
        tracker.config["TRACKERS"]["T411"]["include_screenshots"] = True
        images = [self._image(1, "?a=1&b=2"), self._image(2), self._image(3)]
        description = asyncio.run(tracker._build_description({**self.META, "image_list": images}))
        assert f"{self._thumb(1, '?a=1&amp;b=2')} {self._thumb(2)}<br>\n{self._thumb(3)}<br>\n" in description

    def test_unsafe_screenshots_are_left_out(self) -> None:
        tracker = _tracker()
        tracker.config["TRACKERS"]["T411"]["include_screenshots"] = True
        images = [{**self._image(1), "img_url": 'https://img.example/"x'}, {**self._image(2), "web_url": "javascript:x"}]
        description = asyncio.run(tracker._build_description({**self.META, "image_list": images}))
        assert "Captures d'écran" not in description
        assert "javascript" not in description

    def test_without_tmdb_data(self, monkeypatch: Any) -> None:
        monkeypatch.setitem(globals(), "FR_DATA", {})
        description = asyncio.run(_tracker()._build_description({**self.META, "tmdb": 0, "tmdb_id": 0, "imdb_id": 0}))
        assert "Aucun synopsis disponible." in description
        assert "themoviedb.org" not in description
        assert "[img]" not in description


def test_t411_is_registered() -> None:
    from src.trackersetup import other_api_trackers, tracker_class_map

    assert tracker_class_map["T411"] is T411
    assert "T411" in other_api_trackers
