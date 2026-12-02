"""最小限のWindows用動画プレイヤー (Python 3.11 + PySide6/QtMultimedia).

バックエンド: PySide6に同梱の FFmpeg プラグイン (ffmpegmediaplugin.dll +
avcodec/avformat/avutil/swresample/swscale) が標準で使われる。
外部の VLC / FFmpeg 手動インストールは不要。

機能:
1. ファイル選択で開く / 2. ドラッグ&ドロップ / 3. 再生・一時停止・停止
4. シークバー+再生位置表示 / 5. 音量+ミュート / 6. ウィンドウ追従表示
7. 全画面切替 / 8. 終了・エラー時の安全な処理
"""
from __future__ import annotations

import bisect
import json
import logging
import os
import random
import re
import sys
import tempfile
import time
import updater

from json_persistence import atomic_write_json

from PySide6.QtCore import QEvent, QPointF, Qt, QTimer, QUrl, Slot
from PySide6.QtGui import (
    QAction,
    QActionGroup,
    QColor,
    QDragEnterEvent,
    QDropEvent,
    QIcon,
    QKeySequence,
    QPainter,
    QPainterPath,
    QPen,
    QTextLayout,
    QTextOption,
)
from PySide6.QtMultimedia import (
    QAudioDevice,
    QAudioOutput,
    QMediaDevices,
    QMediaMetaData,
    QMediaPlayer,
)
from PySide6.QtMultimediaWidgets import QVideoWidget
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QDockWidget,
    QDialog,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QFrame,
    QMainWindow,
    QMenu,
    QMessageBox,
    QPushButton,
    QSlider,
    QStyle,
    QStyleOptionSlider,
    QToolTip,
    QTextBrowser,
    QVBoxLayout,
    QWidget,
)

SUPPORTED_FILTER = (
    "動画ファイル (*.mp4 *.mkv *.avi *.mov *.webm *.m4v *.mpg *.mpeg *.wmv);;すべてのファイル (*.*)"
)

# ドロップ/フォルダ走査で扱う拡張子 (小文字で比較)。
VIDEO_EXTS = {".mp4", ".mkv", ".avi", ".mov", ".webm", ".m4v", ".mpg", ".mpeg", ".wmv"}
SUBTITLE_EXTS = {".srt"}
# フォルダをドロップした時に収集する最大件数 (巨大フォルダ対策)。
DROP_MAX_FILES = 500
# 映像上のマウスホイール1回で変える音量 (0-100)。
VOLUME_STEP = 5
# A-B リピートの最短区間 (ms)。これ未満しか離れていない B 点は受け付けない
# (位置更新の粒度で A と B が同一点になり、無限ループになるのを防ぐ)。
AB_MIN_GAP_MS = 500
# 字幕の遅延 (同期ズレ) 調整。1 回の操作で動かす量と、動かせる上限。
SUB_DELAY_STEP_MS = 100
SUB_DELAY_LIMIT_MS = 10000
# ファイル単位の字幕遅延を覚えておく件数 (最後に触ったものから残す)。
SUB_DELAY_MAX_ENTRIES = 100


def format_sub_delay(ms: int) -> str:
    """字幕遅延の表示 (例: +0.2 秒 / -0.1 秒 / 0 秒)。"""
    if not ms:
        return "0 秒"
    return f"{ms / 1000:+.1f} 秒"


def clamp_sub_delay(ms: int) -> int:
    """字幕遅延を上限内 (±SUB_DELAY_LIMIT_MS) に丸める。"""
    return max(-SUB_DELAY_LIMIT_MS, min(SUB_DELAY_LIMIT_MS, int(ms)))


def audio_device_key(device: QAudioDevice) -> str:
    """音声出力先の ID を session.json 用の文字列にする (既定は '')。"""
    if device.isNull():
        return ""
    return bytes(device.id()).hex()


def sanitize_sub_delay_map(value, limit=SUB_DELAY_MAX_ENTRIES) -> dict[str, int]:
    """保存された「ファイル単位の字幕遅延」を検証し、使える分だけ返す。

    - dict でない、キーが文字列でない、値が整数でない (真偽値を含む) ものは捨てる
    - 値は遅延の上限内に丸める
    - キーは recent_key() で正規化し、パスの表記違いは同じファイルとしてまとめる
    - 上限を超えた分は古い方から落とす
    """
    out: dict[str, int] = {}
    if not isinstance(value, dict):
        return out
    for path, ms in value.items():
        if isinstance(path, str) and isinstance(ms, int) and not isinstance(ms, bool):
            out[recent_key(path)] = clamp_sub_delay(ms)
    while len(out) > limit:
        out.pop(next(iter(out)))
    return out


def remember_sub_delay(mapping, path, ms: int,
                       limit=SUB_DELAY_MAX_ENTRIES) -> dict[str, int]:
    """ファイル単位の字幕遅延を更新した写しを返す。

    - 0 に戻したら「覚えていない」状態に戻す (次に開いたときは 0 から)
    - 同じファイルは最後の位置へ移す (上限で落とすとき古い順に落とすため)
    """
    out = dict(mapping)
    if not path:
        return out
    out.pop(path, None)
    if ms:
        out[path] = clamp_sub_delay(ms)
    while len(out) > limit:
        out.pop(next(iter(out)))
    return out


def is_video_file(path: str) -> bool:
    return os.path.splitext(path)[1].lower() in VIDEO_EXTS


def collect_video_files(path: str, recursive: bool = True,
                        limit: int = DROP_MAX_FILES) -> list[str]:
    """ファイル/フォルダから動画ファイルを集める。

    フォルダは既定で再帰的に走査し、名前順 (フォルダも名前順) で返す。
    隠しフォルダ (先頭 '.') は除外し、limit 件で打ち切る。
    """
    if os.path.isfile(path):
        return [path] if is_video_file(path) else []
    if not os.path.isdir(path):
        return []
    out: list[str] = []
    if recursive:
        for root, dirs, files in os.walk(path):
            dirs[:] = sorted(d for d in dirs if not d.startswith("."))
            for name in sorted(files):
                if is_video_file(name):
                    out.append(os.path.join(root, name))
                    if len(out) >= limit:
                        return out
    else:
        for name in sorted(os.listdir(path)):
            p = os.path.join(path, name)
            if os.path.isfile(p) and is_video_file(p):
                out.append(p)
                if len(out) >= limit:
                    return out
    return out

APP_NAME = "シンプル動画プレイヤー"
__version__ = "1.30.5"

# ダーク基調の共通スタイル。字幕ラベルは個別にスタイルを上書きする。
APP_STYLESHEET = """
QMainWindow, QWidget#central_surface { background: #0d1119; }
QWidget#control_bar {
    background: #151a24;
    border-top: 1px solid #2b3444;
}
QPushButton {
    background: #232b39;
    color: #e8edf6;
    border: 1px solid #374154;
    border-radius: 8px;
    padding: 5px 10px;
    min-height: 22px;
}
QPushButton:hover { background: #2d384b; border-color: #52637e; }
QPushButton:pressed { background: #1a2130; }
QPushButton:checked { background: #244a7c; border-color: #5b9bff; color: #ffffff; }
QPushButton:disabled { background: #1a202b; color: #707b8f; border-color: #262e3c; }
QPushButton#btn_play {
    background: #3b82f6; border-color: #3b82f6; color: #ffffff;
    font-weight: 700; min-width: 76px;
}
QPushButton#btn_play:hover { background: #5594ff; }
QPushButton#btn_play:disabled { background: #25365a; color: #8b9ab8; border-color: #2b3d63; }
QPushButton#btn_fullscreen { min-width: 70px; }
QFrame#control_separator { color: #303a4b; background: #303a4b; }
QWidget#update_toast {
    background: rgba(13, 17, 25, 235);
    border: 1px solid #3a4658;
    border-radius: 10px;
}
QLabel#update_toast_icon { font-weight: 700; min-width: 14px; }
QLabel#update_toast_label { color: #e8edf6; font-weight: 600; }
QPushButton#update_toast_close {
    background: transparent; border: none; color: #93a3bd;
    padding: 0; min-height: 0; font-size: 16px;
}
QSlider { background: transparent; }
QSlider::groove:horizontal {
    height: 8px; background: #2b3240; border-radius: 4px;
}
QSlider::sub-page:horizontal {
    background: #3b82f6; border-radius: 4px; margin: -4px 0;
}
QSlider::add-page:horizontal {
    background: #2b3240; border-radius: 4px; margin: -4px 0;
}
QSlider::handle:horizontal {
    width: 16px; height: 16px; margin: -4px 0;
    border-radius: 8px; background: #e8edf6; border: 1px solid #8e97a8;
}
QSlider::handle:horizontal:hover { background: #ffffff; border-color: #6ea8ff; }
QSlider:disabled::sub-page:horizontal { background: #485064; }
QLabel#time_label { color: #e8edf6; font-size: 14px; font-weight: 700; }
QLabel#remaining_label { color: #9aa5b8; font-size: 12px; font-weight: 600; }
QLabel#volume_label { color: #9aa5b8; font-size: 12px; }
QLabel#ab_label, QLabel#shot_label {
    color: #cfe0ff; background: #213451; border: 1px solid #35578a;
    border-radius: 6px; padding: 3px 8px; font-size: 12px;
}
QLabel#empty_hint {
    color: #9aa8c0; font-size: 15px;
    padding: 26px 32px;
    border: 1px dashed #38445a; border-radius: 14px;
    background: rgba(16, 22, 32, 230);
}
QMenuBar { background: #151a24; color: #dbe2ee; padding: 2px 4px; }
QMenuBar::item:selected { background: #244a7c; border-radius: 4px; }
QMenu { background: #1b202a; color: #e6e9f0; border: 1px solid #374154; }
QMenu::item { padding: 6px 24px; }
QMenu::item:selected { background: #244a7c; }
QMenu::separator { height: 1px; background: #2f3746; }
QToolTip {
    background: #202938; color: #e8edf6;
    border: 1px solid #4a5a75; border-radius: 6px; padding: 4px 8px;
}
QDockWidget#playlist_dock { background: #151a24; }
QDockWidget#playlist_dock::title { color: #dbe2ee; padding: 6px; }
QListWidget#playlist_view {
    background: #10151e; color: #dbe2ee;
    border: 1px solid #2b3444; border-radius: 8px;
    alternate-background-color: #151b26;
    selection-background-color: #244a7c;
    padding: 4px;
}
QListWidget#playlist_view::item { padding: 6px 8px; border-radius: 4px; }
"""


def _resource_path(rel: str) -> str:
    """同梱リソースのパスを解決する (PyInstaller の _MEIPASS にも対応)。"""
    base = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(base, rel)


ICON_PATH = _resource_path(os.path.join("assets", "app.ico"))

# 状態ファイルはユーザー領域に置く (Program Files 配下でも書き込めるように)。
STATE_DIR = os.environ.get(
    "MPLAYER_STATE_DIR",
    os.path.join(os.environ.get("LOCALAPPDATA") or os.path.expanduser("~"), "mplayer"),
)
LEGACY_STATE_DIR = os.path.dirname(os.path.abspath(__file__))
RESUME_EXPLICIT = "MPLAYER_RESUME_FILE" in os.environ
SESSION_EXPLICIT = "MPLAYER_SESSION_FILE" in os.environ
RESUME_FILE = os.environ.get("MPLAYER_RESUME_FILE", os.path.join(STATE_DIR, "resume.json"))
SESSION_FILE = os.environ.get("MPLAYER_SESSION_FILE", os.path.join(STATE_DIR, "session.json"))


def load_state_json(path: str, name: str, explicit: bool) -> dict:
    """新配置を読み、無ければ旧配置 (exeと同じフォルダ) から移行読み込みする。"""
    candidates = [path]
    if not explicit:
        legacy = os.path.join(LEGACY_STATE_DIR, name)
        if legacy != path:
            candidates.append(legacy)
    for candidate in candidates:
        if not os.path.isfile(candidate):
            continue
        try:
            with open(candidate, encoding="utf-8") as f:
                data = json.load(f)
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}
    return {}
RESUME_MAX_ENTRIES = 100
RESUME_MIN_MS = 5000       # 先頭側: これより手前は記憶しない (上限値)
RESUME_TAIL_MS = 10000     # 終端側: これより終端に近いと記憶しない (上限値)
# 上の固定値のままだと「記憶できる範囲」が動画より長くなり、15 秒未満の
# 動画は常に対象外になる (30 秒の動画も 5〜20 秒しか記憶できない)。
# 短い動画では動画長に合わせて余裕を縮める。
RESUME_HEAD_DIV = 10       # 先頭側の余裕は動画長の 1/10 まで下げる
RESUME_TAIL_DIV = 5        # 終端側の余裕は動画長の 1/5 まで下げる

# プレイリストのリピート 3 モード。この並び順 = ボタン/キーを押したときの巡回順。
REPEAT_MODES = ("off", "one", "all")
REPEAT_MENU_LABELS = {
    "off": "リピートなし",
    "one": "1 本リピート",
    "all": "全曲リピート",
}
REPEAT_SHORT_LABELS = {"off": "なし", "one": "1 本", "all": "全曲"}

# 「最近使ったファイル」の保持件数 (メニューに出る件数も同じ)。
RECENT_MAX = 10

# ウィンドウ位置・サイズの既定値と下限。保存値が壊れていたり、モニタ構成が
# 変わって画面外になっていたりしたときは既定 (960x600) で開く。
WINDOW_DEFAULT_W = 960
WINDOW_DEFAULT_H = 600
WINDOW_MIN_W = 480
WINDOW_MIN_H = 320
# 画面内に最低これだけ見えていれば許容する (端に寄せた配置を弾かないため)
WINDOW_MIN_VISIBLE_W = 100
WINDOW_MIN_VISIBLE_H = 40


def resume_head_ms(dur: int) -> int:
    """先頭付近を「先頭とみなす」余裕 (ms)。短い動画では動画長に合わせて縮める。"""
    if dur <= 0:
        return RESUME_MIN_MS
    return min(RESUME_MIN_MS, dur // RESUME_HEAD_DIV)


def resume_tail_ms(dur: int) -> int:
    """終端付近を「視聴済みとみなす」余裕 (ms)。短い動画では縮める。"""
    if dur <= 0:
        return RESUME_TAIL_MS
    return min(RESUME_TAIL_MS, dur // RESUME_TAIL_DIV)


def resume_pos_saveable(pos: int, dur: int) -> bool:
    """この位置を「続きから再生」用に記憶してよいか。

    先頭付近 (見始めたばかり) と終端付近 (見終わった) は記憶しない。
    余裕は動画長に応じて縮めるので、短い動画でも途中再開できる。
    """
    if dur <= 0:
        return False
    return resume_head_ms(dur) < pos < dur - resume_tail_ms(dur)


def sanitize_window_rect(x, y, w, h, screens=()) -> tuple[int, int, int, int] | None:
    """保存されたウィンドウの位置・サイズを検証し、使える矩形を返す。

    使えないときは None (呼び出し側は既定のサイズ・位置で開く)。

    - 数値でない値 (文字列・真偽値・None) は不可
    - サイズは下限〜画面の大きさに丸める
    - 画面内にほとんど見えない位置 (画面外・モニタ構成の変更) は不可
    """
    if not all(isinstance(v, int) and not isinstance(v, bool)
               for v in (x, y, w, h)):
        return None
    areas = [s.availableGeometry() for s in screens] if screens else []
    if not areas:
        # 画面情報が取れない環境では下限だけ適用して受け入れる
        return (x, y, max(w, WINDOW_MIN_W), max(h, WINDOW_MIN_H))
    max_w = max(WINDOW_MIN_W, max(a.width() for a in areas))
    max_h = max(WINDOW_MIN_H, max(a.height() for a in areas))
    w = min(max(w, WINDOW_MIN_W), max_w)
    h = min(max(h, WINDOW_MIN_H), max_h)
    for a in areas:
        # 左上が画面内にあれば通常の配置
        if (a.x() <= x < a.x() + a.width()
                and a.y() <= y < a.y() + a.height()):
            return (x, y, w, h)
    for a in areas:
        # 左上が外でも、最低限見えていれば掴めるので許容する
        overlap_w = min(x + w, a.x() + a.width()) - max(x, a.x())
        overlap_h = min(y + h, a.y() + a.height()) - max(y, a.y())
        if overlap_w >= WINDOW_MIN_VISIBLE_W and overlap_h >= WINDOW_MIN_VISIBLE_H:
            return (x, y, w, h)
    return None


def recent_key(path: str) -> str:
    """履歴の重複判定に使うキー (大文字小文字や ./ や .. の違いを吸収する)。"""
    return os.path.normcase(os.path.abspath(path))


def recent_add(paths, path: str, limit: int = RECENT_MAX) -> list[str]:
    """履歴の先頭に path を足す。

    同じファイル (大文字小文字・相対パスの違いを無視して同一) は 1 つにまとめ、
    最後に開いたものが先頭に来る。上限を超えた分は古い方から落とす。
    """
    kept = [p for p in paths if isinstance(p, str)]
    if not path:
        return kept[:limit]
    absolute = os.path.abspath(path)
    key = recent_key(absolute)
    out = [absolute]
    for p in kept:
        if recent_key(p) != key:
            out.append(p)
    return out[:limit]


def recent_prune(paths, exists=os.path.isfile) -> list[str]:
    """存在しないファイルを履歴から除く (順序は保つ)。

    exists はテストで差し替えられるように引数にしてある。
    """
    return [p for p in paths if isinstance(p, str) and exists(p)]


def format_ms(ms: int) -> str:
    if ms <= 0:
        return "00:00"
    s = ms // 1000
    m, s = divmod(s, 60)
    h, m = divmod(m, 60)
    if h > 0:
        return f"{h:02d}:{m:02d}:{s:02d}"
    return f"{m:02d}:{s:02d}"


def _write_json_atomic(path: str, data, **kwargs) -> None:
    """JSON を一時ファイル経由で書き換える (途中終了で壊れないように)。"""
    directory = os.path.dirname(os.path.abspath(path)) or "."
    os.makedirs(directory, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".mplayer-", suffix=".json", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, **kwargs)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except Exception:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


# ---------- 1 フレーム送り ----------
FRAME_STEP_FALLBACK_MS = 33  # fps が取れないときの 1 フレーム (約 30fps)


def frame_step_ms_for(fps) -> int:
    """fps から 1 フレームの長さ (ms) を求める。

    取得できない・異常な値のときは 33ms (約 30fps) とみなす。
    """
    try:
        value = float(fps)
    except (TypeError, ValueError):
        return FRAME_STEP_FALLBACK_MS
    if not 0.5 <= value <= 240:
        return FRAME_STEP_FALLBACK_MS
    return max(1, int(round(1000.0 / value)))


def _fmt_resolution(size) -> str:
    try:
        if size is not None and size.width() > 0 and size.height() > 0:
            return f"{size.width()} x {size.height()}"
    except Exception:
        pass
    return ""


def _fmt_fps(rate) -> str:
    try:
        value = float(rate)
    except (TypeError, ValueError):
        return ""
    return f"{value:g} fps" if value > 0 else ""


def _fmt_kbps(bits) -> str:
    try:
        value = int(bits)
    except (TypeError, ValueError):
        return ""
    return f"{value / 1000:.0f} kbps" if value > 0 else ""


def _fmt_hdr(flag) -> str:
    return "あり" if flag else ""


def _fmt_bytes(size) -> str:
    try:
        value = int(size)
    except (TypeError, ValueError):
        return ""
    return f"{value / (1024 * 1024):.1f} MB ({value:,} バイト)"


def _fmt_codec(value) -> str:
    """コーデックの enum を表示用の名前にする (判別できなければ空)。"""
    name = getattr(value, "name", None)
    if isinstance(name, str) and name and name != "Unknown":
        return name
    text = str(value)
    return "" if (not text or text.startswith("<")) else text


# プロパティに表示する項目。取得できないキーは例外を握って省く
# (PySide6 6.12 + FFmpeg ではコーデックの enum が変換できず取得できない)。
META_ROWS = [
    ("解像度", QMediaMetaData.Key.Resolution, _fmt_resolution),
    ("フレームレート", QMediaMetaData.Key.VideoFrameRate, _fmt_fps),
    ("映像コーデック", QMediaMetaData.Key.VideoCodec, _fmt_codec),
    ("音声コーデック", QMediaMetaData.Key.AudioCodec, _fmt_codec),
    ("映像ビットレート", QMediaMetaData.Key.VideoBitRate, _fmt_kbps),
    ("音声ビットレート", QMediaMetaData.Key.AudioBitRate, _fmt_kbps),
    ("HDR", QMediaMetaData.Key.HasHdrContent, _fmt_hdr),
]


def _parse_srt_timestamp(text: str) -> int:
    """'00:00:01,500' / '00:01:02.250' / '01:02' をミリ秒に変換する。"""
    t = text.strip().replace(",", ".")
    parts = t.split(":")
    if len(parts) == 3:
        h, m, sec = parts
    elif len(parts) == 2:
        h, (m, sec) = 0, parts
    else:
        raise ValueError(f"bad timestamp: {text!r}")
    return int(h) * 3600000 + int(m) * 60000 + int(round(float(sec) * 1000))


def _is_srt_timestamp_line(line: str) -> bool:
    """SRT のタイムスタンプ行かどうか (本文の矢印と区別する)。"""
    return "-->" in line and bool(re.search(r"\d{1,2}:\d{2}", line))


def parse_srt(text: str) -> list[tuple[int, int, str]]:
    """SRT文字列を (開始ms, 終了ms, 本文) のリストに変換する。

    空行区切りが無い SRT も扱える。不正なブロックは黙って読み飛ばす。
    """
    normalized = text.replace("\r\n", "\n").replace("\r", "\n").lstrip("\ufeff")
    lines = normalized.split("\n")
    cues: list[tuple[int, int, str]] = []
    i = 0
    while i < len(lines):
        if not _is_srt_timestamp_line(lines[i]):
            i += 1
            continue
        left, _, right = lines[i].partition("-->")
        try:
            start = _parse_srt_timestamp(left)
            # 末尾に座標等が付く形式 ("... --> 00:00:02,000 X1:..") を許容
            end = _parse_srt_timestamp(right.strip().split()[0])
        except Exception:
            i += 1
            continue
        body_lines: list[str] = []
        i += 1
        while i < len(lines) and not _is_srt_timestamp_line(lines[i]):
            stripped = lines[i].strip()
            # 次のcueの番号行は本文に含めない
            if (stripped.isdigit() and i + 1 < len(lines)
                    and _is_srt_timestamp_line(lines[i + 1])):
                break
            body_lines.append(lines[i])
            i += 1
        body = "\n".join(body_lines).strip()
        if body:
            cues.append((start, end, body))
    cues.sort(key=lambda c: c[0])
    return cues


# 字幕の文字コード選択肢。auto は BOM/UTF-8/CP932 を順に試す。
SUB_ENCODINGS = ("auto", "utf-8", "cp932")
_ENCODING_LABELS = {"auto": "自動", "utf-8": "UTF-8", "cp932": "Shift_JIS"}


def decode_subtitle_bytes(data: bytes, encoding: str = "auto") -> tuple[str, str]:
    """字幕のバイト列をテキストへ復号する。(本文, 採用した文字コード) を返す。

    日本語 SRT は UTF-8 と Shift_JIS(CP932) が混在するため、
    encoding="auto" では BOM → UTF-8(厳密) → CP932 の順に判定する。
    明示指定が失敗した場合も自動判定へフォールバックする (化けより安全)。
    """
    if encoding in ("utf-8", "cp932"):
        try:
            return data.decode(encoding), encoding
        except (UnicodeDecodeError, LookupError):
            pass

    if data.startswith(b"\xef\xbb\xbf"):
        return data.decode("utf-8-sig", errors="replace"), "utf-8"
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        return data.decode("utf-16", errors="replace"), "utf-16"

    for enc in ("utf-8", "cp932"):
        try:
            return data.decode(enc), enc
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace"), "utf-8"


# 字幕の配色とフォント。縁取り色は塗り色の輝度から自動で決める (黒地に黒を防ぐ)。
SUB_COLORS = (
    ("白", (255, 255, 255)),
    ("黒", (0, 0, 0)),
    ("黄", (255, 235, 59)),
    ("水色", (79, 195, 247)),
    ("緑", (124, 252, 0)),
    ("ピンク", (255, 128, 171)),
)
SUB_FONTS = (
    ("既定", ""),
    ("游ゴシック UI", "Yu Gothic UI"),
    ("メイリオ", "Meiryo"),
    ("MS ゴシック", "MS Gothic"),
    ("Segoe UI", "Segoe UI"),
)


def contrast_outline(rgb) -> tuple[int, int, int]:
    """塗り色の輝度から縁取り色 (黒 or 白) を選ぶ。"""
    r, g, b = (int(v) for v in rgb)
    lum = 0.299 * r + 0.587 * g + 0.114 * b
    return (0, 0, 0) if lum >= 128 else (255, 255, 255)


class SubtitleLabel(QLabel):
    """縁取り(アウトライン)付きの字幕ラベル。

    Qt の QLabel は文字の縁取りができないため、QTextLayout で折返しを計算し、
    QPainterPath で縁取り(太い線)と塗りを重ねて描画する。塗り色は設定でき、
    縁取り色は塗り色の輝度から自動で黒/白を選ぶ。背景の半透明帯も自前で描く。
    """

    INSET_X = 10.0
    INSET_Y = 2.0

    def __init__(self, parent=None):
        super().__init__(parent)
        self._outline = True
        self._outline_width = 3.0
        self._outline_color = QColor(0, 0, 0)
        self._fill_color = QColor(255, 255, 255)
        self._font_family = ""
        # 背景 (半透明の黒帯)。縁取りラベル側で描画する (QSS は使わない)。
        self._bg_color = QColor(0, 0, 0, 150)
        self._bg_enabled = True

    def set_outline(self, enabled: bool, width: float | None = None) -> None:
        self._outline = bool(enabled)
        if width is not None:
            self._outline_width = max(0.0, float(width))
        self.update()

    def outline(self) -> bool:
        return self._outline

    def set_fill_color(self, rgb) -> None:
        """文字色を設定し、縁取り色を輝度から自動選択する。"""
        r, g, b = (int(v) for v in rgb)
        self._fill_color = QColor(r, g, b)
        self._outline_color = QColor(*contrast_outline((r, g, b)))
        self.update()

    def fill_color(self) -> QColor:
        return QColor(self._fill_color)

    def outline_color(self) -> QColor:
        return QColor(self._outline_color)

    def set_font_family(self, family: str) -> None:
        """字幕フォントのファミリ名を設定する ("" はシステム既定)。"""
        self._font_family = str(family or "")
        self.update()

    def font_family(self) -> str:
        return self._font_family

    def set_bg_enabled(self, enabled: bool) -> None:
        """背景の半透明帯を表示するかどうか。"""
        self._bg_enabled = bool(enabled)
        self.update()

    def bg_enabled(self) -> bool:
        return self._bg_enabled

    def paintEvent(self, event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        p.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)
        if self._bg_enabled:
            p.fillRect(self.rect(), self._bg_color)

        text = self.text()
        if not text:
            p.end()
            return

        font = self.font()
        avail = max(1.0, self.width() - 2 * self.INSET_X)
        layout = QTextLayout(text, font)
        option = QTextOption()
        option.setWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)
        option.setAlignment(self.alignment())
        layout.setTextOption(option)
        layout.beginLayout()
        lines = []
        height = 0.0
        while True:
            line = layout.createLine()
            if not line.isValid():
                break
            line.setLineWidth(avail)
            line.setPosition(QPointF(0.0, height))
            height += line.height()
            lines.append(line)
        layout.endLayout()

        top = max(self.INSET_Y,
                  (self.height() - height) / 2.0 + self.INSET_Y / 2.0)
        for line in lines:
            snippet = text[line.textStart(): line.textStart() + line.textLength()]
            if not snippet.strip():
                continue
            path = QPainterPath()
            path.addText(
                QPointF(self.INSET_X + line.x(),
                        top + line.y() + line.ascent()), font, snippet)
            if self._outline and self._outline_width > 0:
                pen = QPen(self._outline_color)
                pen.setWidthF(self._outline_width * 2.0)
                pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
                pen.setCapStyle(Qt.PenCapStyle.RoundCap)
                p.setPen(pen)
                p.setBrush(Qt.BrushStyle.NoBrush)
                p.drawPath(path)
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(self._fill_color)
            p.drawPath(path)
        p.end()


# キーボードショートカット (ヘルプ表示とテストで共用)。
SHORTCUTS = [
    ("Ctrl+O", "ファイルを開く"),
    ("Ctrl+S", "スクリーンショットを保存"),
    ("Space", "再生 / 一時停止"),
    ("← / →", "5秒戻る / 5秒進む"),
    ("Ctrl+← / Ctrl+→", "前の動画 / 次の動画"),
    ("↑ / ↓", "音量 +10 / -10"),
    ("M", "ミュート切替"),
    ("S", "字幕 ON / OFF"),
    ("A / B", "A-B リピートの A 点 / B 点を設定"),
    ("C", "A-B リピートを解除"),
    ("] / [", "再生速度 上げる / 下げる"),
    (", / .", "1 フレーム戻る / 進む"),
    ("Shift+, / Shift+.", "字幕を早める / 遅らせる (0.1 秒ずつ)"),
    ("Shift+S", "シャッフル再生の ON / OFF"),
    ("Shift+R", "リピート切替 (なし → 1 本 → 全曲)"),
    ("F / F11", "全画面切替"),
    ("Esc", "全画面を解除"),
    ("F1", "このヘルプを表示"),
]

# アクション識別子 -> 表示キー (説明は既存 SHORTCUTS を再利用)
ACTION_KEYS = {
    "open": "Ctrl+O", "shot": "Ctrl+S", "playpause": "Space",
    "seek_back": "←", "seek_fwd": "→",
    "prev_track": "Ctrl+←", "next_track": "Ctrl+→",
    "volume_up": "↑", "volume_down": "↓",
    "mute": "M", "subs": "S",
    "ab_a": "A", "ab_b": "B", "ab_clear": "C",
    "speed_up": "]", "speed_down": "[",
    "frame_back": ",", "frame_fwd": ".",
    "sub_delay_back": "Shift+,", "sub_delay_fwd": "Shift+.",
    "shuffle": "Shift+S", "repeat": "Shift+R",
    "fullscreen": "F / F11", "exit_fullscreen": "Esc", "help": "F1",
    "fullscreen_f": "F / F11",
}

FIRST_HINT_TEXT = "F1 でショートカット一覧を開けます。操作はメニューとボタンからもできます。"

MOUSE_HELP = [
    ("ダブルクリック", "全画面切替"),
    ("ホイール (映像上)", f"音量を {VOLUME_STEP} ずつ上下"),
    ("ドラッグ&ドロップ", "ファイル / フォルダを開く・プレイリストに追加"),
]

HELP_NOTES = [
    "フォルダをドロップすると、中の動画を名前順にまとめてプレイリストへ追加します (500件まで)。",
    "全画面では操作系が自動で隠れます。マウスを動かすと再表示されます (Esc で解除)。",
    "映像の上でマウスホイールを回すと音量を 5 ずつ調整できます。",
    "字幕の文字コードは自動判定します (「字幕」→「文字コード」で手動指定も可能)。",
    "「字幕」メニューからサイズ・位置・縁取り・文字色・フォントを変更できます。",
    "「字幕」メニューの「背景帯」で字幕の後ろの黒帯を消せます (既定は表示)。",
    "プレイリストはドラッグ、または「上へ」「下へ」で並べ替えできます (順序は保存されます)。",
    "Shift+S でシャッフル再生、Shift+R でリピート (なし → 1 本 → 全曲) を切り替えます (リスト下のボタンでも同じ)。",
    "終了時のウィンドウ位置・サイズ・プレイリストの表示状態を記憶し、次回起動時に復元します (画面外になっていたときは既定のサイズで開きます)。",
    "「ファイル」→「最近使ったファイル」に直近 10 件を残します (消えたファイルは自動で外れ、「履歴をクリア」で消せます)。",
    "A-B リピート: 再生中に A で開始点、B で終了点を決めると、その区間だけを繰り返します (C で解除)。",
    "Ctrl+S で現在のフレームをスクリーンショット (PNG) として動画と同じフォルダに保存します。",
    ", / . で 1 フレームずつ戻る / 進む (再生中に押すと一時停止してから移動します)。",
    "Shift+, / Shift+. で字幕を 0.1 秒ずつ早める / 遅らせます (字幕メニューの「遅延」からも操作できます)。",
    "字幕の遅延は動画ごとに覚えます (別の動画を開くと、その動画で前回合わせた値に戻ります)。",
    "「ファイル」→「プロパティ...」で解像度・フレームレート・ビットレートを確認できます。",
    "終了時に音量・速度・プレイリスト・字幕設定 (表示 ON/OFF 含む) を保存し、次回起動時に復元します。",
    "動画と同じフォルダに同名の .srt があれば、自動で読み込みます。",
    "音が出ないときは「再生」→「音声出力先」で出力先を切り替えてください (既定は OS の既定デバイスに追従します)。",
]

# HELP_NOTES のインデックスをカテゴリごとにまとめる (項目文は変更しない)。
HELP_CATEGORIES = [
    ("ファイル", (0, 9, 11, 15)),
    ("再生", (6, 7, 10, 12, 18)),
    ("字幕", (3, 4, 5, 13, 14, 17)),
    ("表示・設定", (1, 2, 8, 16)),
]


def build_help_html() -> str:
    """ヘルプダイアログの HTML を生成する。"""
    rows = "".join(
        f'<tr><td style="padding:2px 12px 2px 0;"><b>{k}</b></td>'
        f'<td style="padding:2px 0;">{v}</td></tr>'
        for k, v in SHORTCUTS)
    mouse = "".join(
        f'<tr><td style="padding:2px 12px 2px 0;"><b>{k}</b></td>'
        f'<td style="padding:2px 0;">{v}</td></tr>'
        for k, v in MOUSE_HELP)
    notes = "".join(
        f"<h5>{category}</h5><ul>"
        + "".join(f"<li>{HELP_NOTES[i]}</li>" for i in indexes)
        + "</ul>"
        for category, indexes in HELP_CATEGORIES
    )
    return (
        f"<h3>{APP_NAME} v{__version__}</h3>"
        "<h4>キーボードショートカット</h4>"
        f"<table cellspacing='0'>{rows}</table>"
        "<h4>マウス操作</h4>"
        f"<table cellspacing='0'>{mouse}</table>"
        "<h4>ヒント</h4>"
        f"<ul>{notes}</ul>"
    )


class HelpDialog(QDialog):
    """ショートカット一覧と使い方のヒントを表示する非モーダルダイアログ。"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("ヘルプ / ショートカット")
        self.setModal(False)
        self.resize(560, 460)
        layout = QVBoxLayout(self)
        self.browser = QTextBrowser(self)
        self.browser.setObjectName("help_browser")
        self.browser.setOpenExternalLinks(True)
        self.browser.setHtml(build_help_html())
        layout.addWidget(self.browser)
        close_btn = QPushButton("閉じる", self)
        close_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        close_btn.clicked.connect(self.close)
        row = QHBoxLayout()
        row.addStretch(1)
        row.addWidget(close_btn)
        layout.addLayout(row)


class PlayerWindow(QMainWindow):

    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle(f"{APP_NAME} v{__version__}")
        if os.path.isfile(ICON_PATH):
            self.setWindowIcon(QIcon(ICON_PATH))
        self.resize(WINDOW_DEFAULT_W, WINDOW_DEFAULT_H)
        self.setStyleSheet(APP_STYLESHEET)
        self.setAcceptDrops(True)
        # 続きから再生はオプトイン (既定OFF)。セッションから復元される。
        self._resume_enabled = False

        # --- 再生エンジン ---
        self.player = QMediaPlayer(self)
        self.audio = QAudioOutput(self)
        self.player.setAudioOutput(self.audio)
        # 音声出力先。既定 ('') は OS の既定デバイスに追従し、
        # 「再生」→「音声出力先」から特定のデバイスに固定できる。
        self._audio_device_key = ""
        self._default_audio_device_key = audio_device_key(
            QMediaDevices.defaultAudioOutput())
        self._audio_devices: dict[str, QAudioDevice] = {}
        self._audio_device_menu: QMenu | None = None
        self._audio_device_group = QActionGroup(self)
        self._audio_device_group.setExclusive(True)
        self._media_devices = QMediaDevices(self)
        self._media_devices.audioOutputsChanged.connect(self._on_audio_outputs_changed)
        self.video = QVideoWidget(self)
        # アスペクト比を保ったままウィンドウに追従
        self.video.setAspectRatioMode(Qt.AspectRatioMode.KeepAspectRatio)
        self.player.setVideoOutput(self.video)

        # 字幕オーバーレイ: 映像の上に重ねる。マウスは透過させ、
        # ダブルクリックでの全画面切替を妨げない。
        self.subtitle_label = SubtitleLabel(self.video)
        self.subtitle_label.setObjectName("subtitle_label")
        self.subtitle_label.setAlignment(
            Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignBottom)
        self.subtitle_label.setWordWrap(True)
        self.subtitle_label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.subtitle_label.setText("")
        self.subtitle_label.hide()
        # 字幕の表示設定 (サイズpx / 位置: top|middle|bottom / 縁取り / 文字コード)
        self._sub_size = 18
        self._sub_pos = "bottom"
        self._sub_outline = True
        self._sub_bg = True
        self._sub_encoding = "auto"
        self._sub_color = (255, 255, 255)
        self._sub_font = ""
        # 字幕の遅延 (ms)。+ で字幕が遅れて出る。
        # 動画ごとに覚える (`_sub_delays`: パス → ms)。開いたときにその値へ切り替える。
        self._sub_delay_ms = 0
        self._sub_delays: dict[str, int] = {}
        # プレイリストのシャッフル / リピート。全体設定として保存する。
        self._shuffle = False
        self._repeat = "off"
        # シャッフル再生順 (パスのリスト)。プレイリストが変わったら整える。
        self._shuffle_paths: list[str] = []
        # 映像の下端に配置 (addStretch で下寄せ)。背景は字幕行の高さのみ。
        self._overlay = QVBoxLayout(self.video)
        self._rebuild_overlay()
        # 未読込時は「何をすればよいか」を映像領域の中央に示す。
        # 専用レイヤーを重ね、字幕やダブルクリックの操作を妨げないようにする。
        self.empty_layer = QWidget(self.video)
        self.empty_layer.setObjectName("empty_layer")
        self.empty_layer.setAttribute(
            Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        empty_lay = QVBoxLayout(self.empty_layer)
        empty_lay.setContentsMargins(0, 0, 0, 0)
        empty_lay.addStretch(1)
        self.empty_hint = QLabel(
            "<div style='text-align:center'>"
            "<span style='font-size:19px;font-weight:600;color:#dce6f7'>"
            "動画を開いて再生</span>"
            "<br><span style='font-size:12px;color:#93a3bd'>"
            "ファイルをドラッグ＆ドロップ · Ctrl+O でも開けます</span></div>",
            self.empty_layer)
        self.empty_hint.setObjectName("empty_hint")
        self.empty_hint.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.empty_hint.setAttribute(
            Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        empty_lay.addWidget(self.empty_hint, 0, Qt.AlignmentFlag.AlignCenter)
        self.empty_open_btn = QPushButton("ファイルを開く", self.video)
        self.empty_open_btn.setObjectName("btn_empty_open")
        self.empty_open_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.empty_open_btn.clicked.connect(self.open_file_dialog)
        self.empty_open_btn.hide()

        # 自動更新の通知は映像上部のトーストに表示する (操作バーは占有しない)。
        self.update_toast = QWidget(self.video)
        self.update_toast.setObjectName("update_toast")
        toast_lay = QHBoxLayout(self.update_toast)
        toast_lay.setContentsMargins(12, 6, 6, 6)
        toast_lay.setSpacing(8)
        self.toast_icon = QLabel("i", self.update_toast)
        self.toast_icon.setObjectName("update_toast_icon")
        self.toast_label = QLabel("", self.update_toast)
        self.toast_label.setObjectName("update_toast_label")
        self.toast_label.setAlignment(Qt.AlignmentFlag.AlignVCenter)
        self.toast_close = QPushButton("×", self.update_toast)
        self.toast_close.setObjectName("update_toast_close")
        self.toast_close.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.toast_close.setToolTip("通知を閉じる")
        self.toast_close.clicked.connect(self._dismiss_update_toast)
        toast_lay.addWidget(self.toast_icon)
        toast_lay.addWidget(self.toast_label, 1)
        toast_lay.addWidget(self.toast_close)
        self.update_toast.hide()
        empty_lay.addStretch(1)
        self._update_empty_state()
        self._layout_empty_hint()

        # --- UI ---
        # NOTE: 操作系ウィジェットはフォーカスを受け取らない (NoFocus)。
        # Space/矢印キーがフォーカス先ウィジェットと二重に反応するのを防ぐ。
        # キーボード操作は下の QAction ショートカットに一本化する。
        self.open_btn = QPushButton("開く")
        self.open_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.open_btn.setObjectName("btn_open")
        self.open_btn.setToolTip("動画を開く (Ctrl+O)")
        self.open_btn.clicked.connect(self.open_file_dialog)

        self.play_btn = QPushButton()
        self.play_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.play_btn.setObjectName("btn_play")
        self.play_btn.setToolTip("再生 / 一時停止 (Space)")
        self.play_btn.setText("再生")
        self.play_btn.setEnabled(False)
        self.play_btn.clicked.connect(self.toggle_play)

        self.stop_btn = QPushButton("停止")
        self.stop_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.stop_btn.setObjectName("btn_stop")
        self.stop_btn.setToolTip("停止して先頭に戻す")
        self.stop_btn.setEnabled(False)
        self.stop_btn.clicked.connect(self.stop)

        self.time_label = QLabel("00:00 / 00:00")
        self.time_label.setObjectName("time_label")
        self.time_label.setMinimumWidth(140)
        self.remaining_label = QLabel("--:--")
        self.remaining_label.setObjectName("remaining_label")
        self.remaining_label.setMinimumWidth(64)
        self.remaining_label.setAlignment(
            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self.remaining_label.setToolTip("残り時間")

        self.seek = QSlider(Qt.Orientation.Horizontal)
        self.seek.setRange(0, 0)
        self.seek.setObjectName("seek_slider")
        self.seek.setToolTip("シーク (ホバーで時刻を確認 / ←→ で 5秒)")
        self.seek.setMouseTracking(True)
        self.seek.installEventFilter(self)
        # NOTE: sliderMoved ではなく sliderReleased でシークする。
        # ドラッグ中1pxごとに setPosition を呼ぶと FFmpeg バックエンドの
        # シーク要求が殺到し、イベントループがデッドロックする場合がある。
        # さらに setPosition はマウスイベント処理の外 (deferred) で呼ぶ。
        # リリースイベントの直下で呼ぶと Qt 6.12 の FFmpeg バックエンドで
        # 再入デッドロックを起こすことがある (検証で確認)。
        self.seek.sliderReleased.connect(self.seek_released)
        self.seek.actionTriggered.connect(self.seek_action)
        self.seek.setSingleStep(1000)
        self.seek.setPageStep(10000)
        self.seek.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        # 誤操作防止: ファイル未ロード時は無効
        self.seek.setEnabled(False)

        self.vol = QSlider(Qt.Orientation.Horizontal)
        self.vol.setRange(0, 100)
        self.vol.setObjectName("volume_slider")
        self.vol.setValue(80)
        self.vol.setMaximumWidth(120)
        self.vol.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.vol.valueChanged.connect(self.change_volume)

        self.mute_btn = QPushButton("ミュート")
        self.mute_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.mute_btn.setObjectName("btn_mute")
        self.mute_btn.toggled.connect(self._update_mute_label)
        self._update_mute_label(False)
        self.mute_btn.setCheckable(True)
        self.mute_btn.clicked.connect(self.toggle_mute)

        self.speed_btn = QPushButton("速度 1.0x")
        self.speed_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.speed_btn.setObjectName("btn_speed")
        self.speed_btn.setToolTip("再生速度を切り替える ( [ / ] )")
        self.speed_btn.clicked.connect(self.cycle_speed)

        self.subs_btn = QPushButton("字幕")
        self.subs_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.subs_btn.setObjectName("btn_subs")
        self.subs_btn.setToolTip("字幕の表示切替 (S)")
        self.subs_btn.setCheckable(True)
        self.subs_btn.setEnabled(False)
        self.subs_btn.clicked.connect(self.toggle_subtitles)

        self.pl_btn = QPushButton("リスト")
        self.pl_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.pl_btn.setObjectName("btn_playlist")
        self.pl_btn.setToolTip("プレイリストの表示切替")
        self.pl_btn.setCheckable(True)
        self.pl_btn.toggled.connect(self._toggle_playlist_dock)

        # A-B リピートの状態表示 (A 点未設定のときは隠す)。
        self.ab_label = QLabel("")
        self.ab_label.setObjectName("ab_label")
        self.ab_label.setToolTip("A-B リピート: A で開始点、B で終了点、C で解除")
        self.ab_label.hide()

        # スクリーンショット保存の一時メッセージ (数秒で自動的に消える)。
        self.shot_label = QLabel("")
        self.shot_label.setObjectName("shot_label")
        self.shot_label.hide()

        self.fs_btn = QPushButton("全画面")
        self.fs_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.fs_btn.setObjectName("btn_fullscreen")
        self.fs_btn.setToolTip("全画面切替 (F11 / F / ダブルクリック)")
        self.fs_btn.clicked.connect(self.toggle_fullscreen)

        # 上段: 時刻 - シーク - 残り時間。
        top_row = QHBoxLayout()
        top_row.setSpacing(12)
        top_row.addWidget(self.time_label)
        top_row.addWidget(self.seek, 1)
        top_row.addWidget(self.remaining_label)

        # 下段: 再生 / 音量 / 表示切り替え / 全画面の順にグループ化する。
        def separator() -> QFrame:
            line = QFrame()
            line.setObjectName("control_separator")
            line.setFrameShape(QFrame.Shape.VLine)
            line.setFixedWidth(1)
            line.setFixedHeight(26)
            return line

        volume_label = QLabel("音量")
        volume_label.setObjectName("volume_label")
        volume_label.setToolTip("音量 (↑/↓ で ±10、映像上ホイールでも調整)")

        bottom_row = QHBoxLayout()
        bottom_row.setSpacing(6)
        bottom_row.addWidget(self.open_btn)
        bottom_row.addWidget(self.play_btn)
        bottom_row.addWidget(self.stop_btn)
        bottom_row.addWidget(separator())
        bottom_row.addWidget(volume_label)
        bottom_row.addWidget(self.vol)
        bottom_row.addWidget(self.mute_btn)
        bottom_row.addWidget(separator())
        bottom_row.addWidget(self.speed_btn)
        bottom_row.addWidget(self.subs_btn)
        bottom_row.addWidget(self.pl_btn)
        bottom_row.addWidget(self.ab_label)
        bottom_row.addWidget(self.shot_label)
        bottom_row.addStretch(1)
        bottom_row.addWidget(self.fs_btn)

        # 操作系は1つのウィジェットにまとめる (全画面時に一括で隠すため)。
        self.controls = QWidget(self)
        self.controls.setObjectName("control_bar")
        ctl_lay = QVBoxLayout(self.controls)
        ctl_lay.setContentsMargins(8, 9, 8, 9)
        ctl_lay.setSpacing(8)
        ctl_lay.addLayout(top_row)
        ctl_lay.addLayout(bottom_row)

        layout = QVBoxLayout()
        layout.addWidget(self.video, 1)
        layout.addWidget(self.controls)

        central = QWidget(self)
        central.setObjectName("central_surface")
        central.setLayout(layout)
        self.setCentralWidget(central)
        self._central = central
        # 全画面時のフェード用に、映像領域・中央ウィジェットのマウス移動も拾う。
        self.video.setMouseTracking(True)
        central.setMouseTracking(True)
        self.video.installEventFilter(self)
        central.installEventFilter(self)

        # --- プレイリスト (連続再生) ---
        self.playlist = QListWidget()
        self.playlist.setObjectName("playlist_view")
        self.playlist.setAlternatingRowColors(True)
        self.playlist.setSpacing(2)
        self.playlist.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.playlist.itemDoubleClicked.connect(self._on_playlist_activated)
        # 並べ替え: 内部ドラッグ移動のみ許可 (ファイルのドロップは親ウィンドウが処理)。
        self.playlist.setDragDropMode(QAbstractItemView.DragDropMode.InternalMove)
        self.playlist.setDefaultDropAction(Qt.DropAction.MoveAction)
        self.playlist.setDragEnabled(True)
        self.playlist.setAcceptDrops(True)
        self.playlist.setDropIndicatorShown(True)
        self.playlist.setSelectionMode(
            QAbstractItemView.SelectionMode.SingleSelection)

        self.pl_dock = QDockWidget("プレイリスト", self)
        self.pl_dock.setObjectName("playlist_dock")
        pl_panel = QWidget()
        pl_lay = QVBoxLayout(pl_panel)
        pl_lay.setContentsMargins(4, 4, 4, 4)
        pl_lay.setSpacing(4)
        pl_top = QHBoxLayout()
        self.pl_add_btn = QPushButton("追加")
        self.pl_del_btn = QPushButton("削除")
        self.pl_clear_btn = QPushButton("クリア")
        for b in (self.pl_add_btn, self.pl_del_btn, self.pl_clear_btn):
            b.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            pl_top.addWidget(b)
        pl_bot = QHBoxLayout()
        self.prev_btn = QPushButton("前へ")
        self.next_btn = QPushButton("次へ")
        self.pl_up_btn = QPushButton("上へ")
        self.pl_down_btn = QPushButton("下へ")
        for b in (self.prev_btn, self.next_btn, self.pl_up_btn, self.pl_down_btn):
            b.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            pl_bot.addWidget(b)
        # シャッフル / リピート (Shift+S / Shift+R と同じ操作をボタンでも)。
        pl_mode = QHBoxLayout()
        self.shuffle_btn = QPushButton("シャッフル")
        self.shuffle_btn.setCheckable(True)
        self.shuffle_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.shuffle_btn.setToolTip("再生順をランダムにします (Shift+S)")
        self.repeat_btn = QPushButton("リピート: なし")
        self.repeat_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.repeat_btn.setToolTip("押すたびに なし → 1 本 → 全曲 (Shift+R)")
        for b in (self.shuffle_btn, self.repeat_btn):
            pl_mode.addWidget(b)
        self.pl_add_btn.clicked.connect(self.add_files_dialog)
        self.pl_del_btn.clicked.connect(self.remove_selected)
        self.pl_clear_btn.clicked.connect(self.clear_playlist)
        self.prev_btn.clicked.connect(self.play_prev)
        self.next_btn.clicked.connect(self.play_next)
        self.pl_up_btn.clicked.connect(lambda: self.move_selected(-1))
        self.pl_down_btn.clicked.connect(lambda: self.move_selected(+1))
        # toggle_shuffle ではなく set_shuffle に繋ぐ (ボタン表示の更新も行う)。
        self.shuffle_btn.toggled.connect(self.set_shuffle)
        self.repeat_btn.clicked.connect(self.cycle_repeat)
        pl_lay.addLayout(pl_top)
        pl_lay.addWidget(self.playlist, 1)
        pl_lay.addLayout(pl_bot)
        pl_lay.addLayout(pl_mode)
        self.pl_dock.setWidget(pl_panel)
        self.addDockWidget(Qt.DockWidgetArea.RightDockWidgetArea, self.pl_dock)
        self.pl_dock.hide()
        self.pl_dock.visibilityChanged.connect(self.pl_btn.setChecked)

        # --- シグナル ---
        self.player.positionChanged.connect(self.on_position_changed)
        self.player.durationChanged.connect(self.on_duration_changed)
        self.player.playbackStateChanged.connect(self.on_state_changed)
        self.player.mediaStatusChanged.connect(self.on_media_status)
        self.player.errorChanged.connect(self.on_error)
        self.audio.setVolume(0.8)
        # スクリーンショット用: 表示中フレームを保持する。
        # QVideoWidget の内蔵シンクから受け取る (映像は widget が描画する)。
        try:
            self.video.videoSink().videoFrameChanged.connect(self._on_video_frame)
        except Exception:
            pass

        # --- メニュー / ショートカット ---
        file_menu = self.menuBar().addMenu("ファイル")
        open_act = QAction("開く...", self)
        open_act.setObjectName("open")
        open_act.setShortcut(QKeySequence.StandardKey.Open)
        open_act.triggered.connect(self.open_file_dialog)
        file_menu.addAction(open_act)

        sub_open_act = QAction("字幕を開く...", self)
        sub_open_act.triggered.connect(self.open_subtitle_dialog)
        file_menu.addAction(sub_open_act)

        pl_add_act = QAction("プレイリストに追加...", self)
        pl_add_act.triggered.connect(self.add_files_dialog)
        file_menu.addAction(pl_add_act)
        file_menu.addSeparator()

        # 最近使ったファイル (終了時に保存し、次回起動時に復元する)
        self._recent: list[str] = []
        self.recent_menu = QMenu("最近使ったファイル", self)
        file_menu.addMenu(self.recent_menu)
        file_menu.addSeparator()
        self._refresh_recent_menu()

        # スクリーンショット: Ctrl+S で即保存 (既定の保存先) と、名前を付けて保存。
        # メニューとウィンドウ全体の両方に登録し、全画面 (メニューバー非表示) でも
        # Ctrl+S が効くようにする (A-B リピートと同じ作法)。
        self.shot_act = QAction("スクリーンショットを保存", self)
        self.shot_act.setObjectName("shot")
        self.shot_act.setShortcut(QKeySequence("Ctrl+S"))
        self.shot_act.triggered.connect(lambda: self.screenshot())
        file_menu.addAction(self.shot_act)
        self.addAction(self.shot_act)

        self.shot_as_act = QAction("スクリーンショットを名前を付けて保存...", self)
        self.shot_as_act.triggered.connect(lambda: self.screenshot_dialog())
        file_menu.addAction(self.shot_as_act)
        file_menu.addSeparator()

        self.props_act = QAction("プロパティ...", self)
        self.props_act.triggered.connect(self.show_media_info)
        file_menu.addAction(self.props_act)

        self.fs_act = QAction("全画面切替", self)
        self.fs_act.setObjectName("fullscreen")
        self.fs_act.setShortcut(Qt.Key.Key_F11)
        self.fs_act.triggered.connect(self.toggle_fullscreen)
        self.addAction(self.fs_act)

        esc_act = QAction(self)
        esc_act.setObjectName("exit_fullscreen")
        esc_act.setShortcut(Qt.Key.Key_Escape)
        esc_act.triggered.connect(self.exit_fullscreen)
        self.addAction(esc_act)

        # Space: 再生/一時停止。ボタン類はNoFocusのため二重発火しない。
        space_act = QAction(self)
        space_act.setObjectName("playpause")
        space_act.setShortcut(Qt.Key.Key_Space)
        space_act.triggered.connect(self.toggle_play)
        self.addAction(space_act)

        left_act = QAction(self)
        left_act.setObjectName("seek_back")
        left_act.setShortcut(Qt.Key.Key_Left)
        left_act.triggered.connect(lambda: self.seek_by(-5000))
        self.addAction(left_act)

        right_act = QAction(self)
        right_act.setObjectName("seek_fwd")
        right_act.setShortcut(Qt.Key.Key_Right)
        right_act.triggered.connect(lambda: self.seek_by(5000))
        self.addAction(right_act)

        f_act = QAction(self)
        f_act.setObjectName("fullscreen_f")
        f_act.setShortcut(Qt.Key.Key_F)
        f_act.triggered.connect(self.toggle_fullscreen)
        self.addAction(f_act)

        m_act = QAction(self)
        m_act.setObjectName("mute")
        m_act.setShortcut(Qt.Key.Key_M)
        m_act.triggered.connect(lambda: self.mute_btn.click())
        self.addAction(m_act)

        up_act = QAction(self)
        up_act.setObjectName("volume_up")
        up_act.setShortcut(Qt.Key.Key_Up)
        up_act.triggered.connect(lambda: self.vol.setValue(min(100, self.vol.value() + 10)))
        self.addAction(up_act)

        down_act = QAction(self)
        down_act.setObjectName("volume_down")
        down_act.setShortcut(Qt.Key.Key_Down)
        down_act.triggered.connect(lambda: self.vol.setValue(max(0, self.vol.value() - 10)))
        self.addAction(down_act)

        s_act = QAction(self)
        s_act.setObjectName("subs")
        s_act.setShortcut(Qt.Key.Key_S)
        s_act.triggered.connect(lambda: self.subs_btn.click())
        self.addAction(s_act)

        next_act = QAction(self)
        next_act.setObjectName("next_track")
        next_act.setShortcut(QKeySequence("Ctrl+Right"))
        next_act.triggered.connect(self.play_next)
        self.addAction(next_act)

        prev_act = QAction(self)
        prev_act.setObjectName("prev_track")
        prev_act.setShortcut(QKeySequence("Ctrl+Left"))
        prev_act.triggered.connect(self.play_prev)
        self.addAction(prev_act)

        # 再生速度: ] で上げる / [ で下げる (端では据え置き)。
        self.speed_up_act = QAction(self)
        self.speed_up_act.setObjectName("speed_up")
        self.speed_up_act.setShortcut(QKeySequence(Qt.Key.Key_BracketRight))
        self.speed_up_act.triggered.connect(self.speed_up)
        self.addAction(self.speed_up_act)

        self.speed_down_act = QAction(self)
        self.speed_down_act.setObjectName("speed_down")
        self.speed_down_act.setShortcut(QKeySequence(Qt.Key.Key_BracketLeft))
        self.speed_down_act.triggered.connect(self.speed_down)
        self.addAction(self.speed_down_act)

        # A-B リピート (区間リピート)。メニューに載せつつ、全画面でも効くよう
        # ウィンドウ全体のショートカットとしても登録する。
        play_menu = self.menuBar().addMenu("再生")
        play_menu.addSeparator()
        self._audio_device_menu = play_menu.addMenu("音声出力先")
        self._refresh_audio_device_menu()
        play_menu.addSeparator()
        self.resume_act = QAction("続きから再生", self)
        self.resume_act.setCheckable(True)
        self.resume_act.setChecked(self._resume_enabled)
        self.resume_act.setToolTip("動画を開いたときに前回の位置から再開する (既定はOFF)")
        self.resume_act.triggered.connect(self.set_resume_enabled)
        play_menu.addAction(self.resume_act)
        play_menu.addSeparator()
        self.ab_a_act = QAction("A-B: A 点を設定", self)
        self.ab_a_act.setObjectName("ab_a")
        self.ab_a_act.setShortcut(Qt.Key.Key_A)
        self.ab_a_act.triggered.connect(self.set_ab_a)
        play_menu.addAction(self.ab_a_act)
        self.addAction(self.ab_a_act)

        self.ab_b_act = QAction("A-B: B 点を設定してループ", self)
        self.ab_b_act.setObjectName("ab_b")
        self.ab_b_act.setShortcut(Qt.Key.Key_B)
        self.ab_b_act.triggered.connect(self.set_ab_b)
        play_menu.addAction(self.ab_b_act)
        self.addAction(self.ab_b_act)

        self.ab_clear_act = QAction("A-B リピートを解除", self)
        self.ab_clear_act.setObjectName("ab_clear")
        self.ab_clear_act.setShortcut(Qt.Key.Key_C)
        self.ab_clear_act.triggered.connect(self.clear_ab)
        play_menu.addAction(self.ab_clear_act)
        self.addAction(self.ab_clear_act)

        # 1 フレーム送り: 一時停止して 1 フレームずつ確認する (A-B と同じく
        # メニューに載せつつ、全画面でも効くようウィンドウ全体にも登録)。
        play_menu.addSeparator()
        self.step_back_act = QAction("1 フレーム戻る", self)
        self.step_back_act.setObjectName("frame_back")
        self.step_back_act.setShortcut(QKeySequence(Qt.Key.Key_Comma))
        self.step_back_act.triggered.connect(self.step_frame_back)
        play_menu.addAction(self.step_back_act)
        self.addAction(self.step_back_act)

        self.step_fwd_act = QAction("1 フレーム進む", self)
        self.step_fwd_act.setObjectName("frame_fwd")
        self.step_fwd_act.setShortcut(QKeySequence(Qt.Key.Key_Period))
        self.step_fwd_act.triggered.connect(self.step_frame_forward)
        play_menu.addAction(self.step_fwd_act)
        self.addAction(self.step_fwd_act)

        # シャッフル / リピート (プレイリスト再生)。メニューに載せつつ、
        # 全画面 (メニューバー非表示) でも効くようウィンドウ全体にも登録する。
        play_menu.addSeparator()
        self.shuffle_act = QAction("シャッフル再生", self)
        self.shuffle_act.setObjectName("shuffle")
        self.shuffle_act.setCheckable(True)
        self.shuffle_act.setShortcut(
            QKeySequence(Qt.Key.Key_S | Qt.KeyboardModifier.ShiftModifier))
        self.shuffle_act.triggered.connect(self.toggle_shuffle)
        play_menu.addAction(self.shuffle_act)
        self.addAction(self.shuffle_act)

        self.repeat_act = QAction("リピート切替", self)
        self.repeat_act.setObjectName("repeat")
        self.repeat_act.setShortcut(
            QKeySequence(Qt.Key.Key_R | Qt.KeyboardModifier.ShiftModifier))
        self.repeat_act.triggered.connect(self.cycle_repeat)
        play_menu.addAction(self.repeat_act)
        self.addAction(self.repeat_act)

        repeat_menu = play_menu.addMenu("リピート")
        self._repeat_group = QActionGroup(self)
        self._repeat_acts: dict[str, QAction] = {}
        for mode in REPEAT_MODES:
            a = QAction(REPEAT_MENU_LABELS[mode], self)
            a.setCheckable(True)
            a.setChecked(mode == self._repeat)
            a.triggered.connect(lambda _=False, m=mode: self.set_repeat(m))
            self._repeat_group.addAction(a)
            repeat_menu.addAction(a)
            self._repeat_acts[mode] = a

        self._repeat_menu = repeat_menu

        sub_menu = self.menuBar().addMenu("字幕")
        size_menu = sub_menu.addMenu("サイズ")
        self._sub_size_group = QActionGroup(self)
        for label, px in (("小 (14)", 14), ("中 (18)", 18), ("大 (26)", 26)):
            a = QAction(label, self)
            a.setCheckable(True)
            a.setChecked(px == self._sub_size)
            a.triggered.connect(lambda _=False, v=px: self.set_subtitle_size(v))
            self._sub_size_group.addAction(a)
            size_menu.addAction(a)
        pos_menu = sub_menu.addMenu("位置")
        self._sub_pos_group = QActionGroup(self)
        for label, pos in (("下", "bottom"), ("中央", "middle"), ("上", "top")):
            a = QAction(label, self)
            a.setCheckable(True)
            a.setChecked(pos == self._sub_pos)
            a.triggered.connect(lambda _=False, v=pos: self.set_subtitle_pos(v))
            self._sub_pos_group.addAction(a)
            pos_menu.addAction(a)

        self._sub_outline_act = QAction("縁取り", self)
        self._sub_outline_act.setCheckable(True)
        self._sub_outline_act.setChecked(self._sub_outline)
        self._sub_outline_act.triggered.connect(self.set_subtitle_outline)
        sub_menu.addAction(self._sub_outline_act)

        self._sub_bg_act = QAction("背景帯", self)
        self._sub_bg_act.setCheckable(True)
        self._sub_bg_act.setChecked(self._sub_bg)
        self._sub_bg_act.triggered.connect(self.set_subtitle_bg)
        sub_menu.addAction(self._sub_bg_act)

        enc_menu = sub_menu.addMenu("文字コード")
        self._sub_enc_group = QActionGroup(self)
        for enc in SUB_ENCODINGS:
            a = QAction(_ENCODING_LABELS[enc], self)
            a.setCheckable(True)
            a.setChecked(enc == self._sub_encoding)
            a.triggered.connect(lambda _=False, v=enc: self.set_subtitle_encoding(v))
            self._sub_enc_group.addAction(a)
            enc_menu.addAction(a)

        color_menu = sub_menu.addMenu("文字色")
        self._sub_color_group = QActionGroup(self)
        for label, rgb in SUB_COLORS:
            a = QAction(label, self)
            a.setCheckable(True)
            a.setData(list(rgb))
            a.setChecked(tuple(rgb) == self._sub_color)
            a.triggered.connect(lambda _=False, v=rgb: self.set_subtitle_color(v))
            self._sub_color_group.addAction(a)
            color_menu.addAction(a)

        font_menu = sub_menu.addMenu("フォント")
        self._sub_font_group = QActionGroup(self)
        for label, family in SUB_FONTS:
            a = QAction(label, self)
            a.setCheckable(True)
            a.setData(family)
            a.setChecked(family == self._sub_font)
            a.triggered.connect(lambda _=False, v=family: self.set_subtitle_font(v))
            self._sub_font_group.addAction(a)
            font_menu.addAction(a)

        # 字幕の遅延 (同期ズレ) 調整。A-B やフレーム送りと同じく、メニューに
        # 載せつつ全画面でも効くようウィンドウ全体にも登録する。
        sub_menu.addSeparator()
        self._sub_delay_menu = sub_menu.addMenu(f"遅延 (±{SUB_DELAY_LIMIT_MS / 1000:.0f} 秒)")
        self.sub_delay_act = QAction("字幕を 0.1 秒遅らせる", self)
        self.sub_delay_act.setObjectName("sub_delay_fwd")
        self.sub_delay_act.setShortcut(
            QKeySequence(Qt.Key.Key_Period | Qt.KeyboardModifier.ShiftModifier))
        self.sub_delay_act.triggered.connect(self.delay_subtitles)
        self._sub_delay_menu.addAction(self.sub_delay_act)
        self.addAction(self.sub_delay_act)

        self.sub_advance_act = QAction("字幕を 0.1 秒早める", self)
        self.sub_advance_act.setObjectName("sub_delay_back")
        self.sub_advance_act.setShortcut(
            QKeySequence(Qt.Key.Key_Comma | Qt.KeyboardModifier.ShiftModifier))
        self.sub_advance_act.triggered.connect(self.advance_subtitles)
        self._sub_delay_menu.addAction(self.sub_advance_act)
        self.addAction(self.sub_advance_act)

        self.sub_delay_reset_act = QAction("遅延をリセット", self)
        self.sub_delay_reset_act.triggered.connect(self.reset_sub_delay)
        self._sub_delay_menu.addAction(self.sub_delay_reset_act)
        self._sub_delay_menu.addSeparator()

        # 現在値の表示 (押せない情報項目)
        self.sub_delay_info_act = QAction(
            f"現在: {format_sub_delay(self._sub_delay_ms)}", self)
        self.sub_delay_info_act.setEnabled(False)
        self._sub_delay_menu.addAction(self.sub_delay_info_act)

        help_menu = self.menuBar().addMenu("ヘルプ")
        self.help_act = QAction("ショートカット一覧", self)
        self.help_act.setObjectName("help")
        self.help_act.setShortcut(Qt.Key.Key_F1)
        self.help_act.triggered.connect(self.show_shortcuts)
        help_menu.addAction(self.help_act)
        self.check_update_act = QAction("更新を確認...", self)
        self.check_update_act.setObjectName("check_update")
        self.check_update_act.triggered.connect(self.check_for_updates)
        help_menu.addAction(self.check_update_act)
        help_menu.addSeparator()
        about_act = QAction("バージョン情報", self)
        about_act.triggered.connect(self.show_about)
        help_menu.addAction(about_act)
        self._install_action_tooltips()
        self._help_dialog: HelpDialog | None = None
        self._is_fullscreen = False
        # 全画面に入る前のウィンドウ矩形と最大化状態 (全画面のまま終了しても
        # 通常時の位置を保存できるように控える)。
        self._fs_rect: tuple[int, int, int, int] | None = None
        self._fs_maximized = False
        # show() の後に適用する起動時の状態 (最大化 / プレイリスト表示)。
        self._pending_maximized = False
        self._pending_dock = False
        # 全画面で操作が無いとき操作系を隠すまでの待ち時間 (ms)。テストで短縮可能。
        self._fs_hide_ms = 2500
        self._fs_timer = QTimer(self)
        self._fs_timer.setSingleShot(True)
        self._fs_timer.timeout.connect(self._hide_fs_controls)
        self._suppress_error_box = False
        # 初回ヒントの既読状態。restore_session() で上書きされる。
        self._hint_seen = True
        # 遅延シークの世代管理。load()ごとに加算し、古いファイル向けの
        # 予約シークが新ファイルへ誤適用されるのを防ぐ (P5)。
        self._media_gen = 0
        # 新しいソース読込時だけ保持フレームを捨てるための印 (シーク時の
        # LoadedMedia では捨てない)。
        self._frame_source_pending = False
        # 予約中のシーク先 (連続キー入力時に最新予約を基準にするため)。
        self._pending_seek = None
        # 再生速度 (QMediaPlayer.setPlaybackRate)。既定1.0。
        self._rates = [0.5, 1.0, 1.5, 2.0]
        self._rate_idx = 1
        # 前回再生位置。{abspath: {"pos": ms}}。読み込み失敗時は空扱い。
        self._resume = self._load_resume()
        self._current_path: str | None = None
        self._restore_pos: int | None = None
        # 字幕 (SRT)。cues は (開始ms, 終了ms, 本文) の昇順リスト。
        self._cues: list[tuple[int, int, str]] = []
        self._cue_starts: list[int] = []
        self._subs_enabled = False
        # 字幕を表示するかどうかの好み (動画ごとではなく、次回起動時にも引き継ぐ)。
        self._subs_pref = True
        # 現在読み込んでいる字幕ファイル (文字コード切替時の再読込に使う)
        self._current_sub_path: str | None = None
        self._sub_used_encoding = ""
        # 全画面時にプレイリストの表示状態を退避
        self._dock_visible_before_fs = False
        # A-B リピート (区間リピート)。None は未設定。ファイル単位の設定で、
        # 別の動画を開くと解除される (セッションには保存しない)。
        self._ab_a: int | None = None
        self._ab_b: int | None = None
        # スクリーンショット: 直近のフレーム (と、一時停止時に複製した画像) と、
        # メッセージを表示する時間 (ms)。
        self._last_frame = None
        self._last_image = None
        self._image_frame = None  # _last_image を変換した元フレーム
        self._shot_hide_ms = 3000
        self._shot_timer = QTimer(self)
        self._shot_timer.setSingleShot(True)
        self._shot_timer.timeout.connect(self._clear_shot_message)
        # シャッフル / リピートの表示を現在の状態に合わせる (既定はオフ)。
        self._refresh_playlist_controls()

    # ---------- ファイル ----------
    @Slot()
    def open_file_dialog(self) -> None:
        path, _ = QFileDialog.getOpenFileName(self, "動画を開く", "", SUPPORTED_FILTER)
        if path:
            self.load(path)

    def load(self, path: str) -> bool:
        """動画を読み込む。失敗してもクラッシュせず False を返す。"""
        if not os.path.isfile(path):
            QMessageBox.warning(self, "エラー", f"ファイルが見つかりません:\n{path}")
            return False
        self._remember_current()
        self._suppress_error_box = False
        self._media_gen += 1
        self._pending_seek = None
        self._frame_source_pending = True
        self._current_path = os.path.abspath(path)
        # 「最近使ったファイル」の先頭に置く (同じファイルは 1 つにまとめる)
        self._recent = recent_add(self._recent, self._current_path)
        self._refresh_recent_menu()
        # 字幕の遅延はファイル単位 (前のファイルの値を引きずらない)
        self.set_sub_delay(self._sub_delays.get(recent_key(self._current_path), 0),
                           notify=False)
        self._restore_pos = self._resume_pos_for(self._current_path) if self._resume_enabled else None
        # 字幕をリセットし、同名 .srt があれば自動で読み込む
        self.clear_subtitles()
        # A-B リピートはファイル単位の設定。別の動画を開いたら解除する。
        self.clear_ab()
        # スクリーンショット用に保持したフレームも破棄する (前の動画の映像を
        # 保存してしまわないように)。
        self._last_frame = None
        self._last_image = None
        self._image_frame = None
        self.player.setSource(QUrl.fromLocalFile(path))
        self._update_empty_state()
        self.play_btn.setEnabled(True)
        self.stop_btn.setEnabled(True)
        self.seek.setEnabled(True)
        self.subs_btn.setEnabled(True)
        auto_sub = self._sibling_subtitle(self._current_path)
        if auto_sub:
            self.load_subtitles(auto_sub)
        self.setWindowTitle(f"{APP_NAME} v{__version__} - {os.path.basename(path)}")
        self.player.play()
        return True

    # ---------- 前回再生位置 ----------
    @staticmethod
    def _load_resume() -> dict:
        return load_state_json(RESUME_FILE, "resume.json", RESUME_EXPLICIT)

    def _save_resume(self) -> None:
        try:
            while len(self._resume) > RESUME_MAX_ENTRIES:
                self._resume.pop(next(iter(self._resume)))
            atomic_write_json(RESUME_FILE, self._resume, ensure_ascii=False)
        except Exception:
            logging.getLogger(__name__).exception(
                "Failed to save resume state to %s", RESUME_FILE
            )

    def _resume_pos_for(self, path: str | None) -> int | None:
        if not path:
            return None
        try:
            pos = self._resume.get(path, {}).get("pos")
            return pos if isinstance(pos, int) and pos > 0 else None
        except Exception:
            return None

    def set_resume_enabled(self, enabled: bool, notify: bool = True) -> None:
        """続きから再生の ON/OFF。OFFなら未復元・未保存にする。"""
        self._resume_enabled = bool(enabled)
        if (hasattr(self, "resume_act")
                and self.resume_act.isChecked() != self._resume_enabled):
            self.resume_act.setChecked(self._resume_enabled)
        if not self._resume_enabled:
            self._restore_pos = None
        if notify:
            self._show_shot_message(
                f"続きから再生: {'ON' if self._resume_enabled else 'OFF'}")

    def _remember_current(self) -> None:
        """現在の再生位置を保存 (先頭・終端付近は対象外)。"""
        if not self._resume_enabled:
            return
        try:
            path = self._current_path
            if not path:
                return
            pos, dur = self.player.position(), self.player.duration()
            if resume_pos_saveable(pos, dur):
                self._resume.pop(path, None)
                self._resume[path] = {"pos": pos}
                self._save_resume()
        except Exception:
            pass

    def _forget_current(self) -> None:
        """明示的な停止・視聴完了は記憶を消す (次回は先頭から)。"""
        try:
            if self._current_path and self._current_path in self._resume:
                del self._resume[self._current_path]
                self._save_resume()
        except Exception:
            pass

    # ---------- セッション (音量/ミュート/速度/プレイリスト) ----------
    @staticmethod
    def _load_session() -> dict:
        return load_state_json(SESSION_FILE, "session.json", SESSION_EXPLICIT)

    def _refresh_recent_menu(self) -> None:
        """「最近使ったファイル」メニューを作り直す。"""
        self.recent_menu.clear()
        if not self._recent:
            empty = self.recent_menu.addAction("(履歴はありません)")
            empty.setEnabled(False)
            return
        for path in self._recent:
            act = self.recent_menu.addAction(os.path.basename(path) or path)
            act.setData(path)
            act.setToolTip(path)
            act.setStatusTip(path)
            act.triggered.connect(lambda _checked=False, p=path: self.open_recent(p))
        self.recent_menu.addSeparator()
        clear_act = self.recent_menu.addAction("履歴をクリア")
        clear_act.triggered.connect(self.clear_recent)

    def open_recent(self, path: str) -> None:
        """履歴から開く。消えているファイルは履歴から除く。"""
        if not os.path.isfile(path):
            QMessageBox.warning(self, "エラー", f"ファイルが見つかりません:\n{path}")
            self._forget_recent(path)
            return
        self.load(path)

    def _forget_recent(self, path: str) -> None:
        key = recent_key(path)
        self._recent = [p for p in self._recent if recent_key(p) != key]
        self._refresh_recent_menu()

    def clear_recent(self) -> None:
        """履歴を空にする (ファイルは消さない)。"""
        self._recent = []
        self._refresh_recent_menu()

    def _save_session(self) -> None:
        data = {
            "volume": self.vol.value(),
            "muted": self.mute_btn.isChecked(),
            "audio_device": self._audio_device_key,
            "rate": self._rates[self._rate_idx],
            "subtitle_size": self._sub_size,
            "subtitle_pos": self._sub_pos,
            "subtitle_outline": self._sub_outline,
            "subtitle_bg": self._sub_bg,
            "subtitles_enabled": self._subs_pref,
            "subtitle_encoding": self._sub_encoding,
            "subtitle_color": list(self._sub_color),
            "subtitle_font": self._sub_font,
            "subtitle_delay_ms": self._sub_delay_ms,
            # 動画ごとの字幕遅延 (パス → ms)
            "subtitle_delay_files": sanitize_sub_delay_map(self._sub_delays),
            "playlist": self.playlist_paths(),
            "shuffle": self._shuffle,
            "repeat": self._repeat,
            "window": self.window_state_for_save(),
            # 消えているファイルはここで掃除する (履歴が延び続けないように)
            "recent": recent_prune(self._recent),
            "hint_seen": bool(self._hint_seen),
            "resume_enabled": bool(self._resume_enabled),
        }
        try:
            atomic_write_json(SESSION_FILE, data, ensure_ascii=False, indent=2)
        except Exception:
            logging.getLogger(__name__).exception(
                "Failed to save session state to %s", SESSION_FILE
            )

    def _apply_session(self, s: dict) -> None:
        if not isinstance(s, dict):
            return
        vol = s.get("volume")
        if isinstance(vol, int) and 0 <= vol <= 100:
            self.vol.setValue(vol)  # change_volume 経由で audio にも反映
        muted = s.get("muted")
        if isinstance(muted, bool):
            self.mute_btn.setChecked(muted)
            self.audio.setMuted(muted)
        device_key = s.get("audio_device")
        if isinstance(device_key, str):
            self.set_audio_device(device_key)
        rate = s.get("rate")
        if rate in self._rates:
            self._rate_idx = self._rates.index(rate)
            try:
                self.player.setPlaybackRate(rate)
            except Exception:
                pass
            self.speed_btn.setText(f"速度 {rate}x")
        self.set_subtitle_size(s.get("subtitle_size"))
        self.set_subtitle_pos(s.get("subtitle_pos"))
        outline = s.get("subtitle_outline")
        if isinstance(outline, bool):
            self.set_subtitle_outline(outline)
        bg = s.get("subtitle_bg")
        if isinstance(bg, bool):
            self.set_subtitle_bg(bg)
        subs_on = s.get("subtitles_enabled")
        if isinstance(subs_on, bool):
            self.set_subtitles_pref(subs_on)
        enc = s.get("subtitle_encoding")
        if enc in SUB_ENCODINGS:
            self._sub_encoding = enc
            act = getattr(self, "_sub_enc_group", None)
            if act is not None:
                for a in act.actions():
                    if a.text() == _ENCODING_LABELS[enc]:
                        a.setChecked(True)
                        break
        pl = s.get("playlist")
        if isinstance(pl, list):
            paths = [p for p in pl if isinstance(p, str)]
            if paths:
                self.add_to_playlist(paths)
        # シャッフル / リピート (復元時はメッセージを出さない)。
        # プレイリストを復元した後に適用する (シャッフル順に並べるため)。
        shuffle = s.get("shuffle")
        if isinstance(shuffle, bool):
            self.set_shuffle(shuffle, notify=False)
        repeat = s.get("repeat")
        if isinstance(repeat, str) and repeat in REPEAT_MODES:
            self.set_repeat(repeat, notify=False)
        self.set_subtitle_color(s.get("subtitle_color"))
        self.set_subtitle_font(s.get("subtitle_font"))
        self._hint_seen = s.get("hint_seen") is True
        delays = s.get("subtitle_delay_files")
        if isinstance(delays, dict):
            self._sub_delays = sanitize_sub_delay_map(delays)
        delay = s.get("subtitle_delay_ms")
        # 旧形式の共通遅延は起動時 (動画を開く前) だけ反映する。
        # オープン中に適用すると per-file マップへ記録され、
        # 「最初に開いた動画で旧値は破棄される」という仕様と矛盾する。
        if (not self._current_path and isinstance(delay, int)
                and not isinstance(delay, bool)):
            # 復元時はメッセージを出さない (起動直後の操作系を汚さない)
            self.set_sub_delay(delay, notify=False)
        # 最近使ったファイル (消えているファイルはここで除く)
        recent = s.get("recent")
        if isinstance(recent, list):
            self._recent = recent_prune(recent)[:RECENT_MAX]
            self._refresh_recent_menu()
        # ウィンドウの位置・サイズ (最大化とパネル表示は show() の後に適用)
        resume_enabled = s.get("resume_enabled")
        if isinstance(resume_enabled, bool):
            self.set_resume_enabled(resume_enabled, notify=False)
        self.apply_window_state(s.get("window"))

    def restore_session(self) -> None:
        self._apply_session(self._load_session())

    # ---------- ウィンドウの位置・サイズ ----------
    def window_rect_for_save(self) -> tuple[int, int, int, int]:
        """保存用のウィンドウ矩形。全画面・最大化中は通常時の位置を返す。"""
        if self._is_fullscreen and self._fs_rect is not None:
            return self._fs_rect
        r = self.normalGeometry() if self.isMaximized() else self.geometry()
        return (r.x(), r.y(), r.width(), r.height())

    def window_state_for_save(self) -> dict:
        """位置・サイズ・最大化・プレイリストの表示状態 (session.json 用)。

        全画面のまま終了した場合は、全画面に入る前の状態を保存する
        (次回は全画面ではなく通常のウィンドウで開く)。
        """
        x, y, w, h = self.window_rect_for_save()
        if self._is_fullscreen:
            maximized = self._fs_maximized
            dock = self._dock_visible_before_fs
        else:
            maximized = self.isMaximized()
            dock = self.pl_btn.isChecked()
        return {
            "x": x,
            "y": y,
            "w": w,
            "h": h,
            "maximized": bool(maximized),
            "playlist_dock": bool(dock),
        }

    def apply_window_state(self, s) -> bool:
        """保存したウィンドウ状態を適用する (適用できたら True)。

        位置・サイズは今すぐ効くが、最大化とプレイリストの表示は show() の
        後にする。表示前に切り替えるとウィンドウが意図せず出たり、ドックの
        表示状態が元に戻ったりするため。
        """
        if not isinstance(s, dict):
            return False
        rect = sanitize_window_rect(
            s.get("x"), s.get("y"), s.get("w"), s.get("h"),
            QApplication.screens() or ())
        if rect is None:
            return False
        self.setGeometry(*rect)
        self._pending_maximized = s.get("maximized") is True
        self._pending_dock = s.get("playlist_dock") is True
        return True

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        self._layout_empty_hint()
        # 起動時の 1 回だけ、最大化とプレイリストの表示を復元する。
        if self._pending_maximized or self._pending_dock:
            maximized = self._pending_maximized
            dock = self._pending_dock
            self._pending_maximized = False
            self._pending_dock = False
            if dock:
                self.pl_btn.setChecked(True)
            if maximized:
                QTimer.singleShot(0, self.showMaximized)

    # ---------- 字幕 ----------
    @staticmethod
    def _sibling_subtitle(video_path: str | None) -> str | None:
        """動画と同じフォルダの同名 .srt を探す。"""
        if not video_path:
            return None
        stem = os.path.splitext(video_path)[0]
        for cand in (stem + ".srt", stem + ".SRT", stem + ".Srt"):
            if os.path.isfile(cand):
                return cand
        return None

    def _update_empty_state(self) -> None:
        """ソース未設定のときだけ案内を表示する。"""
        empty = self.player.source().isEmpty()
        self.empty_layer.setVisible(empty)
        self.empty_open_btn.setVisible(empty)

    def _layout_empty_hint(self) -> None:
        """案内レイヤーを映像領域いっぱいに広げ、中央に配置する。"""
        self.empty_layer.setGeometry(self.video.rect())
        if self.empty_open_btn.isVisible():
            x = (self.video.width() - self.empty_open_btn.width()) // 2
            y = self.video.height() // 2 + 42
            self.empty_open_btn.move(x, y)
            self.empty_open_btn.raise_()

    def resizeEvent(self, event) -> None:  # noqa: N802
        self._layout_empty_hint()
        self._layout_update_toast()
        super().resizeEvent(event)


    # ---------- 字幕の表示設定 ----------
    def _rebuild_overlay(self) -> None:
        """位置設定に応じて字幕ラベルを再配置する。"""
        while self._overlay.count():
            self._overlay.takeAt(0)
        pos = self._sub_pos
        if pos == "top":
            self._overlay.setContentsMargins(0, 14, 0, 0)
            self._overlay.addWidget(self.subtitle_label)
            self._overlay.addStretch(1)
        elif pos == "middle":
            self._overlay.setContentsMargins(0, 0, 0, 0)
            self._overlay.addStretch(1)
            self._overlay.addWidget(self.subtitle_label)
            self._overlay.addStretch(1)
        else:
            self._overlay.setContentsMargins(0, 0, 0, 14)
            self._overlay.addStretch(1)
            self._overlay.addWidget(self.subtitle_label)
        self.subtitle_label.setStyleSheet(
            "#subtitle_label { color: white;"
            f" padding: 2px 10px; font-size: {self._sub_size}px;"
            + (f' font-family: "{self._sub_font}";' if self._sub_font else "")
            + " }")
        # 文字色 (縁取り色は輝度から自動決定)。
        self.subtitle_label.set_fill_color(self._sub_color)
        # 縁取り幅は文字サイズに追従させる (大きい文字ほど太く)。
        self.subtitle_label.set_outline(self._sub_outline,
                                        max(1.5, self._sub_size * 0.15))
        self.subtitle_label.set_bg_enabled(self._sub_bg)

    def set_subtitle_size(self, px: int) -> None:
        if isinstance(px, int) and 8 <= px <= 72:
            self._sub_size = px
            self._rebuild_overlay()

    def set_subtitle_pos(self, pos: str) -> None:
        if pos in ("top", "middle", "bottom"):
            self._sub_pos = pos
            self._rebuild_overlay()

    def set_subtitle_outline(self, enabled: bool) -> None:
        self._sub_outline = bool(enabled)
        act = getattr(self, "_sub_outline_act", None)
        if act is not None and act.isChecked() != self._sub_outline:
            act.setChecked(self._sub_outline)
        self.subtitle_label.set_outline(
            self._sub_outline, max(1.5, self._sub_size * 0.15))

    def set_subtitle_bg(self, enabled: bool) -> None:
        self._sub_bg = bool(enabled)
        act = getattr(self, "_sub_bg_act", None)
        if act is not None and act.isChecked() != self._sub_bg:
            act.setChecked(self._sub_bg)
        self.subtitle_label.set_bg_enabled(self._sub_bg)

    def set_subtitle_color(self, rgb) -> None:
        """字幕の文字色。既定 (白) 以外は縁取り色を自動で反転する。"""
        try:
            rgb = (int(rgb[0]), int(rgb[1]), int(rgb[2]))
        except (TypeError, IndexError, ValueError):
            return
        if rgb not in [c for _, c in SUB_COLORS]:
            return
        self._sub_color = rgb
        grp = getattr(self, "_sub_color_group", None)
        if grp is not None:
            for a in grp.actions():
                if a.data() == list(rgb):
                    a.setChecked(True)
        self.subtitle_label.set_fill_color(rgb)

    def set_subtitle_font(self, family: str) -> None:
        """字幕フォントのファミリ。"" はシステム既定。"""
        family = str(family or "")
        if family not in [f for _, f in SUB_FONTS]:
            return
        self._sub_font = family
        grp = getattr(self, "_sub_font_group", None)
        if grp is not None:
            for a in grp.actions():
                if a.data() == family:
                    a.setChecked(True)
        self.subtitle_label.set_font_family(family)
        self._rebuild_overlay()

    def set_subtitle_encoding(self, enc: str) -> None:
        """文字コード指定。auto 以外は再読込して反映する。"""
        if enc not in SUB_ENCODINGS:
            return
        self._sub_encoding = enc
        act = getattr(self, "_sub_enc_group", None)
        if act is not None:
            for a in act.actions():
                if a.text() == _ENCODING_LABELS[enc]:
                    a.setChecked(True)
                    break
        if self._current_sub_path:
            self.load_subtitles(self._current_sub_path)

    def set_subtitles_pref(self, enabled: bool) -> None:
        """字幕を表示するかどうかの好み。読み込み済みの cues にも即反映する。"""
        self._subs_pref = bool(enabled)
        if self._cues:
            self._subs_enabled = self._subs_pref
            self.subs_btn.setChecked(self._subs_pref)
            self.subs_btn.setText("字幕 ON" if self._subs_pref else "字幕")
            self.update_subtitle(self.player.position())

    def load_subtitles(self, path: str, encoding: str | None = None) -> bool:
        """SRT を読み込む。読み込めなければ False (クラッシュしない)。"""
        try:
            with open(path, "rb") as f:
                data = f.read()
        except Exception:
            return False
        text, used = decode_subtitle_bytes(data, encoding or self._sub_encoding)
        cues = parse_srt(text)
        self._cues = cues
        self._cue_starts = [c[0] for c in cues]
        # 表示するかどうかは「字幕を表示する」好みに従う (OFF でも cues は保持)。
        show = bool(cues) and self._subs_pref
        self._subs_enabled = show
        self._current_sub_path = path if cues else None
        self._sub_used_encoding = used if cues else ""
        self.subs_btn.setChecked(show)
        self.subs_btn.setText("字幕 ON" if show else "字幕")
        self.update_subtitle(self.player.position())
        return bool(cues)

    def clear_subtitles(self) -> None:
        self._cues = []
        self._cue_starts = []
        self._subs_enabled = False
        self._current_sub_path = None
        self._sub_used_encoding = ""
        self.subtitle_label.setText("")
        self.subtitle_label.hide()
        self.subs_btn.setChecked(False)
        self.subs_btn.setText("字幕")

    @Slot()
    def toggle_subtitles(self) -> None:
        # チェック状態はクリックで既に反転している。ONにしたい時に字幕が
        # 無ければ、同名 .srt の自動読み込みを試みる。
        want_on = self.subs_btn.isChecked()
        # ユーザーの明示操作なので好みも更新する (自動読込側で尊重される)。
        self._subs_pref = want_on
        if want_on and not self._cues:
            auto = self._sibling_subtitle(self._current_path)
            if not (auto and self.load_subtitles(auto)):
                self.subs_btn.setChecked(False)
                self.subs_btn.setText("字幕")
                self.subtitle_label.hide()
                return
        self._subs_enabled = want_on
        self.subs_btn.setText("字幕 ON" if want_on else "字幕")
        self.update_subtitle(self.player.position())

    @Slot()
    def open_subtitle_dialog(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self, "字幕ファイルを選択", "",
            "字幕ファイル (*.srt);;すべてのファイル (*.*)")
        if path:
            self.load_subtitles(path)

    def _cue_text_at(self, pos: int) -> str:
        if not self._cues:
            return ""
        # 遅延は再生位置の方をずらして参照する (+ で字幕が遅れて出る)
        probe = pos - self._sub_delay_ms
        i = bisect.bisect_right(self._cue_starts, probe) - 1
        if i >= 0:
            start, end, body = self._cues[i]
            if start <= probe < end:
                return body
        return ""

    # ---------- 字幕の遅延 (同期ズレ) 調整 ----------
    def sub_delay_ms(self) -> int:
        """現在の字幕遅延 (ms)。+ で字幕が遅れて出る。"""
        return self._sub_delay_ms

    def set_sub_delay(self, ms: int, notify: bool = True) -> int:
        """字幕の遅延を設定する (上限内に丸める)。適用後の値を返す。"""
        value = clamp_sub_delay(ms)
        # ファイル単位の遅延として覚える (0 に戻したら忘れる)。
        # 値が同じでも記憶を触る (上限到達時の古い方からの除外を正しくするため)。
        key = recent_key(self._current_path) if self._current_path else None
        self._sub_delays = remember_sub_delay(self._sub_delays, key, value)
        if value == self._sub_delay_ms:
            if notify:
                self._show_shot_message(f"字幕の遅延: {format_sub_delay(value)}")
            return value
        self._sub_delay_ms = value
        self.sub_delay_info_act.setText(f"現在: {format_sub_delay(value)}")
        # 表示中の字幕を即座に切り替える (次の位置更新を待たない)
        self.update_subtitle(self.player.position())
        if notify:
            self._show_shot_message(f"字幕の遅延: {format_sub_delay(value)}")
        return value

    def nudge_sub_delay(self, delta_ms: int) -> int:
        """遅延を delta_ms だけ動かす (上限で止まる)。"""
        return self.set_sub_delay(self._sub_delay_ms + delta_ms)

    @Slot()
    def delay_subtitles(self) -> None:
        self.nudge_sub_delay(SUB_DELAY_STEP_MS)

    @Slot()
    def advance_subtitles(self) -> None:
        self.nudge_sub_delay(-SUB_DELAY_STEP_MS)

    @Slot()
    def reset_sub_delay(self) -> None:
        self.set_sub_delay(0)

    def update_subtitle(self, pos: int) -> None:
        text = self._cue_text_at(pos) if self._subs_enabled else ""
        if self.subtitle_label.text() != text:
            self.subtitle_label.setText(text)
        self.subtitle_label.setVisible(bool(text))

    # ---------- プレイリスト (連続再生) ----------
    def _toggle_playlist_dock(self, checked: bool) -> None:
        self.pl_dock.setVisible(bool(checked))

    def add_files_dialog(self) -> None:
        paths, _ = QFileDialog.getOpenFileNames(self, "プレイリストに追加", "", SUPPORTED_FILTER)
        if paths:
            self.add_to_playlist(paths)

    def add_to_playlist(self, paths) -> int:
        existing = {self.playlist.item(i).data(Qt.ItemDataRole.UserRole)
                    for i in range(self.playlist.count())}
        added = 0
        for p in paths:
            if not p or not os.path.isfile(p):
                continue
            ap = os.path.abspath(p)
            if ap in existing:
                continue
            it = QListWidgetItem(os.path.basename(p))
            it.setData(Qt.ItemDataRole.UserRole, ap)
            it.setToolTip(ap)
            self.playlist.addItem(it)
            existing.add(ap)
            added += 1
        if added and not self.pl_dock.isVisible():
            self.pl_dock.show()
        return added

    def remove_selected(self) -> None:
        for it in self.playlist.selectedItems():
            self.playlist.takeItem(self.playlist.row(it))

    def playlist_paths(self) -> list[str]:
        """プレイリストのパスを表示順で返す。"""
        return [self.playlist.item(i).data(Qt.ItemDataRole.UserRole)
                for i in range(self.playlist.count())]

    def move_selected(self, delta: int) -> bool:
        """選択項目を上下へ1つ動かす (ドラッグ以外の並べ替え手段)。"""
        if delta == 0:
            return False
        row = self.playlist.currentRow()
        if row < 0:
            items = self.playlist.selectedItems()
            row = self.playlist.row(items[0]) if items else -1
        if row < 0:
            return False
        dst = row + (1 if delta > 0 else -1)
        if not 0 <= dst < self.playlist.count():
            return False
        item = self.playlist.takeItem(row)
        self.playlist.insertItem(dst, item)
        self.playlist.setCurrentRow(dst)
        return True

    def clear_playlist(self) -> None:
        self.playlist.clear()

    def _on_playlist_activated(self, item: QListWidgetItem) -> None:
        self.play_index(self.playlist.row(item))

    def _index_of_current(self) -> int:
        if not self._current_path:
            return -1
        for i in range(self.playlist.count()):
            if self.playlist.item(i).data(Qt.ItemDataRole.UserRole) == self._current_path:
                return i
        return -1

    def play_index(self, i: int) -> bool:
        if 0 <= i < self.playlist.count():
            path = self.playlist.item(i).data(Qt.ItemDataRole.UserRole)
            if path and self.load(path):
                self.playlist.setCurrentRow(i)
                return True
        return False

    def play_next(self) -> bool:
        return self._step_track(+1)

    def play_prev(self) -> bool:
        return self._step_track(-1)

    def _step_track(self, delta: int) -> bool:
        row = self._target_row(delta)
        if row is None:
            return False
        return self.play_index(row)

    def _row_of(self, path: str) -> int | None:
        """パスに対応する行番号 (無ければ None)。"""
        for i in range(self.playlist.count()):
            if self.playlist.item(i).data(Qt.ItemDataRole.UserRole) == path:
                return i
        return None

    def _target_row(self, delta: int) -> int | None:
        """次 (delta>0) / 前 (delta<0) の曲の行番号。無ければ None。

        シャッフル中は内部の再生順、通常は表示順で辿る。端ではリピートが
        「全曲」のときだけ反対側へ回り込む (「1 本」は手動送りでは効かせない)。
        """
        count = self.playlist.count()
        if count == 0:
            return None
        if self._shuffle:
            order = self._shuffle_order()
            if not order:
                return None
            if self._current_path in order:
                i = order.index(self._current_path)
            elif delta > 0:
                # リスト外のファイルから進むときは順番の先頭から
                i = -1
            else:
                i = len(order)
            j = i + delta
            if 0 <= j < len(order):
                return self._row_of(order[j])
            if self._repeat == "all":
                if delta > 0:
                    # 一周したので並びを作り直して先頭から
                    self._rebuild_shuffle_order()
                    return self._row_of(self._shuffle_paths[0])
                return self._row_of(order[-1])
            return None
        row = self._index_of_current()
        if row < 0:
            # 再生中でなければ選択行を基準にする
            row = self.playlist.currentRow()
        if row < 0:
            return 0 if delta > 0 else count - 1
        nxt = row + delta
        if 0 <= nxt < count:
            return nxt
        if self._repeat == "all":
            # 1 曲だけのリストでも同じ曲を先頭から (再読込して繰り返す)
            return 0 if delta > 0 else count - 1
        return None

    def _advance_if_in_playlist(self) -> bool:
        """再生が終わったときに次の曲へ進む (シャッフル / リピートを考慮)。

        - 1 本リピート: 同じファイルを先頭から再生し直す (リスト外でも有効)
        - 全曲リピート: 端まで来たら反対側へ (シャッフル中は組み直して先頭へ)
        - リピートなし: 次の曲が無ければ False (呼び出し側が停止表示にする)
        """
        if self._repeat == "one" and self._current_path:
            # player.stop() は使わない (_do_stop と同じ理由)
            try:
                self.player.setPosition(0)
                self.player.play()
            except Exception:
                return False
            self.seek.setValue(0)
            self._pending_seek = None
            return True
        if self.playlist.count() == 0 or self._index_of_current() < 0:
            # リスト外のファイルは連続再生の対象外 (従来どおり停止表示)
            return False
        row = self._target_row(+1)
        return row is not None and self.play_index(row)

    # ---------- シャッフル / リピート ----------
    def shuffle_enabled(self) -> bool:
        return self._shuffle

    def repeat_mode(self) -> str:
        return self._repeat

    def play_mode_text(self) -> str:
        """シャッフル / リピートの現在値 (操作系に出す文字列)。"""
        sh = "シャッフル ON" if self._shuffle else "シャッフル OFF"
        return f"{sh} / リピート: {REPEAT_SHORT_LABELS[self._repeat]}"

    def _rebuild_shuffle_order(self, first: str | None = None) -> None:
        """シャッフル再生順を作り直す (first があれば先頭に固定)。"""
        paths = self.playlist_paths()
        head = ""
        if first and first in paths:
            head = first
            paths = [p for p in paths if p != first]
        random.shuffle(paths)
        self._shuffle_paths = ([head] if head else []) + paths

    def _shuffle_order(self) -> list[str]:
        """現在のプレイリストに合わせてシャッフル順を整えて返す。

        順番はパスで持つので、追加・削除・並べ替えがあっても行番号のずれを
        気にせず追従できる (消えたパスを落とし、増えたパスを末尾に足す)。
        """
        paths = self.playlist_paths()
        kept = [p for p in self._shuffle_paths if p in paths]
        missing = [p for p in paths if p not in kept]
        if missing:
            random.shuffle(missing)
        self._shuffle_paths = kept + missing
        return self._shuffle_paths

    def _refresh_playlist_controls(self) -> None:
        """シャッフル / リピートの表示を状態に合わせる。"""
        act = getattr(self, "shuffle_act", None)
        if act is not None:
            act.setChecked(self._shuffle)
        btn = getattr(self, "shuffle_btn", None)
        if btn is not None:
            btn.setText("シャッフル ON" if self._shuffle else "シャッフル")
            # setChecked で toggled を再発火させない (notify=False の復元時に
            # メッセージが出てしまうため)。
            blocked = btn.blockSignals(True)
            btn.setChecked(self._shuffle)
            btn.blockSignals(blocked)
        for mode, a in getattr(self, "_repeat_acts", {}).items():
            a.setChecked(mode == self._repeat)
        rbtn = getattr(self, "repeat_btn", None)
        if rbtn is not None:
            rbtn.setText(f"リピート: {REPEAT_SHORT_LABELS[self._repeat]}")

    def set_shuffle(self, on: bool, notify: bool = True) -> bool:
        """シャッフル再生の ON/OFF。適用後の値を返す。"""
        value = bool(on)
        if value != self._shuffle:
            self._shuffle = value
            if value:
                # 再生中の曲を先頭にして、以降をランダムに並べる
                self._rebuild_shuffle_order(self._current_path)
            else:
                self._shuffle_paths = []
        self._refresh_playlist_controls()
        if notify:
            self._show_shot_message(self.play_mode_text())
        return self._shuffle

    def toggle_shuffle(self) -> None:
        self.set_shuffle(not self._shuffle)

    def set_repeat(self, mode: str, notify: bool = True) -> str:
        """リピート モード (off / one / all)。適用後のモードを返す。"""
        if mode not in REPEAT_MODES:
            return self._repeat
        self._repeat = mode
        self._refresh_playlist_controls()
        if notify:
            self._show_shot_message(self.play_mode_text())
        return self._repeat

    def cycle_repeat(self) -> str:
        i = REPEAT_MODES.index(self._repeat)
        return self.set_repeat(REPEAT_MODES[(i + 1) % len(REPEAT_MODES)])

    # ---------- 操作 ----------
    @Slot()
    def toggle_play(self) -> None:
        if self.player.playbackState() == QMediaPlayer.PlaybackState.PlayingState:
            self._remember_current()
            self.player.pause()
        else:
            # ソース未設定ならファイル選択を促す
            if self.player.source().isEmpty():
                self.open_file_dialog()
                return
            self.player.play()

    @Slot()
    def stop(self) -> None:
        # 状態遷移はイベント処理の外で実行 (入力ディスパッチ内の再入デッドロック防止)。
        gen = self._media_gen
        QTimer.singleShot(0, lambda: self._apply_stop(gen))

    def _apply_stop(self, gen: int) -> None:
        if gen == self._media_gen:
            self._do_stop()

    def _do_stop(self) -> None:
        # NOTE: QMediaPlayer.stop() は使わない。一時停止→再開の履歴がある状態で
        # stop() を呼ぶと、呼び出し自体は復帰するが直後のイベント処理が
        # デッドロックする (Qt 6.12 FFmpegバックエンドの問題として確認)。
        # pause()+setPosition(0) の組み合わせは同条件で安全に動作する。
        # 見た目の振る舞い (停止+先頭戻し+「再生」表示) は同等。
        self._forget_current()
        try:
            self.player.pause()
        except Exception:
            return
        try:
            self.player.setPosition(0)
        except Exception:
            pass

    @Slot()
    def seek_released(self) -> None:
        # ドラッグ確定時に1回だけシーク (バックエンドへの要求殺到を避ける)。
        # QTimer経由で遅延実行し、マウスイベント処理内での再入を避ける。
        # 世代を添えて、予約実行前にファイルが切り替わっていたら破棄する。
        self._post_seek(self.seek.value())

    @Slot(int)
    def seek_action(self, action: int) -> None:
        # actionTriggered precedes valueChanged; sliderPosition holds the new target.
        # Mouse drags remain handled once on release.
        if self.seek.isSliderDown():
            return
        self._post_seek(self.seek.sliderPosition())

    def _apply_seek(self, gen: int, target: int) -> None:
        if gen != self._media_gen:
            return
        if self._pending_seek == target:
            self._pending_seek = None
        try:
            self.player.setPosition(target)
        except Exception:
            pass

    def _post_seek(self, target: int) -> None:
        gen = self._media_gen
        self._pending_seek = target
        QTimer.singleShot(0, lambda: self._apply_seek(gen, target))

    def seek_by(self, delta_ms: int) -> None:
        """キーボード用相対シーク。範囲外は丸め、安全な遅延経路を使う。
        連続入力時は予約中の値を基準に累積する。"""
        if self.player.duration() <= 0:
            return
        base = self._pending_seek if self._pending_seek is not None else self.player.position()
        target = min(max(base + delta_ms, 0), self.player.duration())
        self.seek.setValue(target)
        self._post_seek(target)

    # ---------- 1 フレーム送り ----------
    def frame_step_ms(self) -> int:
        """1 フレームの長さ (ms)。fps が取れないときは 33ms とみなす。"""
        try:
            rate = self.player.metaData().value(
                QMediaMetaData.Key.VideoFrameRate)
        except Exception:
            rate = None
        return frame_step_ms_for(rate)

    def step_frame(self, delta: int) -> bool:
        """1 フレームだけ移動する (delta: -1 = 戻る / +1 = 進む)。

        再生中に押したときは一時停止してから移動する。端では動かさず False。
        連続入力時は予約中の位置を基準に累積する。
        """
        if not self._current_path or self.player.duration() <= 0 or delta == 0:
            return False
        if self.player.playbackState() == QMediaPlayer.PlaybackState.PlayingState:
            self._remember_current()
            self.player.pause()
        base = self._pending_seek
        if base is None:
            base = self.player.position()
        # 終端は duration - 1 までに抑える (終端で EOS にしない)。
        limit = max(0, self.player.duration() - 1)
        # 端では「進む」で戻る、「戻る」で進むような逆走を起こさない。
        if delta > 0 and base >= limit:
            return False
        if delta < 0 and base <= 0:
            return False
        target = min(max(base + self.frame_step_ms() * delta, 0), limit)
        if target == base:
            return False
        self.seek.setValue(target)
        self._post_seek(target)
        return True

    @Slot()
    def step_frame_back(self) -> None:
        self.step_frame(-1)

    @Slot()
    def step_frame_forward(self) -> None:
        self.step_frame(1)

    # ---------- A-B リピート (区間リピート) ----------
    def ab_state(self) -> tuple[int | None, int | None]:
        """(A 点, B 点)。未設定は None。"""
        return self._ab_a, self._ab_b

    def ab_active(self) -> bool:
        """A 点・B 点が有効な区間 (AB_MIN_GAP_MS 以上) として設定されているか。"""
        a, b = self._ab_a, self._ab_b
        return a is not None and b is not None and b - a >= AB_MIN_GAP_MS

    def set_ab_a(self) -> bool:
        """現在位置を A 点に設定する。既存の B 点は解除する (ループ停止)。

        未ロード時 (長さ不明) は何もしない。
        """
        dur = self.player.duration()
        if dur <= 0:
            return False
        self._ab_a = min(max(self.player.position(), 0), dur)
        self._ab_b = None
        self._update_ab_label()
        return True

    def set_ab_b(self) -> bool:
        """現在位置を B 点に設定し、A-B ループを開始する。

        A 点が未設定、または現在位置が A 点の直後 (AB_MIN_GAP_MS 未満) の
        場合は受け付けない (区間が潰れて無限ループになるのを防ぐ)。
        """
        dur = self.player.duration()
        if dur <= 0 or self._ab_a is None:
            return False
        b = min(max(self.player.position(), 0), dur)
        if b - self._ab_a < AB_MIN_GAP_MS:
            return False
        self._ab_b = b
        self._update_ab_label()
        return True

    def clear_ab(self) -> None:
        """A-B リピートを解除する (未設定なら何もしない)。"""
        if self._ab_a is None and self._ab_b is None:
            return
        self._ab_a = None
        self._ab_b = None
        self._update_ab_label()

    def ab_label_text(self) -> str:
        """状態表示の文言 (テスト・デバッグ用)。"""
        if self._ab_a is None:
            return ""
        if self._ab_b is None:
            return f"A-B: A {format_ms(self._ab_a)} (B 未設定)"
        return f"A-B ループ {format_ms(self._ab_a)} → {format_ms(self._ab_b)}"

    def _update_ab_label(self) -> None:
        text = self.ab_label_text()
        self.ab_label.setText(text)
        self.ab_label.setVisible(bool(text))

    def _maybe_ab_loop(self, pos: int) -> None:
        """B 点に達したら A 点へ戻す。

        再生中のみ働く (シーク操作や一時停止中の位置を勝手に戻さない)。
        バックエンドへの再入を避けるため、既存の遅延シーク経路を使う。
        """
        if not self.ab_active():
            return
        if self.player.playbackState() != QMediaPlayer.PlaybackState.PlayingState:
            return
        a, b = self._ab_a, self._ab_b
        if pos < b or self._pending_seek == a:
            return
        self.seek.setValue(a)
        self._post_seek(a)

    # ---------- スクリーンショット ----------
    def _on_video_frame(self, frame) -> None:
        """表示中のフレームを保持する (スクリーンショット用)。

        再生中はフレームを参照するだけ (コピーしない)。一時停止中は
        変換できたフレームを画像として複製し、直近の有効な画像を残す。
        変換に失敗したフレームで上書きすると、一時停止直後に
        スクリーンショットが失敗するためである。
        """
        try:
            if frame is None or not frame.isValid():
                return
            self._last_frame = frame
            if self.player.playbackState() == QMediaPlayer.PlaybackState.PlayingState:
                return
            image = self._frame_to_image(frame)
            if image is not None:
                self._last_image = image
                self._image_frame = frame
        except Exception:
            pass

    @staticmethod
    def _frame_to_image(frame):
        """QVideoFrame を QImage に変換する (できないときは None)。"""
        try:
            if frame is None or not frame.isValid():
                return None
            image = frame.toImage()
        except Exception:
            return None
        return None if image.isNull() else image

    def _cache_still_image(self) -> None:
        """一時停止/停止した時点のフレームを画像として固定する。"""
        if self._last_frame is None:
            return
        image = self._frame_to_image(self._last_frame)
        if image is not None:
            self._last_image = image
            self._image_frame = self._last_frame

    def screenshot_image(self):
        """現在のフレームを優先し、変換できない場合は直近の有効な画像を返す。"""
        frame = self._last_frame
        if frame is not None and frame.isValid():
            # 同じフレームなら同じ QImage を返す (呼ぶたびに別オブジェクトに
            # ならないようにして、更新待ちが正しく動くようにする)。
            if self._image_frame is not frame:
                image = self._frame_to_image(frame)
                if image is not None:
                    self._image_frame = frame
                    self._last_image = image
            if self._image_frame is frame and self._last_image is not None \
                    and not self._last_image.isNull():
                return self._last_image
        if self._last_image is not None and not self._last_image.isNull():
            return self._last_image
        return None

    def has_frame(self) -> bool:
        """スクリーンショットに使える映像を保持しているか。"""
        return self._last_image is not None or self._last_frame is not None

    def default_screenshot_path(self) -> str | None:
        """既定の保存先を返す。動画と同じフォルダに「動画名_日時.png」。

        動画を開いていないときは None。同じ秒に続けて保存した場合に
        上書きしないよう、既にある名前は連番を付けて避ける。
        """
        if not self._current_path:
            return None
        stem = os.path.splitext(os.path.basename(self._current_path))[0]
        folder = os.path.dirname(self._current_path)
        base = f"{stem}_{time.strftime('%Y%m%d-%H%M%S')}"
        target = os.path.join(folder, base + ".png")
        n = 2
        while os.path.exists(target):
            target = os.path.join(folder, f"{base}_{n}.png")
            n += 1
        return target

    def screenshot(self, path: str | None = None) -> str | None:
        """現在のフレームを PNG で保存し、保存先を返す (失敗時は None)。

        保存先を省略した場合は動画と同じフォルダへ保存する。
        失敗しても例外にせず、状態表示にメッセージを出すだけにする。
        """
        target = path or self.default_screenshot_path()
        if not target:
            self._show_shot_message("保存できません: 動画を開いてください")
            return None
        image = self.screenshot_image()
        if image is None:
            self._show_shot_message("保存できません: 映像が出ていません")
            return None
        try:
            ok = bool(image.save(target, "PNG"))
        except Exception:
            ok = False
        if not ok:
            self._show_shot_message(f"保存に失敗しました: {os.path.basename(target)}")
            return None
        self._show_shot_message(f"スクリーンショットを保存: {os.path.basename(target)}")
        return target

    def screenshot_dialog(self) -> None:
        """保存先を選んでスクリーンショットを保存する。"""
        default = self.default_screenshot_path()
        if not default:
            self._show_shot_message("保存できません: 動画を開いてください")
            return
        path, _ = QFileDialog.getSaveFileName(
            self, "スクリーンショットを保存", default, "PNG 画像 (*.png)")
        if not path:
            return
        if not path.lower().endswith(".png"):
            path += ".png"
        self.screenshot(path)

    def _install_action_tooltips(self) -> None:
        """SHORTCUTS とアクション text からツールチップを生成する。"""
        def description_for(key: str) -> str:
            for label, desc in SHORTCUTS:
                if key == label or key in [part.strip() for part in label.split(" / ")]:
                    return desc
            return ""

        for act in self.findChildren(QAction):
            if act.isSeparator():
                continue
            key = ACTION_KEYS.get(act.objectName())
            if key:
                # text のある QAction は toolTip() が text を返すため、
                # 識別子付きアクションは既存値に関わらず上書きする。
                desc = act.text() or description_for(key)
                act.setToolTip(f"{desc} ({key})" if desc else key)

    def maybe_show_first_hint(self) -> None:
        """初回起動時に一度だけ、他に通知が無ければヒントを出す。"""
        if self._hint_seen or self.shot_label.isVisible() or self.shot_label.text():
            return
        self._show_shot_message(FIRST_HINT_TEXT)
        self._hint_seen = True

    def _show_shot_message(self, text: str) -> None:
        self.shot_label.setText(text)
        self.shot_label.setVisible(True)
        # 全画面では、メッセージが消えるまで操作系も表示したままにする。
        if self._is_fullscreen:
            self._show_fs_controls()
            self._fs_timer.start(max(self._fs_hide_ms, self._shot_hide_ms))
        self._shot_timer.start(self._shot_hide_ms)

    def _clear_shot_message(self) -> None:
        self.shot_label.setText("")
        self.shot_label.hide()

    def refresh_update_label(self) -> None:
        """自動更新の状態を映像上部のトーストに反映する。"""
        state = updater.status()
        text = state["text"]
        if not text:
            self.update_toast.hide()
            return
        if text.startswith("更新完了"):
            icon, color = "✓", "#7ee787"
        elif (text.startswith("更新に失敗") or text.startswith("更新の適用に失敗")):
            icon, color = "!", "#ff7b72"
        elif "更新あり" in text:
            icon, color = "↓", "#79c0ff"
        elif "確認中" in text:
            icon, color = "…", "#dce6f7"
        else:
            icon, color = "i", "#dce6f7"
        style = (f"QLabel#update_toast_icon, QLabel#update_toast_label "
                 f"{{ color: {color}; }}")
        self.toast_icon.setText(icon)
        self.toast_icon.setStyleSheet(style)
        self.toast_label.setText(text)
        self.toast_label.setStyleSheet(style)
        self.update_toast.setVisible(True)
        self._layout_update_toast()
        if not state["staged"] and time.time() - state["time"] > 5:
            updater.clear_status()
            self.update_toast.hide()

    def show_update_result(self, result: dict) -> None:
        """更新結果を次回起動時に目立たせて知らせる (モーダルなし)。"""
        if result.get("ok"):
            old = str(result.get("from") or "?").lstrip("v")
            new = str(result.get("to") or "?").lstrip("v")
            updater.set_status(f"更新完了: v{old} → v{new}", staged=True)
            QTimer.singleShot(12000, updater.clear_status)
        else:
            reason = result.get("reason") or "詳細はログを確認してください"
            updater.set_status(f"更新に失敗しました: {reason}", staged=True)
            QTimer.singleShot(20000, updater.clear_status)

    def _dismiss_update_toast(self) -> None:
        updater.clear_status()
        self.update_toast.hide()

    def _layout_update_toast(self) -> None:
        width = min(560, max(260, self.video.width() - 40))
        x = (self.video.width() - width) // 2
        self.update_toast.setGeometry(x, 12, width, 42)
        self.update_toast.raise_()

    def check_for_updates(self) -> None:
        if not updater.enabled():
            updater.set_status("自動更新は無効です")
            return
        app_dir = os.path.dirname(sys.executable)
        exe_name = os.path.basename(sys.executable)
        updater.set_status("更新を確認中…")
        updater.start_background_check(app_dir, __version__)

    # ---------- プロパティ (メディア情報) ----------
    def _meta_text(self, key, formatter, meta=None) -> str:
        """メタデータを表示用の文字列にする。

        未対応のキー (PySide6 が変換できないコーデックなど) や例外は
        握りつぶして空文字にする。プロパティ表示が落ちないことを優先する。
        meta を渡すと取得済みのメタデータを使い回す (毎回のコピーを避ける)。
        """
        if meta is None:
            try:
                meta = self.player.metaData()
            except Exception:
                return ""
        try:
            value = meta.value(key)
        except Exception:
            return ""
        if value is None or value == "":
            return ""
        try:
            return formatter(value)
        except Exception:
            return ""

    def media_info_lines(self) -> list[tuple[str, str]]:
        """「プロパティ」に出す (項目, 値)。取得できない項目は省く。"""
        rows: list[tuple[str, str]] = []
        path = self._current_path
        if path and os.path.isfile(path):
            rows.append(("ファイル", os.path.basename(path)))
            rows.append(("場所", os.path.dirname(path)))
            try:
                rows.append(("サイズ", _fmt_bytes(os.path.getsize(path))))
            except OSError:
                pass
        if self.player.duration() > 0:
            rows.append(("長さ", format_ms(self.player.duration())))
        try:
            meta = self.player.metaData()
        except Exception:
            meta = None
        for label, key, formatter in META_ROWS:
            text = self._meta_text(key, formatter, meta) if meta is not None else ""
            if text:
                rows.append((label, text))
        return rows

    def media_info_text(self) -> str:
        """プロパティの本文 (1 行 1 項目)。テストと表示で共用。"""
        return "\n".join(f"{label}: {value}"
                         for label, value in self.media_info_lines())

    @Slot()
    def show_media_info(self) -> None:
        """「プロパティ」ダイアログを表示する (動画未ロードでも落とさない)。"""
        if not self._current_path:
            QMessageBox.information(self, "プロパティ",
                                    "動画を開いていません。")
            return
        body = self.media_info_text() or "(取得できる情報がありません)"
        QMessageBox.information(self, "プロパティ",
                                f"{APP_NAME} v{__version__}\n\n{body}")

    @Slot()
    def cycle_speed(self) -> None:
        self._rate_idx = (self._rate_idx + 1) % len(self._rates)
        self._apply_rate()

    def speed_up(self) -> None:
        """再生速度を1段階上げる ([ は下げる)。端では据え置き。"""
        self._step_speed(+1)

    def speed_down(self) -> None:
        self._step_speed(-1)

    def _step_speed(self, delta: int) -> None:
        idx = min(max(self._rate_idx + delta, 0), len(self._rates) - 1)
        if idx == self._rate_idx:
            return
        self._rate_idx = idx
        self._apply_rate()

    def _apply_rate(self) -> None:
        rate = self._rates[self._rate_idx]
        try:
            self.player.setPlaybackRate(rate)
        except Exception:
            pass
        self.speed_btn.setText(f"速度 {rate}x")

    # ---------- 音声出力先 ----------
    def _refresh_audio_device_menu(self) -> None:
        menu = self._audio_device_menu
        if menu is None:
            return
        for act in list(self._audio_device_group.actions()):
            self._audio_device_group.removeAction(act)
        menu.clear()
        self._audio_devices = {
            key: device
            for device in QMediaDevices.audioOutputs()
            if not device.isNull() and (key := audio_device_key(device))
        }
        # OS によって列挙順が違うため、説明順に並べる。
        devices = sorted(
            self._audio_devices.items(), key=lambda item: item[1].description())
        current = "システム既定"
        for key, device in devices:
            if key == self._audio_device_key:
                current = device.description()
                break
        menu.setTitle(f"音声出力先: {current}")
        choices = [("", "システム既定")]
        choices += [(key, device.description()) for key, device in devices]
        for key, label in choices:
            act = QAction(label, menu)
            act.setCheckable(True)
            act.setChecked(key == self._audio_device_key)
            act.setData(key)
            act.triggered.connect(
                lambda _checked=False, k=key: self.set_audio_device(k))
            self._audio_device_group.addAction(act)
            menu.addAction(act)

    def _apply_audio_device(self, device: QAudioDevice) -> None:
        """出力先を適用し、再生中でも新しい出力へ音声を切り替える。

        setDevice() だけだと OS 側の既定デバイス変更時に再生中の
        音声ストリームが古いデバイスへ送り続けることがあるため、
        QAudioOutput を一旦外して付け直し、レンダラーを作り直す。
        """
        was_playing = (
            self.player.playbackState()
            == QMediaPlayer.PlaybackState.PlayingState)
        try:
            self.player.setAudioOutput(None)
            self.audio.setDevice(device)
            self.player.setAudioOutput(self.audio)
        except Exception:
            # 付け替えに失敗しても、元の audio output は必ず戻す。
            try:
                self.player.setAudioOutput(self.audio)
            except Exception:
                pass
        if (was_playing and self.player.playbackState()
                != QMediaPlayer.PlaybackState.PlayingState):
            try:
                self.player.play()
            except Exception:
                pass

    def _on_audio_outputs_changed(self) -> None:
        # Windows で既定の出力先を変えると audioOutputsChanged が出る。
        # Qt には既定デバイス専用のシグナルが無いので ID を覚えて比較する。
        default_key = audio_device_key(QMediaDevices.defaultAudioOutput())
        default_changed = default_key != self._default_audio_device_key
        self._default_audio_device_key = default_key
        if self._audio_device_key:
            # 選択中のデバイスが抜けたら既定へ戻す (消えた出力先へ送り続けない)。
            devices = {
                audio_device_key(d) for d in QMediaDevices.audioOutputs()
                if not d.isNull()
            }
            if self._audio_device_key not in devices:
                self._audio_device_key = ""
                self._apply_audio_device(QAudioDevice())
        elif default_changed:
            # 「システム既定」を使っている間は OS の切り替えに追従する。
            self._apply_audio_device(QAudioDevice())
        self._refresh_audio_device_menu()

    def set_audio_device(self, key: str) -> None:
        """出力先を切り替える。未知の ID はシステム既定にフォールバック。"""
        if not isinstance(key, str):
            key = ""
        if key not in self._audio_devices:
            key = ""
        self._audio_device_key = key
        device = self._audio_devices.get(key)
        self._apply_audio_device(device if device is not None else QAudioDevice())
        self._refresh_audio_device_menu()

    @Slot(int)
    def change_volume(self, value: int) -> None:
        self.audio.setVolume(value / 100.0)
        self.vol.setToolTip(f"音量 {value}% (↑/↓ で ±10)")
        if value > 0 and self.mute_btn.isChecked():
            self.mute_btn.setChecked(False)
            self.audio.setMuted(False)

    def nudge_volume(self, delta: int) -> bool:
        """音量を delta だけ変える (範囲外は clamp)。変化があれば True。"""
        if not delta:
            return False
        before = self.vol.value()
        new = max(self.vol.minimum(), min(self.vol.maximum(), before + delta))
        if new == before:
            return False
        self.vol.setValue(new)  # change_volume 経由で audio にも反映・ミュート解除
        return True

    @Slot()
    def toggle_mute(self) -> None:
        muted = self.mute_btn.isChecked()
        self.audio.setMuted(muted)

    def _update_mute_label(self, muted: bool) -> None:
        self.mute_btn.setText("解除" if muted else "ミュート")
        self.mute_btn.setToolTip(
            "ミュートを解除 (M)" if muted else "ミュート (M)")
    @Slot()
    def toggle_fullscreen(self) -> None:
        if self._is_fullscreen:
            self.exit_fullscreen()
        else:
            # 全画面に入る前の状態を控える (全画面のまま終了しても通常時の
            # 位置を保存できるように)。
            self._fs_rect = self.window_rect_for_save()
            self._fs_maximized = self.isMaximized()
            self._is_fullscreen = True
            self._dock_visible_before_fs = self.pl_dock.isVisible()
            self.pl_dock.hide()
            self.menuBar().hide()
            self.showFullScreen()
            self.fs_btn.setText("全画面解除")
            self._show_fs_controls()
            self._fs_timer.start(self._fs_hide_ms)

    @Slot()
    def exit_fullscreen(self) -> None:
        if self._is_fullscreen:
            self._is_fullscreen = False
            was_maximized = self._fs_maximized
            self._fs_rect = None
            self._fs_timer.stop()
            self._show_fs_controls()
            if was_maximized:
                self.showMaximized()
            else:
                self.showNormal()
            self.menuBar().show()
            if self._dock_visible_before_fs:
                self.pl_dock.show()
            self.fs_btn.setText("全画面")

    # ---------- 全画面: 操作系の自動表示/フェード ----------
    def note_activity(self) -> None:
        """マウス操作などの合図。全画面中は操作系を表示してタイマーを張り直す。"""
        if not self._is_fullscreen:
            return
        self._show_fs_controls()
        self._fs_timer.start(self._fs_hide_ms)

    def _show_fs_controls(self) -> None:
        if not self.controls.isVisible():
            self.controls.setVisible(True)
        if self.cursor().shape() == Qt.CursorShape.BlankCursor:
            self.unsetCursor()

    def _hide_fs_controls(self) -> None:
        """全画面で一定時間操作が無いとき、操作系とカーソルを隠す。"""
        if not self._is_fullscreen:
            return
        self.controls.hide()
        self.setCursor(Qt.CursorShape.BlankCursor)

    def mouseMoveEvent(self, event) -> None:  # noqa: N802
        self.note_activity()
        super().mouseMoveEvent(event)

    def _seek_time_at(self, x: int) -> int:
        """シークバーの x 座標に対応する時刻 (ms) を返す。"""
        dur = self.player.duration()
        if dur <= 0 or self.seek.maximum() <= 0 or not self.seek.isEnabled():
            return 0
        option = QStyleOptionSlider()
        self.seek.initStyleOption(option)
        style = self.seek.style()
        handle = style.pixelMetric(
            QStyle.PixelMetric.PM_SliderLength, option, self.seek)
        # sliderValueFromPosition はグローブ左端からの座標を取る。
        # つまみ幅の半分を差し引かないと両端の時刻がずれる。
        space = max(1, self.seek.width() - handle)
        value = QStyle.sliderValueFromPosition(
            self.seek.minimum(), self.seek.maximum(),
            int(x) - handle // 2, space, option.upsideDown)
        return max(0, min(dur, value))

    def _show_seek_preview(self, event) -> None:
        value = self._seek_time_at(event.position().x())
        if value <= 0 and self.seek.maximum() <= 0:
            return
        text = format_ms(value)
        self.seek.setToolTip(text)
        QToolTip.showText(
            self.seek.mapToGlobal(event.position().toPoint()), text, self.seek)

    def eventFilter(self, obj, event) -> bool:  # noqa: N802
        # 映像領域のリサイズに合わせて空状態の案内を再配置する。
        if obj is self.video and event.type() == QEvent.Type.Resize:
            self._layout_empty_hint()
        # シークバー上では現在位置を動かさず、ホバー位置の時刻だけを示す。
        if obj is self.seek:
            if event.type() == QEvent.Type.MouseMove:
                self._show_seek_preview(event)
            elif event.type() == QEvent.Type.Leave:
                QToolTip.hideText()
                self.seek.setToolTip("シーク (ホバーで時刻を確認 / ←→ で 5秒)")
        # 子ウィジェット (映像領域など) 上のマウス移動も活動として扱う。
        if event.type() == QEvent.Type.MouseMove and self._is_fullscreen:
            self.note_activity()
        # 映像上のホイールで音量を上下する (スライダー上は既定動作に任せる)。
        elif event.type() == QEvent.Type.Wheel and obj is self.video:
            dy = event.angleDelta().y()
            if dy:
                self.nudge_volume(VOLUME_STEP if dy > 0 else -VOLUME_STEP)
                self.note_activity()
                event.accept()
                return True
        return super().eventFilter(obj, event)

    @Slot()
    def show_shortcuts(self) -> None:
        """ショートカット一覧ダイアログを表示する (非モーダル・使い回し)。"""
        if self._help_dialog is None:
            self._help_dialog = HelpDialog(self)
        self._help_dialog.show()
        self._help_dialog.raise_()
        self._help_dialog.activateWindow()

    @Slot()
    def show_about(self) -> None:
        info = updater.last_check()
        latest = f"最新: {info['tag']}" if info.get("tag") else "最新: 未確認"
        checked = f"最終確認: {info['time']}" if info.get("time") else "最終確認: 未実施"
        auto = "" if updater.enabled() else "\n自動更新: 無効 (開発/テスト環境)"
        QMessageBox.about(
            self, "バージョン情報",
            f"{APP_NAME}\n\n"
            f"現在: v{__version__}\n{latest}\n{checked}{auto}\n\n"
            "最小限のローカル動画プレイヤー (Windows / PySide6)。\n"
            "再生: PySide6同梱のFFmpegバックエンド。外部FFmpeg不要。")

    def mouseDoubleClickEvent(self, event) -> None:  # noqa: N802
        self.toggle_fullscreen()
        super().mouseDoubleClickEvent(event)

    def closeEvent(self, event) -> None:  # noqa: N802
        # 再生を先に止めてから閉じる。stop() ではなく pause() を使う
        # (_do_stop と同じ理由: player.stop() 後のデッドロック防止)。
        # 閉じる前に位置を記憶する (次回起動時に再開できる)。
        self._remember_current()
        self._save_session()
        try:
            self.player.pause()
        except Exception:
            pass
        super().closeEvent(event)

    # ---------- ドラッグ&ドロップ ----------
    def dragEnterEvent(self, event: QDragEnterEvent) -> None:  # noqa: N802
        if event.mimeData().hasUrls():
            event.acceptProposedAction()
        else:
            super().dragEnterEvent(event)

    def dropEvent(self, event: QDropEvent) -> None:  # noqa: N802
        urls = event.mimeData().urls()
        paths = [p for p in (u.toLocalFile() for u in urls) if p]
        if not paths:
            super().dropEvent(event)
            return

        # 字幕ファイル単体のドロップは、字幕として読み込む。
        if len(paths) == 1 and os.path.isfile(paths[0]) and \
                os.path.splitext(paths[0])[1].lower() in SUBTITLE_EXTS:
            if self.load_subtitles(paths[0]):
                event.acceptProposedAction()
                return

        videos: list[str] = []
        other_files: list[str] = []
        for p in paths:
            if os.path.isdir(p):
                videos.extend(collect_video_files(p))
            elif is_video_file(p):
                videos.append(p)
            elif os.path.isfile(p):
                other_files.append(p)

        # 重複を除去 (順序は保持)。
        seen: set[str] = set()
        unique: list[str] = []
        for v in videos:
            key = os.path.abspath(v)
            if key not in seen:
                seen.add(key)
                unique.append(v)
        videos = unique

        if not videos:
            # 動画が無い場合は従来動作 (先頭のファイルを開く)。
            if other_files:
                self.load(other_files[0])
                event.acceptProposedAction()
                return
            super().dropEvent(event)
            return

        if len(videos) == 1 and not other_files:
            self.load(videos[0])
            event.acceptProposedAction()
            return

        # 複数 (フォルダ展開含む) はプレイリストに追加し、先頭を再生する。
        self.add_to_playlist(videos)
        row = self._row_of_path(os.path.abspath(videos[0]))
        if row >= 0:
            self.play_index(row)
        event.acceptProposedAction()

    def _row_of_path(self, path: str) -> int:
        for i in range(self.playlist.count()):
            if self.playlist.item(i).data(Qt.ItemDataRole.UserRole) == path:
                return i
        return -1

    # ---------- 再生状態反映 ----------

    def _sync_time_labels(self, pos: int, dur: int, ended: bool = False) -> None:
        """経過 / 総時間と残り時間をまとめて更新する。"""
        pos = max(0, int(pos))
        dur = max(0, int(dur))
        suffix = " (終了)" if ended else ""
        self.time_label.setText(f"{format_ms(pos)} / {format_ms(dur)}{suffix}")
        if ended:
            self.remaining_label.setText("—")
        elif dur <= 0:
            self.remaining_label.setText("--:--")
        else:
            self.remaining_label.setText("-" + format_ms(max(0, dur - pos)))
    @Slot(int)
    def on_position_changed(self, pos: int) -> None:
        if not self.seek.isSliderDown():
            self.seek.setValue(pos)
        self._sync_time_labels(pos, self.player.duration())
        self.update_subtitle(pos)
        self._maybe_ab_loop(pos)

    @Slot(int)
    def on_duration_changed(self, dur: int) -> None:
        self.seek.setRange(0, max(0, dur))
        self._sync_time_labels(self.player.position(), dur)
        # 前回位置の復元 (1回のみ)。範囲外は無視し、安全な遅延経路を使う。
        if self._restore_pos is not None:
            pos, self._restore_pos = self._restore_pos, None
            if resume_pos_saveable(pos, dur):
                self._post_seek(pos)

    @Slot(QMediaPlayer.PlaybackState)
    def on_state_changed(self, state: QMediaPlayer.PlaybackState) -> None:
        if state == QMediaPlayer.PlaybackState.PlayingState:
            self.play_btn.setText("一時停止")
        else:
            self.play_btn.setText("再生")
            # 静止した時点のフレームを画像として固定する (スクリーンショット用)。
            self._cache_still_image()

    @Slot(QMediaPlayer.MediaStatus)
    def on_media_status(self, status: QMediaPlayer.MediaStatus) -> None:
        if status == QMediaPlayer.MediaStatus.LoadedMedia:
            # 新しいソースが読み込めた時点で保持フレームを捨てる。直前に
            # 開いていた動画のフレームが遅れて届いても保存しない。
            # シークでも LoadedMedia が出るため、新しいソースのときだけ実行する。
            if self._frame_source_pending:
                self._frame_source_pending = False
                self._last_frame = None
                self._last_image = None
                self._image_frame = None
        elif status == QMediaPlayer.MediaStatus.EndOfMedia:
            # 終了時は先頭に戻して停止表示にする (自動リピートはしない)。
            # player.stop() は使わない (_do_stop と同じ理由)。
            # 世代付き遅延で処理し、直後に別ファイルへ切り替わっていたら破棄する。
            gen = self._media_gen
            QTimer.singleShot(0, lambda: self._apply_eos(gen))
        elif status == QMediaPlayer.MediaStatus.InvalidMedia:
            if not self._suppress_error_box:
                self._suppress_error_box = True
                gen = self._media_gen
                QTimer.singleShot(
                    0, lambda g=gen: self._show_deferred_error(
                        g, "再生エラー", "このファイルは再生できません。対応形式か確認してください。"))

    def _apply_eos(self, gen: int) -> None:
        if gen != self._media_gen:
            return
        if self.player.mediaStatus() != QMediaPlayer.MediaStatus.EndOfMedia:
            return
        # A-B ループ中は終端で止めず、A 点へ戻して再生を続ける。
        # ここは遅延実行 (QTimer) の中なので、直接 setPosition しても安全。
        if self.ab_active():
            try:
                self.player.setPosition(self._ab_a)
                # 一時停止中に終端へ達した場合は位置だけ戻し、勝手に再生しない。
                if self.player.playbackState() == QMediaPlayer.PlaybackState.PlayingState:
                    self.player.play()
            except Exception:
                pass
            self.seek.setValue(self._ab_a)
            self._pending_seek = None
            return
        # プレイリストに次があれば連続再生、なければ停止表示。
        if self._advance_if_in_playlist():
            return
        self._do_stop()
        self._sync_time_labels(0, self.player.duration(), ended=True)

    def _show_deferred_error(self, gen: int, title: str, text: str) -> None:
        """再生シグナル内でのモーダル表示を避け、次のイベントで表示する。"""
        if gen != self._media_gen or not self._suppress_error_box:
            return
        self._suppress_error_box = False
        QMessageBox.warning(self, title, text)

    @Slot()
    def on_error(self) -> None:
        err = self.player.error()
        if err == QMediaPlayer.Error.NoError:
            self._suppress_error_box = False
            return
        msg = self.player.errorString() or "不明な再生エラー"
        # InvalidMedia と重複表示しない
        if not self._suppress_error_box:
            self._suppress_error_box = True
            gen = self._media_gen
            QTimer.singleShot(0, lambda g=gen, m=msg: self._show_deferred_error(
                g, "再生エラー", f"読み込みに失敗しました:\n{m}"))


def _run_selftest(argv: list[str]) -> int:
    """配布exe/CI 用の自己診断。動画を開き、実際にデコードが進むか確認する。

    使い方:
        mplayer.exe --selftest <動画> [--selftest-out <結果jsonパス>]
    終了コード: 0=成功, 1=失敗。ウィンドウ付きexeでも結果が取れるよう、
    指定があればJSONファイルにも書き出す。
    """
    import time

    video = ""
    out_path = None
    try:
        i = argv.index("--selftest")
        skip_next = False
        for token in argv[i + 1:]:
            if skip_next:
                skip_next = False
                continue
            if token == "--selftest-out":
                skip_next = True
                continue
            if token.startswith("--"):
                continue
            video = token
            break
    except ValueError:
        pass
    if "--selftest-out" in argv:
        j = argv.index("--selftest-out")
        if j + 1 < len(argv):
            out_path = argv[j + 1]

    app = QApplication(argv[:1])
    w = PlayerWindow()
    w.show()
    w.vol.setValue(0)  # 診断中は無音
    result = {"ok": False, "reason": "", "position": 0, "duration": 0}

    if not video or not os.path.isfile(video):
        result["reason"] = f"video not found: {video!r}"
    else:
        w.load(video)
        deadline = time.time() + 15.0
        while time.time() < deadline:
            app.processEvents()
            pos, dur = w.player.position(), w.player.duration()
            if dur > 0 and pos > 0:
                result.update(ok=True, position=pos, duration=dur)
                break
            time.sleep(0.05)
        if not result["ok"]:
            result["reason"] = "no playback progress within 15s"

    try:
        w.player.pause()
    except Exception:
        pass
    if out_path:
        try:
            with open(out_path, "w", encoding="utf-8") as f:
                json.dump(result, f, ensure_ascii=False)
        except Exception:
            pass
    return 0 if result["ok"] else 1


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv if argv is None else argv)
    if "--selftest" in args:
        return _run_selftest(args)
    app = QApplication(sys.argv if argv is None else argv)
    # ダイアログやツールチップも同じテーマにする (PlayerWindow にも設定済み)。
    app.setStyleSheet(APP_STYLESHEET)
    if os.path.isfile(ICON_PATH):
        app.setWindowIcon(QIcon(ICON_PATH))
    w = PlayerWindow()
    w.restore_session()
    w.show()
    result = updater.consume_update_result()
    if result:
        w.show_update_result(result)
    auto_on = updater.enabled()
    if auto_on:
        app_dir = os.path.dirname(sys.executable)
        exe_name = os.path.basename(sys.executable)
        app.aboutToQuit.connect(lambda: updater.finalize(app_dir, exe_name))
        updater.start_background_check(app_dir, __version__)
    if auto_on or result:
        update_timer = QTimer(w)
        update_timer.timeout.connect(w.refresh_update_label)
        update_timer.start(400)
    if not w._hint_seen:
        QTimer.singleShot(300, w.maybe_show_first_hint)
    # 起動引数で動画指定があれば自動オープン (検証用)
    if len(args) > 1 and os.path.isfile(args[1]):
        w.load(args[1])
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
