"""What the window can ask for.

pywebview exposes every public method here to the page, so this is a trust
boundary: arguments arrive from JavaScript and are checked before use, file
operations only touch files Keepsake downloaded or its folders hold, and links
opened in the browser must be ordinary web addresses. Everything is held in
one private attribute, because pywebview would expose a public one too.
"""

import json
import math
import os
import threading
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import cast

import webview

from keepsake import (
    __version__,
    cookies,
    eraser,
    library,
    media,
    paths,
    probe,
    process,
    store,
    textremoval,
    winapi,
)
from keepsake.app import App, known
from keepsake.links import LINK_FILES, extract_urls, kind
from keepsake.options import BUILT_IN_PRESETS, DEFAULTS, MODES, one_folder, own_folders, per_job
from keepsake.subscriptions import overrides_from

type Data = dict[str, object]
LINK_FILE_LIMIT = 20_000_000  # bytes: a list of links, not a video
# A stroke from the eraser: at most this many points, and a brush this wide.
STROKE_POINTS = 20_000
BRUSH_LARGEST = 4000.0


def as_text(value: object, default: str = "") -> str:
    """Return a string from the page, or the default."""
    return value if isinstance(value, str) else default


def as_number(value: object, default: float = 0.0) -> float:
    """Return a number from the page, or the default."""
    return (
        float(value) if isinstance(value, int | float) and not isinstance(value, bool) else default
    )


def as_mapping(value: object) -> Mapping[str, object]:
    """Return a record from the page, or an empty one."""
    return cast("Mapping[str, object]", value) if isinstance(value, Mapping) else {}


def as_ids(value: object) -> list[str]:
    """Return a list of job ids from the page."""
    return (
        [v for v in cast("list[object]", value) if isinstance(v, str)]
        if isinstance(value, list)
        else []
    )


def attempt(edit: Callable[[], Data | None]) -> Data:
    """Run an eraser step and return what it drew, {} for nothing, or what went wrong."""
    try:
        return edit() or {}
    except RuntimeError as problem:
        return {"error": str(problem)}


def nearest_folder(path: str) -> Path | None:
    """Return the folder itself if it is there, or the nearest one above it that is."""
    if not path.strip():
        return None
    for folder in (Path(path), *Path(path).parents):
        if folder.is_dir():
            return folder
    return None


class Api:
    """The window's view of Keepsake."""

    def __init__(self, app: App) -> None:
        """Serve this running app."""
        self._app = app

    # --- starting up and keeping in step ---

    def boot(self) -> Data:
        """Return everything the window needs to draw itself the first time."""
        app = self._app
        return {
            "settings": app.options.dump(),
            "defaults": DEFAULTS,
            "own_folders": own_folders(),
            "browsers": cookies.browsers(),
            "afterimage": paths.AFTERIMAGE.is_file(),
            "data": str(paths.DATA),
            "version": __version__,
            "presets": list(app.all_presets()),
            "builtin": list(BUILT_IN_PRESETS),
            "accounts": cookies.sign_ins(),
        }

    def state(self) -> Data:
        """Return what changes: the jobs, the tools, updates and the queue's clock."""
        app = self._app
        return {
            "jobs": app.queue.views(),
            "tools": app.updater.tools,
            "updating": app.updater.busy,
            "note": app.updater.note,
            "app": app.updater.app,
            "reason": app.queue.reason,
            "held": app.queue.held_until,
            "after_all": app.queue.after_all,
            "subs": [sub.view() for sub in app.subs.items],
            "next": app.queue.serial + 1,
        }

    def set_title(self, title: object) -> None:
        """Show progress in the title bar."""
        self._app.set_title(as_text(title, "Keepsake")[:120])

    def window_command(self, name: object) -> None:
        """Do what a title bar button does: "minimize", "maximize" (or restore) or "close"."""
        winapi.window_command(self._app.hwnd, as_text(name))

    def maximized(self) -> bool:
        """Return whether the window fills the screen, for the button that restores it."""
        return winapi.maximized(self._app.hwnd)

    def clipboard(self) -> list[str]:
        """Return links copied since the last look, or nothing."""
        app = self._app
        serial = winapi.clipboard_serial()
        if serial == app.clip_serial:
            return []
        first, app.clip_serial = app.clip_serial is None, serial
        # Whatever was copied before launch is offered, never taken unasked.
        if first and app.options.clipboard == "auto":
            return []
        return extract_urls(winapi.clipboard_text())

    # --- settings and presets ---

    def save_settings(self, changes: object) -> Data:
        """Apply some settings and return them all."""
        return self._app.save_settings(as_mapping(changes)).dump()

    def reset_settings(self) -> Data:
        """Go back to every default, keeping the download folder."""
        app = self._app
        return app.save_settings({**DEFAULTS, "folder": app.options.folder}).dump()

    def apply_preset(self, name: object) -> Data:
        """Switch to a preset."""
        return self._app.apply_preset(as_text(name)).dump()

    def save_preset(self, name: object) -> list[str]:
        """Keep the current settings as a preset; return every preset's name."""
        self._app.save_preset(as_text(name)[:60])
        return list(self._app.all_presets())

    def delete_preset(self, name: object) -> list[str]:
        """Forget a preset; return every preset's name."""
        self._app.delete_preset(as_text(name))
        return list(self._app.all_presets())

    def export_settings(self) -> bool:
        """Save settings, presets and subscriptions to a file the user chooses."""
        target = self._dialog(webview.FileDialog.SAVE, save_filename="keepsake-settings.json")
        if not target:
            return False
        app = self._app
        bundle = {
            "settings": app.options.dump(),
            "presets": app.presets,
            "subscriptions": [sub.view() for sub in app.subs.items],
        }
        Path(target).write_text(json.dumps(bundle, indent=1), encoding="utf-8")
        return True

    def import_settings(self) -> Data | None:
        """Load settings, presets and subscriptions from a file the user chooses."""
        source = self._dialog(webview.FileDialog.OPEN, file_types=("Keepsake settings (*.json)",))
        if not source:
            return None
        bundle = as_mapping(store.load(Path(source), {}))
        app = self._app
        for name, values in as_mapping(bundle.get("presets")).items():
            if isinstance(values, dict) and name not in BUILT_IN_PRESETS:
                app.presets[name] = cast("dict[str, object]", values)
        store.save(paths.DATA / "presets.json", app.presets)
        raw_subs = bundle.get("subscriptions")
        for raw in cast("list[object]", raw_subs) if isinstance(raw_subs, list) else []:
            if isinstance(raw, Mapping):
                app.subs.add(cast("Mapping[str, object]", raw))
        return app.save_settings(as_mapping(bundle.get("settings"))).dump()

    # --- downloading ---

    def add(self, text: object, mode: object = None, extra: object = None) -> dict[str, int]:
        """Queue every link in some text: how many there were, how many were new and known."""
        app = self._app
        found = extract_urls(as_text(text))
        options = per_job(app.options, extra)
        chosen = mode if isinstance(mode, str) and mode in MODES else options.mode
        before = set(app.queue.jobs)
        for url in found:
            app.queue.add(url, chosen, options)
        known = sum(app.queue.history.downloaded_before(url) is not None for url in found)
        return {"found": len(found), "added": len(set(app.queue.jobs) - before), "before": known}

    def probe(self, url: object, mode: object = None) -> Data:
        """Return what is behind a link, and whether it was downloaded before."""
        app = self._app
        chosen = mode if isinstance(mode, str) and mode in MODES else app.options.mode
        found = probe.probe(as_text(url), chosen, app.options)
        before = app.queue.history.downloaded_before(as_text(url).strip())
        found["before"] = before.get("finished") if before else None
        return found

    def search(self, query: object, source: object, count: object = 30) -> Data:
        """Return search results."""
        amount = int(min(100, max(5, as_number(count, 30))))
        return probe.search(
            as_text(query)[:200], as_text(source, "youtube"), amount, self._app.options
        )

    def log(self, job_id: object) -> list[str]:
        """Return the end of a job's log."""
        job = self._app.queue.get(as_text(job_id))
        return list(job.log)[-800:] if job else []

    def act(self, action: object, job_ids: object) -> None:
        """Do one thing to some jobs: pause, cancel, retry, remove, or move."""
        queue, ids = self._app.queue, as_ids(job_ids)
        actions = {
            "pause": queue.pause,
            "cancel": queue.cancel,
            "retry": queue.retry,
            "remove": queue.remove,
        }
        name = as_text(action)
        if name in actions:
            queue.each(ids, actions[name])
        elif name in ("top", "up", "down", "bottom"):
            for job_id in ids:
                queue.move(job_id, name)

    def everything(self, action: object) -> None:
        """Do one thing to the whole queue."""
        queue = self._app.queue
        match as_text(action):
            case "pause":
                queue.each(queue.ids("running", "queued"), queue.pause)
            case "resume":
                queue.each(queue.ids("paused"), queue.retry)
            case "cancel":
                queue.each(queue.ids("running", "queued", "paused"), queue.cancel)
            case "retry":
                queue.each(queue.ids("failed") + queue.incomplete(), queue.retry)
            case "clear":
                queue.clear_finished()
            case "hold":
                queue.hold(held=True)
            case "release":
                queue.hold(held=False)
            case _:
                return

    def schedule(self, when: object) -> None:
        """Start the queue at a time of day; empty starts it now."""
        self._app.queue.schedule(as_text(when))

    def after_all(self, action: object) -> str:
        """Choose what happens when everything has finished."""
        chosen = as_text(action)
        if chosen in ("nothing", "notify", "sleep", "shutdown", "quit"):
            self._app.queue.after_all = chosen
        return self._app.queue.after_all

    def cancel_shutdown(self) -> None:
        """Call off a shutdown Keepsake started."""
        process.run([paths.tool("shutdown"), "/a"])

    def repair(self, job_id: object) -> None:
        """Fix a failed download in one press: clear yt-dlp's cache, move to the nightly, retry."""
        app = self._app
        job = app.queue.get(as_text(job_id))
        if not job or not job.repairable:
            return
        job.repairable = False
        job.stage = "Repairing"
        job.log.append("--- repairing: clearing the cache and moving to the nightly yt-dlp")
        app.queue.dirty = True

        def work() -> None:
            app.queue.clear_cache(job)
            app.updater.install("nightly", "")
            app.save_settings({"ytdlp_channel": "nightly"})
            app.queue.retry(job.id)

        threading.Thread(target=work, daemon=True, name="repair").start()

    # --- files ---

    def library(self) -> list[Data]:
        """Return the pictures, videos and sounds in the download folders."""
        unique: dict[str, Data] = {}
        # Every kind can go to one folder, which is walked once.
        folders = {os.path.normcase(str(f)): str(f) for f in self._app.folders().values()}
        for folder in folders.values():
            for entry in library.files(folder):
                unique.setdefault(os.path.normcase(str(entry["path"])), entry)
        found = sorted(unique.values(), key=lambda entry: -float(str(entry["time"])))
        numbers = self._app.queue.history.serials()
        for entry in found[: library.MOST]:
            serial = numbers.get(os.path.normcase(str(entry["path"])))
            if serial:
                entry["serial"] = serial
        return found[: library.MOST]

    def convert(self, path: object, how: object, start: object = 0, end: object = 0) -> str:
        """Queue a conversion of a file and return its job's id, or "" when it cannot be done.

        How: compatible, a sound format, trim, exact or gif.
        """
        app = self._app
        source = known(app, as_text(path))
        if (
            not source
            or not source.is_file()
            or as_text(how) not in ("compatible", "trim", "exact", "gif", *media.SOUND_FORMATS)
        ):
            return ""
        return app.queue.add(
            str(source),
            as_text(how),
            app.options,
            job_kind="convert",
            title=source.name,
            start=as_number(start),
            end=as_number(end),
        ).id

    # --- the text eraser ---

    def text_removal(self) -> Data:
        """Return whether the eraser is set up, and how big its download is."""
        return textremoval.status()

    def set_up_text_removal(self) -> bool:
        """Queue setting the eraser up: fetching its two models."""
        self._app.queue.add(
            "text-removal",
            "eraser",
            self._app.options,
            job_kind="setup",
            title="Setting up Remove Text",
        )
        return True

    def forget_text_removal(self) -> Data:
        """Delete the eraser's models, to free the space."""
        if any(
            job.job_kind == "setup" and job.status == "running"
            for job in self._app.queue.jobs.values()
        ):
            return textremoval.status()
        self._app.eraser.close()
        textremoval.forget()
        return textremoval.status()

    def eraser_open(self, path: object) -> Data:
        """Open a picture in the eraser and start loading its models; {} if it cannot be."""
        source = known(self._app, as_text(path))
        if (
            not source
            or not source.is_file()
            or source.suffix.lower() not in eraser.PICTURES
            or not textremoval.ready()
        ):
            return {}
        return attempt(lambda: self._app.eraser.open(source, textremoval.models()))

    def eraser_suggest(self) -> Data:
        """Mark what looks laid over the open picture, as a first guess to keep or erase."""
        return attempt(self._app.eraser.suggest)

    def eraser_stroke(self, points: object, size: object, erase: object, snap: object) -> Data:
        """Add a stroke to the marked part, or erase one from it.

        Points: x, y, x, y... in the picture's pixels. Size: the brush across, in pixels.
        """
        numbers = [
            float(value)
            for value in store.items(points)[: 2 * STROKE_POINTS]
            if isinstance(value, int | float)
            and not isinstance(value, bool)
            and math.isfinite(value)
        ]
        pairs = list(zip(numbers[::2], numbers[1::2], strict=False))
        width = min(max(as_number(size, 1.0), 1.0), BRUSH_LARGEST)
        if not math.isfinite(width):
            return {}
        return attempt(
            lambda: self._app.eraser.stroke(pairs, width, erase=erase is True, snapped=snap is True)
        )

    def eraser_remove(self) -> Data:
        """Paint over everything marked."""
        return attempt(self._app.eraser.remove)

    def eraser_undo(self) -> Data:
        """Take back the last stroke, suggestion or removal."""
        return attempt(self._app.eraser.undo)

    def eraser_save(self) -> Data:
        """Save the edited picture as a copy beside the original, and say where."""

        def save() -> Data:
            saved = self._app.eraser.save()
            return {"path": str(saved)} if saved else {}

        return attempt(save)

    def eraser_close(self) -> None:
        """Let the open picture go."""
        self._app.eraser.close()

    def open_path(self, path: object) -> None:
        """Open a downloaded file in its usual program."""
        target = known(self._app, as_text(path))
        if target and target.exists():
            process.open_with_windows(target)

    def reveal(self, path: object) -> str:
        """Show a downloaded file in Explorer, and say how it went.

        "shown", or "folder" when the file is gone but its folder is there and
        opens instead, or "gone" when neither is.
        """
        target = known(self._app, as_text(path))
        if target and target.exists():
            if not winapi.show_in_folder(target):
                process.open_with_windows(target.parent)
            return "shown"
        if target and target.parent.is_dir():
            process.open_with_windows(target.parent)
            return "folder"
        return "gone"

    def open_directory(self, path: object) -> bool:
        """Open a folder in Explorer. A download folder that is not there yet is made first."""
        target = known(self._app, as_text(path))
        if target:
            target.mkdir(parents=True, exist_ok=True)
        else:
            target = Path(as_text(path))
            if not as_text(path) or not target.is_dir():
                return False
        process.open_with_windows(target)
        return True

    def use_folders(self, which: object) -> Data:
        """Put every kind of download in a Keepsake folder in Downloads, or back in Windows' own."""
        changes = one_folder() if as_text(which) == "downloads" else own_folders()
        return self._app.save_settings(changes).dump()

    def subtitles(self, path: object) -> list[dict[str, str]]:
        """Return a video's subtitles, beside it and inside it, for the player."""
        target = known(self._app, as_text(path))
        if not target or not target.is_file() or kind(target) != "video":
            return []
        return media.subtitle_tracks(target)

    def plays_everywhere(self, path: object) -> bool:
        """Return whether a video is already H.264 and AAC in an MP4, so needs no playable copy."""
        target = known(self._app, as_text(path))
        return bool(target and target.is_file() and media.plays_everywhere(target))

    def save_frame(self, path: object, seconds: object) -> str | None:
        """Save the frame the player is showing as a picture beside the video; return its path."""
        target = known(self._app, as_text(path))
        if not target or not target.is_file() or kind(target) != "video":
            return None
        saved = media.save_frame(target, max(0.0, as_number(seconds)))
        return str(saved) if saved else None

    def waveform(self, path: object) -> str:
        """Return a picture of a downloaded file's sound, as a link the window can show, or ""."""
        target = known(self._app, as_text(path))
        if not target or not target.is_file() or kind(target) not in ("audio", "video"):
            return ""
        drawn = media.waveform(target, paths.DATA / "waves")
        return drawn.as_uri() if drawn else ""

    def player_art(self, path: object) -> dict[str, str]:
        """Return a download's own thumbnail and its sound's waveform, for a phone's player."""
        target = known(self._app, as_text(path))
        if not target or not target.is_file() or kind(target) not in ("audio", "video"):
            return {"picture": "", "wave": ""}
        url = self._app.queue.history.thumb_for(str(target))
        picture = library.cover(url, paths.DATA / "covers") if url else None
        wave = media.waveform(target, paths.DATA / "waves")
        return {"picture": str(picture or ""), "wave": str(wave or "")}

    def thumbnail(self, path: object) -> str:
        """Return a small picture of a downloaded file for its library tile, as a link, or ""."""
        target = known(self._app, as_text(path))
        what = kind(target) if target and target.is_file() else ""
        if not target or what not in ("image", "video"):
            return ""
        made = media.thumbnail(target, paths.DATA / "thumbs", video=what == "video")
        return made.as_uri() if made else ""

    def copy_path(self, path: object) -> bool:
        """Put a downloaded file's path on the clipboard."""
        target = known(self._app, as_text(path))
        return bool(target) and winapi.set_clipboard_text(str(target))

    def delete(self, path: object) -> bool:
        """Move a downloaded file to the Recycle Bin."""
        target = known(self._app, as_text(path))
        if not (target and target.is_file() and winapi.recycle(target)):
            return False
        # A deleted download can be fetched again: the archive forgets it.
        archive = paths.DATA / "yt-dlp-archive.txt"
        lines = self._app.queue.history.keys_for(target)
        if lines and archive.is_file():
            library.forget(archive, lines)
        return True

    def afterimage(self, path: object) -> None:
        """Open a downloaded video in Afterimage."""
        target = known(self._app, as_text(path))
        if target and kind(target) == "video" and paths.AFTERIMAGE.is_file():
            process.detach([str(paths.AFTERIMAGE), str(target)], cwd=str(paths.AFTERIMAGE.parent))

    def open_folder(self, which: object = "downloads") -> None:
        """Open a folder: "downloads" is wherever the latest download went, with it selected."""
        name = as_text(which)
        if name == "downloads":
            self._app.open_folder()
            return
        folders = {
            **self._app.folders(),
            "data": paths.DATA,
            "plugins": paths.DATA / "yt-dlp-plugins",
        }
        folder = folders.get(name, folders["videos"])
        folder.mkdir(parents=True, exist_ok=True)
        process.open_with_windows(folder)

    def open_url(self, url: object) -> None:
        """Open a web page in the browser."""
        link = as_text(url)
        if link.startswith(("http://", "https://")):
            process.open_with_windows(link)

    def pick_folder(self, start: object = "") -> str | None:
        """Ask for a folder, starting in the one being changed, or as near it as there is one."""
        begin = nearest_folder(as_text(start)) or nearest_folder(self._app.options.folder)
        return self._dialog(webview.FileDialog.FOLDER, directory=str(begin or ""))

    def pick_file(self, purpose: object) -> str | None:
        """Ask for a cookies.txt or a file of links."""
        types = {
            "cookies": ("Cookie files (*.txt)", "All files (*.*)"),
            "links": ("Text or link files (*.txt;*.url;*.csv;*.html)", "All files (*.*)"),
        }
        return self._dialog(webview.FileDialog.OPEN, file_types=types.get(as_text(purpose), ()))

    def read_links(self, path: object) -> str:
        """Return the links in a file the user picked, one per line."""
        source = Path(as_text(path))
        if not source.is_file() or source.stat().st_size > LINK_FILE_LIMIT:
            return ""
        return "\n".join(extract_urls(source.read_text(encoding="utf-8", errors="replace")))

    def _dialog(
        self,
        kind_of: webview.FileDialog,
        *,
        directory: str = "",
        save_filename: str = "",
        file_types: tuple[str, ...] = (),
    ) -> str | None:
        window = self._app.window
        if window is None:
            return None
        chosen = window.create_file_dialog(
            kind_of, directory=directory, save_filename=save_filename, file_types=file_types
        )
        return str(chosen[0]) if chosen else None

    # --- history ---

    def playlists(self) -> list[dict[str, object]]:
        """Return the playlists."""
        return library.playlists()

    def save_playlist(self, playlist: object) -> list[dict[str, object]]:
        """Store a new or changed playlist and return them all."""
        return library.save_playlist(playlist)

    def delete_playlist(self, playlist_id: object) -> list[dict[str, object]]:
        """Drop a playlist and return the rest."""
        return library.delete_playlist(as_text(playlist_id))

    def history(self) -> Data:
        """Return every finished download, and the totals."""
        history = self._app.queue.history
        return {"entries": history.entries, "stats": history.stats()}

    def forget(self, entry_id: object) -> None:
        """Drop one history record."""
        self._app.queue.history.forget(as_text(entry_id))

    def clear_history(self) -> None:
        """Drop every history record."""
        self._app.queue.history.clear()

    def export_history(self) -> bool:
        """Save the history as a spreadsheet the user places."""
        target = self._dialog(webview.FileDialog.SAVE, save_filename="keepsake-history.csv")
        if not target:
            return False
        self._app.queue.history.export(Path(target))
        return True

    # --- subscriptions ---

    def add_subscription(self, raw: object) -> bool:
        """Start watching something, and look at it straight away."""
        form = as_mapping(raw)
        made = self._app.subs.add({**form, "overrides": overrides_from(form.get("overrides"))})
        if made:
            self._app.check_subscription(made.id)
        return made is not None

    def update_subscription(self, sub_id: object, raw: object) -> None:
        """Change a subscription."""
        form = dict(as_mapping(raw))
        if "overrides" in form:
            form["overrides"] = overrides_from(form["overrides"])
        self._app.subs.update(as_text(sub_id), form)

    def remove_subscription(self, sub_id: object) -> None:
        """Stop watching something."""
        self._app.subs.remove(as_text(sub_id))

    def check_subscription(self, sub_id: object) -> None:
        """Look at one subscription now; "all" looks at every one."""
        if as_text(sub_id) == "all":
            self._app.check_all()
        else:
            self._app.check_subscription(as_text(sub_id))

    # --- archives ---

    def archives(self) -> list[Data]:
        """Return the archives that remember what was downloaded, named for people."""
        names = {sub.id: sub.name for sub in self._app.subs.items}
        found = library.archives()
        for entry in found:
            stem = Path(str(entry["file"])).stem
            entry["label"] = f"Subscription: {names[stem]}" if stem in names else str(entry["file"])
        return found

    def archive_entries(self, name: object) -> list[str]:
        """Return what one archive remembers."""
        path = library.archive_path(as_text(name))
        return library.entries(path) if path else []

    def archive_forget(self, name: object, lines: object) -> int:
        """Make an archive forget some downloads, so they can be fetched again."""
        path = library.archive_path(as_text(name))
        return library.forget(path, as_ids(lines)) if path else 0

    # --- signing in ---

    def sign_in(self, url: object) -> bool:
        """Open a site to sign into; its session is kept when the window closes."""
        return self._app.sign_in(as_text(url))

    def sign_ins(self) -> list[Mapping[str, object]]:
        """Return the sites signed into from Keepsake."""
        return cookies.sign_ins()

    def forget_sign_in(self, site: object) -> list[Mapping[str, object]]:
        """Forget a sign-in."""
        cookies.forget(as_text(site))
        return cookies.sign_ins()

    # --- the phone link, and files dragged in and out ---

    def phone(self, action: object = "") -> Data:
        """Turn the phone link on or off, or say how it is."""
        link = self._app.phone
        match as_text(action):
            case "on":
                try:
                    return link.start()
                except OSError as problem:
                    return {"on": False, "error": str(problem)}
            case "off":
                return link.stop()
            case "clear":
                return link.unsend()
            case _:
                return link.status()

    def send_to_phone(self, paths: object) -> Data:
        """Offer downloaded files to the phone."""
        found = [known(self._app, as_text(raw)) for raw in as_ids(paths)]
        return self._app.phone.send([path for path in found if path])

    def take_drop(self, where: object) -> Data:
        """Act on files just dropped on the window.

        Dropped on the phone link, they are offered to the phone. Anywhere else,
        pictures, videos and sounds are copied into the library, a cookies.txt
        becomes the sign-in, and the links in any other text file are returned.
        """
        app = self._app
        dropped, app.dropped = app.dropped, []
        files = [Path(raw) for raw in dict.fromkeys(dropped) if Path(raw).is_file()]
        if as_text(where) == "phone":
            return {"phone": app.phone.send(files)}
        links: list[str] = []
        taken: list[str] = []
        signed = ""
        for path in files:
            if kind(path):
                if app.take_in(path) != path:
                    taken.append(path.name)
            elif path.suffix.lower() in LINK_FILES and path.stat().st_size <= LINK_FILE_LIMIT:
                text = path.read_text(encoding="utf-8", errors="replace")
                if text.startswith(("# Netscape HTTP Cookie File", "# HTTP Cookie File")):
                    app.save_settings({"cookies": "file", "cookie_file": str(path)})
                    signed = path.name
                else:
                    links += extract_urls(text)
        return {
            "links": "\n".join(links),
            "taken": taken,
            "cookies": signed,
            "settings": app.options.dump(),
        }

    def drag_out(self, paths: object) -> int:
        """Drag downloaded files out of the window as Explorer would, until the button is let go."""
        found = [known(self._app, as_text(raw)) for raw in as_ids(paths)]
        files = [path for path in found if path and path.is_file()]
        return winapi.drag_out(self._app.hwnd, files) if files else 0

    # --- updates ---

    def update_tools(self, pin: object = "") -> bool:
        """Update yt-dlp and gallery-dl now, or install one yt-dlp version."""
        return self._app.updater.update_tools(self._app.options.ytdlp_channel, as_text(pin))

    def check_app_update(self) -> Data:
        """Look for a new Keepsake now."""
        updater = self._app.updater
        if updater.app["state"] not in ("checking", "downloading", "ready"):
            threading.Thread(target=updater.check, kwargs={"apply": True}, daemon=True).start()
        return updater.app

    def restart(self) -> None:
        """Restart, finishing an update."""
        self._app.restart()
