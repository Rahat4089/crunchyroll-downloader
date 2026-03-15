# Crunchyroll Pyrofork Bot

Python Pyrofork Telegram bot that:

1. reads your Crunchyroll `etp_rt` token from `cookies.txt`,
2. uses `widevine/device.wvd` to request Widevine content keys,
3. downloads encrypted DASH streams,
4. decrypts them,
5. uploads the final MKV file back to the Telegram user.

## Requirements

- Python 3.11+
- [ffmpeg](https://ffmpeg.org/)
- `mp4decrypt` (Bento4 CLI)
- Crunchyroll account cookie (`etp_rt`) in `cookies.txt`
- Widevine device file in `widevine/device.wvd`

## Install

```bash
pip install -r requirements.txt
```

## Environment Variables

Set these before running:

- `API_ID` - Telegram API ID
- `API_HASH` - Telegram API hash
- `BOT_TOKEN` - Telegram bot token

Optional:

- `COOKIE_FILE` (default: `cookies.txt`)
- `WIDEVINE_DEVICE` (default: `widevine/device.wvd`)
- `DOWNLOAD_ROOT` (default: `downloads`)
- `DEFAULT_VIDEO_QUALITY` (default: `1080p`)
- `DEFAULT_AUDIO_LOCALE` (default: `ja-JP`)
- `DEFAULT_SUBS_LOCALE` (default: `en-US`)

## cookies.txt format

Supported:

1. Netscape format (recommended)
2. raw cookie string containing `etp_rt=...`

Example Netscape line:

```text
.crunchyroll.com	TRUE	/	TRUE	0	etp_rt	your_cookie_value_here
```

## Run

```bash
python bot.py
```

## Bot command

```text
/download <watch_url> [quality] [audio_locale] [subs_locale]
```

Example:

```text
/download https://www.crunchyroll.com/watch/GEXH3W5W7/example-title 1080p ja-JP en-US
```
