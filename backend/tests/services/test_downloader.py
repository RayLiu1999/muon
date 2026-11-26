import os

import pytest

from app.services import downloader


class _FakeYoutubeDL:
    """模擬 yt-dlp：記錄拿到的 cookiefile，並在結束時像真的一樣覆寫它。"""

    seen_cookiefiles: list[str | None] = []
    error: Exception = RuntimeError("Sign in to confirm you're not a bot")

    def __init__(self, opts: dict):
        self.cookiefile = opts.get("cookiefile")
        _FakeYoutubeDL.seen_cookiefiles.append(self.cookiefile)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        # yt-dlp 關閉時會把 cookie jar 寫回 cookiefile，這裡模擬登入 cookie 被清空
        if self.cookiefile:
            with open(self.cookiefile, "w") as file:
                file.write("# Netscape HTTP Cookie File\n")
        return False

    def extract_info(self, url: str, download: bool):
        raise _FakeYoutubeDL.error


@pytest.fixture
def master_cookies(tmp_path, monkeypatch):
    path = tmp_path / "cookies.txt"
    path.write_text("# Netscape HTTP Cookie File\n.youtube.com\tTRUE\t/\tTRUE\t0\tSID\tsecret\n")
    monkeypatch.setattr(downloader, "COOKIE_SOURCE_PATH", str(path))
    monkeypatch.setattr(downloader, "RETRY_SLEEP_SECONDS", 0)
    monkeypatch.setattr(downloader.yt_dlp, "YoutubeDL", _FakeYoutubeDL)
    _FakeYoutubeDL.seen_cookiefiles = []
    return path


def test_build_ydl_opts_uses_given_cookiefile():
    qc = downloader._get_quality_config("best")

    with_cookie = downloader._build_ydl_opts("task", qc, "m4a", None, "/tmp/copy.txt")
    without_cookie = downloader._build_ydl_opts("task", qc, "m4a", None)

    assert with_cookie["cookiefile"] == "/tmp/copy.txt"
    assert "cookiefile" not in without_cookie


def test_download_never_rewrites_master_cookie_file(master_cookies):
    original = master_cookies.read_text()

    downloader.download_audio_sync("abc", "task-1")

    assert master_cookies.read_text() == original
    # 每次重試都拿到不同的暫存副本，而且用完就刪除
    seen = _FakeYoutubeDL.seen_cookiefiles
    assert len(seen) == len(downloader.PLAYER_CLIENT_ATTEMPTS)
    assert len(set(seen)) == len(seen)
    assert all(path and path != str(master_cookies) for path in seen)
    assert not any(os.path.exists(path) for path in seen)
    assert downloader.download_tasks["task-1"]["status"] == "failed"


def test_download_without_master_cookie_file(master_cookies):
    master_cookies.unlink()

    downloader.download_audio_sync("abc", "task-2")

    assert set(_FakeYoutubeDL.seen_cookiefiles) == {None}
