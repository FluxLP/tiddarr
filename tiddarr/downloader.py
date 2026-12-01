"""Download queue: one worker thread that runs `tiddl download` per job."""

import logging
import os
import signal
import subprocess
import threading
import time

from . import artwork, db, library
from .config import TIDDL_CMD
from .tidal import TidalError, tidal

log = logging.getLogger(__name__)

STALL_TIMEOUT = 15 * 60  # kill tiddl if no new file appeared for this long
_wake = threading.Event()
_current: dict = {"job": None, "proc": None, "cancel": False, "requeue": False}


def paused() -> bool:
    return db.get_setting("queue_paused") == "1"


def pause():
    """Stop downloading. The running job goes back to the queue; tiddl skips
    the tracks that are already on disk when it is resumed."""
    db.set_setting("queue_paused", "1")
    if _current["job"] and _current["proc"]:
        _current["requeue"] = True
        _kill(_current["proc"])


def resume():
    db.set_setting("queue_paused", "0")
    _wake.set()


def clear(unmonitor: bool = True) -> int:
    """Remove every waiting job and stop the running one."""
    jobs = db.q("SELECT id, kind, tidal_id, album_id FROM queue WHERE status IN ('queued','downloading')")
    if unmonitor:
        # otherwise the next release check would queue them again
        ids = [j["album_id"] for j in jobs if j["kind"] == "album" and j["album_id"]]
        for i in range(0, len(ids), 500):
            chunk = ids[i:i + 500]
            db.run(f"UPDATE albums SET monitored=0 WHERE id IN ({','.join('?' * len(chunk))}) AND track_files < COALESCE(available_tracks, num_tracks, 1)", chunk)
    track_ids = [j["tidal_id"] for j in jobs if j["kind"] == "track"]
    for i in range(0, len(track_ids), 500):
        chunk = track_ids[i:i + 500]
        db.run(f"UPDATE playlist_tracks SET state='matched' WHERE state='queued' AND tidal_id IN ({','.join('?' * len(chunk))})", chunk)
    db.run("UPDATE queue SET status='cancelled', message='queue cleared', finished_at=CURRENT_TIMESTAMP WHERE status='queued'")
    library.prune_orphans()
    if _current["job"] and _current["proc"]:
        _current["cancel"] = True
        _kill(_current["proc"])
    return len(jobs)


def enqueue_album(album_id: int) -> int | None:
    a = db.one(
        "SELECT al.*, ar.name AS artist_name FROM albums al JOIN artists ar ON ar.id=al.artist_id WHERE al.id=?",
        (album_id,),
    )
    if not a or not a["tidal_id"]:
        return None
    if db.one("SELECT id FROM queue WHERE album_id=? AND status IN ('queued','downloading')", (album_id,)):
        return None
    db.run("UPDATE albums SET monitored=1 WHERE id=?", (album_id,))
    cur = db.run(
        "INSERT INTO queue(kind, tidal_id, album_id, title, artist, cover) VALUES ('album',?,?,?,?,?)",
        (a["tidal_id"], album_id, library.full_title(a), a["artist_name"], a["cover"]),
    )
    _wake.set()
    return cur.lastrowid


def enqueue_track(track: dict) -> int:
    album = tidal.album(track["album"]["id"])
    album_id = library.ensure_album(album, monitored=False)
    cur = db.run(
        "INSERT INTO queue(kind, tidal_id, album_id, title, artist, cover) VALUES ('track',?,?,?,?,?)",
        (track["id"], album_id, track["title"], (track.get("artist") or {}).get("name"),
         track["album"].get("cover")),
    )
    _wake.set()
    return cur.lastrowid


def cancel(job_id: int):
    job = db.one("SELECT * FROM queue WHERE id=?", (job_id,))
    if not job:
        return
    if job["status"] == "queued":
        db.run("UPDATE queue SET status='cancelled', finished_at=CURRENT_TIMESTAMP WHERE id=?", (job_id,))
    elif job["status"] == "downloading" and _current["job"] == job_id and _current["proc"]:
        _current["cancel"] = True
        _kill(_current["proc"])


def retry(job_id: int):
    db.run(
        "UPDATE queue SET status='queued', progress=0, message=NULL, log='', started_at=NULL, finished_at=NULL "
        "WHERE id=? AND status IN ('failed','cancelled')",
        (job_id,),
    )
    _wake.set()


def _kill(proc):
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except ProcessLookupError:
        pass


def _count_files(folder) -> int:
    if not folder.is_dir():
        return 0
    return sum(1 for _ in library._iter_audio(folder))


def _fail(job_id: int, message: str):
    db.run(
        "UPDATE queue SET status='failed', message=?, finished_at=CURRENT_TIMESTAMP WHERE id=?",
        (message, job_id),
    )


def _settle_duplicate_release(album: dict, lines: list[str], expected: int):
    """Stop monitoring a single/EP whose tracks all exist already.

    A single often shares its title with the album it comes from, so both map
    to the same folder. tiddl then reports every track as "Exists", the files
    count for the album, and the single would stay missing and be queued again
    every hour.
    """
    if _settle_shared_folder(album):
        return
    if (album.get("type") or "").upper() not in ("SINGLE", "EP"):
        return
    exists = sum(1 for l in lines if l.lstrip().startswith("Exists "))
    row = db.one("SELECT track_files FROM albums WHERE id=?", (album["id"],))
    if exists >= expected and row and row["track_files"] < expected:
        db.run("UPDATE albums SET monitored=0 WHERE id=?", (album["id"],))
        log.info("album %s: all tracks already in the library, no longer monitored", album["id"])


def _settle_shared_folder(album: dict) -> bool:
    """Hide a release whose folder already belongs to another album row.

    Tidal often lists the same release several times (re-uploads with the
    same title and year, or a single named like its album). They all map to
    one folder, the scan links it to only one row, and the others would stay
    "missing" forever, re-queued on every run. Treat them as the duplicates
    they are, the same way the artist refresh hides duplicate editions.
    """
    row = db.one("SELECT folder, track_files, artist_id FROM albums WHERE id=?", (album["id"],))
    if not row or row["folder"] or row["track_files"]:
        return False
    folder = library.album_dir({"folder": db.one("SELECT folder FROM artists WHERE id=?", (row["artist_id"],))["folder"]}, {**album, "folder": None})
    owner = db.one(
        "SELECT id FROM albums WHERE folder=? AND id<>? AND track_files>0", (folder, album["id"])
    )
    if not owner:
        return False
    db.run("UPDATE albums SET monitored=0, hidden=1 WHERE id=?", (album["id"],))
    log.info("album %s: same folder as album %s, hidden as duplicate", album["id"], owner["id"])
    return True


def _run(job: dict):
    album = db.one("SELECT * FROM albums WHERE id=?", (job["album_id"],))
    artist = db.one("SELECT * FROM artists WHERE id=?", (album["artist_id"],)) if album else None
    if not album or not artist:
        return _fail(job["id"], "Album was removed from the library")

    quality = db.get_setting("quality")
    root = library.music_dir()
    if not root.is_dir():
        return _fail(job["id"], f"Music directory {root} does not exist")

    # Tidal answers 401 when the subscription does not allow streaming; tiddl
    # mistakes that for an expired token and refreshes forever. Check first.
    try:
        first_track = job["tidal_id"] if job["kind"] == "track" else None
        if first_track is None:
            tracks = tidal.album_tracks(album["tidal_id"])
            if not tracks:
                return _fail(job["id"], "Album has no downloadable tracks")
            first_track = tracks[0]["id"]
            # Tidal lists tracks that are not available here in numberOfTracks
            # but leaves them out of the track list.
            album["available_tracks"] = len(tracks)
            db.run("UPDATE albums SET available_tracks=? WHERE id=?", (len(tracks), album["id"]))
        tidal.check_stream(first_track, quality)
    except TidalError as e:
        if e.sub_status == 5003 or e.status in (401, 403):
            msg = f"Tidal refused the stream: {e}. Is your subscription active?"
        else:
            msg = f"Tidal error: {e}"
        return _fail(job["id"], msg)

    template = library.output_template(artist, album)
    url = f"https://tidal.com/{'track' if job['kind'] == 'track' else 'album'}/{job['tidal_id']}"
    cmd = [
        *TIDDL_CMD, "download",
        "--path", str(root), "--scan-path", str(root),
        "--track-quality", quality,
        "--threads-count", db.get_setting("threads") or "4",
        "--output", template,
        "url", url,
    ]
    target = root / library.album_dir(artist, album)
    expected = 1 if job["kind"] == "track" else (album.get("available_tracks") or album["num_tracks"] or 1)
    before = _count_files(target) if job["kind"] == "track" else 0

    db.run(
        "UPDATE queue SET status='downloading', started_at=CURRENT_TIMESTAMP, message=?, log=? WHERE id=?",
        (f"{expected} track(s) → {target.relative_to(root)}", " ".join(cmd) + "\n", job["id"]),
    )
    env = {**os.environ, "COLUMNS": "120", "TERM": "dumb", "NO_COLOR": "1"}
    proc = subprocess.Popen(
        cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        env=env, start_new_session=True, errors="replace",
    )
    _current.update(job=job["id"], proc=proc, cancel=False, requeue=False)

    lines: list[str] = []
    reader = threading.Thread(
        target=lambda: [lines.append(l.rstrip()) for l in proc.stdout], daemon=True
    )
    reader.start()

    last_count, last_change = -1, time.time()
    while proc.poll() is None:
        time.sleep(2)
        count = _count_files(target) - before
        if count != last_count:
            last_count, last_change = count, time.time()
        progress = min(count / expected, 1.0) if expected else 0
        db.run(
            "UPDATE queue SET progress=?, log=? WHERE id=?",
            (progress, "\n".join(lines[-200:]), job["id"]),
        )
        if time.time() - last_change > STALL_TIMEOUT:
            lines.append("No progress for 15 minutes, aborting.")
            _kill(proc)
    reader.join(timeout=5)
    log_text = "\n".join(lines[-300:])

    count = _count_files(target) - before
    if _current["requeue"]:
        db.run(
            "UPDATE queue SET status='queued', progress=0, started_at=NULL, message='paused', log=? WHERE id=?",
            (log_text, job["id"]),
        )
    elif _current["cancel"]:
        db.run(
            "UPDATE queue SET status='cancelled', log=?, finished_at=CURRENT_TIMESTAMP WHERE id=?",
            (log_text, job["id"]),
        )
    elif count >= expected or (proc.returncode == 0 and count > 0):
        db.run(
            "UPDATE queue SET status='completed', progress=1, message=?, log=?, finished_at=CURRENT_TIMESTAMP WHERE id=?",
            (f"{count} track(s) in {target.relative_to(root)}", log_text, job["id"]),
        )
    else:
        db.run(
            "UPDATE queue SET status='failed', message=?, log=? , finished_at=CURRENT_TIMESTAMP WHERE id=?",
            (f"tiddl exited with {proc.returncode}, {count}/{expected} tracks on disk", log_text, job["id"]),
        )
    _current.update(job=None, proc=None, cancel=False, requeue=False)
    library.scan(artist["folder"])
    if job["kind"] == "album" and proc.returncode == 0:
        _settle_duplicate_release(album, lines, expected)
    if album["id"]:
        artwork.apply_album_art(album["id"])
        artwork.apply_artist_art(artist["id"])


def worker():
    did_work = False
    while True:
        if paused():
            _wake.wait(30)
            _wake.clear()
            continue
        job = db.one("SELECT * FROM queue WHERE status='queued' ORDER BY id LIMIT 1")
        if not job:
            if did_work:
                from . import playlists

                from . import integrations

                playlists.refresh_m3u_all()
                integrations.notify_all()
                did_work = False
            _wake.wait(30)
            _wake.clear()
            continue
        try:
            _run(job)
        except Exception as e:
            log.exception("job %s failed", job["id"])
            _fail(job["id"], f"Internal error: {e}")
        did_work = True


def start():
    threading.Thread(target=worker, daemon=True, name="downloader").start()
