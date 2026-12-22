"""The store never loses applications to a file it cannot use."""

import json

import pytest

from applications_mcp.store import FILE_NAME, Store


def _add(store, application_id):
    store.mutate(lambda state: state["applications"].update({application_id: {"application_id": application_id}}))


def _damaged(tmp_path):
    return sorted(tmp_path.glob(f"{FILE_NAME}.damaged-*"))


@pytest.mark.parametrize("content", ['{"applications": {"APP-1": {"applica', "[]", '{"applications": 7}', ""])
def test_a_damaged_file_is_kept_when_the_store_starts(tmp_path, content):
    (tmp_path / FILE_NAME).write_text(content, encoding="utf-8")
    store = Store(tmp_path)
    assert store.count() == 0
    _add(store, "APP-NEW")
    (kept,) = _damaged(tmp_path)
    assert kept.read_text(encoding="utf-8") == content
    assert Store(tmp_path).count() == 1


def test_a_file_damaged_under_a_running_store_loses_nothing(tmp_path):
    store = Store(tmp_path)
    _add(store, "APP-1")
    (tmp_path / FILE_NAME).write_text("{broken", encoding="utf-8")
    assert store.count() == 1
    _add(store, "APP-2")
    assert [p.read_text(encoding="utf-8") for p in _damaged(tmp_path)] == ["{broken"]
    assert set(json.loads((tmp_path / FILE_NAME).read_text(encoding="utf-8"))["applications"]) == {"APP-1", "APP-2"}


def test_a_file_that_cannot_be_opened_is_not_replaced(tmp_path, monkeypatch):
    store = Store(tmp_path)
    _add(store, "APP-1")
    before = (tmp_path / FILE_NAME).read_bytes()
    path_type = type(store.path)
    real_open = path_type.open

    def refused(self, mode="r", *args, **kwargs):
        if self.name == FILE_NAME and mode == "r":
            raise PermissionError(13, "Permission denied")
        return real_open(self, mode, *args, **kwargs)

    with monkeypatch.context() as patched:
        patched.setattr(path_type, "open", refused)
        with pytest.raises(PermissionError):
            Store(tmp_path)
        store._mtime_ns = 0  # another process rewrote the file
        with pytest.raises(PermissionError):
            _add(store, "APP-2")
        with pytest.raises(PermissionError):  # and it is not forgotten on the next call
            _add(store, "APP-2")
    assert (tmp_path / FILE_NAME).read_bytes() == before
    assert not _damaged(tmp_path)
    _add(store, "APP-2")
    assert Store(tmp_path).count() == 2


def test_a_change_that_was_not_written_is_not_kept(tmp_path, monkeypatch):
    store = Store(tmp_path)
    _add(store, "APP-1")

    def full(state):
        raise OSError(28, "No space left on device")

    with monkeypatch.context() as patched:
        patched.setattr(store, "_write", full)
        with pytest.raises(OSError):
            _add(store, "APP-2")
    assert store.count() == 1
    _add(store, "APP-3")
    assert set(Store(tmp_path).snapshot()["applications"]) == {"APP-1", "APP-3"}
