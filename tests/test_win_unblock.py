"""Regression: GitHub-Release zips mark extracted files with Mark-of-the-Web
(Zone.Identifier); clr_loader then fails to load Python.Runtime.dll
(pywebview#1215). self_unblock clears the marker from our install tree."""
import app.win_unblock as wu


class TestWinUnblock:
    def test_unblock_tree_removes_ads(self, tmp_path):
        (tmp_path / "a.dll").write_bytes(b"x")
        (tmp_path / "sub").mkdir()
        (tmp_path / "sub" / "b.dll").write_bytes(b"x")
        (tmp_path / "a.dll:Zone.Identifier").write_text("[ZoneTransfer]")
        (tmp_path / "sub" / "b.dll:Zone.Identifier").write_text("[ZoneTransfer]")
        removed = wu.unblock_tree(str(tmp_path))
        assert removed == 2
        assert not (tmp_path / "a.dll:Zone.Identifier").exists()
        assert not (tmp_path / "sub" / "b.dll:Zone.Identifier").exists()
        assert (tmp_path / "a.dll").read_bytes() == b"x"  # payload untouched

    def test_unblock_tree_noop_when_clean(self, tmp_path):
        (tmp_path / "a.dll").write_bytes(b"x")
        assert wu.unblock_tree(str(tmp_path)) == 0

    def test_has_mark(self, tmp_path):
        f = tmp_path / "x.dll"
        f.write_bytes(b"x")
        assert not wu.has_mark(str(f))
        (tmp_path / "x.dll:Zone.Identifier").write_text("[ZoneTransfer]")
        assert wu.has_mark(str(f))

    def test_self_unblock_noop_when_not_frozen(self, tmp_path, monkeypatch):
        # source checkout (not frozen): must be a no-op regardless of marks
        monkeypatch.setattr(wu.sys, "frozen", False, raising=False)
        marked = tmp_path / "app.dll:Zone.Identifier"
        marked.write_text("[ZoneTransfer]")
        monkeypatch.setattr(wu.os.path, "abspath", lambda p: str(tmp_path / "app.exe"))
        monkeypatch.setattr(wu.os.path, "dirname", lambda p: str(tmp_path))
        wu.self_unblock()
        assert marked.exists()  # untouched
