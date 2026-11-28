"""任务栏快捷播控：贴在任务栏上的迷你播放条。

自绘一条圆角胶囊，不进任务栏、不抢焦点、不占 Alt+Tab；位置由
SHAppBarMessage(ABM_GETTASKBARPOS) 算出来，跟着任务栏走。
没有歌在放的时候自己藏起来。

刻意没做「拖动停靠」：那需要额外维护一套虚线占位逻辑，收益只是换个位置，
先把「抬手就能暂停/切歌」这件事做顺。
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt

from PyQt5.QtCore import QPoint, QRect, QSize, Qt, QTimer, pyqtSignal
from PyQt5.QtGui import QColor, QFontMetrics, QPainter, QPainterPath, QPen, QPixmap
from PyQt5.QtWidgets import (
    QApplication, QHBoxLayout, QLabel, QPushButton, QVBoxLayout, QWidget,
)

from gui import icons
from gui.style import BG, BORDER, MUTED, TEXT

RADIUS = 8      # 跟着封面走的小圆角：太大就成了胶囊，衬得封面很局促
HEIGHT = 38
TRAY_RESERVE = 210      # 右侧留给系统托盘的宽度
MAX_WIDTH = 320


class _Taskbar:
    """读任务栏矩形。ABM_GETTASKBARPOS 不受 DPI 虚拟化影响，拿到的就是物理像素。"""

    ABM_GETTASKBARPOS = 0x00000005

    class APPBARDATA(ctypes.Structure):
        _fields_ = [
            ("cbSize", wt.DWORD),
            ("hWnd", wt.HWND),
            ("uCallbackMessage", wt.UINT),
            ("uEdge", wt.UINT),
            ("rc", wt.RECT),
            ("lParam", wt.LPARAM),
        ]

    @classmethod
    def tray_left(cls) -> int | None:
        """系统托盘（通知区域）的左边界，逻辑像素。

        直接留固定宽度会偏：托盘图标多少因人而异，图标多了就压上去。
        """
        try:
            user32 = ctypes.windll.user32
            tray_wnd = user32.FindWindowW("Shell_TrayWnd", None)
            if not tray_wnd:
                return None
            notify = user32.FindWindowExW(tray_wnd, None, "TrayNotifyWnd", None)
            if not notify:
                return None
            rc = wt.RECT()
            if not user32.GetWindowRect(notify, ctypes.byref(rc)):
                return None
            if rc.right - rc.left <= 0:
                return None
            screen = QApplication.primaryScreen()
            dpr = (screen.devicePixelRatio() if screen is not None else 1.0) or 1.0
            return int(rc.left / dpr)
        except Exception:
            return None

    @classmethod
    def rect(cls) -> QRect | None:
        """返回逻辑像素的矩形（SHAppBarMessage 给的是物理像素）。"""
        data = cls.APPBARDATA()
        data.cbSize = ctypes.sizeof(cls.APPBARDATA)
        try:
            ok = ctypes.windll.shell32.SHAppBarMessage(cls.ABM_GETTASKBARPOS,
                                                       ctypes.byref(data))
        except Exception:
            return None
        if not ok:
            return None
        rc = data.rc
        if rc.right - rc.left <= 2 or rc.bottom - rc.top <= 2:
            return None      # 任务栏自动隐藏时只剩一条 2px 的边
        from PyQt5.QtWidgets import QApplication

        screen = QApplication.primaryScreen()
        dpr = screen.devicePixelRatio() if screen is not None else 1.0
        dpr = dpr or 1.0
        return QRect(int(rc.left / dpr), int(rc.top / dpr),
                     int((rc.right - rc.left) / dpr),
                     int((rc.bottom - rc.top) / dpr))


class DockHint(QWidget):
    """拖动时在任务栏停靠位画一个虚线框，提示「松手就放这儿」。"""

    def __init__(self) -> None:
        super().__init__(None, Qt.Tool | Qt.FramelessWindowHint
                         | Qt.WindowStaysOnTopHint | Qt.WindowDoesNotAcceptFocus
                         | Qt.WindowTransparentForInput)
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.setAttribute(Qt.WA_ShowWithoutActivating)
        self.setAttribute(Qt.WA_TransparentForMouseEvents)

    def paintEvent(self, event) -> None:  # noqa: N802
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing, True)
        pen = QPen(QColor(MUTED), 1, Qt.DashLine)
        painter.setPen(pen)
        painter.setBrush(Qt.NoBrush)
        painter.drawRoundedRect(self.rect().adjusted(0, 0, -1, -1), RADIUS, RADIUS)
        painter.setPen(QColor(MUTED))
        font = self.font()
        font.setPointSizeF(9)
        painter.setFont(font)
        painter.drawText(self.rect(), Qt.AlignCenter, "松手固定播控")


class TaskbarPill(QWidget):
    """贴在任务栏上的播放条。"""

    closed = pyqtSignal()

    def __init__(self, main) -> None:
        super().__init__(None, Qt.Tool | Qt.FramelessWindowHint
                         | Qt.WindowStaysOnTopHint | Qt.WindowDoesNotAcceptFocus)
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.setAttribute(Qt.WA_ShowWithoutActivating)
        self.setWindowTitle("任务栏播控")
        self._main = main
        self._title = ""
        self._artist = ""
        self._playing = False
        self._cover: QPixmap | None = None
        self._drag_from: QPoint | None = None
        self._custom: QPoint | None = None    # 拖出任务栏后的自由位置
        self._hint: DockHint | None = None

        row = QHBoxLayout(self)
        row.setContentsMargins(6, 3, 6, 3)
        row.setSpacing(8)

        self.cover = QLabel()
        self.cover.setFixedSize(26, 26)
        self.cover.setPixmap(icons.pixmap("music", MUTED, 18))
        self.cover.setAlignment(Qt.AlignCenter)
        row.addWidget(self.cover)

        # 两行：曲名 + 歌手，和系统那种「标题 / 副标题」的排法一致
        text_box = QVBoxLayout()
        text_box.setContentsMargins(0, 0, 0, 0)
        text_box.setSpacing(0)
        self.lbl = QLabel("")
        self.lbl.setStyleSheet(f"color: {TEXT}; font-size: 12px;")
        self.lbl_sub = QLabel("")
        self.lbl_sub.setStyleSheet(f"color: {MUTED}; font-size: 10px;")
        text_box.addWidget(self.lbl)
        text_box.addWidget(self.lbl_sub)
        row.addLayout(text_box, 1)

        self.btn_prev = self._button("skip-back", "上一首", main._play_prev)
        self.btn_play = self._button("play", "播放/暂停", main.player.toggle)
        self.btn_next = self._button("skip-forward", "下一首", main._play_next)
        self.btn_close = self._button("x", "关闭播控（可在设置里重新打开）", self._close)
        for btn in (self.btn_prev, self.btn_play, self.btn_next, self.btn_close):
            row.addWidget(btn)

        self.setFixedHeight(HEIGHT)
        self.setFixedWidth(MAX_WIDTH)

        # 任务栏位置/大小会变（换分辨率、任务栏换边、自动隐藏），定期跟一下
        self._timer = QTimer(self)
        self._timer.setInterval(2000)
        self._timer.timeout.connect(self._auto_dock)
        self._timer.start()

    # ---------------------------------------------------------------- 外观

    def _button(self, name: str, tip: str, slot) -> QPushButton:
        btn = QPushButton()
        btn.setIcon(icons.stateful(name, MUTED, TEXT, 15))
        btn.setIconSize(QSize(15, 15))
        btn.setFixedSize(26, 26)
        btn.setCursor(Qt.PointingHandCursor)
        btn.setToolTip(tip)
        btn.setFocusPolicy(Qt.NoFocus)
        # 胶囊上的按钮只留图标，不要方框
        btn.setStyleSheet(
            "QPushButton { background: transparent; border: none; border-radius: 6px; }"
            "QPushButton:hover { background: rgba(255,255,255,0.08); }"
            "QPushButton:pressed { background: rgba(255,255,255,0.14); }"
        )
        btn.clicked.connect(slot)
        return btn

    def paintEvent(self, event) -> None:  # noqa: N802
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing, True)
        path = QPainterPath()
        # 底边方、上边圆：贴在任务栏上更像「从任务栏长出来的」
        rect = self.rect().adjusted(0, 0, -1, -1)
        path.addRoundedRect(rect.x(), rect.y(), rect.width(), rect.height(),
                            RADIUS, RADIUS)
        painter.setPen(QPen(QColor(BORDER), 1))
        painter.setBrush(QColor(BG).lighter(108))
        painter.drawPath(path)

    # ---------------------------------------------------------------- 内容

    def _save_pos(self, pos: QPoint | None) -> None:
        settings = getattr(self._main, "settings", None)
        if settings is None:
            return
        settings.setValue("pill_pos", f"{pos.x()},{pos.y()}" if pos else "")

    def _close(self) -> None:
        self.hide()
        self.closed.emit()

    def set_song(self, song) -> None:
        if song is None:
            self._title = ""
            self._artist = ""
            self.lbl.setText("")
            self.lbl_sub.setText("")
            self.update()
            return
        self._title = getattr(song, "name", "") or ""
        self._artist = getattr(song, "artist_text", "") or ""
        self._apply_text()

    def set_cover(self, data: bytes) -> None:
        if not data:
            self._cover = None
            self.cover.setPixmap(icons.pixmap("music", MUTED, 18))
            return
        pix = QPixmap()
        if not pix.loadFromData(data):
            return
        self._cover = pix.scaled(26, 26, Qt.KeepAspectRatioByExpanding,
                                 Qt.SmoothTransformation)
        rounded = QPixmap(26, 26)
        rounded.fill(Qt.transparent)
        painter = QPainter(rounded)
        painter.setRenderHint(QPainter.Antialiasing, True)
        path = QPainterPath()
        path.addRoundedRect(0, 0, 26, 26, 5, 5)
        painter.setClipPath(path)
        painter.drawPixmap(0, 0, self._cover)
        painter.end()
        self.cover.setPixmap(rounded)

    def set_playing(self, playing: bool) -> None:
        self._playing = playing
        self.btn_play.setIcon(
            icons.stateful("pause" if playing else "play", MUTED, TEXT, 15))

    def _apply_text(self) -> None:
        if not self._title:
            self.lbl.setText("未在播放")
            self.lbl_sub.setText("点一首歌开始")
            self.lbl_sub.setVisible(True)
            self.setToolTip("任务栏快捷播控")
            return
        # 宽度：总宽 - 内边距 - 封面 - 间距 - 四个按钮
        width = max(60, self.width() - 6 - 26 - 8 - 26 * 4 - 6 - 10)
        title_metrics = QFontMetrics(self.lbl.font())
        sub_metrics = QFontMetrics(self.lbl_sub.font())
        self.lbl.setText(title_metrics.elidedText(self._title, Qt.ElideRight, width))
        self.lbl_sub.setText(sub_metrics.elidedText(self._artist, Qt.ElideRight, width))
        self.lbl_sub.setVisible(bool(self._artist))

    # ---------------------------------------------------------------- 贴靠

    def _auto_dock(self) -> None:
        if self._drag_from is not None:
            return          # 用户正拖着，别跟人抢位置
        if self._custom is not None:
            self.move(self._clamp(self._custom))
            return
        self.dock()

    def _clamp(self, pos: QPoint) -> QPoint:
        """夹到当前屏幕的可用区域里，换分辨率/拔显示器后不至于飘到看不见的地方。"""
        screen = QApplication.screenAt(pos) or QApplication.primaryScreen()
        if screen is None:
            return pos
        area = screen.availableGeometry()
        x = min(max(pos.x(), area.left() + 4), area.right() - self.width() - 4)
        y = min(max(pos.y(), area.top() + 4), area.bottom() - self.height() - 4)
        return QPoint(int(x), int(y))

    def set_custom_pos(self, x: int, y: int) -> None:
        self._custom = self._clamp(QPoint(int(x), int(y)))
        self.move(self._custom)

    def unpin(self) -> None:
        """回贴任务栏。"""
        self._custom = None
        self._save_pos(None)
        self.dock()

    def dock(self) -> None:
        rect = _Taskbar.rect()
        if rect is None:
            # 任务栏自动隐藏了，跟着藏，别浮在半空
            self.hide()
            return
        height = min(HEIGHT, max(28, rect.height() - 6))
        self.setFixedHeight(height)
        width = min(MAX_WIDTH, max(200, rect.width() // 3))
        self.setFixedWidth(width)
        edge = _Taskbar.tray_left()
        right_limit = (edge - 8) if edge else (rect.right() - TRAY_RESERVE)
        x = right_limit - width
        if x < rect.left() + 8:
            x = rect.left() + 8
        y = rect.top() + (rect.height() - height) // 2
        self.move(QPoint(int(x), int(y)))
        self.raise_()

    def _slot(self) -> QRect | None:
        """胶囊该待的位置（不真的移动窗口）。"""
        rect = _Taskbar.rect()
        if rect is None:
            return None
        height = min(HEIGHT, max(28, rect.height() - 6))
        width = min(MAX_WIDTH, max(200, rect.width() // 3))
        edge = _Taskbar.tray_left()
        right_limit = (edge - 8) if edge else (rect.right() - TRAY_RESERVE)
        x = max(rect.left() + 8, right_limit - width)
        y = rect.top() + (rect.height() - height) // 2
        return QRect(int(x), int(y), width, height)

    def mousePressEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.LeftButton:
            self._drag_from = event.globalPos() - self.frameGeometry().topLeft()
            slot = self._slot()
            if slot is not None:
                if self._hint is None:
                    self._hint = DockHint()
                self._hint.setGeometry(slot)
                self._hint.show()
                self._hint.raise_()
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseDoubleClickEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.LeftButton:
            self.unpin()
            event.accept()
            return
        super().mouseDoubleClickEvent(event)

    def mouseMoveEvent(self, event) -> None:  # noqa: N802
        if self._drag_from is not None and event.buttons() & Qt.LeftButton:
            self.move(event.globalPos() - self._drag_from)
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        if self._drag_from is not None and event.button() == Qt.LeftButton:
            self._drag_from = None
            if self._hint is not None:
                self._hint.hide()
            rect = _Taskbar.rect()
            inside = rect is not None and rect.adjusted(0, -12, 0, 0).contains(event.globalPos())
            if inside:
                self._custom = None
                self._save_pos(None)
                self.dock()
            else:
                # 拖到桌面上就钉在那儿，和汽水音乐「拖出去固定」一样
                self._custom = self._clamp(self.pos())
                self.move(self._custom)
                self._save_pos(self._custom)
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def show_now(self) -> None:
        """露出来。没歌也露——用户点了开关就该看得见东西。"""
        self._apply_text()
        if self._custom is not None:
            self.move(self._clamp(self._custom))
        else:
            self.dock()
        if self.isVisible():
            self.raise_()
            return
        self.show()
        self.raise_()      # 不调 activateWindow，免得抢焦点
