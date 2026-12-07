import os
import httpx

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()


async def _post_telegram(text: str) -> None:
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        return

    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    payload = {
        "chat_id": TELEGRAM_CHAT_ID,
        "text": text,
        "parse_mode": "Markdown",
    }

    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.post(url, json=payload)
            resp.raise_for_status()
    except Exception as exc:
        print(f"[Telegram Notification Error] {exc}")


async def send_telegram_progress(
    playlist: str,
    card: str,
    percent: int,
    current: int,
    total: int,
    converted: int = 0,
    skipped: int = 0,
    failed: int = 0,
) -> None:
    text = (
        f"⏳ *Sync Progress: {percent}%* ({current}/{total})\n"
        f"• *Playlist:* `{playlist}`\n"
        f"• *SD Card:* `{card}`\n"
        f"• *Converted/Copied:* {converted} | *Skipped:* {skipped} | *Failed:* {failed}"
    )
    await _post_telegram(text)


async def send_telegram_notification(
    playlist: str,
    card: str,
    success: bool,
    converted: int = 0,
    skipped: int = 0,
    pruned: int = 0,
    failed: int = 0,
    m3u_files: list[str] | None = None,
    error_msg: str = "",
) -> None:
    if success:
        playlists_str = ", ".join(m3u_files) if m3u_files else "None"
        text = (
            f"✅ *Playlist Sync Complete*\n"
            f"• *Playlist:* `{playlist}`\n"
            f"• *SD Card:* `{card}`\n"
            f"• *Converted/Copied:* {converted}\n"
            f"• *Skipped:* {skipped}\n"
            f"• *Pruned:* {pruned}\n"
            f"• *Failed tracks:* {failed}\n"
            f"• *.m3u files:* `{playlists_str}`"
        )
    else:
        text = (
            f"❌ *Playlist Sync Failed*\n"
            f"• *Playlist:* `{playlist}`\n"
            f"• *SD Card:* `{card}`\n"
            f"• *Error:* `{error_msg}`"
        )

    await _post_telegram(text)
