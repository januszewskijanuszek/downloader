import shutil
import os
import sys

import yt_dlp
import spotipy
from spotipy.oauth2 import SpotifyClientCredentials

HAS_FFMPEG = shutil.which("ffmpeg") is not None

SPOTIFY_CLIENT_ID = os.environ.get("SPOTIFY_CLIENT_ID", "44e7169e5038421787a3dedd346fc146")
SPOTIFY_CLIENT_SECRET = os.environ.get("SPOTIFY_CLIENT_SECRET", "5b1fd2349a3e4ec98c33e123298e252f")


def _get_spotify_client():
    if not SPOTIFY_CLIENT_ID or not SPOTIFY_CLIENT_SECRET:
        print("Error: Set SPOTIFY_CLIENT_ID and SPOTIFY_CLIENT_SECRET environment variables.",
              file=sys.stderr)
        print("Get them free at https://developer.spotify.com/dashboard",
              file=sys.stderr)
        sys.exit(1)
    return spotipy.Spotify(auth_manager=SpotifyClientCredentials(
        client_id=SPOTIFY_CLIENT_ID,
        client_secret=SPOTIFY_CLIENT_SECRET,
    ))


def _all_pages(sp, page):
    """Yield every item of a paged Spotify result (one page holds 50-100)."""
    while page:
        yield from page["items"]
        page = sp.next(page) if page.get("next") else None


def _describe_track(track, thumb=None):
    artist = track["artists"][0]["name"]
    title = track["name"]
    images = (track.get("album") or {}).get("images") or []
    return {
        "query": f"{artist} - {title}",
        "title": title,
        "artist": artist,
        "duration": (track.get("duration_ms") or 0) / 1000 or None,
        "thumb": images[-1]["url"] if images else thumb,
    }


def get_collection(url):
    """Return type, title, owner, thumb and all tracks for a Spotify URL."""
    sp = _get_spotify_client()
    if "track" in url:
        track = _describe_track(sp.track(url))
        return {"type": "track", "title": track["title"], "owner": track["artist"],
                "thumb": track["thumb"], "tracks": [track]}
    elif "album" in url:
        album = sp.album(url)
        images = album.get("images") or []
        thumb = images[0]["url"] if images else None
        return {"type": "album", "title": album["name"], "owner": album["artists"][0]["name"],
                "thumb": thumb,
                "tracks": [_describe_track(t, thumb) for t in _all_pages(sp, album["tracks"])]}
    elif "playlist" in url:
        playlist = sp.playlist(url, fields="name,images,owner(display_name)")
        images = playlist.get("images") or []
        tracks = []
        for item in _all_pages(sp, sp.playlist_items(url)):
            t = item.get("track") or item.get("item")
            if t and t.get("artists"):  # skips podcasts and removed tracks
                tracks.append(_describe_track(t))
        return {"type": "playlist", "title": playlist["name"],
                "owner": (playlist.get("owner") or {}).get("display_name") or "",
                "thumb": images[0]["url"] if images else None, "tracks": tracks}
    else:
        raise ValueError("Unsupported Spotify URL. Use a track, album, or playlist link.")


def _parse_spotify_url(url):
    """Extract track/album/playlist info from a Spotify URL."""
    return get_collection(url)["tracks"]


def get_track_info(url):
    """Show track info from a Spotify URL without downloading."""
    tracks = _parse_spotify_url(url)
    for i, t in enumerate(tracks, 1):
        print(f"{i}. {t['artist']} - {t['title']}")
    print(f"\nTotal: {len(tracks)} track(s)")
    return tracks


def download_track(url, output_dir="downloads", audio_format="mp3"):
    """Download Spotify track(s) by searching YouTube and saving as audio."""
    os.makedirs(output_dir, exist_ok=True)
    tracks = _parse_spotify_url(url)

    print(f"Found {len(tracks)} track(s). Downloading to '{output_dir}/' as {audio_format}...\n")

    opts = {
        "format": "bestaudio/best",
        "outtmpl": os.path.join(output_dir, "%(title)s.%(ext)s"),
        "quiet": False,
        "default_search": "ytsearch",
        "noplaylist": True,
    }

    if HAS_FFMPEG:
        opts["postprocessors"] = [
            {
                "key": "FFmpegExtractAudio",
                "preferredcodec": audio_format,
                "preferredquality": "192",
            }
        ]
    else:
        print("Note: ffmpeg not found – audio will be saved in its original format.\n")

    with yt_dlp.YoutubeDL(opts) as ydl:
        for i, track in enumerate(tracks, 1):
            print(f"\n[{i}/{len(tracks)}] {track['query']}")
            try:
                ydl.download([f"ytsearch:{track['query']}"])
            except Exception as e:
                print(f"  Failed: {e}")

    print(f"\nDone! Saved to '{output_dir}/'")


def main():
    import argparse

    parser = argparse.ArgumentParser(description="Spotify Downloader")
    parser.add_argument("url", type=str, help="Spotify URL (track, album, or playlist)")
    parser.add_argument("-f", "--format", type=str, default="mp3",
                        choices=["mp3", "flac", "ogg", "opus", "m4a", "wav"],
                        help="Audio format (default: mp3)")
    parser.add_argument("-o", "--output", type=str, default="downloads",
                        help="Output directory (default: downloads)")
    parser.add_argument("-i", "--info", action="store_true",
                        help="Show track info without downloading")

    args = parser.parse_args()

    if args.info:
        get_track_info(args.url)
        return

    download_track(args.url, output_dir=args.output, audio_format=args.format)


if __name__ == "__main__":
    main()
