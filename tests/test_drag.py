"""A file dragged out of the window hands over the real paths, from subfolders too."""

from pathlib import Path

from keepsake import winapi


def test_the_drag_carries_every_file(tmp_path: Path) -> None:
    """Explorer and chat apps read CF_HDROP, so that is what has to list the files."""
    (tmp_path / "sub").mkdir()
    first = tmp_path / "one clip.mp4"
    second = tmp_path / "sub" / "two é.jpg"
    first.write_bytes(b"x")
    second.write_bytes(b"y")
    winapi.ole32.OleInitialize(None)
    data = winapi.data_object([first, second])
    assert data
    try:
        assert winapi.dragged_names(data) == [str(first), str(second)]
    finally:
        winapi.com_call(data, 2)
