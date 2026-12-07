import os
import json
import glob
import shutil
import asyncio
from pathlib import Path
from typing import List
from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse, StreamingResponse
from pydantic import BaseModel
import mutagen
import re
import hashlib
import secrets
import urllib.parse
import httpx
from notifier import send_telegram_notification, send_telegram_progress



app = FastAPI(title="SD Playlist Sync")

MUSIC_DIR = "/music"
SDCARD_BASE = "/sdcard"
PLAYLISTS_DIR = "/playlists"
MEDIA_EXTS = {".mp3", ".flac", ".wav", ".ogg", ".m4a", ".aac", ".wma", ".opus"}
NAVIDROME_URL = os.getenv("NAVIDROME_URL", "").rstrip("/")
NAVIDROME_USER = os.getenv("NAVIDROME_USER", "")
NAVIDROME_PASS = os.getenv("NAVIDROME_PASS", "")



os.makedirs(PLAYLISTS_DIR, exist_ok=True)


class PlaylistPayload(BaseModel):
    tracks: List[str]


def navidrome_params(extra: dict = None) -> dict:
    salt = secrets.token_hex(6)
    token = hashlib.md5(f"{NAVIDROME_PASS}{salt}".encode("utf-8")).hexdigest()
    params = {
        "u": NAVIDROME_USER,
        "t": token,
        "s": salt,
        "v": "1.16.1",
        "c": "sd-playlist-sync",
        "f": "json",
    }
    if extra:
        params.update(extra)
    return params

async def scan_navidrome_library() -> List[dict]:
    if not NAVIDROME_URL or not NAVIDROME_USER:
        raise HTTPException(status_code=400, detail="Navidrome URL/credentials not configured")

    tracks = []
    offset = 0
    batch_size = 500

    async with httpx.AsyncClient(timeout=30.0) as client:
        while True:
            resp = await client.get(
                f"{NAVIDROME_URL}/rest/search3.view",
                params=navidrome_params({
                    "query": "",
                    "artistCount": 0,
                    "albumCount": 0,
                    "songCount": batch_size,
                    "songOffset": offset,
                }),
            )
            resp.raise_for_status()
            sub = resp.json().get("subsonic-response", {})
            if sub.get("status") != "ok":
                err = sub.get("error", {}).get("message", "Navidrome auth/API error")
                raise HTTPException(status_code=502, detail=err)

            songs = sub.get("searchResult3", {}).get("song", [])
            if not songs:
                break

            for s in songs:
                # Prefix path with "navidrome:" so sync knows to stream from Navidrome
                suffix = s.get("suffix", "flac")
                tracks.append({
                    "path": f"navidrome:{s['id']}.{suffix}",
                    "title": s.get("title", "Unknown Title"),
                    "artist": s.get("artist", "Unknown Artist"),
                    "album": s.get("album", "Unknown Album"),
                    "genre": s.get("genre", "Unknown Genre"),
                    "duration": int(s.get("duration", 0)),
                })

            if len(songs) < batch_size:
                break
            offset += batch_size

    tracks.sort(key=lambda x: (x["artist"].lower(), x["album"].lower(), x["title"].lower()))
    return tracks

async def get_navidrome_playlists() -> List[dict]:
    if not NAVIDROME_URL or not NAVIDROME_USER:
        return []
    async with httpx.AsyncClient(timeout=15.0) as client:
        resp = await client.get(
            f"{NAVIDROME_URL}/rest/getPlaylists.view",
            params=navidrome_params(),
        )
        resp.raise_for_status()
        sub = resp.json().get("subsonic-response", {})
        if sub.get("status") != "ok":
            return []
        raw_pls = sub.get("playlists", {}).get("playlist", [])
        return [
            {
                "id": p["id"],
                "name": p.get("name", p["id"]),
                "songCount": p.get("songCount", 0),
            }
            for p in raw_pls
        ]



def sanitize_filename(name: str) -> str:
    # Replace characters illegal on Windows / FAT32 / exFAT SD cards
    cleaned = re.sub(r'[\\/*?:"<>|]', "_", name).strip().strip(".")
    return cleaned or "Untitled"


def extract_metadata(filepath: str, rel_path: str) -> dict:
    meta = {
        "path": rel_path,
        "title": Path(filepath).stem,
        "artist": "Unknown Artist",
        "album": "Unknown Album",
        "genre": "Unknown Genre",
        "duration": 0,
    }
    try:
        audio = mutagen.File(filepath, easy=True)
        if audio:
            if "title" in audio and audio["title"]:
                meta["title"] = audio["title"][0]
            if "artist" in audio and audio["artist"]:
                meta["artist"] = audio["artist"][0]
            if "album" in audio and audio["album"]:
                meta["album"] = audio["album"][0]
            if "genre" in audio and audio["genre"]:
                meta["genre"] = audio["genre"][0]
            if hasattr(audio, "info") and hasattr(audio.info, "length"):
                meta["duration"] = int(audio.info.length)
    except Exception:
        pass
    return meta


def scan_library() -> List[dict]:
    tracks = []
    if not os.path.exists(MUSIC_DIR):
        return tracks
    for root, _, files in os.walk(MUSIC_DIR):
        for f in files:
            if Path(f).suffix.lower() in MEDIA_EXTS:
                full_path = os.path.join(root, f)
                rel_path = os.path.relpath(full_path, MUSIC_DIR)
                tracks.append(extract_metadata(full_path, rel_path))
    tracks.sort(key=lambda x: x["path"].lower())
    return tracks


def get_mounted_cards() -> List[str]:
    if not os.path.exists(SDCARD_BASE):
        return []
    return sorted([
        d for d in os.listdir(SDCARD_BASE)
        if os.path.isdir(os.path.join(SDCARD_BASE, d))
    ])


def write_windows_playlists(
    m3u_dir: str,
    playlist_name: str,
    music_folder_name: str,
    filenames: List[str],
    split_playlists: bool = True,
    relative_paths: bool = False
) -> List[str]:
    for old_file in glob.glob(os.path.join(m3u_dir, f"{playlist_name}*.m3u")):
        os.remove(old_file)

    filenames = sorted(filenames, key=lambda s: s.lower())
    total = len(filenames)
    if total == 0:
        return []

    def format_entry(name: str) -> bytes:
        if relative_paths:
            return f"../{music_folder_name}/{name}\r\n".encode("utf-8")
        return f"D:\\{music_folder_name}\\{name}\r\n".encode("utf-8")

    created = []
    if not split_playlists or total <= 500:
        out_name = f"{playlist_name}.m3u"
        out_path = os.path.join(m3u_dir, out_name)
        with open(out_path, "wb") as f:
            f.write(b"#EXTM3U\r\n")
            for name in filenames:
                f.write(format_entry(name))
        created.append(out_name)
    else:
        for i in range(0, total, 500):
            part = (i // 500) + 1
            chunk = filenames[i:i + 500]
            out_name = f"{playlist_name}_{part}.m3u"
            out_path = os.path.join(m3u_dir, out_name)
            with open(out_path, "wb") as f:
                f.write(b"#EXTM3U\r\n")
                for name in chunk:
                    f.write(format_entry(name))
            created.append(out_name)
    return created




@app.get("/", response_class=HTMLResponse)
async def serve_ui():
    return HTMLResponse(content=HTML_UI, headers={"Cache-Control": "no-store"})


@app.get("/api/init")
async def api_init(source: str = "local"):
    playlists = [
        Path(f).stem for f in sorted(os.listdir(PLAYLISTS_DIR))
        if f.endswith(".json")
    ]
    if source == "navidrome":
        tracks = await scan_navidrome_library()
        nd_playlists = await get_navidrome_playlists()
    else:
        tracks = await asyncio.to_thread(scan_library)
        nd_playlists = []

    return {
        "tracks": tracks,
        "playlists": playlists,
        "navidrome_playlists": nd_playlists,
        "cards": get_mounted_cards(),
    }


@app.get("/api/navidrome/playlist/{playlist_id}")
async def get_navidrome_playlist_tracks(playlist_id: str):
    if not NAVIDROME_URL or not NAVIDROME_USER:
        raise HTTPException(status_code=400, detail="Navidrome not configured")

    async with httpx.AsyncClient(timeout=20.0) as client:
        resp = await client.get(
            f"{NAVIDROME_URL}/rest/getPlaylist.view",
            params=navidrome_params({"id": playlist_id}),
        )
        resp.raise_for_status()
        sub = resp.json().get("subsonic-response", {})
        if sub.get("status") != "ok":
            err = sub.get("error", {}).get("message", "Failed to load Navidrome playlist")
            raise HTTPException(status_code=502, detail=err)

        entries = sub.get("playlist", {}).get("entry", [])
        tracks = []
        for s in entries:
            suffix = s.get("suffix", "flac")
            tracks.append({
                "path": f"navidrome:{s['id']}.{suffix}",
                "title": s.get("title", "Unknown Title"),
                "artist": s.get("artist", "Unknown Artist"),
                "album": s.get("album", "Unknown Album"),
                "genre": s.get("genre", "Unknown Genre"),
                "duration": int(s.get("duration", 0)),
            })
        return {"id": playlist_id, "tracks": tracks}


@app.get("/api/playlist/{name}")
async def get_playlist(name: str):
    path = os.path.join(PLAYLISTS_DIR, f"{name}.json")
    if not os.path.exists(path):
        return {"name": name, "tracks": []}
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


@app.post("/api/playlist/{name}")
async def save_playlist(name: str, payload: PlaylistPayload):
    safe_name = "".join(c for c in name if c.isalnum() or c in " _-").strip()
    if not safe_name:
        raise HTTPException(status_code=400, detail="Invalid playlist name")
    path = os.path.join(PLAYLISTS_DIR, f"{safe_name}.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump({"name": safe_name, "tracks": payload.tracks}, f, indent=2)
    return {"status": "saved", "name": safe_name}

@app.delete("/api/playlist/{name}")
async def delete_playlist(name: str):
    safe_name = "".join(c for c in name if c.isalnum() or c in " _-").strip()
    if not safe_name:
        raise HTTPException(status_code=400, detail="Invalid playlist name")
    path = os.path.join(PLAYLISTS_DIR, f"{safe_name}.json")
    if os.path.exists(path):
        os.remove(path)
    return {"status": "deleted", "name": safe_name}

CARD_CONFIG_FILE = ".playlist-sync.json"


@app.get("/api/card/{card}/config")
async def get_card_config(card: str):
    card_root = os.path.join(SDCARD_BASE, card)
    if not os.path.isdir(card_root):
        raise HTTPException(status_code=404, detail="SD card not found")
    cfg_path = os.path.join(card_root, CARD_CONFIG_FILE)
    if not os.path.exists(cfg_path):
        return {}
    try:
        with open(cfg_path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


@app.get("/api/sync/review")
async def sync_review(
    playlist: str,
    card: str,
    format: str = "aac",
    prune: bool = False,
    split_playlists: bool = True,
    shared_music: bool = False
):
    pl_path = os.path.join(PLAYLISTS_DIR, f"{playlist}.json")
    card_root = os.path.join(SDCARD_BASE, card)

    if not os.path.exists(pl_path) or not os.path.isdir(card_root):
        raise HTTPException(status_code=404, detail="Playlist or SD card not found")

    with open(pl_path, "r", encoding="utf-8") as f:
        tracks = json.load(f).get("tracks", [])

    dest_folder = os.path.join(card_root, "music" if shared_music else playlist)
    m3u_folder = os.path.join(card_root, "playlist")

    # Batch-fetch Navidrome song titles if any Navidrome tracks exist
    nd_songs = {}
    if any(t.startswith("navidrome:") for t in tracks) and NAVIDROME_URL and NAVIDROME_USER:
        try:
            for item in await scan_navidrome_library():
                nd_songs[item["path"]] = item["title"]
        except Exception:
            pass

    target_filenames = []
    to_convert = 0
    to_skip = 0
    missing = 0

    for rel_track in tracks:
        is_navidrome = rel_track.startswith("navidrome:")
        if is_navidrome:
            raw_id_ext = rel_track.split(":", 1)[1]
            song_id = Path(raw_id_ext).stem
            src_ext = Path(raw_id_ext).suffix.lower() or ".flac"
            title = nd_songs.get(rel_track)
            if not title:
                async with httpx.AsyncClient(timeout=15.0) as client:
                    r = await client.get(
                        f"{NAVIDROME_URL}/rest/getSong.view",
                        params=navidrome_params({"id": song_id}),
                    )
                    title = r.json().get("subsonic-response", {}).get("song", {}).get("title", song_id)
            safe_title = sanitize_filename(title)
            ext_map = {"aac": ".m4a", "mp3": ".mp3", "flac": ".flac"}
            out_filename = f"{safe_title}{src_ext}" if format == "copy" else f"{safe_title}{ext_map.get(format, '.mp3')}"
        else:
            src_file = os.path.join(MUSIC_DIR, rel_track)
            if not os.path.exists(src_file):
                missing += 1
                continue
            meta = await asyncio.to_thread(extract_metadata, src_file, rel_track)
            safe_title = sanitize_filename(meta["title"])
            if format == "copy":
                out_filename = f"{safe_title}{Path(src_file).suffix.lower()}"
            else:
                ext_map = {"aac": ".m4a", "mp3": ".mp3", "flac": ".flac"}
                out_filename = f"{safe_title}{ext_map.get(format, '.mp3')}"

        target_filenames.append(out_filename)
        if os.path.exists(os.path.join(dest_folder, out_filename)):
            to_skip += 1
        else:
            to_convert += 1

    to_prune = []
    if prune and os.path.isdir(dest_folder):
        keep_set = set(target_filenames)
        for existing in sorted(os.listdir(dest_folder)):
            existing_path = os.path.join(dest_folder, existing)
            if os.path.isfile(existing_path) and (
                existing.startswith(".tmp_") or (Path(existing).suffix.lower() in MEDIA_EXTS and existing not in keep_set)
            ):
                to_prune.append(existing)

    total_m3u = len(target_filenames)
    if total_m3u == 0:
        m3u_files = []
    elif not split_playlists or total_m3u <= 500:
        m3u_files = [f"{playlist}.m3u"]
    else:
        parts = (total_m3u + 499) // 500
        m3u_files = [f"{playlist}_{i}.m3u" for i in range(1, parts + 1)]

    return {
        "to_convert": to_convert,
        "to_skip": to_skip,
        "missing": missing,
        "to_prune": len(to_prune),
        "prune_files": to_prune,
        "m3u_files": m3u_files,
        "dest_folder": dest_folder,
        "m3u_folder": m3u_folder,
    }
ACTIVE_SYNC = {
    "cancelled": False,
    "proc": None,
}


@app.post("/api/sync/cancel")
async def cancel_sync():
    ACTIVE_SYNC["cancelled"] = True
    proc = ACTIVE_SYNC.get("proc")
    if proc and proc.returncode is None:
        try:
            proc.kill()
        except Exception:
            pass
    return {"status": "cancelling"}


@app.get("/api/sync/stream")
async def sync_stream(
    playlist: str,
    card: str,
    format: str = "aac",
    bitrate: str = "320k",
    sample_rate: str = "44100",
    prune: bool = False,
    split_playlists: bool = True,
    shared_music: bool = False,
    relative_paths: bool = False
):
    pl_path = os.path.join(PLAYLISTS_DIR, f"{playlist}.json")
    card_root = os.path.join(SDCARD_BASE, card)

    if not os.path.exists(pl_path) or not os.path.isdir(card_root):
        raise HTTPException(status_code=404, detail="Playlist or SD card not found")

    with open(pl_path, "r", encoding="utf-8") as f:
        tracks = json.load(f).get("tracks", [])

    async def event_generator():
        def sse(payload: dict) -> str:
            return f"data: {json.dumps(payload)}\n\n"

        converted = 0
        skipped = 0
        pruned = 0
        failed = 0
        m3us = []

        try:
            m3u_folder = os.path.join(card_root, "playlist")
            if shared_music:
                music_folder_name = "music"
                dest_folder = os.path.join(card_root, "music")
            else:
                music_folder_name = playlist
                dest_folder = os.path.join(card_root, playlist)

            os.makedirs(dest_folder, exist_ok=True)
            os.makedirs(m3u_folder, exist_ok=True)
            cfg_path = os.path.join(card_root, CARD_CONFIG_FILE)
            with open(cfg_path, "w", encoding="utf-8") as cf:
                json.dump({
                    "format": format,
                    "bitrate": bitrate,
                    "sample_rate": sample_rate,
                    "prune": prune,
                    "split_playlists": split_playlists,
                    "shared_music": shared_music,
                    "relative_paths": relative_paths,
                }, cf, indent=2)
           

            total = len(tracks)
            synced_filenames = []
            last_milestone = 0
            ACTIVE_SYNC["cancelled"] = False
            ACTIVE_SYNC["proc"] = None
            yield sse({"type": "start", "total": total, "message": f"Starting sync of {total} tracks to {card}..."})

            for idx, rel_track in enumerate(tracks, start=1):
                if ACTIVE_SYNC["cancelled"]:
                    break                
                is_navidrome = rel_track.startswith("navidrome:")

                if is_navidrome:
                    raw_id_ext = rel_track.split(":", 1)[1]
                    song_id = Path(raw_id_ext).stem
                    src_ext = Path(raw_id_ext).suffix.lower() or ".flac"
                    async with httpx.AsyncClient(timeout=15.0) as client:
                        r = await client.get(
                            f"{NAVIDROME_URL}/rest/getSong.view",
                            params=navidrome_params({"id": song_id}),
                        )
                        song_data = r.json().get("subsonic-response", {}).get("song", {})
                    meta = {
                        "title": song_data.get("title", song_id),
                        "artist": song_data.get("artist", "Unknown Artist"),
                        "album": song_data.get("album", "Unknown Album"),
                        "genre": song_data.get("genre", "Unknown Genre"),
                    }
                    base_stem = sanitize_filename(meta["title"])
                    stream_qs = urllib.parse.urlencode(navidrome_params({"id": song_id, "format": "raw"}))
                    src_input = f"{NAVIDROME_URL}/rest/stream.view?{stream_qs}"
                else:
                    src_file = os.path.join(MUSIC_DIR, rel_track)
                    if not os.path.exists(src_file):
                        failed += 1
                        yield sse({"type": "progress", "current": idx, "total": total, "message": f"Missing: {rel_track}"})
                        continue
                    meta = await asyncio.to_thread(extract_metadata, src_file, rel_track)
                    base_stem = sanitize_filename(meta["title"])
                    src_ext = Path(src_file).suffix.lower()
                    src_input = src_file

                if format == "copy":
                    out_filename = f"{base_stem}{src_ext}"
                    out_file = os.path.join(dest_folder, out_filename)
                    if os.path.exists(out_file):
                        skipped += 1
                        yield sse({"type": "progress", "current": idx, "total": total, "message": f"[{idx}/{total}] Skipped: {out_filename}"})
                    else:
                        if is_navidrome:
                            async with httpx.AsyncClient(timeout=60.0) as client:
                                async with client.stream("GET", src_input) as resp:
                                    resp.raise_for_status()
                                    with open(out_file, "wb") as f:
                                        async for chunk in resp.aiter_bytes():
                                            f.write(chunk)
                        else:
                            await asyncio.to_thread(shutil.copy2, src_file, out_file)
                        converted += 1
                        yield sse({"type": "progress", "current": idx, "total": total, "message": f"[{idx}/{total}] Copied: {out_filename}"})
                else:
                    safe_title = sanitize_filename(meta["title"])
                    ext_map = {"aac": ".m4a", "mp3": ".mp3", "flac": ".flac"}
                    out_ext = ext_map.get(format, ".mp3")
                    out_filename = f"{safe_title}{out_ext}"
                    out_file = os.path.join(dest_folder, out_filename)
                    temp_file = os.path.join(dest_folder, f".tmp_{safe_title}{out_ext}")

                    if os.path.exists(out_file):
                        skipped += 1
                        yield sse({"type": "progress", "current": idx, "total": total, "message": f"[{idx}/{total}] Skipped: {out_filename}"})
                    else:
                        yield sse({"type": "progress", "current": idx, "total": total, "message": f"[{idx}/{total}] Converting: {out_filename}..."})
                        if format == "flac":
                            cmd = [
                                "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
                                "-i", src_input,
                                "-map", "0",
                                "-map_metadata", "0",
                                "-c:a", "flac",
                                "-c:v", "copy",
                                temp_file,
                            ]
                        else:
                            cmd = [
                                "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
                                "-i", src_input, "-vn", "-map_metadata", "-1",
                            ]
                            if format == "aac":
                                cmd += ["-c:a", "aac", "-profile:a", "aac_low", "-ar", sample_rate, "-b:a", bitrate, "-movflags", "+faststart"]
                            else:
                                cmd += ["-c:a", "libmp3lame", "-ar", sample_rate, "-b:a", bitrate, "-id3v2_version", "3"]

                            cmd += [
                                "-metadata", f"title={meta['title']}",
                                "-metadata", f"artist={meta['artist']}",
                                "-metadata", f"album={meta['album']}",
                                "-metadata", f"genre={meta['genre']}",
                                temp_file,
                            ]

                        proc = await asyncio.create_subprocess_exec(
                            *cmd,
                            stdout=asyncio.subprocess.DEVNULL,
                            stderr=asyncio.subprocess.PIPE
                        )
                        ACTIVE_SYNC["proc"] = proc
                        _, stderr = await proc.communicate()
                        ACTIVE_SYNC["proc"] = None
                        if ACTIVE_SYNC["cancelled"]:
                            if os.path.exists(temp_file):
                                os.remove(temp_file)
                            break
                        if proc.returncode == 0 and os.path.exists(temp_file):
                            os.replace(temp_file, out_file)
                            converted += 1
                        else:
                            if os.path.exists(temp_file):
                                os.remove(temp_file)
                            failed += 1
                            err_msg = stderr.decode().strip() or "Unknown FFmpeg error"
                            yield sse({"type": "progress", "current": idx, "total": total, "message": f"[{idx}/{total}] Failed: {out_filename} ({err_msg})"})
                            continue

                synced_filenames.append(out_filename)

                if total > 0:
                    milestone = ((idx * 100) // total // 10) * 10
                    if 10 <= milestone < 100 and milestone > last_milestone:
                        last_milestone = milestone
                        await send_telegram_progress(
                            playlist=playlist,
                            card=card,
                            percent=milestone,
                            current=idx,
                            total=total,
                            converted=converted,
                            skipped=skipped,
                            failed=failed,
                        )

            if ACTIVE_SYNC["cancelled"]:
                await send_telegram_notification(
                    playlist=playlist,
                    card=card,
                    success=False,
                    converted=converted,
                    skipped=skipped,
                    pruned=pruned,
                    failed=failed,
                    error_msg="Cancelled by user",
                )
                yield sse({
                    "type": "done",
                    "message": f"🛑 Sync cancelled! Converted/Copied: {converted}, Skipped: {skipped}"
                })
                return

            if prune:
                keep_set = set(synced_filenames)
                for existing in os.listdir(dest_folder):
                    existing_path = os.path.join(dest_folder, existing)
                    if not os.path.isfile(existing_path):
                        continue
                    if existing.startswith(".tmp_") or (
                        Path(existing).suffix.lower() in MEDIA_EXTS and existing not in keep_set
                    ):
                        await asyncio.to_thread(os.remove, existing_path)
                        pruned += 1
                        yield sse({"type": "progress", "current": total, "total": total, "message": f"Pruned orphan: {existing}"})

            m3us = await asyncio.to_thread(
                write_windows_playlists,
                m3u_folder,
                playlist,
                music_folder_name,
                synced_filenames,
                split_playlists,
                relative_paths
            )

            await send_telegram_notification(
                playlist=playlist,
                card=card,
                success=(failed == 0),
                converted=converted,
                skipped=skipped,
                pruned=pruned,
                failed=failed,
                m3u_files=m3us,
                error_msg=f"{failed} track(s) failed during sync" if failed > 0 else "",
            )

            yield sse({
                "type": "done",
                "message": f"Done! Converted/Copied: {converted}, Skipped: {skipped}, Pruned: {pruned}, Failed: {failed}. Created: {', '.join(m3us)}"
            })

        except Exception as exc:
            await send_telegram_notification(
                playlist=playlist,
                card=card,
                success=False,
                converted=converted,
                skipped=skipped,
                pruned=pruned,
                failed=failed,
                error_msg=str(exc),
            )
            yield sse({"type": "done", "message": f"❌ Sync aborted with error: {exc}"})


    return StreamingResponse(event_generator(), media_type="text/event-stream")


HTML_UI = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<title>SD Playlist Sync</title>
<style>
  * { box-sizing: border-box; }
  body { font-family: system-ui, -apple-system, sans-serif; background: #111; color: #eee; margin: 0; padding: 20px; }
  .wrap { max-width: 900px; margin: auto; }
  .tabs { display: flex; gap: 8px; margin-bottom: 16px; }
  .tab-btn { flex: 1; background: #1c1c1e; color: #9ca3af; border: 1px solid #2c2c2e; padding: 12px; border-radius: 8px; font-size: 0.9rem; font-weight: 600; cursor: pointer; text-align: center; transition: all 0.15s; }
  .tab-btn:hover { background: #262629; color: #fff; }
  .tab-btn.active { background: #2563eb; color: #fff; border-color: #2563eb; }
  .card { background: #1c1c1e; border: 1px solid #2c2c2e; border-radius: 10px; padding: 20px; display: none; flex-direction: column; height: 80vh; }
  .card.active { display: flex; }
  h2 { margin: 0 0 12px 0; font-size: 1.1rem; border-bottom: 1px solid #2c2c2e; padding-bottom: 8px; }
  input, select, button { background: #2c2c2e; color: #fff; border: 1px solid #3a3a3c; padding: 8px 12px; border-radius: 6px; font-size: 0.85rem; }
  button { background: #2563eb; border: none; cursor: pointer; font-weight: 600; }
  button:hover { background: #1d4ed8; }
  button:disabled { background: #3a3a3c; cursor: not-allowed; }
  button.sec { background: #3a3a3c; }
  button.sec:hover { background: #48484a; }
  button.ok { background: #059669; }
  button.ok:hover { background: #047857; }
  .row { display: flex; gap: 8px; margin-bottom: 12px; }
  .list { flex: 1; overflow-y: auto; border: 1px solid #2c2c2e; border-radius: 6px; background: #141416; }
  .item { padding: 8px 12px; border-bottom: 1px solid #242426; display: flex; justify-content: space-between; align-items: center; gap: 8px; }
  .item:hover { background: #222225; }
  .meta { min-width: 0; }
  .title { font-size: 0.85rem; font-weight: 500; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .sub { font-size: 0.75rem; color: #9ca3af; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .bar-wrap { width: 100%; height: 8px; background: #2c2c2e; border-radius: 4px; overflow: hidden; margin: 12px 0; }
  .bar { height: 100%; width: 0%; background: #2563eb; transition: width 0.2s; }
  .log { flex: 1; background: #09090b; border: 1px solid #2c2c2e; border-radius: 6px; padding: 10px; font-family: monospace; font-size: 0.78rem; overflow-y: auto; white-space: pre-wrap; color: #d1d5db; }
  .nav-footer { display: flex; justify-content: space-between; align-items: center; margin-top: 14px; padding-top: 12px; border-top: 1px solid #2c2c2e; }
  .status-pill { font-size: 0.8rem; color: #9ca3af; }
</style>
</head>
<body>
<div class="wrap">
  <div class="tabs">
    <button class="tab-btn active" id="tabBtn0" onclick="switchTab(0)">1. Music Library</button>
    <button class="tab-btn" id="tabBtn1" onclick="switchTab(1)">2. Playlist Builder (0)</button>
    <button class="tab-btn" id="tabBtn2" onclick="switchTab(2)">3. SD Card & FFmpeg</button>
  </div>

  <div class="card active" id="tab0">
    <h2 id="libHeader">1. Music Library</h2>
    <div class="row">
      <label class="sub" style="align-self:center;">Library:</label>
      <select id="libSource" onchange="init()">
        <option value="local" selected>Local Library</option>
        <option value="navidrome">Navidrome</option>
      </select>
      <input id="search" list="searchHistory" placeholder="Search title, artist, genre, path..." style="flex:1" oninput="renderLibrary()" onkeydown="if(event.key==='Enter') saveSearchTerm()">
      <datalist id="searchHistory"></datalist>
      <button class="sec" onclick="addFiltered()">+ Add Filtered</button>
    </div>
    <div class="row" id="ndPlaylistRow" style="display:none;">
      <label class="sub" style="align-self:center;">Navidrome Playlist:</label>
      <select id="ndPlSelect" style="flex:1" onchange="filterByNavidromePlaylist()">
        <option value="">All Navidrome Songs</option>
      </select>
      <button class="ok" onclick="addNavidromePlaylist()">+ Add Entire Playlist</button>
    </div>
    <div class="list" id="libList"></div>
    <div class="nav-footer">
      <span class="status-pill" id="libStatus">0 tracks in current playlist</span>
      <button onclick="switchTab(1)">Continue to Playlist Builder →</button>
    </div>
  </div>

  <div class="card" id="tab1">
    <h2 id="plHeader">2. Playlist Builder (0)</h2>
    <div class="row">
      <select id="plSelect" style="flex:1" onchange="loadPlaylist()"></select>
      <button class="sec" onclick="newPlaylist()">New</button>
      <button class="ok" onclick="savePlaylist()">Save</button>
      <button class="sec" onclick="clearPlaylist()">Clear</button>
      <button style="background:#dc2626;" onclick="deletePlaylist()">Delete</button>
    </div>
    <div class="list" id="plList"></div>
    <div class="nav-footer">
      <button class="sec" onclick="switchTab(0)">← Back to Library</button>
      <button onclick="switchTab(2)">Continue to SD Sync →</button>
    </div>
  </div>

  <div class="card" id="tab2">
    <h2>3. SD Card & FFmpeg</h2>
    <div class="sub" id="syncSummary" style="margin-bottom:12px; color:#d1d5db;">Active Playlist: None (0 tracks)</div>

    <label class="sub">Target SD Card</label>
    <div class="row" style="margin-top:4px;">
      <select id="cardSelect" style="flex:1" onchange="loadCardConfig()"></select>
      <button class="sec" onclick="init()">↻</button>
    </div>

    <label class="sub">Conversion Settings</label>
    <div class="row" style="margin-top:4px;">
      <select id="fmtSelect" style="flex:1">
        <option value="mp3">MP3 (LAME)</option>
        <option value="aac" selected>AAC (.m4a)</option>
        <option value="flac">FLAC (.flac)</option>
        <option value="copy">Direct Copy</option>
      </select>
      <select id="bitSelect">
        <option value="320k">320k</option>
        <option value="256k" selected>256k</option>
        <option value="192k">192k</option>
      </select>
        <select id="rateSelect">
        <option value="44100" selected>44100 Hz</option>
        <option value="48000">48000 Hz</option>
        <option value="32000">32000 Hz</option>
      </select>
    </div>
    <label class="row" style="align-items:center; cursor:pointer; font-size:0.82rem; color:#d1d5db; margin-top:4px;">
      <input type="checkbox" id="pruneCheck"  style="width:auto; margin:0;">
       Remove files from SD folder not in playlist
    </label>
    <label class="row" style="align-items:center; cursor:pointer; font-size:0.82rem; color:#d1d5db;">
      <input type="checkbox" id="splitCheck" checked style="width:auto; margin:0;">
      Split .m3u playlists over 500 tracks (_1, _2, ...)
    </label>
    <label class="row" style="align-items:center; cursor:pointer; font-size:0.82rem; color:#d1d5db;"> 
      <input type="checkbox" id="sharedMusicCheck" style="width:auto; margin:0;">
      Put all songs in shared "music" folder (otherwise uses playlist name folder)
    </label>
    <label class="row" style="align-items:center; cursor:pointer; font-size:0.82rem; color:#d1d5db;">
      <input type="checkbox" id="relPathCheck" style="width:auto; margin:0;">
      Use relative paths in .m3u (..\music\filename)
    </label>

    <div class="row" style="margin-top:4px; margin-bottom:0;">
      <button id="reviewBtn" class="sec" onclick="reviewSync()" style="flex:1; padding:10px;">Review</button>
      <button id="syncBtn" onclick="startSync()" style="flex:2; padding:10px;">Sync & Build Windows .m3u</button>
      <button id="cancelBtn" onclick="cancelSync()" disabled style="flex:1; padding:10px; background:#dc2626;">Cancel</button>
    </div>
    <div class="bar-wrap"><div class="bar" id="progBar"></div></div>
    <div class="log" id="logBox">Ready.</div>

    <div class="nav-footer">
      <button class="sec" onclick="switchTab(1)">← Back to Playlist</button>
      <span class="status-pill">Step 3 of 3</span>
    </div>
  </div>
</div>

<script>
let library = [];
let allLibraryTracks = [];
let ndPlaylists = [];
let currentTracks = [];
let activeTab = 0;

function switchTab(idx) {
  activeTab = idx;
  for (let i = 0; i < 3; i++) {
    document.getElementById(`tab${i}`).classList.toggle("active", i === idx);
    document.getElementById(`tabBtn${i}`).classList.toggle("active", i === idx);
  }
  updateCounters();
}

function updateCounters() {
  const count = currentTracks.length;
  const plName = document.getElementById("plSelect").value || "Unsaved";
  document.getElementById("plHeader").textContent = `2. Playlist Builder (${count})`;
  document.getElementById("tabBtn1").textContent = `2. Playlist Builder (${count})`;
  document.getElementById("libStatus").textContent = `${count} track(s) in "${plName}"`;
  document.getElementById("syncSummary").textContent = `Ready to sync "${plName}" (${count} tracks)`;
}

const SEARCH_HISTORY_KEY = "sd_sync_search_history";

function loadSearchHistory() {
  const saved = JSON.parse(localStorage.getItem(SEARCH_HISTORY_KEY) || "[]");
  document.getElementById("searchHistory").innerHTML = saved
    .map(term => `<option value="${term.replace(/"/g, "&quot;")}">`)
    .join("");
}

function saveSearchTerm() {
  const term = document.getElementById("search").value.trim();
  if (!term) return;
  let saved = JSON.parse(localStorage.getItem(SEARCH_HISTORY_KEY) || "[]");
  // Remove duplicate (case-insensitive) and move latest term to the top (max 30 items)
  saved = [term, ...saved.filter(s => s.toLowerCase() !== term.toLowerCase())].slice(0, 30);
  localStorage.setItem(SEARCH_HISTORY_KEY, JSON.stringify(saved));
  loadSearchHistory();
}


function fmtTime(s) {
  if (!s) return "--:--";
  return Math.floor(s / 60) + ":" + String(s % 60).padStart(2, "0");
}

function log(msg) {
  const box = document.getElementById("logBox");
  box.textContent += "\\n" + msg;
  box.scrollTop = box.scrollHeight;
}

async function loadCardConfig() {
  const card = document.getElementById("cardSelect").value;
  if (!card) return;
  const res = await fetch(`/api/card/${encodeURIComponent(card)}/config`);
  if (!res.ok) return;
  const cfg = await res.json();
  if (!Object.keys(cfg).length) return;

  if (cfg.format) document.getElementById("fmtSelect").value = cfg.format;
  if (cfg.bitrate) document.getElementById("bitSelect").value = cfg.bitrate;
  if (cfg.sample_rate) document.getElementById("rateSelect").value = cfg.sample_rate;
  if (typeof cfg.prune === "boolean") document.getElementById("pruneCheck").checked = cfg.prune;
  if (typeof cfg.split_playlists === "boolean") document.getElementById("splitCheck").checked = cfg.split_playlists;
  if (typeof cfg.shared_music === "boolean") document.getElementById("sharedMusicCheck").checked = cfg.shared_music;
  if (typeof cfg.relative_paths === "boolean") document.getElementById("relPathCheck").checked = cfg.relative_paths;
  log(`Loaded saved settings for "${card}".`);
}


async function init() {
  loadSearchHistory();
  const source = document.getElementById("libSource").value;
  document.getElementById("libHeader").textContent = `1. Music Library (Loading...)`;

  const res = await fetch(`/api/init?source=${encodeURIComponent(source)}`);
  if (!res.ok) {
    const err = await res.json().catch(() => ({ detail: "Failed to load library" }));
    document.getElementById("libHeader").textContent = `1. Music Library (Error)`;
    return alert(err.detail);
  }
  const data = await res.json();
  allLibraryTracks = data.tracks;
  library = data.tracks;
  ndPlaylists = data.navidrome_playlists || [];

  const ndRow = document.getElementById("ndPlaylistRow");
  const ndSel = document.getElementById("ndPlSelect");
  if (source === "navidrome") {
    ndRow.style.display = "flex";
    ndSel.innerHTML = `<option value="">All Navidrome Songs (${allLibraryTracks.length})</option>` +
      ndPlaylists.map(p => `<option value="${p.id}">${p.name} (${p.songCount})</option>`).join("");
  } else {
    ndRow.style.display = "none";
    ndSel.innerHTML = "";
  }
  document.getElementById("libHeader").textContent = `1. Music Library (${library.length})`;


  const plSel = document.getElementById("plSelect");
  const prev = plSel.value;
  plSel.innerHTML = data.playlists.map(p => `<option value="${p}">${p}</option>`).join("");
  if (prev && data.playlists.includes(prev)) plSel.value = prev;

  const cardSel = document.getElementById("cardSelect");
  cardSel.innerHTML = data.cards.length
    ? data.cards.map(c => `<option value="${c}">${c}</option>`).join("")
    : `<option value="">No SD card mounted</option>`;
  await loadCardConfig();

  renderLibrary();
  if (plSel.value) await loadPlaylist();
  updateCounters();
}


function renderLibrary() {
  const q = document.getElementById("search").value.toLowerCase();
  const filtered = library.filter(t =>
    t.path.toLowerCase().includes(q) ||
    t.artist.toLowerCase().includes(q) ||
    t.title.toLowerCase().includes(q) ||
    t.genre.toLowerCase().includes(q)
  );
  document.getElementById("libList").innerHTML = filtered.slice(0, 300).map(t => `
    <div class="item">
      <div class="meta">
        <div class="title">${t.title}</div>
        <div class="sub">${t.artist} • ${t.album} • ${t.genre} (${fmtTime(t.duration)})</div>
      </div>
      <button onclick='addTrack(${JSON.stringify(t.path)})'>+</button>
    </div>
  `).join("");
}

function addTrack(path) {
  if (!currentTracks.includes(path)) {
    currentTracks.push(path);
    currentTracks.sort((a, b) => a.localeCompare(b));
    renderPlaylist();
  }
}

function addFiltered() {
  saveSearchTerm();
  const q = document.getElementById("search").value.toLowerCase();
  const filtered = library.filter(t =>
    t.path.toLowerCase().includes(q) ||
    t.artist.toLowerCase().includes(q) ||
    t.title.toLowerCase().includes(q) ||
    t.genre.toLowerCase().includes(q)
  ).map(t => t.path);
  currentTracks = Array.from(new Set([...currentTracks, ...filtered])).sort((a, b) => a.localeCompare(b));
  renderPlaylist();
}

async function filterByNavidromePlaylist() {
  const plId = document.getElementById("ndPlSelect").value;
  if (!plId) {
    library = allLibraryTracks;
    document.getElementById("libHeader").textContent = `1. Music Library (${library.length})`;
    renderLibrary();
    return;
  }
  document.getElementById("libHeader").textContent = `1. Music Library (Loading playlist...)`;
  const res = await fetch(`/api/navidrome/playlist/${encodeURIComponent(plId)}`);
  if (!res.ok) return alert("Failed to load Navidrome playlist");
  const data = await res.json();
  library = data.tracks;
  document.getElementById("libHeader").textContent = `1. Music Library (${library.length})`;
  renderLibrary();
}

async function addNavidromePlaylist() {
  const plId = document.getElementById("ndPlSelect").value;
  if (!plId) return alert("Select a Navidrome playlist first!");
  const res = await fetch(`/api/navidrome/playlist/${encodeURIComponent(plId)}`);
  if (!res.ok) return alert("Failed to fetch Navidrome playlist");
  const data = await res.json();
  const paths = data.tracks.map(t => t.path);
  currentTracks = Array.from(new Set([...currentTracks, ...paths])).sort((a, b) => a.localeCompare(b));
  renderPlaylist();
  alert(`Added ${paths.length} tracks from Navidrome playlist!`);
}


function removeTrack(idx) {
  currentTracks.splice(idx, 1);
  renderPlaylist();
}

function renderPlaylist() {
  updateCounters();
  document.getElementById("plList").innerHTML = currentTracks.map((p, i) => `
    <div class="item">
      <div class="title" style="font-size:0.8rem">${p}</div>
      <button class="sec" onclick="removeTrack(${i})">✕</button>
    </div>
  `).join("");
}

async function newPlaylist() {
  const name = prompt("Enter playlist name (e.g., massive playlist):");
  if (!name) return;
  await fetch(`/api/playlist/${encodeURIComponent(name)}`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ tracks: [] })
  });
  await init();
  document.getElementById("plSelect").value = name;
  currentTracks = [];
  renderPlaylist();
}

async function loadPlaylist() {
  const name = document.getElementById("plSelect").value;
  if (!name) return;
  const res = await fetch(`/api/playlist/${encodeURIComponent(name)}`);
  const data = await res.json();
  currentTracks = data.tracks || [];
  renderPlaylist();
}

async function savePlaylist() {
  const name = document.getElementById("plSelect").value;
  if (!name) return alert("Create a playlist first!");
  await fetch(`/api/playlist/${encodeURIComponent(name)}`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ tracks: currentTracks })
  });
  updateCounters();
  log(`Saved "${name}" (${currentTracks.length} tracks).`);
}

function clearPlaylist() {
  if (!currentTracks.length) return;
  if (!confirm("Remove all tracks from the current playlist view? (Click Save to keep it empty.)")) return;
  currentTracks = [];
  renderPlaylist();
}

async function deletePlaylist() {
  const name = document.getElementById("plSelect").value;
  if (!name) return alert("No playlist selected to delete.");
  if (!confirm(`Permanently delete playlist "${name}"?`)) return;

  const res = await fetch(`/api/playlist/${encodeURIComponent(name)}`, {
    method: "DELETE"
  });
  if (!res.ok) return alert("Failed to delete playlist.");

  currentTracks = [];
  renderPlaylist();
  await init();
  log(`Deleted playlist "${name}".`);
}

async function reviewSync() {
  const playlist = document.getElementById("plSelect").value;
  const card = document.getElementById("cardSelect").value;
  const format = document.getElementById("fmtSelect").value;
  const prune = document.getElementById("pruneCheck").checked;
  const split_playlists = document.getElementById("splitCheck").checked;
  const shared_music = document.getElementById("sharedMusicCheck").checked;

  if (!playlist || !card) return alert("Select both a playlist and an SD card.");
  await savePlaylist();

  const btn = document.getElementById("reviewBtn");
  btn.disabled = true;
  document.getElementById("progBar").style.width = "0%";
  document.getElementById("logBox").textContent = "Running dry-run review...";

  try {
    const params = new URLSearchParams({ playlist, card, format, prune, split_playlists, shared_music });
    const res = await fetch(`/api/sync/review?${params.toString()}`);
    if (!res.ok) {
      const err = await res.json().catch(() => ({ detail: "Review failed" }));
      log("❌ " + err.detail);
      return;
    }
    const d = await res.json();
    log(`📋 Dry-Run Review for "${playlist}" on "${card}":`);
    log(`• Converted / Copied: ${d.to_convert}`);
    log(`• Skipped (already on SD): ${d.to_skip}`);
    if (d.missing > 0) log(`• Missing source files: ${d.missing}`);
    log(`• Pruned: ${d.to_prune}`);
    log(`• Playlists to create: ${d.m3u_files.length ? d.m3u_files.join(", ") : "None"}`);
    if (d.prune_files.length) {
      log(`• Files that will be pruned: ${d.prune_files.join(", ")}`);
    }
  } finally {
    btn.disabled = false;
  }
}

let currentEventSource = null;

async function cancelSync() {
  const cancelBtn = document.getElementById("cancelBtn");
  cancelBtn.disabled = true;
  log("🛑 Cancelling sync...");
  await fetch("/api/sync/cancel", { method: "POST" });
}

async function startSync() {
  const playlist = document.getElementById("plSelect").value;
  const card = document.getElementById("cardSelect").value;
  const format = document.getElementById("fmtSelect").value;
  const bitrate = document.getElementById("bitSelect").value;

  if (!playlist || !card) return alert("Select both a playlist and an SD card.");
  await savePlaylist();

  const btn = document.getElementById("syncBtn");
  const cancelBtn = document.getElementById("cancelBtn");
  const bar = document.getElementById("progBar");
  btn.disabled = true;
  cancelBtn.disabled = false;
  bar.style.width = "0%";
  document.getElementById("logBox").textContent = "Connecting to SSE stream...";

  const sample_rate = document.getElementById("rateSelect").value;
  const prune = document.getElementById("pruneCheck").checked;
  const split_playlists = document.getElementById("splitCheck").checked;
  const shared_music = document.getElementById("sharedMusicCheck").checked;
  const relative_paths = document.getElementById("relPathCheck").checked;
  const params = new URLSearchParams({
  playlist, card, format, bitrate, sample_rate, prune, split_playlists, shared_music, relative_paths
  });

  const es = new EventSource(`/api/sync/stream?${params.toString()}`);
  currentEventSource = es;

  es.onmessage = (e) => {
    const data = JSON.parse(e.data);
    if (data.type === "start") {
      log(data.message);
    } else if (data.type === "progress") {
      const pct = data.total ? Math.round((data.current / data.total) * 100) : 0;
      bar.style.width = pct + "%";
      log(data.message);
    } else if (data.type === "done") {
      bar.style.width = "100%";
      log(data.message);
      btn.disabled = false;
      cancelBtn.disabled = true;
      currentEventSource = null;
      es.close();
    }
  };

  es.onerror = () => {
    log("❌ SSE connection closed.");
    btn.disabled = false;
    cancelBtn.disabled = true;
    currentEventSource = null;
    es.close();
  };
}

init();
</script>
</body>
</html>"""
