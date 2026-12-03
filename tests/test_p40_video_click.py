"""P40: 映像クリックで再生切替、左右ダブルクリックで 10秒シーク。"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TMP = os.path.join(BASE, "tmp_p40")
os.makedirs(TMP, exist_ok=True)
os.environ["MPLAYER_SESSION_FILE"] = os.path.join(TMP, "session.json")

from helpers import (check, finish, make_app, patch_message_boxes,  # noqa: E402
                     pump, silence, wait_until)

import time  # noqa: E402

from PySide6.QtCore import QEvent, QPoint, QPointF, Qt  # noqa: E402
from PySide6.QtGui import QMouseEvent  # noqa: E402
from PySide6.QtMultimedia import QMediaPlayer  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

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
    t0 = time.time()
    QTest.mouseClick(w.video, Qt.MouseButton.LeftButton, pos=center)
    check("single click pauses", wait_until(
        lambda: w.player.playbackState() == QMediaPlayer.PlaybackState.PausedState,
        3000))
    elapsed = time.time() - t0
    check("pause has no noticeable lag", elapsed < 0.2,
          f"elapsed={elapsed:.3f}s")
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
    # 実 GUI のダブルクリック列 (Press, Release, DblClick, Release) でも
    # 再生状態は変わらず、シークだけが反映される。
    seq_before = w.player.position()
    seq_state = w.player.playbackState()
    for etype in (QEvent.Type.MouseButtonPress, QEvent.Type.MouseButtonRelease,
                  QEvent.Type.MouseButtonDblClick, QEvent.Type.MouseButtonRelease):
        ev = QMouseEvent(etype, QPointF(right), QPointF(right),
                         Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton,
                         Qt.KeyboardModifier.NoModifier)
        QApplication.sendEvent(w.video, ev)
    pump(150)
    check("real dblclick sequence keeps state",
          w.player.playbackState() == seq_state,
          f"state={w.player.playbackState()}")
    check("real dblclick sequence seeks forward",
          w.player.position() >= seq_before + 9000,
          f"pos={w.player.position()} before={seq_before}")
    seq_after = w.player.position()

    left = QPoint(int(w.video.width() * 0.2), w.video.height() // 2)
    QTest.mouseDClick(w.video, Qt.MouseButton.LeftButton, pos=left)
    check("left dblclick seeks backward", wait_until(
        lambda: w.player.position() <= seq_after - 9000, 3000))
    after_left = w.player.position()
    check("backward is about 10s", abs((after_left - seq_after) + 10000) < 1500,
          f"delta={after_left - seq_after}")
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