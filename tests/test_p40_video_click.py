"""P40: 映像クリックで再生切替、左右ダブルクリックで 10秒シーク。"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TMP = os.path.join(BASE, "tmp_p40")
os.makedirs(TMP, exist_ok=True)
os.environ["MPLAYER_SESSION_FILE"] = os.path.join(TMP, "session.json")

from helpers import check, finish, make_app, patch_message_boxes, silence, wait_until  # noqa: E402

from PySide6.QtCore import QPoint, Qt  # noqa: E402
from PySide6.QtMultimedia import QMediaPlayer  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402

from main import PlayerWindow  # noqa: E402


def main():
    patch_message_boxes()
    make_app()
    w = PlayerWindow()
    w.show()
    silence(w)
    check("media loaded", w.load(os.path.join(BASE, "test_60s.mp4")))
    check("playing", wait_until(
        lambda: w.player.playbackState() == QMediaPlayer.PlaybackState.PlayingState
        and w.player.position() > 500, 10000))
    check("duration allows 10s seek", w.player.duration() > 30000,
          f"duration={w.player.duration()}")

    center = QPoint(w.video.width() // 2, w.video.height() // 2)
    QTest.mouseClick(w.video, Qt.MouseButton.LeftButton, pos=center)
    check("single click pauses", wait_until(
        lambda: w.player.playbackState() == QMediaPlayer.PlaybackState.PausedState,
        3000))
    QTest.mouseClick(w.video, Qt.MouseButton.LeftButton, pos=center)
    check("single click resumes", wait_until(
        lambda: w.player.playbackState() == QMediaPlayer.PlaybackState.PlayingState,
        3000))

    w.player.pause()
    QTest.qWait(300)
    before = w.player.position()
    right = QPoint(int(w.video.width() * 0.8), w.video.height() // 2)
    QTest.mouseDClick(w.video, Qt.MouseButton.LeftButton, pos=right)
    check("right dblclick seeks forward", wait_until(
        lambda: w.player.position() >= before + 9000, 3000))
    after_right = w.player.position()
    check("forward is about 10s", abs((after_right - before) - 10000) < 1500,
          f"delta={after_right - before}")
    check("still paused after dblclick",
          w.player.playbackState() == QMediaPlayer.PlaybackState.PausedState)
    check("dblclick does not toggle fullscreen", not w.isFullScreen())
    check("no pending single click", not w._click_timer.isActive())

    left = QPoint(int(w.video.width() * 0.2), w.video.height() // 2)
    QTest.mouseDClick(w.video, Qt.MouseButton.LeftButton, pos=left)
    check("left dblclick seeks backward", wait_until(
        lambda: w.player.position() <= after_right - 9000, 3000))
    after_left = w.player.position()
    check("backward is about 10s", abs((after_left - after_right) + 10000) < 1500,
          f"delta={after_left - after_right}")
    check("still paused after left dblclick",
          w.player.playbackState() == QMediaPlayer.PlaybackState.PausedState)

    QTest.mouseClick(w.video, Qt.MouseButton.LeftButton, pos=center)
    check("single click still works after dblclick", wait_until(
        lambda: w.player.playbackState() == QMediaPlayer.PlaybackState.PlayingState,
        3000))
    w.close()
    return finish("P40video_click")


if __name__ == "__main__":
    sys.exit(main())