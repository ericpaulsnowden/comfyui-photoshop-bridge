"""Runtime context that decouples ``cpsb`` from ComfyUI itself.

Every other module in this package receives a :class:`CpsbContext` instead of
importing ``server`` or ``folder_paths`` directly. The real context is built
exactly once, in the top-level ``__init__.py``, from ComfyUI's own
``server.PromptServer`` and ``folder_paths`` modules. Tests build a fake
context that points at ``tmp_path`` directories and records emitted events,
so the rest of ``cpsb`` is fully testable without ComfyUI installed.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import stat
import threading
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

logger = logging.getLogger("cpsb")

#: Signature of the callable used to push a websocket event to every
#: connected ComfyUI frontend client (``PromptServer.instance.send_sync`` in
#: production).
SendEvent = Callable[[str, dict], None]

#: The managed-folder name used when the setting is empty or invalid.
DEFAULT_MANAGED_FOLDER_NAME = "photoshop"

#: Default values for every backend-persisted setting (PROTOCOL.md §2,
#: ``GET/POST /cpsb/settings``).
DEFAULT_SETTINGS: dict[str, Any] = {
    "photoshop_path": "",
    "debounce_ms": 800,
    "cleanup_days": 14,
    "sibling_outputs": True,
    "managed_folder_name": DEFAULT_MANAGED_FOLDER_NAME,
}


def sanitize_managed_name(raw: Any) -> str:
    """Reduce a ``managed_folder_name`` value to one safe path segment.

    The managed-folder name becomes a directory under ComfyUI's ``input/``
    and is echoed into image subfolders the frontend fetches, so it must be
    a single, benign path component. Anything containing a path separator or
    a parent reference, or that is empty/whitespace once stripped, falls back
    to :data:`DEFAULT_MANAGED_FOLDER_NAME`. Applied both when a value is
    written (``POST /cpsb/settings``) and when it is read (defense in depth
    against a hand-edited ``cpsb.json``).

    Args:
        raw: The candidate value (any type; non-strings are rejected).

    Returns:
        A safe single-segment folder name.
    """
    if not isinstance(raw, str):
        return DEFAULT_MANAGED_FOLDER_NAME
    name = raw.strip()
    if not name:
        return DEFAULT_MANAGED_FOLDER_NAME
    if name in (".", ".."):
        return DEFAULT_MANAGED_FOLDER_NAME
    if any(sep in name for sep in ("/", "\\", os.sep)) or (os.altsep and os.altsep in name):
        return DEFAULT_MANAGED_FOLDER_NAME
    return name


def replace_into_place(
    tmp_path: Path, dest: Path, on_placed: Callable[[], None] | None = None
) -> None:
    """Move the finished *tmp_path* onto *dest*, replacing what is there.

    ``os.replace`` does this atomically on an ordinary filesystem. An SMB
    share mounted through the Linux desktop (gvfs) refuses it with
    ``FileExistsError`` when *dest* exists, although a rename to a free name
    works there. On that error the existing file is moved aside to a sibling,
    the new one takes its name, and the sibling is removed. If the new file
    cannot take the name, the old one is moved back and the error propagates;
    if even that fails, the error names the sibling holding the old version.

    The sibling's name starts with a dot and ends in ``.bak``, never ``.psd``:
    the save watcher and every PSD listing skip it. *on_placed* runs as soon
    as *dest* is the new file, before the sibling is removed (which can be
    slow on a share). The caller removes *tmp_path* on failure. Same recovery
    as comfyui-premiere-bridge's ``cprb.context.replace_into_place``.
    """
    aside = _put_in_place(tmp_path, dest)
    if on_placed is not None:
        on_placed()
    if aside is None:
        return
    try:
        aside.unlink()
    except OSError as exc:
        logger.warning(
            "cpsb: saved %s, but the previous version could not be removed and is still at %s (%s)",
            dest,
            aside,
            exc,
        )


def _put_in_place(tmp_path: Path, dest: Path) -> Path | None:
    """The renames of :func:`replace_into_place`; returns the sibling the old
    file was moved to, or ``None`` where that was not needed."""
    try:
        os.replace(tmp_path, dest)
        return None
    except FileExistsError:
        # Only a file is ever moved aside. Not Path.is_dir(): on Python 3.14 it
        # answers False when the lookup itself fails.
        with contextlib.suppress(FileNotFoundError):
            if stat.S_ISDIR(os.stat(dest).st_mode):
                raise
    aside = dest.with_name(f".cpsb-{os.urandom(4).hex()}.bak")
    try:
        os.rename(dest, aside)
    except FileNotFoundError:
        # *dest* vanished since the refusal: the name is free now.
        os.rename(tmp_path, dest)
        return None
    try:
        os.rename(tmp_path, dest)
    except BaseException as exc:
        try:
            os.rename(aside, dest)
        except OSError as restore_exc:
            # The old version is intact, but in a hidden file: say where.
            raise OSError(
                f"could not save {dest}: {exc}; the previous version is at {aside} "
                f"(moving it back failed: {restore_exc})"
            ) from exc
        raise
    return aside


class SettingsStore:
    """Thread-safe, disk-persisted store for the ``cpsb.json`` settings file.

    Backs the ``GET``/``POST /cpsb/settings`` routes (PROTOCOL.md §2). Reads
    are served from an in-memory copy; writes are merged and flushed to disk
    atomically (write-to-temp, then :func:`replace_into_place`) so a crash mid-write never leaves
    a truncated ``cpsb.json`` behind.
    """

    def __init__(self, path: Path, defaults: dict[str, Any] | None = None) -> None:
        """Load *path* into memory, seeding any missing key from *defaults*.

        Args:
            path: Location of the settings JSON file (``<user_dir>/cpsb.json``
                in production). Does not need to exist yet.
            defaults: Values used for keys absent from both the file and a
                prior in-memory state. Defaults to :data:`DEFAULT_SETTINGS`.
        """
        self._path = path
        self._defaults = dict(defaults if defaults is not None else DEFAULT_SETTINGS)
        self._lock = threading.Lock()
        self._data = self._load()

    def _load(self) -> dict[str, Any]:
        data = dict(self._defaults)
        if self._path.exists():
            try:
                stored = json.loads(self._path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                logger.warning("Could not read settings file %s: %s", self._path, exc)
            else:
                if isinstance(stored, dict):
                    data.update(stored)
                else:
                    logger.warning("Settings file %s did not contain a JSON object", self._path)
        return data

    def as_dict(self) -> dict[str, Any]:
        """Return a snapshot of every current setting."""
        with self._lock:
            return dict(self._data)

    def get(self, key: str, default: Any = None) -> Any:
        """Return a single setting's current value."""
        with self._lock:
            return self._data.get(key, default)

    def update(self, partial: dict[str, Any]) -> dict[str, Any]:
        """Merge *partial* into the stored settings and persist to disk.

        Args:
            partial: Keys to overwrite; keys already present and not in
                *partial* are left untouched.

        Returns:
            The full settings object after the merge.
        """
        with self._lock:
            self._data.update(partial)
            self._save()
            return dict(self._data)

    def _save(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = self._path.with_suffix(".json.tmp")
        tmp_path.write_text(json.dumps(self._data, indent=2, sort_keys=True), encoding="utf-8")
        replace_into_place(tmp_path, self._path)


def load_settings(user_dir: Path) -> SettingsStore:
    """Build the :class:`SettingsStore` backed by ``<user_dir>/cpsb.json``."""
    return SettingsStore(user_dir / "cpsb.json")


@dataclass
class CpsbContext:
    """Everything ``cpsb`` needs from its host, injected rather than imported.

    Attributes:
        input_dir: ComfyUI's ``input/`` directory. Handoffs live under
            ``input_dir / <managed_folder_name>`` (see :attr:`cpsb_input_dir`).
        output_dir: ComfyUI's ``output/`` directory (for sibling outputs).
        temp_dir: ComfyUI's ``temp/`` directory.
        user_dir: ComfyUI's per-user directory (settings persistence).
        send_event: Pushes a named event with a JSON-serializable payload to
            every connected frontend (``PromptServer.send_sync`` in
            production; a recording stub in tests).
        settings: The backend-persisted settings store.
    """

    input_dir: Path
    output_dir: Path
    temp_dir: Path
    user_dir: Path
    send_event: SendEvent
    settings: SettingsStore

    @property
    def managed_folder_name(self) -> str:
        """The current, sanitized ``managed_folder_name`` setting.

        Read (and re-sanitized) on every access so a live settings change is
        picked up by the next handoff without a restart, and a hand-edited
        ``cpsb.json`` can never smuggle in a path separator.
        """
        return sanitize_managed_name(
            self.settings.get("managed_folder_name", DEFAULT_MANAGED_FOLDER_NAME)
        )

    @property
    def cpsb_input_dir(self) -> Path:
        """The managed ``input/<managed_folder_name>/`` folder holding every handoff.

        The property name is stable (many call sites), but the folder it
        points at is the configurable ``managed_folder_name`` (default
        ``"photoshop"``), not a hardcoded ``"cpsb"``.
        """
        return self.input_dir / self.managed_folder_name
