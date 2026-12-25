"""CpsbContext / SettingsStore: sanitize_managed_name and the managed-folder
property (PROTOCOL.md §1/§2).
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from cpsb.context import (
    DEFAULT_MANAGED_FOLDER_NAME,
    CpsbContext,
    SettingsStore,
    replace_into_place,
    sanitize_managed_name,
)
from cpsb.load_psd import _list_psd_files
from cpsb.psd_io import PSD_EXTENSIONS
from cpsb.routes import _fs_list_scan


class TestSanitizeManagedName:
    """The managed-folder name becomes a directory under ``input/`` and is
    echoed into image subfolders the frontend fetches, so anything that
    isn't a single, benign path component must fall back to the default
    (PROTOCOL.md §2).
    """

    @pytest.mark.parametrize(
        "raw",
        [
            "../x",  # parent-reference traversal
            "a/b",  # embedded separator
            "a\\b",  # embedded backslash, unconditionally rejected
            "",  # empty
            "  ",  # whitespace-only
            ".",  # current-dir reference
            "..",  # parent-dir reference
            "/etc/passwd",  # absolute path
            "..\\..\\windows",  # traversal via backslash
        ],
        ids=[
            "parent-ref-traversal",
            "forward-slash",
            "backslash",
            "empty",
            "whitespace-only",
            "dot",
            "dotdot",
            "absolute-path",
            "backslash-traversal",
        ],
    )
    def test_hostile_strings_fall_back_to_default(self, raw: str) -> None:
        assert sanitize_managed_name(raw) == DEFAULT_MANAGED_FOLDER_NAME

    @pytest.mark.parametrize(
        "raw",
        [None, 123, 1.5, True, ["photoshop"], {"name": "photoshop"}],
        ids=["none", "int", "float", "bool", "list", "dict"],
    )
    def test_non_string_types_fall_back_to_default(self, raw: object) -> None:
        assert sanitize_managed_name(raw) == DEFAULT_MANAGED_FOLDER_NAME

    def test_os_sep_variant_falls_back_to_default(self) -> None:
        # Exercises the actual os.sep check on whatever platform the suite
        # runs on, distinct from the hardcoded "/" and "\\" literal checks
        # above (defense in depth: both are checked unconditionally,
        # regardless of the host OS's own separator).
        assert sanitize_managed_name(f"weird{os.sep}name") == DEFAULT_MANAGED_FOLDER_NAME

    def test_altsep_rejected_when_platform_has_one(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # os.altsep is None on POSIX; simulate a Windows-style alternate
        # separator so the os.altsep branch is exercised on every platform.
        monkeypatch.setattr(os, "altsep", "/")
        assert sanitize_managed_name("a/b") == DEFAULT_MANAGED_FOLDER_NAME

    def test_valid_name_passes_through_unchanged(self) -> None:
        assert sanitize_managed_name("my-photoshop-folder") == "my-photoshop-folder"

    def test_surrounding_whitespace_is_stripped(self) -> None:
        assert sanitize_managed_name("  photoshop  ") == "photoshop"

    def test_default_itself_passes_through(self) -> None:
        assert sanitize_managed_name(DEFAULT_MANAGED_FOLDER_NAME) == DEFAULT_MANAGED_FOLDER_NAME


@pytest.fixture
def context(tmp_path: Path) -> CpsbContext:
    input_dir = tmp_path / "input"
    input_dir.mkdir()
    return CpsbContext(
        input_dir=input_dir,
        output_dir=tmp_path / "output",
        temp_dir=tmp_path / "temp",
        user_dir=tmp_path / "user",
        send_event=lambda event, payload: None,
        settings=SettingsStore(tmp_path / "user" / "cpsb.json"),
    )


class TestManagedFolderNameProperty:
    """``CpsbContext.managed_folder_name`` re-sanitizes on every access, so a
    live settings change (or a hand-edited ``cpsb.json``) can never smuggle
    a path separator into ``cpsb_input_dir``.
    """

    def test_defaults_when_unset(self, context: CpsbContext) -> None:
        assert context.managed_folder_name == DEFAULT_MANAGED_FOLDER_NAME
        assert context.cpsb_input_dir == context.input_dir / DEFAULT_MANAGED_FOLDER_NAME

    def test_reflects_a_valid_setting(self, context: CpsbContext) -> None:
        context.settings.update({"managed_folder_name": "custom-folder"})
        assert context.managed_folder_name == "custom-folder"
        assert context.cpsb_input_dir == context.input_dir / "custom-folder"

    def test_hostile_stored_value_still_sanitized_on_read(self, context: CpsbContext) -> None:
        # Bypasses sanitize_managed_name entirely, simulating a hand-edited
        # cpsb.json rather than a value that went through POST /cpsb/settings.
        context.settings.update({"managed_folder_name": "../../etc"})
        assert context.managed_folder_name == DEFAULT_MANAGED_FOLDER_NAME
        assert context.cpsb_input_dir == context.input_dir / DEFAULT_MANAGED_FOLDER_NAME

    def test_picks_up_a_live_change_without_restart(self, context: CpsbContext) -> None:
        assert context.managed_folder_name == DEFAULT_MANAGED_FOLDER_NAME
        context.settings.update({"managed_folder_name": "renamed"})
        assert context.managed_folder_name == "renamed"


def test_settings_are_saved_again_on_a_share_that_refuses_replace(
    tmp_path: Path, refusing_share: None
) -> None:
    path = tmp_path / "cpsb.json"
    SettingsStore(path).update({"debounce_ms": 100})
    SettingsStore(path).update({"debounce_ms": 200})

    assert SettingsStore(path).get("debounce_ms") == 200
    assert list(tmp_path.iterdir()) == [path]


class TestReplaceIntoPlaceOnAShareThatRefusesReplace:
    @pytest.fixture
    def target(self, tmp_path: Path, refusing_share: None) -> Path:
        target = tmp_path / "review.psd"
        target.write_bytes(b"old")
        return target

    @pytest.fixture
    def finished(self, target: Path) -> Path:
        finished = target.with_name("new.tmp")
        finished.write_bytes(b"new")
        return finished

    def test_the_old_file_comes_back_when_the_new_one_cannot_take_the_name(
        self, target: Path, finished: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        rename = os.rename

        def failing(src, dst) -> None:
            if src == finished:
                raise OSError("share went away")
            rename(src, dst)

        monkeypatch.setattr(os, "rename", failing)
        with pytest.raises(OSError, match="share went away"):
            replace_into_place(finished, target)

        assert target.read_bytes() == b"old"
        assert set(target.parent.iterdir()) == {target, finished}

    def test_a_failed_move_back_says_where_the_old_file_is(
        self, target: Path, finished: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        rename = os.rename

        def failing(src, dst) -> None:
            if dst == target:
                raise OSError("share went away")
            rename(src, dst)

        monkeypatch.setattr(os, "rename", failing)
        with pytest.raises(OSError) as raised:
            replace_into_place(finished, target)

        (kept,) = set(target.parent.iterdir()) - {finished}
        assert kept.read_bytes() == b"old"
        assert str(kept) in str(raised.value)

    def test_a_folder_with_that_name_is_left_alone(self, tmp_path: Path, refusing_share) -> None:
        folder = tmp_path / "review.psd"
        folder.mkdir()
        (folder / "keep.txt").write_text("keep", encoding="utf-8")
        finished = tmp_path / "new.tmp"
        finished.write_bytes(b"new")

        with pytest.raises(OSError):
            replace_into_place(finished, folder)

        assert (folder / "keep.txt").read_text(encoding="utf-8") == "keep"

    def test_nothing_is_moved_when_the_share_cannot_say_whether_it_is_a_folder(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Path.is_dir() answers False to a failed lookup on Python 3.14."""
        folder = tmp_path / "review.psd"
        folder.mkdir()
        (folder / "keep.txt").write_text("keep", encoding="utf-8")
        finished = tmp_path / "new.tmp"
        finished.write_bytes(b"new")

        with monkeypatch.context() as patched:
            real_stat = os.stat

            def failing_stat(path, *args, **kwargs):
                if str(path) == str(folder):
                    raise OSError(5, "Input/output error")
                return real_stat(path, *args, **kwargs)

            def refusing(src, dst) -> None:
                # The share stops answering only after the refusal.
                patched.setattr(os, "stat", failing_stat)
                patched.setattr(os.path, "isdir", lambda path: False)
                raise FileExistsError(17, "File exists", str(dst))

            patched.setattr(os, "replace", refusing)
            with pytest.raises(OSError):
                replace_into_place(finished, folder)

        assert (folder / "keep.txt").read_text(encoding="utf-8") == "keep"
        assert set(tmp_path.iterdir()) == {folder, finished}

    def test_an_old_file_that_cannot_be_removed_is_logged_and_not_listed(
        self,
        target: Path,
        finished: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        def locked(self: Path, missing_ok: bool = False) -> None:
            raise PermissionError("locked")

        monkeypatch.setattr(Path, "unlink", locked)
        with caplog.at_level("WARNING", logger="cpsb"):
            replace_into_place(finished, target)

        assert target.read_bytes() == b"new"
        (kept,) = set(target.parent.iterdir()) - {target}
        assert str(kept) in caplog.text
        # The Load PSD dropdown and the Browse dialog show only the PSD.
        assert _list_psd_files(target.parent) == [target.name]
        _, files, _ = _fs_list_scan(target.parent, PSD_EXTENSIONS)
        assert [entry["name"] for entry in files] == [target.name]
