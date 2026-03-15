import asyncio
import base64
import os
import re
import shutil
import subprocess
import tempfile
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urljoin
from xml.etree import ElementTree

import requests
from pyrogram import Client, filters
from pyrogram.types import Message
from pywidevine.cdm import Cdm
from pywidevine.device import Device
from pywidevine.pssh import PSSH

CRUNCHYROLL_TOKEN_URL = "https://www.crunchyroll.com/auth/v1/token"
CRUNCHYROLL_PLAYBACK_URL = "https://www.crunchyroll.com/playback/v3/{content_id}/web/firefox/play"
CRUNCHYROLL_LICENSE_URL = "https://www.crunchyroll.com/license/v1/license/widevine"
CRUNCHYROLL_EPISODE_INFO_URL = (
    "https://www.crunchyroll.com/content/v2/cms/objects/"
    "{content_id}?ratings=true&preferred_audio_language=ja-JP&locale=en-US"
)
CRUNCHYROLL_DELETE_STREAM_URL = "https://www.crunchyroll.com/playback/v1/token/{content_id}/{stream_token}"

USER_AGENT = "Mozilla/5.0 (X11; Linux x86_64; rv:147.0) Gecko/20100101 Firefox/147.0"
AUTHORIZATION_BASIC = "Basic bm9haWhkZXZtXzZpeWcwYThsMHE6"

COOKIE_FILE = Path(os.getenv("COOKIE_FILE", "cookies.txt"))
WIDEVINE_DEVICE = Path(os.getenv("WIDEVINE_DEVICE", "widevine/device.wvd"))
DOWNLOAD_ROOT = Path(os.getenv("DOWNLOAD_ROOT", "downloads"))
DEFAULT_AUDIO_LOCALE = os.getenv("DEFAULT_AUDIO_LOCALE", "ja-JP")
DEFAULT_VIDEO_QUALITY = os.getenv("DEFAULT_VIDEO_QUALITY", "1080p")
DEFAULT_SUBS_LOCALE = os.getenv("DEFAULT_SUBS_LOCALE", "en-US")
MAX_DOWNLOAD_RETRIES = int(os.getenv("MAX_DOWNLOAD_RETRIES", "5"))


def sanitize_filename(value: str) -> str:
    value = re.sub(r'[\\/:*?"<>|]+', "_", value)
    return value.rstrip(" .")


def parse_watch_content_id(url: str) -> str:
    match = re.search(r"/watch/([A-Za-z0-9]{9,14})", url)
    if not match:
        raise ValueError("Invalid Crunchyroll watch URL. Expected /watch/<content_id>.")
    return match.group(1)


def parse_etp_rt(cookies_path: Path) -> str:
    if not cookies_path.exists():
        raise FileNotFoundError(f"Cookie file not found: {cookies_path}")

    content = cookies_path.read_text(encoding="utf-8", errors="ignore")

    # Netscape cookie format: domain \t include_subdomains \t path \t secure \t expires \t name \t value
    for raw_line in content.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split("\t")
        if len(parts) >= 7 and parts[5] in {"etp_rt", "ept_rt"}:
            return parts[6]

    # Fallback for "key=value; key2=value2" style dumps
    match = re.search(r"(?:^|[;\s])(?:etp_rt|ept_rt)=([^;\s]+)", content)
    if match:
        return match.group(1)

    raise ValueError('Could not find "etp_rt" in cookies.txt')


class CrunchyrollClient:
    def __init__(self, etp_rt: str) -> None:
        self.etp_rt = etp_rt
        self.device_id = str(uuid.uuid4())
        self.session = requests.Session()
        self.session.headers.update({"User-Agent": USER_AGENT})
        self.access_token = ""

    def get_access_token(self) -> str:
        data = {
            "device_id": self.device_id,
            "device_type": "Firefox on Linux",
            "grant_type": "etp_rt_cookie",
        }
        response = self.session.post(
            CRUNCHYROLL_TOKEN_URL,
            headers={
                "Authorization": AUTHORIZATION_BASIC,
                "Content-Type": "application/x-www-form-urlencoded",
            },
            data=data,
            cookies={"device_id": self.device_id, "etp_rt": self.etp_rt},
            timeout=30,
        )
        response.raise_for_status()
        payload = response.json()
        token = payload.get("access_token", "")
        if not token:
            raise RuntimeError(f"Failed to fetch access token: {payload}")
        self.access_token = token
        return token

    def _auth_headers(self) -> dict[str, str]:
        if not self.access_token:
            self.get_access_token()
        return {"Authorization": f"Bearer {self.access_token}", "User-Agent": USER_AGENT}

    def request(self, method: str, url: str, **kwargs: Any) -> requests.Response:
        headers = kwargs.pop("headers", {})
        merged_headers = self._auth_headers()
        merged_headers.update(headers)
        response = self.session.request(method, url, headers=merged_headers, timeout=60, **kwargs)
        if response.status_code == 401:
            self.get_access_token()
            merged_headers = self._auth_headers()
            merged_headers.update(headers)
            response = self.session.request(method, url, headers=merged_headers, timeout=60, **kwargs)
        response.raise_for_status()
        return response

    def get_episode_info(self, content_id: str) -> dict[str, Any]:
        url = CRUNCHYROLL_EPISODE_INFO_URL.format(content_id=content_id)
        payload = self.request("GET", url).json()
        data = payload.get("data", [])
        if not data:
            raise RuntimeError(f"No episode metadata found for content_id={content_id}")
        return data[0]

    def get_playback(self, content_id: str) -> dict[str, Any]:
        url = CRUNCHYROLL_PLAYBACK_URL.format(content_id=content_id)
        payload = self.request("GET", url).json()
        if payload.get("error"):
            raise RuntimeError(f"Playback API returned an error: {payload['error']}")
        return payload

    def release_stream(self, content_id: str, stream_token: str) -> None:
        url = CRUNCHYROLL_DELETE_STREAM_URL.format(content_id=content_id, stream_token=stream_token)
        try:
            self.request("DELETE", url)
        except Exception:
            # Not fatal for download completion.
            pass

    def request_license(self, challenge: bytes, content_id: str, video_token: str) -> bytes:
        response = self.request(
            "POST",
            CRUNCHYROLL_LICENSE_URL,
            headers={
                "Content-Type": "application/octet-stream",
                "X-Cr-Content-Id": content_id,
                "X-Cr-Video-Token": video_token,
                "Origin": "https://static.crunchyroll.com",
                "Referer": "https://static.crunchyroll.com/",
            },
            data=challenge,
        )
        payload = response.json()
        encoded_license = payload.get("license")
        if not encoded_license:
            raise RuntimeError(f"License response did not include license: {payload}")
        return base64.b64decode(encoded_license)


def get_widevine_keys(
    pssh_b64: str,
    content_id: str,
    video_token: str,
    crunchyroll: CrunchyrollClient,
    device_path: Path,
) -> dict[str, str]:
    if not device_path.exists():
        raise FileNotFoundError(f"Widevine device file not found: {device_path}")

    device = Device.load(device_path)
    cdm = Cdm.from_device(device)
    session_id = cdm.open()
    try:
        challenge = cdm.get_license_challenge(session_id, PSSH(pssh_b64))
        license_blob = crunchyroll.request_license(challenge, content_id=content_id, video_token=video_token)
        cdm.parse_license(session_id, license_blob)
        keys: dict[str, str] = {}
        for key in cdm.get_keys(session_id):
            key_type = getattr(key.type, "name", str(key.type)).upper()
            if key_type != "CONTENT":
                continue

            kid = key.kid.hex() if hasattr(key.kid, "hex") else str(key.kid).replace("-", "")
            value = key.key.hex() if hasattr(key.key, "hex") else str(key.key)
            keys[kid] = value
        if not keys:
            raise RuntimeError("No Widevine content keys returned by license.")
        return keys
    finally:
        cdm.close(session_id)


@dataclass
class Representation:
    base_url: str
    representation_id: str
    initialization: str
    media: str
    start_number: int
    timeline_numbers: list[int]
    pssh_b64: str | None


def _resolve_ns(tag: str) -> str:
    if tag.startswith("{"):
        return tag.split("}", 1)[0].strip("{")
    return ""


def _replace_number_template(template: str, number: int) -> str:
    template = template.replace("$Number$", str(number))

    def repl(match: re.Match[str]) -> str:
        width = int(match.group(1))
        return f"{number:0{width}d}"

    return re.sub(r"\$Number%0(\d+)d\$", repl, template)


def _segment_numbers(segment_timeline: ElementTree.Element | None, start_number: int) -> list[int]:
    if segment_timeline is None:
        raise RuntimeError("SegmentTimeline is missing from MPD.")

    numbers: list[int] = []
    current = start_number
    for seg in segment_timeline:
        repeat = int(seg.attrib.get("r", "0"))
        if repeat < 0:
            raise RuntimeError("Negative SegmentTimeline repeats are not supported by this bot.")
        count = repeat + 1
        for _ in range(count):
            numbers.append(current)
            current += 1
    return numbers


def _extract_segment_template(
    rep: ElementTree.Element,
    adaptation_set: ElementTree.Element,
    mpd_root: ElementTree.Element,
    ns: str,
) -> tuple[str, str, int, list[int]]:
    prefix = f"{{{ns}}}" if ns else ""

    rep_template = rep.find(f"{prefix}SegmentTemplate")
    set_template = adaptation_set.find(f"{prefix}SegmentTemplate")
    template = rep_template or set_template
    if template is None:
        raise RuntimeError("No SegmentTemplate found for representation.")

    initialization = template.attrib.get("initialization")
    media = template.attrib.get("media")
    if not initialization or not media:
        raise RuntimeError("SegmentTemplate is missing initialization/media attributes.")
    start_number = int(template.attrib.get("startNumber", "1"))

    timeline = template.find(f"{prefix}SegmentTimeline")
    numbers = _segment_numbers(timeline, start_number)

    rep_base = rep.find(f"{prefix}BaseURL")
    set_base = adaptation_set.find(f"{prefix}BaseURL")
    mpd_base = mpd_root.find(f"{prefix}BaseURL")
    if rep_base is not None and rep_base.text:
        base_url = rep_base.text.strip()
    elif set_base is not None and set_base.text:
        base_url = set_base.text.strip()
    elif mpd_base is not None and mpd_base.text:
        base_url = mpd_base.text.strip()
    else:
        raise RuntimeError("No BaseURL found in MPD.")

    return base_url, initialization, media, start_number, numbers


def _extract_pssh_b64(adaptation_set: ElementTree.Element, ns: str) -> str | None:
    prefix = f"{{{ns}}}" if ns else ""
    for cp in adaptation_set.findall(f"{prefix}ContentProtection"):
        for child in list(cp):
            if child.tag.endswith("pssh") and child.text:
                return child.text.strip()
    return None


def _pick_video_representation(
    representations: list[ElementTree.Element],
    ns: str,
    quality: str,
) -> ElementTree.Element:
    match = re.search(r"(\d+)", quality.lower())
    requested_height = int(match.group(1)) if match else 9_999
    chosen = None
    chosen_height = -1
    fallback = None
    fallback_height = -1
    for rep in representations:
        height_raw = rep.attrib.get("height")
        if not height_raw:
            continue
        height = int(height_raw)
        if height <= requested_height and height > chosen_height:
            chosen = rep
            chosen_height = height
        if height > fallback_height:
            fallback = rep
            fallback_height = height
    if chosen is not None:
        return chosen
    if fallback is not None:
        return fallback
    raise RuntimeError("No video representation with a height attribute found.")


def _pick_audio_representation(representations: list[ElementTree.Element]) -> ElementTree.Element:
    chosen = None
    chosen_bw = -1
    for rep in representations:
        bw = int(rep.attrib.get("bandwidth", "0"))
        if bw > chosen_bw:
            chosen = rep
            chosen_bw = bw
    if chosen is None:
        raise RuntimeError("No audio representation found.")
    return chosen


def parse_mpd_for_streams(manifest_url: str, crunchyroll: CrunchyrollClient, quality: str) -> tuple[Representation, Representation]:
    response = crunchyroll.request("GET", manifest_url, headers={"User-Agent": USER_AGENT})
    root = ElementTree.fromstring(response.content)
    ns = _resolve_ns(root.tag)
    prefix = f"{{{ns}}}" if ns else ""

    period = root.find(f"{prefix}Period")
    if period is None:
        raise RuntimeError("MPD does not contain a Period.")

    video_set = None
    audio_set = None
    for adaptation_set in period.findall(f"{prefix}AdaptationSet"):
        mime_type = adaptation_set.attrib.get("mimeType", "")
        content_type = adaptation_set.attrib.get("contentType", "")
        if "video" in mime_type or content_type == "video":
            video_set = adaptation_set
        elif "audio" in mime_type or content_type == "audio":
            audio_set = adaptation_set

    if video_set is None or audio_set is None:
        raise RuntimeError("Could not identify audio/video adaptation sets.")

    video_reps = video_set.findall(f"{prefix}Representation")
    audio_reps = audio_set.findall(f"{prefix}Representation")
    if not video_reps or not audio_reps:
        raise RuntimeError("MPD adaptation sets do not contain representations.")

    video_rep = _pick_video_representation(video_reps, ns, quality)
    audio_rep = _pick_audio_representation(audio_reps)

    video_base, video_init, video_media, video_start, video_numbers = _extract_segment_template(video_rep, video_set, root, ns)
    audio_base, audio_init, audio_media, audio_start, audio_numbers = _extract_segment_template(audio_rep, audio_set, root, ns)

    video_pssh = _extract_pssh_b64(video_set, ns) or _extract_pssh_b64(audio_set, ns)
    audio_pssh = _extract_pssh_b64(audio_set, ns) or video_pssh

    video_repr = Representation(
        base_url=urljoin(manifest_url, video_base),
        representation_id=video_rep.attrib["id"],
        initialization=video_init,
        media=video_media,
        start_number=video_start,
        timeline_numbers=video_numbers,
        pssh_b64=video_pssh,
    )
    audio_repr = Representation(
        base_url=urljoin(manifest_url, audio_base),
        representation_id=audio_rep.attrib["id"],
        initialization=audio_init,
        media=audio_media,
        start_number=audio_start,
        timeline_numbers=audio_numbers,
        pssh_b64=audio_pssh,
    )
    return video_repr, audio_repr


def build_segment_url(base_url: str, representation_id: str, template: str, number: int | None = None) -> str:
    rendered = template.replace("$RepresentationID$", representation_id)
    if number is not None:
        rendered = _replace_number_template(rendered, number)
    return urljoin(base_url, rendered)


def download_with_retries(session: requests.Session, url: str, retries: int = MAX_DOWNLOAD_RETRIES) -> bytes:
    last_error: Exception | None = None
    for attempt in range(retries):
        try:
            response = session.get(
                url,
                timeout=60,
                headers={
                    "Origin": "https://static.crunchyroll.com",
                    "Referer": "https://static.crunchyroll.com/",
                    "User-Agent": USER_AGENT,
                },
            )
            response.raise_for_status()
            return response.content
        except Exception as exc:  # noqa: PERF203
            last_error = exc
            if attempt + 1 < retries:
                # small linear backoff keeps retries responsive for bot users
                time.sleep((attempt + 1) * 1.5)
    raise RuntimeError(f"Failed to download segment after {retries} retries: {url}. Error: {last_error}")


def download_representation(session: requests.Session, representation: Representation, output_path: Path) -> None:
    init_url = build_segment_url(
        base_url=representation.base_url,
        representation_id=representation.representation_id,
        template=representation.initialization,
    )
    with output_path.open("wb") as encrypted_file:
        encrypted_file.write(download_with_retries(session, init_url))
        total = len(representation.timeline_numbers)
        for idx, number in enumerate(representation.timeline_numbers, start=1):
            seg_url = build_segment_url(
                base_url=representation.base_url,
                representation_id=representation.representation_id,
                template=representation.media,
                number=number,
            )
            encrypted_file.write(download_with_retries(session, seg_url))
            if idx % 25 == 0 or idx == total:
                print(f"[download] {output_path.name}: {idx}/{total} segments")


def decrypt_mp4(encrypted_file: Path, decrypted_file: Path, keys: dict[str, str]) -> None:
    if shutil.which("mp4decrypt") is None:
        raise RuntimeError("mp4decrypt is not installed. Install Bento4 tools and make mp4decrypt available in PATH.")

    cmd = ["mp4decrypt"]
    for kid, key in keys.items():
        cmd.extend(["--key", f"{kid}:{key}"])
    cmd.extend([str(encrypted_file), str(decrypted_file)])
    subprocess.run(cmd, check=True)


def merge_tracks(video_file: Path, audio_file: Path, output_file: Path, subtitle_file: Path | None = None) -> None:
    if shutil.which("ffmpeg") is None:
        raise RuntimeError("ffmpeg is not installed or unavailable in PATH.")

    cmd = [
        "ffmpeg",
        "-y",
        "-i",
        str(video_file),
        "-i",
        str(audio_file),
    ]
    if subtitle_file is not None and subtitle_file.exists():
        cmd.extend(["-i", str(subtitle_file), "-c:s", "copy"])
    cmd.extend(["-c:v", "copy", "-c:a", "copy", str(output_file)])
    subprocess.run(cmd, check=True)


def pick_subtitle_url(playback: dict[str, Any], locale: str) -> str | None:
    subtitles = playback.get("subtitles", {})
    entry = subtitles.get(locale)
    if isinstance(entry, dict):
        return entry.get("url")
    return None


def download_subtitle(session: requests.Session, subtitle_url: str, output_path: Path) -> None:
    response = session.get(subtitle_url, timeout=60, headers={"User-Agent": USER_AGENT})
    response.raise_for_status()
    output_path.write_bytes(response.content)


def resolve_audio_content_id(cr: CrunchyrollClient, content_id: str, requested_audio_locale: str) -> tuple[str, dict[str, Any]]:
    info = cr.get_episode_info(content_id)
    metadata = info.get("episode_metadata", {})
    if metadata.get("audio_locale") == requested_audio_locale:
        return content_id, info

    versions = metadata.get("versions") or []
    for version in versions:
        if version.get("audio_locale") == requested_audio_locale and version.get("guid"):
            new_content_id = version["guid"]
            return new_content_id, cr.get_episode_info(new_content_id)

    raise RuntimeError(
        f"Requested audio locale '{requested_audio_locale}' is unavailable for this episode."
    )


def build_output_filename(episode_info: dict[str, Any], quality: str) -> str:
    metadata = episode_info.get("episode_metadata", {})
    title = sanitize_filename(metadata.get("series_title", "Crunchyroll"))
    season = int(metadata.get("season_number", 0))
    episode = int(metadata.get("episode_number", 0))
    return f"{title} S{season:02d}E{episode:02d} [{quality}].mkv"


def download_decrypt_episode(
    watch_url: str,
    quality: str,
    audio_locale: str,
    subtitles_locale: str,
) -> tuple[Path, str]:
    etp_rt = parse_etp_rt(COOKIE_FILE)
    crunchyroll = CrunchyrollClient(etp_rt)

    original_content_id = parse_watch_content_id(watch_url)
    content_id, episode_info = resolve_audio_content_id(crunchyroll, original_content_id, audio_locale)
    playback = crunchyroll.get_playback(content_id)

    manifest_url = playback.get("url")
    stream_token = playback.get("token")
    if not manifest_url or not stream_token:
        raise RuntimeError("Playback response is missing manifest URL or stream token.")

    series_dir_name = sanitize_filename(
        episode_info.get("episode_metadata", {}).get("series_title", "Crunchyroll")
    )
    out_dir = DOWNLOAD_ROOT / series_dir_name
    out_dir.mkdir(parents=True, exist_ok=True)
    output_file = out_dir / build_output_filename(episode_info, quality)
    if output_file.exists():
        return output_file, f"Already downloaded: {output_file.name}"

    video_repr, audio_repr = parse_mpd_for_streams(manifest_url, crunchyroll, quality)
    pssh = video_repr.pssh_b64 or audio_repr.pssh_b64
    if not pssh:
        raise RuntimeError("PSSH not found in MPD manifest.")

    keys = get_widevine_keys(
        pssh_b64=pssh,
        content_id=content_id,
        video_token=stream_token,
        crunchyroll=crunchyroll,
        device_path=WIDEVINE_DEVICE,
    )

    with tempfile.TemporaryDirectory(prefix="crbot-") as tmp:
        tmp_path = Path(tmp)
        video_enc = tmp_path / "video_encrypted.mp4"
        audio_enc = tmp_path / "audio_encrypted.m4a"
        video_dec = tmp_path / "video_decrypted.mp4"
        audio_dec = tmp_path / "audio_decrypted.m4a"
        subtitle_file = tmp_path / "subs.ass"

        session = requests.Session()
        download_representation(session, video_repr, video_enc)
        download_representation(session, audio_repr, audio_enc)

        decrypt_mp4(video_enc, video_dec, keys)
        decrypt_mp4(audio_enc, audio_dec, keys)

        subs_url = pick_subtitle_url(playback, subtitles_locale)
        include_subs = False
        if subs_url:
            download_subtitle(session, subs_url, subtitle_file)
            include_subs = True

        merge_tracks(video_dec, audio_dec, output_file, subtitle_file if include_subs else None)

    crunchyroll.release_stream(content_id=content_id, stream_token=stream_token)
    msg = (
        f"Downloaded and decrypted: {output_file.name}\n"
        f"Audio: {audio_locale}, Subs: {subtitles_locale}, Quality: {quality}"
    )
    return output_file, msg


def get_required_env(name: str) -> str:
    value = os.getenv(name, "").strip()
    if not value:
        raise RuntimeError(f"Environment variable {name} is required.")
    return value


def create_bot_client() -> Client:
    return Client(
        "cr-widevine-bot",
        api_id=int(get_required_env("API_ID")),
        api_hash=get_required_env("API_HASH"),
        bot_token=get_required_env("BOT_TOKEN"),
    )


app = create_bot_client()


@app.on_message(filters.command("start"))
async def start_handler(_: Client, message: Message) -> None:
    await message.reply_text(
        "Send:\n"
        "`/download <crunchyroll_watch_url> [quality] [audio_locale] [subs_locale]`\n\n"
        "Example:\n"
        "`/download https://www.crunchyroll.com/watch/GEXH3W5W7/example-title 1080p ja-JP en-US`",
        quote=True,
    )


@app.on_message(filters.command("download"))
async def download_handler(_: Client, message: Message) -> None:
    if not message.text:
        return
    parts = message.text.split()
    if len(parts) < 2:
        await message.reply_text(
            "Usage: /download <watch_url> [quality] [audio_locale] [subs_locale]",
            quote=True,
        )
        return

    watch_url = parts[1].strip()
    quality = parts[2].strip() if len(parts) > 2 else DEFAULT_VIDEO_QUALITY
    audio_locale = parts[3].strip() if len(parts) > 3 else DEFAULT_AUDIO_LOCALE
    subs_locale = parts[4].strip() if len(parts) > 4 else DEFAULT_SUBS_LOCALE

    status = await message.reply_text("Starting download/decrypt pipeline...", quote=True)

    try:
        output_file, done_msg = await asyncio.to_thread(
            download_decrypt_episode,
            watch_url,
            quality,
            audio_locale,
            subs_locale,
        )
        await status.edit_text("Uploading to Telegram...")
        await message.reply_document(
            str(output_file),
            caption=done_msg,
            quote=True,
        )
        await status.edit_text("Completed.")
    except Exception as exc:
        await status.edit_text(f"Failed: {exc}")


if __name__ == "__main__":
    DOWNLOAD_ROOT.mkdir(parents=True, exist_ok=True)
    app.run()
