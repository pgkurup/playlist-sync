# SD Playlist Sync

A browser-based tool for building playlists from a local music library and syncing them to a mounted SD card.

The app scans audio metadata, lets you create and save playlists, converts or copies tracks, and generates Windows-compatible `.m3u` playlist files.

## Features

- Search a music library by title, artist, album, genre, or path
- Create, edit, load, and save playlists
- Detect mounted SD cards
- Convert audio with FFmpeg:
  - AAC (`.m4a`)
  - MP3
  - Direct copy
- Configure bitrate and sample rate
- Remove stale media from a playlist folder
- Split `.m3u` files after 500 tracks
- Show live sync progress through Server-Sent Events

## Requirements

- Docker and Docker Compose
- A local folder containing your music
- An SD card or removable media mount accessible from Docker

FFmpeg is included in the provided Docker image.

## Quick Start

1. Makes ure the DAP is mounted first else the container wont boot.
   Update the volume paths in `docker-compose.yml`:

   ```yaml
   volumes:
     - "/path/to/your/music:/music:ro"
     - "/path/to/mounted/sdcard:/sdcard/disk:rw"
     - "./saved_playlists:/playlists"
   ```

   The music path becomes `/music` inside the container. The SD card path becomes `/sdcard/disk`, and `disk` appears as the selectable target in the web UI.

2. Start the application:

   ```bash
   docker compose up -d --build
   ```

3. Open [http://localhost:8000](http://localhost:8000).

4. Stop the application:

   ```bash
   docker compose down
   ```

## Using the Web Interface

1. **Music Library**  
   Search the library and add individual tracks or all tracks matching a search.

2. **Playlist Builder**  
   Create a new playlist or select an existing one. Remove tracks as needed, then save the playlist.

3. **SD Card & FFmpeg**  
   Select a mounted card and output format. Optionally enable stale-file pruning or `.m3u` splitting, then start the sync.

Saved playlist JSON files are stored in `saved_playlists/`.

## Sync Behavior

Each playlist is written to a folder named after the playlist on the target card:

```text
<mounted-card-root>/<playlist-name>/<tracks>
<mounted-card-root>/<playlist-name>/<playlist-name>.m3u
```

For playlist conversion:

- AAC output uses `.m4a` files
- MP3 output uses `.mp3` files
- Direct copy preserves the original file extension
- Existing output files are skipped
- Existing destination tracks are not overwritten

When pruning is enabled, media files not present in the active playlist and temporary `.tmp_*` files are removed from that playlist folder.

The app generates Windows-style `.m3u` entries using `D:\<playlist-name>\...`. By default, playlists over 500 tracks are split into `_1`, `_2`, and subsequent files.

## Supported Audio Formats

The library scanner recognizes:

```text
.mp3  .flac  .wav  .ogg  .m4a  .aac  .wma  .opus
```

Metadata is read with Mutagen. Tracks with no readable metadata use fallback title, artist, album, and genre values.

## Docker Configuration

The default compose configuration maps:

| Host/container path | Purpose | Mount mode |
| --- | --- | --- |
| Music library -> `/music` | Source tracks | Read-only |
| SD card -> `/sdcard/disk` | Sync destination | Read/write |
| `./saved_playlists` -> `/playlists` | Saved playlist JSON | Read/write |

The container listens on port `8000`.

## Local Development

The application can also run without Docker. Its source paths are fixed to `/music`, `/sdcard`, and `/playlists`, so create or mount data at those locations first.

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
uvicorn main:app --host 0.0.0.0 --port 8000 --reload
```

Install FFmpeg and ensure it is available on `PATH`.

## API Overview

- `GET /` - Web interface
- `GET /api/init` - Library, saved playlists, and mounted cards
- `GET /api/playlist/{name}` - Load a playlist
- `POST /api/playlist/{name}` - Save a playlist
- `GET /api/sync/stream` - Start sync and receive Server-Sent Events
