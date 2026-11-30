# Upload Assistant © 2025 Audionut & wastaken7 — Licensed under UAPL v1.0
#
# T411 (t411.org) — French tracker with a custom (non-UNIT3D) API.
#
# API surface:
#   GET  /api_upload.php    category tree (no auth)
#   POST /api_upload.php    multipart upload:
#     required: passkey, name, category and sub_category (display names),
#               nfo_text, torrent_file
#     optional: poster_url, imdb_id (tt0000000)
#     answers {success, id, details_url, download_url, torrent_filename,
#     torrent_base64} or {success: false, error}. torrent_base64 is the
#     .torrent carrying the user's passkey: it is the one to seed, and the
#     response must never be printed or stored.
#     There is no description field.
#   GET  /torznab           search feed (no auth), limit (100 max) and offset.
#     q is one contiguous substring of the stored title: word order and
#     separators matter, and titles mix dots and spaces. season/ep are
#     ignored. t=movie&imdbid= only finds entries filed with an IMDb id.
#
# Torrents: the site requires them NOT private (DHT/PeX on), BitTorrent v1,
# info.source = "T411". The tracker answers on /announce.php; /announce,
# quoted by the site's guide, serves an HTML page.

import asyncio
import base64
import binascii
import os
import re
from typing import Any, Optional

import aiofiles
import defusedxml.ElementTree as ET
import httpx
from torf import TorfError, Torrent
from unidecode import unidecode

from src.console import console
from src.nfo_generator import decode_nfo, is_multi_episode_nfo
from src.tmdb import TmdbManager
from src.trackers.COMMON import COMMON
from src.trackers.FRENCH import _FRENCH_AUDIO_THRESHOLD as FRENCH_AUDIO_THRESHOLD
from src.trackers.FRENCH import FrenchTrackerMixin

Meta = dict[str, Any]

PAGE_SIZE = 100  # torznab page size (site maximum)
MAX_OFFSET = 5000  # hard cap so a misbehaving feed can't loop forever

# Resolution → sub-category of "Films"
FILM_RESOLUTIONS: dict[str, str] = {
    "4320p": "8K & 6K UHD / VR",
    "2160p": "4K UHD",
    "1080p": "1080p HD",
    "1080i": "1080p HD",
    "720p": "720p HD",
}

# Codec family → its spellings in release names and in meta
CODEC_FAMILIES: dict[str, str] = {
    "AVC": r"[hx][ .]?264|avc",
    "HEVC": r"[hx][ .]?265|hevc",
    "AV1": r"av1",
    "VC-1": r"vc-?1",
}

# Layout of the site's own uploader script, for releases without an NFO.
NFO_TEMPLATE = """\
=============================================================================
                       T 4 1 1   R É T R O   2 0 2 6
                La Communauté du Partage P2P Francophone
=============================================================================
  RELEASE       : {name}
  CATÉGORIE     : {category} ({sub_category})
  TAILLE TOTALE : {size}
  FICHIERS      : {file_count} fichier(s)
  TRACKER       : {announce_url}
=============================================================================
                              INFORMATIONS TECHNIQUES
=============================================================================
{mediainfo}
=============================================================================
              Le partage est un droit, le ratio un devoir !
              © T411 — https://t411.org/ — Bon seed à tous !
============================================================================="""


class T411(FrenchTrackerMixin):
    # The site's naming guide spells the source "WEB-DL", but _format_name
    # keeps only the group hyphen, and "WEB" is what most releases there use.
    WEB_LABEL: str = "WEB"
    notag_label: str = "NOTAG"

    def __init__(self, config: dict[str, Any]) -> None:
        self.config = config
        self.common = COMMON(config)
        self.tracker = "T411"
        self.source_flag = "T411"
        self.base_url = "https://t411.org"
        self.upload_url = f"{self.base_url}/api_upload.php"
        self.torznab_url = f"{self.base_url}/torznab"
        self.torrent_url = f"{self.base_url}/details.php?id="
        self.announce_url = f"{self.base_url}/announce.php"
        tracker_config = self.config["TRACKERS"].setdefault(self.tracker, {})
        self.passkey = str(tracker_config.get("passkey", "") or "").strip()
        # Every torrent-creation path reads the announce from the config block.
        tracker_config["announce_url"] = self.announce_url
        self.tmdb_manager = TmdbManager(config)
        self.banned_groups: list[Any] = []

    async def edit_desc(self, _meta: Meta) -> None:
        # Hook required by trackerhandle; the API has no description field.
        return None

    # ── Category ──

    def _get_categories(self, meta: Meta) -> tuple[str, str]:
        """(category, sub_category) display names, as listed by GET /api_upload.php."""
        resolution = str(meta.get("resolution") or "")
        is_anime = bool(meta.get("anime") or meta.get("mal_id"))
        if meta.get("category") == "TV":
            if not meta.get("tv_pack"):
                # The site files single anime episodes here too.
                return "Séries", "Épisodes Individuels"
            if is_anime:
                return "Animes & Mangas", "Anime Saisons Complètes"
            if resolution in ("4320p", "2160p", "1080p", "1080i"):
                return "Séries", "Saisons Complètes (4K / 8K / 1080p)"
            return "Séries", "Saisons Complètes (HD 720p / WEB)"

        # The site files HD films by resolution, animation included.
        if resolution in FILM_RESOLUTIONS:
            return "Films", FILM_RESOLUTIONS[resolution]
        genres = f"{meta.get('genres', '')} {meta.get('keywords', '')}".lower()
        if "documentary" in genres:
            return "Films", "Documentaires & Reportages"
        if is_anime or "animation" in genres:
            return "Films", "Films d'Animation & OAV"
        return "Films", "Longs-métrages / Cinéma"

    # ── Dupes ──

    @staticmethod
    def _imdb_id(meta: Meta) -> str:
        digits = re.sub(r"^tt", "", str(meta.get("imdb_id") or ""), flags=re.IGNORECASE)
        return f"tt{digits.zfill(7)}" if digits.isdigit() and int(digits) > 0 else ""

    @staticmethod
    def _codec_family(text: str) -> str:
        return next((family for family, spelling in CODEC_FAMILIES.items() if re.search(rf"(?<![a-z0-9])(?:{spelling})(?![a-z0-9])", text, re.IGNORECASE)), "")

    @staticmethod
    def _title_parts(name: str, year: str, is_tv: bool) -> list[str]:
        """What precedes the year (movies) or the season (series) in a release
        name; empty when it has neither. A series title is also given without
        its trailing year, which may belong to the title or not."""
        if not is_tv:
            # Last occurrence: the title itself may hold the same number.
            matches = list(re.finditer(rf"(?<!\d){re.escape(year)}(?!\d)", name)) if year else []
            return [name[: matches[-1].start()]] if matches else []
        season = re.search(r"(?<![a-z0-9])s\d{1,4}(?=e\d|[^a-z0-9]|$)", name, re.IGNORECASE)
        if not season:
            return []
        title = name[: season.start()]
        return [title, re.sub(r"[\W_]+(?:19|20)\d{2}[\W_]*$", "", title)]

    async def search_existing(self, meta: Meta, _disctype: Any = None) -> list[dict[str, Any]]:
        dupes: list[dict[str, Any]] = []
        if not await self.get_additional_checks(meta):
            meta["skipping"] = self.tracker
            return dupes

        title = str(meta.get("title") or "")
        fr_title = str(meta.get("frtitle") or "") or await self._get_french_title(meta)
        year = str(meta.get("year") or "").strip()
        is_tv = meta.get("category") == "TV"
        debug = bool(meta.get("debug"))

        def _normalize(s: str) -> str:
            return "".join(w for w in re.findall(r"[a-z0-9]+", unidecode(s).lower()) if w not in ("and", "et"))

        # Releases of our group usually share our own file's title.
        titles = [title, fr_title, *self._title_parts(str(meta.get("uuid") or ""), year, is_tv)]

        # q is a literal substring: query each title as is, space-separated
        # and dot-separated. Not every entry has an IMDb id, so the id lookup
        # adds to the title queries instead of replacing them.
        queries: list[str] = []
        for t in titles:
            words = re.sub(r"[^a-zA-Z0-9 ]", " ", unidecode(t)).split()
            for q in (t.strip(), " ".join(words), ".".join(words)):
                if q and q.lower() not in (seen.lower() for seen in queries):
                    queries.append(q)
        searches: list[dict[str, str]] = [{"t": "search", "q": q} for q in queries]
        imdb_id = self._imdb_id(meta)
        if imdb_id and not is_tv:
            searches.insert(0, {"t": "movie", "imdbid": imdb_id})

        titles_norm = {_normalize(t) for t in titles} - {""}
        group = self._get_release_group(meta)
        group_re = re.compile(rf"(?<![a-z0-9]){re.escape(group)}(?![a-z0-9])", re.IGNORECASE)
        codec = self._codec_family(str(meta.get("video_encode") or "")) or self._codec_family(str(meta.get("video_codec") or ""))
        # A VOSTFR/VO upload must be blocked by an equivalent French-audio
        # release from ANY group or codec, so those filters must keep it.
        upload_audio = await self._build_audio_string(meta)
        upload_level = max((self._extract_french_lang_tag(part)[1] for part in upload_audio.split(".")), default=0)
        upload_lacks_french_audio = upload_level < FRENCH_AUDIO_THRESHOLD

        seen_links: set[str] = set()
        for search in searches:
            items = await self._search_torznab(search)
            if items is None:
                # A dupe could sit on a page we never read: fail closed.
                console.print(
                    f"[yellow]{self.tracker}: incomplete dupe search for '{search.get('q') or search.get('imdbid')}', skipping tracker to avoid a false negative.[/yellow]"
                )
                meta["skipping"] = self.tracker
                return []

            for item in items:
                name = item["name"]
                if item["link"] in seen_links:
                    continue
                reason = ""
                # The generic dupe filter compares neither the work nor the
                # codec. Equality, not containment: a longer title is another
                # work. An IMDb result is the right work whatever its title.
                if "imdbid" not in search and not any(_normalize(t) in titles_norm for t in self._title_parts(name, year, is_tv)):
                    reason = "title or year"
                else:
                    name_codec = self._codec_family(name)
                    if group and not group_re.search(name):
                        reason = "group"
                    elif codec and name_codec and codec != name_codec:
                        reason = "codec"
                    if reason and upload_lacks_french_audio and self._extract_french_lang_tag(name)[1] >= FRENCH_AUDIO_THRESHOLD:
                        reason = ""
                if reason:
                    if debug:
                        console.print(f"[dim]{self.tracker} dupe skip ({reason} mismatch): {name}[/dim]")
                    continue
                seen_links.add(item["link"])
                # No "download" key: cross-seeding would add a public torrent
                # to the client without any upload to this site.
                dupes.append(item)

        if debug:
            console.print(f"[cyan]{self.tracker} dupe search found {len(dupes)} result(s)[/cyan]")
        return await self._check_french_lang_dupes(dupes, meta)

    async def _search_torznab(self, search: dict[str, str]) -> Optional[list[dict[str, Any]]]:
        """All feed entries for ``search``, or None when a page could not be
        read (HTTP error, bad XML, or still full at the cap)."""
        items: list[dict[str, Any]] = []
        for offset in range(0, MAX_OFFSET, PAGE_SIZE):
            try:
                async with httpx.AsyncClient(timeout=30.0) as client:
                    response = await client.get(self.torznab_url, params={**search, "limit": PAGE_SIZE, "offset": offset})
                if response.status_code != 200:
                    return None
                root = ET.fromstring(response.text)
            except (httpx.RequestError, ET.ParseError):
                return None
            # Error documents (<error …/>) carry no channel: not an empty result.
            if root.find("channel") is None:
                return None
            page = list(root.iter("item"))
            for item in page:
                link = (item.findtext("guid") or "").strip()
                size = (item.findtext("size") or "").strip()
                items.append(
                    {
                        "name": (item.findtext("title") or "").strip(),
                        "size": int(size) if size.isdigit() else 0,
                        "link": link,
                        "id": link.rsplit("=", 1)[-1],
                    }
                )
            if len(page) < PAGE_SIZE:
                return items
        return None

    # ── Upload ──

    def _prepare_torrent(self, torrent_path: str) -> tuple[bytes, int, int]:
        """Make our own .torrent match the site rules: not private, and no
        passkey left from a previous run that saved the site's copy here.
        Returns its bytes, the size of the release and its file count."""
        torrent = Torrent.read(torrent_path)
        torrent.metainfo["info"].pop("private", None)
        torrent.metainfo["announce"] = self.announce_url
        torrent.metainfo.pop("announce-list", None)
        torrent.metainfo["comment"] = ""
        torrent.write(torrent_path, overwrite=True)
        return torrent.dump(), torrent.size, len(torrent.files)

    @staticmethod
    def _save_site_torrent(torrent_path: str, encoded: Any) -> bool:
        """Replace our .torrent with the site's personal copy, provided it
        describes the same data. When it doesn't, ours is deleted: without a
        passkey it cannot be seeded on the site."""
        if isinstance(encoded, str) and encoded:
            try:
                content = base64.b64decode(encoded)
                site_info = Torrent.read_stream(content).metainfo["info"]
                own_info = Torrent.read(torrent_path).metainfo["info"]
            except (binascii.Error, TorfError):
                pass
            else:
                if all(site_info.get(key) == own_info.get(key) for key in ("name", "piece length", "pieces", "length", "files")):
                    with open(torrent_path, "wb") as f:
                        f.write(content)
                    return True
        os.remove(torrent_path)
        return False

    async def upload(self, meta: Meta, _disctype: str) -> bool:
        status = meta["tracker_status"][self.tracker]
        if not self.passkey:
            status["status_message"] = "data error: passkey missing from the config"
            return False

        # Embed the release NFO in the .torrent when one exists, like the
        # other French trackers.
        nfo_files = self._get_nfo_files(meta)
        if nfo_files:
            await self._recreated_torrent_if_nfo(meta, self.common, self.config, self.tracker, self.source_flag)
        else:
            await self.common.create_torrent_for_upload(meta, self.tracker, self.source_flag)
        torrent_path = f"{meta['base_dir']}/tmp/{meta['uuid']}/[{self.tracker}].torrent"
        torrent_bytes, size_bytes, file_count = await asyncio.to_thread(self._prepare_torrent, torrent_path)

        name = (await self.get_name(meta))["name"]
        category, sub_category = self._get_categories(meta)

        # The original release NFO, untouched, when there is one (a
        # multi-episode MediaInfo concatenation is too long for the field);
        # otherwise the site's template around the full MediaInfo, patched to
        # the tracker release name.
        usable_nfo = bool(nfo_files) and not await is_multi_episode_nfo(nfo_files[0])
        nfo_path = nfo_files[0] if usable_nfo else await self._get_or_generate_mediainfo_as_nfo(meta)
        if not nfo_path:
            status["status_message"] = "data error: no NFO or MediaInfo to send"
            return False
        async with aiofiles.open(nfo_path, "rb") as f:
            nfo_text = decode_nfo(await f.read())
        if not usable_nfo:
            if size_bytes >= 1024**3:
                size = f"{round(size_bytes / 1024**3, 2)} Go"
            elif size_bytes >= 1024**2:
                size = f"{round(size_bytes / 1024**2, 2)} Mo"
            else:
                size = f"{round(size_bytes / 1024, 1)} Ko"
            nfo_text = NFO_TEMPLATE.format(
                name=name,
                category=category,
                sub_category=sub_category,
                size=size,
                file_count=file_count,
                announce_url=self.announce_url,
                mediainfo=self._patch_mi_filename(nfo_text, name).strip(),
            )

        data = {"name": name, "category": category, "sub_category": sub_category, "nfo_text": nfo_text}
        if meta.get("poster"):
            data["poster_url"] = str(meta["poster"])
        imdb_id = self._imdb_id(meta)
        if imdb_id:
            data["imdb_id"] = imdb_id

        if meta.get("debug"):
            console.print(f"[cyan]{self.tracker} Debug — request data:[/cyan]")
            for key, value in data.items():
                console.print(f"  {key}: {f'{len(value)} characters' if key == 'nfo_text' else value}", markup=False)
            status["status_message"] = "Debug mode, not uploaded."
            return True

        # Never retried: after a timeout the release may already be live, and
        # a second POST would publish it twice.
        try:
            async with httpx.AsyncClient(timeout=60.0) as client:
                response = await client.post(
                    self.upload_url,
                    data={"passkey": self.passkey, **data},
                    files={"torrent_file": (f"{name}.torrent", torrent_bytes, "application/x-bittorrent")},
                )
        except httpx.RequestError as e:
            status["status_message"] = f"data error: {type(e).__name__} — check the site before retrying, the release may be live"
            return False

        try:
            payload = response.json()
        except ValueError:
            payload = None
        if not isinstance(payload, dict) or not payload.get("success"):
            # Only the site's own message: the rest may hold the passkey.
            error = payload.get("error") if isinstance(payload, dict) else None
            status["status_message"] = f"data error: HTTP {response.status_code}: {error or 'unexpected response'}"
            return False

        status["torrent_id"] = str(payload.get("id") or "")
        status["status_message"] = "Uploaded"
        if not await asyncio.to_thread(self._save_site_torrent, torrent_path, payload.get("torrent_base64")):
            console.print(
                f"[bold yellow]{self.tracker}: the release is live but NOT seeding — the site returned no usable .torrent. "
                f"Download it from {self.torrent_url}{status['torrent_id']} and add it to your client.[/bold yellow]"
            )
        return True
