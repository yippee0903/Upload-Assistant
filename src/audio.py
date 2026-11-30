# Upload Assistant © 2025 Audionut & wastaken7 — Licensed under UAPL v1.0
import asyncio
import json
import os
import re
import traceback
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, Optional, TypedDict, Union, cast

import cli_ui
import langcodes

from src.console import console
from src.trackers.COMMON import COMMON


# Specific exception for lossy DTS core duplicate detection
class LossyDtsDuplicateError(ValueError):
    pass


Meta = dict[str, Any]
TrackDict = dict[str, Any]


# Compiled pattern shared with src/trackers/FRENCH.py — keep in sync.
# `AD` must be uppercase to avoid matching the lowercase word "ad"
# (e.g. Italian "ad alta voce", English noun "Ad"). Only the
# "audio description" alternative is case-insensitive.
AD_TRACK_RE = re.compile(r"(?i:\baudio[\s_-]?description\b)|\bAD\b")


class AudioTrackFact(TypedDict):
    """One audio track, as facts rather than raw MediaInfo keys.

    Produced once per release (see audio_track_facts) so that trackers do not
    re-parse MediaInfo. The region subtag is kept: "fr-CA" and "fr-FR" are
    different dubs (VFQ vs VFF), which a display name alone cannot tell apart.
    """

    index: int
    language: str  # raw tag, lowercased ("fr-ca", "fr", "en", "")
    base_language: str  # primary subtag ("fr")
    region: str  # region subtag, lowercased ("ca"), or ""
    title: str
    format: str
    channels: int
    default: bool
    commentary: bool
    audio_description: bool


def audio_track_fact(track: Mapping[str, Any], index: int = 0) -> AudioTrackFact:
    """Facts for one MediaInfo audio track dict."""
    language = str(track.get("Language") or "").strip().lower()
    base, _, region = language.replace("_", "-").partition("-")
    title = str(track.get("Title") or track.get("title") or "")
    try:
        channels = int(str(track.get("Channels") or 0))
    except (TypeError, ValueError):
        channels = 0
    return {
        "index": index,
        "language": language,
        "base_language": base,
        "region": region,
        "title": title,
        "format": str(track.get("Format") or ""),
        "channels": channels,
        "default": str(track.get("Default") or "").lower() == "yes",
        "commentary": "comment" in title.lower(),
        "audio_description": bool(AD_TRACK_RE.search(title)),
    }


def audio_track_facts(meta: Mapping[str, Any]) -> list[AudioTrackFact]:
    """Facts for every audio track of meta["mediainfo"], in stream order."""
    tracks = ((meta.get("mediainfo") or {}).get("media") or {}).get("track") or []
    return [audio_track_fact(t, i) for i, t in enumerate(t for t in tracks if t.get("@type") == "Audio")]


# ── Shared codec mapping tables ──────────────────────────────────────
# Used by both _get_audio_v2 (global meta['audio']) and
# codec_info_from_track (per-track for French trackers).
AUDIO_CODEC_MAP: dict[str, str] = {
    "DTS": "DTS",
    "AAC": "AAC",
    "AAC LC": "AAC",
    "AC-3": "DD",
    "E-AC-3": "DD+",
    "A_EAC3": "DD+",
    "Enhanced AC-3": "DD+",
    "MLP FBA": "TrueHD",
    "FLAC": "FLAC",
    "Opus": "Opus",
    "Vorbis": "VORBIS",
    "PCM": "LPCM",
    "LPCM Audio": "LPCM",
    "Dolby Digital Audio": "DD",
    "Dolby Digital Plus Audio": "DD+",
    "Dolby Digital Plus": "DD+",
    "Dolby TrueHD Audio": "TrueHD",
    "DTS Audio": "DTS",
    "DTS-HD Master Audio": "DTS-HD MA",
    "DTS-HD High-Res Audio": "DTS-HD HRA",
    "DTS:X Master Audio": "DTS:X",
}
AUDIO_EXTRA: dict[str, str] = {"XLL": "-HD MA", "XLL X": ":X", "ES": "-ES"}
FORMAT_EXTRA: dict[str, str] = {"JOC": " Atmos", "16-ch": " Atmos", "Atmos Audio": " Atmos"}
FORMAT_SETTINGS_EXTRA: dict[str, str] = {"Dolby Surround EX": "EX"}
COMMERCIAL_NAMES: dict[str, str] = {
    "Dolby Digital": "DD",
    "Dolby Digital Plus": "DD+",
    "Dolby TrueHD": "TrueHD",
    "DTS-ES": "DTS-ES",
    "DTS-HD High": "DTS-HD HRA",
    "Free Lossless Audio Codec": "FLAC",
    "DTS-HD Master Audio": "DTS-HD MA",
}


def _resolve_codec(
    format_str: str,
    additional_str: str,
    commercial_str: str,
    format_settings: str,
    format_profile: str,
    chan: str,
) -> tuple[str, str, str]:
    """Determine codec, format-settings suffix, and extra tag from raw fields.

    Returns ``(codec, format_settings, extra)``.
    Shared by :func:`_get_audio_v2` and :func:`codec_info_from_track`.
    """
    codec = ""
    extra = ""
    search_format = True

    if commercial_str:
        for key, value in COMMERCIAL_NAMES.items():
            if key in commercial_str:
                codec = value
                search_format = False
            if "Atmos" in commercial_str or FORMAT_EXTRA.get(additional_str, "") == " Atmos":
                extra = " Atmos"

    if search_format:
        codec = AUDIO_CODEC_MAP.get(format_str, "") + AUDIO_EXTRA.get(additional_str, "")
        extra = FORMAT_EXTRA.get(additional_str, "")

    fs = FORMAT_SETTINGS_EXTRA.get(format_settings, "")
    fs = "EX" if fs == "EX" and chan == "5.1" else ""

    if not codec:
        codec = format_str

    if format_str.startswith("DTS") and additional_str and additional_str.endswith("X"):
        codec = "DTS:X"

    if format_str == "MPEG Audio":
        if format_profile == "Layer 2":
            codec = "MP2"
        elif format_profile == "Layer 3":
            codec = "MP3"

    if codec == "DD" and chan == "7.1":
        codec = "DD+"

    return codec, fs, extra


class AudioManager:
    def __init__(self, config: dict[str, Any]) -> None:
        self.config = config

    async def get_audio_v2(
        self,
        mi: Mapping[str, Any],
        meta: Meta,
        bdinfo: Optional[Mapping[str, Any]],
    ) -> tuple[str, str, bool, bool]:
        return await _get_audio_v2(self.config, mi, meta, bdinfo)


def determine_channel_count(
    channels: Any,
    channel_layout: Optional[str],
    additional: Any,
    format: Any,
) -> str:
    # Coerce channels to string and extract first integer (handles values like "6 channels", "8 / 6", etc.)
    s = str(channels).strip() if channels is not None else ""
    m = re.search(r"\d+", s)
    if not m:
        return "Unknown"

    channels = int(m.group(0))
    channel_layout = channel_layout.strip() if channel_layout else ""

    # Handle specific Atmos/immersive audio cases first
    if is_atmos_or_immersive_audio(additional, format, channel_layout) and channel_layout:
        return handle_atmos_channel_count(channels, channel_layout)

    # Handle standard channel layouts with proper LFE detection
    if channel_layout:
        return parse_channel_layout(channels, channel_layout)

    # Fallback for when no layout information is available
    return fallback_channel_count(channels)


def is_atmos_or_immersive_audio(additional: Any, format: Any, channel_layout: Optional[str]) -> bool:
    """Check if this is Dolby Atmos, DTS:X, or other immersive audio format."""
    atmos_indicators = ["JOC", "Atmos", "16-ch", "Atmos Audio", "TrueHD Atmos", "E-AC-3 JOC", "Dolby Atmos"]

    dtsx_indicators = ["DTS:X", "XLL X"]

    # Check in additional features
    if additional and any(indicator in str(additional) for indicator in atmos_indicators + dtsx_indicators):
        return True

    # Check in format
    if format and any(indicator in str(format) for indicator in atmos_indicators + dtsx_indicators):
        return True

    # Check for height channels in layout (indicating immersive audio)
    if channel_layout:
        height_indicators = [
            "Tfc",
            "Tfl",
            "Tfr",
            "Tbl",
            "Tbr",
            "Tbc",  # Top channels
            "TFC",
            "TFL",
            "TFR",
            "TBL",
            "TBR",
            "TBC",  # Top channels (uppercase)
            "Vhc",
            "Vhl",
            "Vhr",  # Vertical height channels
            "Ch",
            "Lh",
            "Rh",
            "Chr",
            "Lhr",
            "Rhr",  # Height variants
            "Top",
            "Height",  # Generic height indicators
        ]
        if any(indicator in channel_layout for indicator in height_indicators):
            return True

    return False


def handle_atmos_channel_count(channels: int, channel_layout: str) -> str:
    """Handle Dolby Atmos and immersive audio channel counting."""

    # Parse the layout to count bed and height channels
    bed_channels, lfe_count, height_channels = parse_atmos_layout(channel_layout)

    if height_channels > 0:
        if lfe_count > 0:
            return f"{bed_channels}.{lfe_count}.{height_channels}"
        else:
            return f"{bed_channels}.0.{height_channels}"
    else:
        # Fallback to standard counting
        return parse_channel_layout(channels, channel_layout)


def parse_atmos_layout(channel_layout: Optional[str]) -> tuple[int, int, int]:
    """Parse channel layout to separate bed channels, LFE, and height channels."""
    if not channel_layout:
        return 0, 0, 0

    layout = channel_layout.upper()

    # Split by spaces to get individual channel identifiers
    channels = layout.split()
    bed_count = 0
    height_count = 0
    lfe_count = 0

    for channel in channels:
        channel = channel.strip()
        if not channel:
            continue

        # Check for LFE first
        if "LFE" in channel:
            lfe_count += 1
        # Check for height channels
        elif any(
            height_indicator in channel
            for height_indicator in [
                "TFC",
                "TFL",
                "TFR",
                "TBL",
                "TBR",
                "TBC",  # Top channels
                "VHC",
                "VHL",
                "VHR",  # Vertical height
                "CH",
                "LH",
                "RH",
                "CHR",
                "LHR",
                "RHR",  # Height variants
                "TSL",
                "TSR",
                "TLS",
                "TRS",  # Top surround
            ]
        ):
            height_count += 1
        # Everything else is a bed channel
        elif channel in [
            "L",
            "R",
            "C",
            "FC",
            "LS",
            "RS",
            "SL",
            "SR",
            "BL",
            "BR",
            "BC",
            "SB",
            "FLC",
            "FRC",
            "LC",
            "RC",
            "LW",
            "RW",
            "FLW",
            "FRW",
            "LSS",
            "RSS",
            "SIL",
            "SIR",
            "LB",
            "RB",
            "CB",
            "CS",
        ]:
            bed_count += 1

    return bed_count, lfe_count, height_count


def parse_channel_layout(channels: int, channel_layout: str) -> str:
    """Parse standard channel layout to determine proper channel count notation."""
    layout = channel_layout.upper()

    # Count LFE channels
    lfe_count = layout.count("LFE")
    if lfe_count == 0 and "LFE" in layout:
        lfe_count = 1

    # Handle multiple LFE channels (rare but possible)
    if lfe_count > 1:
        main_channels = channels - lfe_count
        return f"{main_channels}.{lfe_count}"
    elif lfe_count == 1:
        return f"{channels - 1}.1"
    else:
        if "object" in channel_layout.lower() and channels > 7:
            channels -= 1
            # Object-based audio without LFE, assume .1 configuration
            return f"{channels}.1"
        # No LFE detected
        if channels <= 2:
            return f"{channels}.0"
        else:
            # Check for specific mono layouts
            if "MONO" in layout or channels == 1:
                return "1.0"
            # Check for specific stereo layouts
            elif channels == 2:
                return "2.0"
            # For multichannel without LFE, assume it's a .0 configuration
            else:
                return f"{channels}.0"


def fallback_channel_count(channels: int) -> str:
    """Fallback channel counting when no layout information is available."""
    if channels <= 2:
        return f"{channels}.0"
    elif channels == 3:
        return "2.1"  # Assume L/R/LFE
    elif channels == 4:
        return "3.1"  # Assume L/R/C/LFE
    elif channels == 5:
        return "4.1"  # Assume L/R/Ls/Rs/LFE
    elif channels == 6:
        return "5.1"  # Standard 5.1
    elif channels == 7:
        return "6.1"  # 6.1 or 7.0
    elif channels == 8:
        return "7.1"  # Standard 7.1
    else:
        return f"{channels - 1}.1"


async def _get_audio_v2(
    config: dict[str, Any],
    mi: Mapping[str, Any],
    meta: Meta,
    bdinfo: Optional[Mapping[str, Any]],
) -> tuple[str, str, bool, bool]:
    extra = ""
    dual = ""
    has_audiodesc = False
    has_commentary = False
    meta["bloated"] = False
    meta.setdefault("bloated_trackers", [])
    is_auro3d = False
    bd_mi = None
    additional: Any = ""
    format: Any = ""
    commercial: Any = ""
    chan: str = ""
    format_settings: str = ""
    format_profile: str = ""
    channel_layout: str = ""
    codec: str = ""

    # Get formats
    if bdinfo is not None:  # Disks
        audio_entries = cast(list[dict[str, Any]], bdinfo.get("audio", [{}]))
        first_audio: dict[str, Any] = audio_entries[0] if audio_entries else {}
        additional = first_audio.get("atmos_why_you_be_like_this", "")
        if isinstance(additional, str) and "atmos" in additional.lower():
            common = COMMON(config)
            bd_mi = await common.get_bdmv_mediainfo(meta)
            try:
                base_dir = meta.get("base_dir")
                folder_id = meta.get("uuid") or meta.get("folder_id")
                if base_dir and folder_id:
                    mi_path = os.path.join(base_dir, "tmp", folder_id, "MediaInfo.json")
                    if os.path.exists(mi_path):
                        mi_text = await asyncio.to_thread(Path(mi_path).read_text, encoding="utf-8")
                        mi = json.loads(mi_text)
                        if meta.get("debug"):
                            console.print(f"[yellow]Loaded MediaInfo from file:[/yellow] {mi_path}")
            except Exception:
                if meta.get("debug"):
                    console.print("[red]Failed to load MediaInfo.json from tmp directory[/red]")
                    console.print(traceback.format_exc())
                bd_mi = None
        else:
            format_settings = ""
            format = first_audio.get("codec", "")
            commercial = format
            chan = str(first_audio.get("channels", "") or "")

    if bdinfo is None or bd_mi is not None:  # Rips or BD with mediainfo
        mi_map = mi
        tracks = cast(list[TrackDict], cast(Mapping[str, Any], mi_map.get("media", {})).get("track", []))
        audio_tracks = [t for t in tracks if t.get("@type") == "Audio"]
        meta["has_multiple_default_audio_tracks"] = len([track for track in audio_tracks if track.get("Default") == "Yes"]) > 1
        meta["non_disc_has_pcm_audio_tracks"] = meta.get("type") != "DISC" and any(track.get("Format") == "PCM" for track in audio_tracks)
        first_audio_track = None
        if audio_tracks:
            tracks_with_order = [t for t in audio_tracks if t.get("StreamOrder") and not isinstance(t.get("StreamOrder"), dict)]
            if tracks_with_order:
                try:
                    first_audio_track = min(tracks_with_order, key=lambda x: int(str(x.get("StreamOrder", "999"))))
                except (ValueError, TypeError):
                    first_audio_track = tracks_with_order[0]
            else:
                tracks_with_id = [t for t in audio_tracks if t.get("ID") and not isinstance(t.get("ID"), dict)]
                if tracks_with_id:
                    try:
                        # Extract numeric part from ID (e.g., "128 (0x80)" -> 128)
                        def get_id_num(x: Mapping[str, Any]) -> int:
                            id_match = re.search(r"\d+", str(x.get("ID", "999")))
                            return int(id_match.group()) if id_match else 999

                        first_audio_track = min(tracks_with_id, key=get_id_num)
                    except (ValueError, TypeError, AttributeError):
                        first_audio_track = tracks_with_id[0]
                else:
                    first_audio_track = audio_tracks[0]

        track: TrackDict = first_audio_track or {}
        format = track.get("Format", "")
        commercial = track.get("Format_Commercial", "") or track.get("Format_Commercial_IfAny", "")
        if track.get("Language", "") == "zxx":
            meta["silent"] = True

        additional = track.get("Format_AdditionalFeatures", "")

        format_settings = str(track.get("Format_Settings") or "")
        if format_settings in ["Explicit"]:
            format_settings = ""
        format_profile = track.get("Format_Profile", "")
        # Channels
        channels = track.get("Channels_Original", track.get("Channels"))
        if not str(channels).isnumeric():
            channels = track.get("Channels")
        try:
            channel_layout = track.get("ChannelLayout", "") or track.get("ChannelLayout_Original", "") or track.get("ChannelPositions", "")
        except Exception:
            channel_layout = ""

        # Enhanced channel count determination based on MediaArea AudioChannelLayout
        if meta.get("debug"):
            console.print(f"DEBUG: Channels: {channels}, Channel Layout: {channel_layout}, Additional: {additional}, Format: {format}")
        chan = determine_channel_count(channels, channel_layout, additional, format)

        try:
            dts_core_additional_check(meta)
        except LossyDtsDuplicateError:
            # Propagate specific error so callers can handle it explicitly
            raise

        if meta.get("dual_audio", False):
            dual = "Dual-Audio"
        else:
            # if not meta.get('original_language', '').startswith('en'):
            if not meta["is_disc"]:
                eng, orig, non_en_non_commentary = False, False, False
                orig_lang = meta.get("original_language", "").lower()
                if meta["debug"]:
                    console.print(f"DEBUG: Original Language: {orig_lang}")
                try:
                    tracks = cast(list[TrackDict], cast(Mapping[str, Any], mi_map.get("media", {})).get("track", []))
                    # no proper auro3d marker in mediainfo, which leaves us vulnerable to misdetection
                    # only scope the first track to reduce false positives
                    first_audio_track = next((t for t in tracks if t.get("@type") == "Audio"), None)
                    first_audio_title = None
                    if first_audio_track:
                        first_audio_title = first_audio_track.get("title") or first_audio_track.get("Title")
                    is_auro3d = bool(first_audio_title and "auro3d" in str(first_audio_title).lower())
                    has_commentary = False
                    has_audiodesc = False
                    has_compatibility = False
                    has_coms = [t for t in tracks if "commentary" in str(t.get("Title") or "").lower()]
                    has_compat = [t for t in tracks if "compatibility" in str(t.get("Title") or "").lower()]
                    # Scope AD detection to Audio-typed, non-commentary, non-compat
                    # tracks so that an "Audio Description commentary" does not
                    # falsely trigger the AD-only flag.
                    _non_special_audio = [
                        t
                        for t in tracks
                        if t.get("@type") == "Audio" and "commentary" not in str(t.get("Title") or "").lower() and "compatibility" not in str(t.get("Title") or "").lower()
                    ]
                    has_ad = [t for t in _non_special_audio if AD_TRACK_RE.search(str(t.get("Title") or ""))]
                    if has_coms:
                        has_commentary = True
                    if has_ad:
                        has_audiodesc = True
                    if has_compat:
                        has_compatibility = True
                    if meta["debug"]:
                        console.print(f"DEBUG: Found {len(has_coms)} commentary tracks, has_commentary = {has_commentary}")
                        console.print(f"DEBUG: Found {len(has_ad)} audio description, has_audiodesc = {has_audiodesc}")
                        console.print(f"DEBUG: Found {len(has_compat)} compatibility tracks, has_compatibility = {has_compatibility}")
                    audio_tracks = [t for t in _non_special_audio if not AD_TRACK_RE.search(str(t.get("Title") or ""))]
                    # Explicitly set/clear ad_only_audio so stale values from a
                    # previous gather_prep run cannot carry over and block uploads.
                    if has_ad and not audio_tracks:
                        meta["ad_only_audio"] = True
                    else:
                        # Fallback: if no AD tracks were detected by title but the
                        # release folder name contains "Audio Description" (a common
                        # convention for ATVP/streamer releases where track Title
                        # fields may be empty), and there is only one audio track,
                        # treat it as AD-only so the upload is flagged.
                        release_basename = os.path.basename(os.path.normpath(str(meta.get("path") or "")))
                        path_has_ad = bool(AD_TRACK_RE.search(release_basename.replace(".", " ")))
                        if path_has_ad and len(_non_special_audio) == 1:
                            meta["ad_only_audio"] = True
                            has_audiodesc = True
                            if meta["debug"]:
                                console.print(f"DEBUG: AD-only flagged via release name: {release_basename}")
                        else:
                            meta["ad_only_audio"] = False
                    audio_language = None
                    if meta["debug"]:
                        console.print(f"DEBUG: Audio Tracks (not commentary)= {len(audio_tracks)}")

                    # First pass: collect all audio languages and set flags
                    non_eng_non_orig_languages: list[str] = []
                    for t in audio_tracks:
                        audio_language = str(t.get("Language") or "")
                        if meta["debug"]:
                            console.print(f"DEBUG: Audio Language = {audio_language}")
                        audio_language = audio_language.lower().strip()
                        if audio_language.startswith("en"):
                            if meta["debug"]:
                                console.print(f"DEBUG: Found English audio track: {audio_language}")
                            eng = True

                        if audio_language and "en" not in audio_language and audio_language.startswith(orig_lang):
                            if meta["debug"]:
                                console.print(f"DEBUG: Found original language audio track: {audio_language}")
                            orig = True

                        variants = ["zh", "cn", "cmn", "no", "nb"]
                        if any(audio_language.startswith(var) for var in variants) and any(orig_lang.startswith(var) for var in variants):
                            if meta["debug"]:
                                console.print(f"DEBUG: Found original language audio track with variant: {audio_language}")
                            orig = True

                        is_orig_variant = any(audio_language.startswith(var) for var in variants) and any(orig_lang.startswith(var) for var in variants)
                        if (
                            audio_language
                            and not audio_language.startswith(orig_lang)
                            and not audio_language.startswith("en")
                            and not audio_language.startswith("zx")
                            and not is_orig_variant
                        ):
                            non_en_non_commentary = True
                            non_eng_non_orig_languages.append(audio_language)

                    # Second pass: now that we have complete information about all tracks, check for bloat
                    if non_eng_non_orig_languages:
                        # Compute is_eng_original once with complete track information
                        is_eng_original = orig_lang == "en" and eng and non_en_non_commentary

                        # Check all non-English, non-original languages for bloat
                        bloated_check(meta, non_eng_non_orig_languages, is_eng_original_with_non_eng=is_eng_original)

                    # Check for disallowed compatibility tracks (same language, different codec)
                    check_disallowed_compat_tracks(meta, audio_tracks)

                    if ((eng and (orig or non_en_non_commentary)) or (orig and non_en_non_commentary)) and len(audio_tracks) > 1 and not meta.get("no_dual", False):
                        dual = "Dual-Audio"
                        meta["dual_audio"] = True
                    elif eng and not orig and orig_lang not in ["zxx", "xx", "en", None] and not meta.get("no_dub", False):
                        dual = "Dubbed"
                except Exception:
                    console.print(traceback.format_exc())
                    pass

    if isinstance(additional, dict):
        additional = ""  # Set empty string if additional is a dictionary

    additional_str = str(additional or "")
    format_str = str(format or "")
    commercial_str = str(commercial or "")

    codec, format_settings, extra = _resolve_codec(
        format_str,
        additional_str,
        commercial_str,
        format_settings,
        format_profile,
        chan,
    )

    if codec == "DD+" and chan == "7.1" and format_str == "AC-3":
        console.print("[warning] Detected codec is DD but channel count is 7.1, correcting to DD+")

    if not extra and is_auro3d:
        extra = " Auro3D"

    audio = f"{dual} {codec or ''} {format_settings or ''} {chan or ''}{extra or ''}"
    audio = " ".join(audio.split())
    return audio, chan, has_commentary, has_audiodesc


def codec_info_from_track(track: Mapping[str, Any]) -> str:
    """Compute the audio codec + channels string for a single MediaInfo track.

    Returns e.g. ``DTS-HD MA 5.1``, ``DTS:X 7.1``, ``DD+ 5.1 Atmos``.

    Used by French trackers to determine the audio portion of the release
    name from a specific track (e.g. the first French audio track) rather
    than from the global ``meta['audio']`` which always reflects the first
    track in stream order.
    """
    format_str = str(track.get("Format", "") or "")
    commercial_str = str(track.get("Format_Commercial", "") or track.get("Format_Commercial_IfAny", "") or "")
    additional: Any = track.get("Format_AdditionalFeatures", "")
    if isinstance(additional, dict):
        additional = ""
    additional_str = str(additional or "")

    fmt_settings = str(track.get("Format_Settings") or "")
    if fmt_settings in ("Explicit",):
        fmt_settings = ""
    format_profile = str(track.get("Format_Profile", "") or "")

    # Channels
    channels = track.get("Channels_Original", track.get("Channels"))
    if not str(channels).isnumeric():
        channels = track.get("Channels")
    try:
        channel_layout = str(track.get("ChannelLayout", "") or "") or str(track.get("ChannelLayout_Original", "") or "") or str(track.get("ChannelPositions", "") or "")
    except Exception:
        channel_layout = ""

    chan = determine_channel_count(channels, channel_layout, additional_str, format_str)

    codec, fs, extra = _resolve_codec(
        format_str,
        additional_str,
        commercial_str,
        fmt_settings,
        format_profile,
        chan,
    )

    audio = f"{codec or ''} {fs or ''} {chan or ''}{extra or ''}"
    return " ".join(audio.split())


def check_disallowed_compat_tracks(meta: Meta, audio_tracks: list[TrackDict]) -> None:
    """Detect audio tracks that function as compatibility tracks but are not allowed.

    Within one language, a track is a compatibility track when a track of a higher
    quality tier exists: lossless above DD+/DTS, both above AC-3/AAC. The only
    allowed case is a TrueHD (Format "MLP FBA") main track with a single AC-3
    compatibility track. Anything else (a DD+ next to a TrueHD, a DTS next to a
    DTS-HD MA, an AAC next to a DD+, two compatibility tracks...) is flagged.

    Sets meta["has_disallowed_compat_track"] = True if such tracks are found.
    """
    TRUEHD_FORMAT = "MLP FBA"

    def tier(track: TrackDict) -> int:
        # Raw MediaInfo reports every DTS flavour as Format "DTS": the lossless
        # ones are told apart by the commercial name, the compression mode or
        # the XLL feature.
        fmt = str(track.get("Format") or "").strip()
        commercial = str(track.get("Format_Commercial_IfAny") or "")
        lossless = (
            track.get("Compression_Mode") == "Lossless"
            or fmt in ("MLP FBA", "FLAC", "PCM", "DTS-HD MA")
            or "Master Audio" in commercial
            or "DTS:X" in commercial
            or "XLL" in str(track.get("Format_AdditionalFeatures") or "")
        )
        if lossless:
            return 3
        if fmt.startswith("AAC") or fmt in ("AC-3", "MPEG Audio", "Opus", "Vorbis"):
            return 1
        return 2  # E-AC-3, DTS core, DTS-HD HRA

    # A track titled as a distinct mix is its own thing, not a downmix of another track.
    distinct_mix = re.compile(r"\b(?:mix|remix|alternate|isolated|score|theatrical)\b", re.IGNORECASE)

    def channels(track: TrackDict) -> int:
        try:
            return int(track.get("Channels_Original") or track.get("Channels") or 0)
        except (TypeError, ValueError):
            return 0

    def is_downmix(ch: int, widest_main: int) -> bool:
        return ch == 0 or (ch >= 2 and (widest_main == 0 or ch <= widest_main))

    lang_groups: dict[str, list[TrackDict]] = {}
    for track in audio_tracks:
        if distinct_mix.search(str(track.get("Title") or "")):
            continue
        lang = str(track.get("Language") or "").lower().strip() or "__unknown__"
        lang_groups.setdefault(lang, []).append(track)

    for lang, tracks_in_lang in lang_groups.items():
        if len(tracks_in_lang) < 2:
            continue
        top = max(tier(t) for t in tracks_in_lang)
        mains = [t for t in tracks_in_lang if tier(t) == top]
        # A compatibility track is a downmix: never more channels than the track
        # it accompanies, and never mono (a mono track is the original mono mix).
        # Unknown channel counts (0) leave the codec tiers to decide.
        widest_main = max(channels(t) for t in mains)
        compats = [t for t in tracks_in_lang if tier(t) < top and is_downmix(channels(t), widest_main)]
        if not compats:
            continue
        if all(str(t.get("Format") or "").strip() == TRUEHD_FORMAT for t in mains) and len(compats) == 1 and str(compats[0].get("Format") or "").strip() == "AC-3":
            continue  # standard TrueHD + AC-3 compatibility track
        meta["has_disallowed_compat_track"] = True
        if meta.get("debug"):
            console.print(f"[yellow]DEBUG: Disallowed compat track detected for language '{lang}': formats = {[str(t.get('Format') or '') for t in tracks_in_lang]}[/yellow]")
        return


def bloated_check(meta: Meta, audio_languages: Union[Sequence[str], str], is_eng_original_with_non_eng: bool = False) -> None:
    # Normalize to list
    if isinstance(audio_languages, str):
        audio_languages = [audio_languages]

    bloat_is_allowed = [
        "ASC",
        "BJS",
        "BT",
        "C411",
        "CBR",
        "DC",
        "DP",
        "DRAU",
        "FF",
        "G3MINI",
        "GF",
        "HDF",
        "LCD",
        "LUME",
        "NST",
        "SAM",
        "SHRI",
        "SP",
        "T411",
        "TL",
        "TOS",
        "V3X",
    ]
    # Trackers that allow specific languages (list of allowed language codes per tracker)
    tracker_allowed_bloat_languages = {
        "AITHER": ["en"],
        "ANT": ["en"],
        "BLU": ["en"],
        "ITT": ["it"],
        "LT": ["es"],
        "PT": ["pt"],
        "SPD": ["ro"],
        "TTR": ["es"],
        "UTP": ["uk", "en"],
    }

    # Track whether we've already printed messages
    printed_not_allowed = False
    printed_warning = False

    # Loop through each audio language
    for audio_language in audio_languages:
        trackers_to_warn: list[str] = []

        for tracker in cast(list[str], meta.get("trackers", [])):
            # Check if this language is in the tracker's allowed languages list
            if tracker in tracker_allowed_bloat_languages:
                allowed_langs = tracker_allowed_bloat_languages[tracker]
                if any(audio_language.lower().startswith(lang.lower()) for lang in allowed_langs):
                    continue
            if tracker not in bloat_is_allowed:
                trackers_to_warn.append(tracker)

        # If no trackers to warn about for this language, continue to next
        if not trackers_to_warn:
            continue

        # Convert language code to full language name
        language_display = audio_language
        try:
            # Clean up the language code - take only the first part before any dash or underscore
            clean_lang = audio_language.split("-")[0].split("_")[0].strip().lower()
            if clean_lang:
                lang = langcodes.Language.get(clean_lang)
                language_display = lang.display_name()
        except (LookupError, AttributeError, ValueError) as e:
            # Silently fall back to the original language code
            if meta.get("debug"):
                console.print(f"[yellow]Debug: Unable to convert language code '{audio_language}' to full name: {e}[/yellow]")

        # Separate trackers that don't allow bloat at all vs those that just warn
        # Only remove trackers if this is an English original with English and non-English tracks
        not_allowed_trackers = []
        warning_trackers = []

        if is_eng_original_with_non_eng:
            not_allowed_trackers = [t for t in trackers_to_warn if t in ["ANT", "BHD", "ULCX", "MTV"]]
            warning_trackers = [t for t in trackers_to_warn if t not in ["ANT", "BHD", "ULCX", "MTV"]]
        else:
            warning_trackers = trackers_to_warn

        # Handle trackers that don't allow bloated releases (only for English original with English and non-English audio)
        if not_allowed_trackers and not printed_not_allowed:
            not_allowed_list = ", ".join(not_allowed_trackers)
            console.print(
                f"[bold red]This release is English original, has English audio, but also has [bold yellow]{language_display}[/bold yellow] audio and is not allowed on [yellow]{not_allowed_list}[/yellow][/bold red]"
            )
            # Remove these trackers from meta['trackers']
            meta["trackers"] = [t for t in meta.get("trackers", []) if t not in not_allowed_trackers]
            meta["bloated"] = True
            for _t in not_allowed_trackers:
                if _t not in meta.setdefault("bloated_trackers", []):
                    meta["bloated_trackers"].append(_t)
            printed_not_allowed = True
            if meta["debug"]:
                console.print(f"[yellow]Removed trackers: {not_allowed_list}[/yellow]")
                console.print(f"[yellow]Remaining trackers: {', '.join(meta['trackers']) if meta['trackers'] else 'None'}[/yellow]")

        # Handle trackers that warn about bloat (only print once)
        if warning_trackers and not printed_warning:
            trackers = ", ".join(warning_trackers)
            # If we already printed the not_allowed message, use a simplified message
            if printed_not_allowed:
                warning_msg = f"[bold red]This release may also be considered bloated on [yellow]{trackers}[/yellow][/bold red]"
            else:
                # Build warning message based on context
                if is_eng_original_with_non_eng:
                    warning_msg = f"[bold red]This release is English original, has English audio, but also has [bold yellow]{language_display}[/bold yellow] audio (not commentary).\nThis may be considered bloated on [yellow]{trackers}[/yellow][/bold red]"
                else:
                    warning_msg = f"[bold red]This release has a(n) [bold yellow]{language_display}[/bold yellow] audio track, which is not original language, not English\nand may be considered bloated on [yellow]{trackers}[/yellow][/bold red]"

            console.print(warning_msg)
            printed_warning = True
            meta["bloated"] = True
            for _t in warning_trackers:
                if _t not in meta.setdefault("bloated_trackers", []):
                    meta["bloated_trackers"].append(_t)

        # Early exit if we've printed both messages
        if printed_not_allowed and printed_warning:
            return


def dts_core_additional_check(meta: Meta) -> None:
    mediainfo_tracks = meta.get("mediainfo", {}).get("media", {}).get("track") or []
    audio_tracks = [track for track in mediainfo_tracks if track.get("@type") == "Audio"]
    warned_once = False
    # Iterate pairs once (i < j) to avoid duplicate comparisons
    n = len(audio_tracks)
    for i in range(n):
        track_one = audio_tracks[i]
        for j in range(i + 1, n):
            track_two = audio_tracks[j]
            track_one_is_dts_hd_ma = track_one.get("Format_Commercial_IfAny") == "DTS-HD Master Audio"
            track_two_is_dts_hd_ma = track_two.get("Format_Commercial_IfAny") == "DTS-HD Master Audio"
            track_one_is_lossy_dts = track_one.get("Format_Commercial_IfAny") != "DTS-HD Master Audio" and track_one.get("Format") == "DTS"
            track_two_is_lossy_dts = track_two.get("Format_Commercial_IfAny") != "DTS-HD Master Audio" and track_two.get("Format") == "DTS"
            track_one_properties = (
                track_one.get("Duration"),
                track_one.get("FrameRate"),
                track_one.get("FrameCount"),
                track_one.get("Language"),
            )
            track_two_properties = (
                track_two.get("Duration"),
                track_two.get("FrameRate"),
                track_two.get("FrameCount"),
                track_two.get("Language"),
            )
            # Ensure at least one property across both tracks is non-None to avoid matching on empty metadata
            has_meaningful_properties = any(p is not None for p in (*track_one_properties, *track_two_properties))
            # Order-agnostic detection: one track is DTS-HD MA and the other is lossy DTS
            is_pair_hd_lossy = (track_one_is_dts_hd_ma and track_two_is_lossy_dts) or (track_two_is_dts_hd_ma and track_one_is_lossy_dts)
            if is_pair_hd_lossy and has_meaningful_properties and track_one_properties == track_two_properties:
                # Determine which index is HD MA and which is the lossy core for messages
                if track_one_is_dts_hd_ma and track_two_is_lossy_dts:
                    hd_idx, lossy_idx = i + 1, j + 1
                    hd_track = track_one
                else:
                    hd_idx, lossy_idx = j + 1, i + 1
                    hd_track = track_two

                if meta.get("debug"):
                    console.print(
                        f"[yellow]DEBUG: Detected potential DTS core duplicate between tracks {i + 1} and {j + 1}, matched on properties: (Duration={hd_track.get('Duration')}, FrameRate={hd_track.get('FrameRate')}, FrameCount={hd_track.get('FrameCount')}, Language={hd_track.get('Language')})[/yellow]"
                    )
                if not warned_once:
                    warned_once = True
                    console.print(f"[bold red]DTS audio track #{lossy_idx} appears to be a lossy duplicate of DTS-HD MA track #{hd_idx}.[/bold red]")
                    if not meta.get("unattended", False) or meta.get("unattended_confirm", False):
                        try:
                            allow = cli_ui.ask_yes_no("Do you want to upload anyway?", default=False)
                        except Exception:
                            allow = False
                        if allow:
                            return
                        else:
                            raise LossyDtsDuplicateError("Upload cancelled due to lossy DTS core duplicate detected.")
                    else:
                        raise LossyDtsDuplicateError("Upload cancelled due to lossy DTS core duplicate detected.")
