"""主窗口。"""
from __future__ import annotations

import logging
import os
import shutil
import subprocess
import threading
import time
from collections import Counter
from pathlib import Path

from PyQt5.QtCore import (
    QEasingCurve,
    QFileSystemWatcher,
    QPropertyAnimation,
    QRectF,
    QSettings,
    QSize,
    Qt,
    QTimer,
    QUrl,
    pyqtSignal,
)
from PyQt5.QtGui import (
    QColor,
    QCursor,
    QDesktopServices,
    QIcon,
    QKeySequence,
    QPainter,
    QPalette,
    QPixmap,
    QRegion,
)
from PyQt5.QtCore import QEvent
from PyQt5.QtWidgets import (
    QAbstractItemView,
    QSizePolicy,
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QGraphicsOpacityEffect,
    QGridLayout,
    QHBoxLayout,
    QTabWidget,
    QHeaderView,
    QLabel,
    QMainWindow,
    QMenu,
    QProgressBar,
    QPushButton,
    QRadioButton,
    QShortcut,
    QSpinBox,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ncm import LocalBackend, Store
from ncm import __version__ as APP_VERSION
from ncm import auth
from ncm.trace import trace
from ncm.runlog import runlog
from ncm import archive as archive_mod
from ncm import cache as cache_mod
from ncm import local as local_mod
from ncm.downloader import (
    CANCELLED,
    CACHE_MISS,
    FAILED,
    NO_COPYRIGHT,
    OK,
    SKIPPED,
    SOURCE_LABEL,
    SOURCE_SHORT,
    STATUS_TEXT,
    TRIAL,
    Downloader,
    TaskResult,
)
from ncm.models import (
    QUALITY_LABEL, QUALITY_ORDER, UNDECODABLE, Song, normalize_level,
)
from ncm.store import (
    FOLDER_LABELS,
    NAME_LABELS,
    build_template,
    render_template,
)
from ncm.targets import parse_target
from ncm.transcode import ffmpeg_path
from gui import icons
from gui.combo import style_combo
from gui.dialog import MessageDialog, RoundDialog
from gui.help import HelpDialog
from gui.inputs import HistoryLineEdit
from gui.console import CommandConsole, ConsoleWindow
from gui.mini_queue import HEAD_H as QUEUE_HEAD_H
from gui.mini_queue import MiniQueueDock, QueueHeader, QueueSheet
from gui.mockdata import MockData
from gui.shadow import clip_outside_window, render_shadow
from gui.style import BG, MUTED, PANEL, QSS
from gui.table import FluidTable, TwoLineNameDelegate
from gui.player import (
    BUFFERING, LOADING, PAUSED, PLAYING, STOPPED, PlayerEngine, TopBar,
)
from gui.workers import BatchTask, Task

# GUI 一起进程就开始记：导入这个模块就意味着界面要起来了。放在这里而不是
# MainWindow.__init__，是为了把「窗口构造之前」的日志（依赖初始化、后端探测）
# 也收进环形缓冲，面板晚开时才能补出完整历史
runlog.install()

HEADERS = ["", "曲名", "艺人", "专辑", "时长", "音质", "进度"]

log = logging.getLogger("ncm.gui")

STATUS_COLOR = {
    OK: "#4caf7d",
    SKIPPED: MUTED,
    CANCELLED: MUTED,
    NO_COPYRIGHT: "#d9a13b",
    TRIAL: "#d9a13b",
    CACHE_MISS: "#d9a13b",
    FAILED: "#e8554a",
}


def _fmt_size(num: int) -> str:
    if not num:
        return ""
    return f"{num / 1048576:.1f} MB"


SORT_KEYS = {
    "title": lambda s: s.name.lower(),
    "artist": lambda s: s.artist_text.lower(),
    "album": lambda s: (s.album.lower(), s.track_no),
    "duration": lambda s: s.duration_ms,
}

# 界面上只给三种明确选择，「自动」留在命令行用
GUI_SOURCES = ("client", "web", "cache", "local")

# 接口单次返回上限，翻页也按这个步长走
PAGE_SIZE = 50


def _registry_has_settings() -> bool:
    """只读地看一眼注册表里有没有旧版遗留，绝不创建键。"""
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\ncm\downloader") as key:
            return winreg.QueryInfoKey(key)[1] > 0
    except OSError:
        return False


def _drop_legacy_registry() -> None:
    import winreg

    try:
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER, r"Software\ncm\downloader", 0, winreg.KEY_ALL_ACCESS
        ) as key:
            while True:
                try:
                    name, _, _ = winreg.EnumValue(key, 0)
                except OSError:
                    break
                winreg.DeleteValue(key, name)
    except OSError:
        pass
    try:
        winreg.DeleteKey(winreg.HKEY_CURRENT_USER, r"Software\ncm\downloader")
    except OSError:
        pass


def _open_settings() -> QSettings:
    """界面偏好写在程序目录的 settings.ini，不再进注册表。

    老版本用 QSettings("ncm","downloader") 存在注册表，第一次跑便携版时
    把已有的键搬过来，然后把注册表项整个删掉。
    """
    from ncm import paths

    ini = paths.settings_path()
    fresh = not ini.exists()
    settings = QSettings(str(ini), QSettings.IniFormat)
    if fresh:
        if _registry_has_settings():
            legacy = QSettings("ncm", "downloader")
            for key in legacy.allKeys():
                settings.setValue(key, legacy.value(key))
            legacy.clear()
            legacy.sync()
            _drop_legacy_registry()
        # 写一个版本号，顺便让 settings.ini 落盘（空 QSettings 不会生成文件）
        from ncm import __version__

        settings.setValue("app_version", __version__)
        settings.sync()
    return settings


def _migrate_legacy_config() -> None:
    """把老版本放在用户目录的 config.json（含登录态）搬到程序目录。"""
    from ncm import paths

    legacy = Path.home() / ".ncm-downloader" / "config.json"
    target = paths.config_path()
    if target.exists() or not legacy.exists():
        return
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(legacy.read_bytes())
    except OSError:
        pass


def default_download_dir() -> Path:
    """默认落盘位置：程序目录下的 downloads。

    便携模式的前提是所有东西都在一起，所以不再往「音乐」目录写。
    用户可以在设置里改成任意位置。
    """
    from ncm import paths

    return paths.downloads_dir()

# 底部操作栏按钮统一高度：设置、选择器、「下载选中」共用一个值，避免一高一低
ACTION_BTN_H = 32
# 档位后缀与说明：哪几档要会员，让用户在选之前就知道，而不是下完才发现被降级
QUALITY_BADGE = {
    "exhigh": " · VIP",
    "lossless": " · VIP",
    "hires": " · VIP",
    "jyeffect": " · VIP",
    "dolby": " · SVIP",
    "sky": " · SVIP",
    "jymaster": " · SVIP",
}
QUALITY_HINT = {
    "standard": "128k 左右，免费也能拿",
    "exhigh": "极高 HQ，320k，需要普通会员",
    "lossless": "无损 SQ，FLAC，需要普通会员",
    "hires": "Hi-Res 高解析 FLAC（24bit），需要普通会员；只有部分专辑有",
    "jyeffect": "高清臻音 Spatial Audio，2.6 Mbps 级 FLAC，需要普通会员",
    "dolby": "臻音全景声 Audio Vivid，av3a 编码：能下载，本机播不了（播放时自动改联网）",
    "sky": "沉浸环绕声 Surround Audio，av3a 编码：能下载，本机播不了（播放时自动改联网）",
    "jymaster": "超清母带 Master，4.4 Mbps 级 FLAC，需要 SVIP；单曲约 100 MB",
}
# 紧凑模式下把两个选择器压到刚够显示最长选项（Hi-Res / 仅缓存），给按钮让出宽度
MINI_LEVEL_W = 80
MINI_SOURCE_W = 80
# QSS 里的 min-width 会把 setFixedWidth 顶回去（78 + padding + 边框 = 96），
# 紧凑模式用控件级样式临时解除，退出时置空即回到全局规则
_NARROW_COMBO_QSS = "QComboBox { min-width: 0; }"
# 紧凑模式队列卡：行高 28（比标准表格的 30 紧一点，4 行也不占地方），
# 卡片内边距只留 1px 上边和 4px 下边（左右 1px 给 QSS 边框让位）
QUEUE_ROW_H = 28
QUEUE_CARD_PAD_TOP = 1
QUEUE_CARD_PAD_BOTTOM = 4
QUEUE_EMPTY_H = 46
# 空队列提示：标准窗口跟在标题下面；紧凑模式是卡内的一整行，左基线要对齐列表
_QUEUE_HINT_STD_QSS = "color:#7a7a82; font-size:11px; padding:2px 2px 4px 2px;"
_QUEUE_HINT_CARD_QSS = "color:#7f7f89; font-size:11.5px; padding-left:10px;"


SETTINGS_TABS_QSS = """
QTabWidget::pane { border: none; }
QTabBar::tab {
    background: transparent;
    color: #96969e;
    padding: 7px 14px;
    margin-right: 2px;
    border-bottom: 2px solid transparent;
    font-size: 13px;
}
QTabBar::tab:hover { color: #d8d8dc; }
QTabBar::tab:selected { color: #ffffff; border-bottom: 2px solid #e8554a; }
"""


def _bar_qss(color: str) -> str:
    # 直接 setStyleSheet 会覆盖掉全局样式，背景与圆角必须一起带上
    return (
        "QProgressBar { background: #2e2e34; border: none; border-radius: 3px; }"
        f"QProgressBar::chunk {{ background: {color}; border-radius: 3px; }}"
    )

def _status_tone(text: str) -> str:
    """队列状态词 -> 浮层里的颜色语气。"""
    if text.startswith("完成"):
        return "ok"
    if text.startswith(("失败", "无版权")):
        return "fail"
    if text.startswith(("缓存", "仅试听")):
        return "warn"
    return "muted"



class SettingsDialog(RoundDialog):
    """账号登录与下载参数。登录后音质上限由账号权限决定。"""

    sig_account = pyqtSignal(object)   # 后台刷新账号信息的结果

    def __init__(
        self,
        settings: QSettings,
        out_dir: Path,
        cache_dir: Path | None = None,
        parent=None,
        busy: bool = False,
    ):
        super().__init__(parent, "设置", width=620)
        self._settings = settings
        self.out_dir = Path(out_dir)
        # 批量下载进行中就锁住保存目录：这一批还在往老目录写，改了会分叉出两份索引
        self._busy = busy
        self.logged_out = False
        self.cache_dir = Path(cache_dir) if cache_dir else None
        self.changed = False
        self.dev_requested = False
        self.sig_account.connect(self._on_account_refreshed)

        layout = self.body_layout
        # 设置项越加越多，一列排下来找不到东西：按用途分四页
        tabs = QTabWidget(self)
        tabs.setObjectName("settingsTabs")
        tabs.setDocumentMode(True)
        tabs.setStyleSheet(SETTINGS_TABS_QSS)
        layout.addWidget(tabs, 1)

        def make_page():
            page = QWidget()
            box = QVBoxLayout(page)
            box.setContentsMargins(16, 14, 16, 14)
            box.setSpacing(10)
            lay = QFormLayout()
            lay.setSpacing(10)
            box.addLayout(lay)
            box.addStretch(1)
            return page, lay

        page_account, form_account = make_page()
        page_download, form_download = make_page()
        page_cache, form_cache = make_page()
        page_ui, form_ui = make_page()
        tabs.addTab(page_account, "账号")
        tabs.addTab(page_download, "下载")
        tabs.addTab(page_cache, "缓存与播放")
        tabs.addTab(page_ui, "界面")

        form = form_account

        account_row = QHBoxLayout()
        account_row.setSpacing(8)
        self.account_label = QLabel()
        account_row.addWidget(self.account_label, 1)
        btn_login = QPushButton("扫码登录")
        btn_login.clicked.connect(self._login)
        account_row.addWidget(btn_login)
        self.btn_logout = QPushButton("退出")
        self.btn_logout.clicked.connect(self._logout)
        account_row.addWidget(self.btn_logout)
        # 会员状态只在登录那一刻存了一份，买了会员不重新登录还是旧的
        self.btn_refresh_account = QPushButton("刷新")
        self.btn_refresh_account.setToolTip("重新向服务器确认昵称和会员状态")
        self.btn_refresh_account.clicked.connect(self._refresh_vip)
        account_row.addWidget(self.btn_refresh_account)
        form.addRow("账号", account_row)

        self.workers = QSpinBox()
        self.workers.setRange(1, 8)
        self.workers.setValue(settings.value("workers", 4, type=int))
        form_download.addRow("并发数", self.workers)

        self.to_mp3 = QCheckBox("把 m4a / flac 转成 mp3")
        self.to_mp3.setChecked(settings.value("to_mp3", False, type=bool))
        self.to_mp3.setToolTip(
            "转码按源码率上浮一档（如 96k AAC → 160k mp3），需要系统装有 ffmpeg"
        )
        form_download.addRow("输出格式", self.to_mp3)

        # 转码能不能用直接写出来，别等用户勾了才发现失败
        self.ffmpeg_state = QLabel()
        self.ffmpeg_state.setObjectName("muted")
        form_download.addRow("", self.ffmpeg_state)
        self._refresh_ffmpeg_state()

        self.name_box = QComboBox()
        for key, label in NAME_LABELS.items():
            self.name_box.addItem(label, key)
        self.name_box.setCurrentIndex(
            max(0, self.name_box.findData(settings.value("name_pattern", "artist_title", type=str)))
        )
        style_combo(self.name_box)
        form_download.addRow("文件名", self.name_box)

        self.folder_box = QComboBox()
        for key, label in FOLDER_LABELS.items():
            self.folder_box.addItem(label, key)
        self.folder_box.setCurrentIndex(
            max(0, self.folder_box.findData(settings.value("folder_pattern", "artist_album", type=str)))
        )
        style_combo(self.folder_box)
        form_download.addRow("分类", self.folder_box)

        self.preview = QLabel()
        self.preview.setObjectName("muted")
        self.preview.setWordWrap(True)
        form_download.addRow("", self.preview)

        dir_row = QHBoxLayout()
        dir_row.setSpacing(8)
        self.dir_value = QLabel()
        self.dir_value.setObjectName("muted")
        # 路径很长时允许被压缩：不然它会把整行撑宽，左边标签被挤出可视区
        self.dir_value.setMinimumWidth(0)
        self.dir_value.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        dir_row.addWidget(self.dir_value, 1)
        btn_pick = QPushButton("更改")
        btn_pick.setFixedHeight(30)
        btn_pick.setMinimumWidth(58)
        btn_pick.clicked.connect(self._pick_dir)
        if self._busy:
            btn_pick.setEnabled(False)
            btn_pick.setToolTip("下载进行中，完成后才能改保存目录")
        dir_row.addWidget(btn_pick)
        form_download.addRow("保存目录", dir_row)

        cache_row = QHBoxLayout()
        cache_row.setSpacing(6)
        self.cache_value = QLabel()
        self.cache_value.setObjectName("muted")
        self.cache_value.setMinimumWidth(0)
        self.cache_value.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        cache_row.addWidget(self.cache_value, 1)
        btn_detect = QPushButton("自动检测")
        btn_detect.setFixedHeight(30)
        btn_detect.setToolTip("重新在默认位置查找客户端的播放缓存")
        btn_detect.clicked.connect(self._detect_cache)
        cache_row.addWidget(btn_detect)
        btn_cache = QPushButton("选择")
        btn_cache.setFixedHeight(30)
        btn_cache.setMinimumWidth(58)
        btn_cache.clicked.connect(self._pick_cache)
        cache_row.addWidget(btn_cache)
        btn_report = QPushButton("诊断")
        btn_report.setFixedHeight(30)
        btn_report.setMinimumWidth(58)
        btn_report.setToolTip(
            "统计缓存目录里到底有多少 .uc、多少已下完，排查「有文件却不显示」"
        )
        btn_report.clicked.connect(self._show_cache_report)
        cache_row.addWidget(btn_report)
        form_cache.addRow("缓存目录", cache_row)

        # 本地音乐：下载目录固定包含，这里再挂一个装歌的文件夹
        saved_local = settings.value("local_dir", "", type=str)
        self.local_dir: Path | None = (
            Path(saved_local)
            if saved_local and Path(saved_local).is_dir()
            else None
        )
        local_row = QHBoxLayout()
        local_row.setSpacing(8)
        self.local_value = QLabel()
        self.local_value.setObjectName("muted")
        self.local_value.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        local_row.addWidget(self.local_value, 1)
        btn_local = QPushButton("选择")
        btn_local.setFixedHeight(30)
        btn_local.setMinimumWidth(58)
        btn_local.setToolTip("除了下载目录，再扫一个放音乐的文件夹（只读，不会改动里面的文件）")
        btn_local.clicked.connect(self._pick_local)
        local_row.addWidget(btn_local)
        btn_local_clear = QPushButton("清除")
        btn_local_clear.setFixedHeight(30)
        btn_local_clear.setMinimumWidth(58)
        btn_local_clear.setToolTip("只扫下载目录")
        btn_local_clear.clicked.connect(self._clear_local)
        local_row.addWidget(btn_local_clear)
        form_cache.addRow("本地音乐", local_row)
        self._refresh_local_text()

        # 未登录时听 VIP 歌会缓存成试听片段，登录后仍是残片；给个入口清掉
        play_row = QHBoxLayout()
        play_row.setSpacing(8)
        self.play_cache_state = QLabel("播放时解密出的临时文件")
        self.play_cache_state.setObjectName("muted")
        play_row.addWidget(self.play_cache_state, 1)
        btn_play_cache = QPushButton("清理")
        btn_play_cache.setFixedHeight(30)
        btn_play_cache.setMinimumWidth(58)
        btn_play_cache.setToolTip(
            "清掉播放缓存。若某首歌还停在试听片段，清完重新播放会取完整版"
        )
        btn_play_cache.clicked.connect(self._clear_play_cache)
        play_row.addWidget(btn_play_cache)
        form_cache.addRow("播放缓存", play_row)

        # 系统解码器不全的机器（N 版、精简版）无法直接解码 m4a/flac，给一个开关
        self.compat_play = QCheckBox("无法直接播放时自动转换")
        self.compat_play.setChecked(settings.value("compat_play", False, type=bool))
        self.compat_play.setToolTip(
            "有些电脑的系统解码器不全，缓存里的 m4a / flac 会无法直接播放。\n"
            "开启后遇到这种文件，先用内置 ffmpeg 转成 WAV 再播放：\n"
            "· 音频不重新压缩，音质不变\n"
            "· 首次需要 1~3 秒，临时占用磁盘（约每分钟 10 MB）\n"
            "默认关闭；播放失败时状态栏会给出开启入口。"
        )
        form_cache.addRow("兼容播放", self.compat_play)


        # 下载中断会留下 .part，默认保留是为了续传；用户想收空间得有个入口
        part_row = QHBoxLayout()
        part_row.setSpacing(8)
        self.part_state = QLabel("中断下载的临时文件，保留可续传")
        self.part_state.setObjectName("muted")
        part_row.addWidget(self.part_state, 1)
        btn_clear_part = QPushButton("清理")
        btn_clear_part.setFixedHeight(30)
        btn_clear_part.setMinimumWidth(58)
        btn_clear_part.setToolTip("删掉保存目录下所有 .part，未下完的歌下次要从头下")
        btn_clear_part.clicked.connect(self._clear_parts)
        part_row.addWidget(btn_clear_part)
        form_download.addRow("下载残留", part_row)

        # 客户端只留很有限的播放缓存，换歌可能把上一首删掉；开启后由我们自己留一份
        keep_row = QHBoxLayout()
        keep_row.setSpacing(8)
        self.keep_cache = QCheckBox("保留缓存歌曲")
        self.keep_cache.setChecked(
            settings.value("keep_cache", False, type=bool)
        )
        self.keep_cache.setToolTip(
            "把扫描到的缓存解密存一份到 cache-store。\n"
            "客户端删掉旧缓存后，这些歌仍然能在「本地缓存」里看到并播放。\n"
            "占用磁盘，上限 2 GB，超出按最久未访问淘汰。"
        )
        keep_row.addWidget(self.keep_cache, 1)
        self.cache_store_state = QLabel()
        self.cache_store_state.setObjectName("muted")
        keep_row.addWidget(self.cache_store_state)
        btn_clear_store = QPushButton("清理")
        btn_clear_store.setFixedHeight(30)
        btn_clear_store.setMinimumWidth(58)
        btn_clear_store.setToolTip("删掉已保留的缓存歌曲")
        btn_clear_store.clicked.connect(self._clear_cache_store)
        keep_row.addWidget(btn_clear_store)
        form_cache.addRow("缓存存档", keep_row)
        self.keep_cache.stateChanged.connect(lambda _=0: self._refresh_store_state())
        self._refresh_store_state()

        # 客户端边听边写缓存，没听完的就是半截；导出时得决定拿它怎么办
        partial_row = QHBoxLayout()
        partial_row.setSpacing(8)
        self.partial_fallback = QCheckBox("缓存未下完时联网补齐")
        self.partial_fallback.setChecked(
            settings.value("partial_fallback", True, type=bool)
        )
        self.partial_fallback.setToolTip(
            "客户端是边听边缓存的，没听完的歌只有半截。\n"
            "勾选：导出这些歌时自动联网取完整版（推荐）。\n"
            "不勾：直接跳过，不会生成半截的文件。"
        )
        partial_row.addWidget(self.partial_fallback, 1)
        form_cache.addRow("未缓存完", partial_row)

        self.startup_view = QComboBox()
        self.startup_view.addItem("标准窗口", "full")
        self.startup_view.addItem("紧凑模式", "mini")
        saved_view = settings.value("startup_view", "full", type=str)
        self.startup_view.setCurrentIndex(
            max(0, self.startup_view.findData(saved_view))
        )
        self.startup_view.setToolTip(
            "只决定下次启动时用哪种窗口；进来以后仍可用 Ctrl+M 随时切换"
        )
        style_combo(self.startup_view)
        form_ui.addRow("启动视图", self.startup_view)

        self.mini_queue = QComboBox()
        self.mini_queue.addItem("折叠面板（底部，可收起）", "panel")
        self.mini_queue.addItem("单行停靠（点开看全部）", "dock")
        self.mini_queue.addItem("不显示", "off")
        saved_queue = settings.value("mini_queue", "panel", type=str)
        self.mini_queue.setCurrentIndex(
            max(0, self.mini_queue.findData(saved_queue))
        )
        self.mini_queue.setToolTip(
            "只影响紧凑模式（400px 窄窗口）；标准窗口里队列始终是完整表格。\n"
            "折叠面板：占一块高度，标题行可直接收起，进度一直看得见。\n"
            "单行停靠：只占一行，点一下弹出明细。"
        )
        style_combo(self.mini_queue)
        form_ui.addRow("紧凑队列", self.mini_queue)

        # 关闭行为：只影响点右上角 ×。最小化始终是普通最小化，不进托盘
        close_row = QHBoxLayout()
        close_row.setSpacing(14)
        self.close_tray = QRadioButton("最小化到系统托盘")
        self.close_quit = QRadioButton("退出程序")
        saved_close = settings.value("close_action", "quit", type=str)
        if saved_close == "tray":
            self.close_tray.setChecked(True)
        else:
            self.close_quit.setChecked(True)
        self.close_tray.setToolTip(
            "点 × 时收进托盘：下载、播放都继续，托盘菜单里可以真正退出"
        )
        self.close_quit.setToolTip("点 × 时直接退出程序")
        close_row.addWidget(self.close_tray)
        close_row.addWidget(self.close_quit)
        close_row.addStretch(1)
        form_ui.addRow("关闭主面板", close_row)

        history_row = QHBoxLayout()
        history_row.setSpacing(8)
        self.history_state = QLabel("最近 10 条搜索记录")
        self.history_state.setObjectName("muted")
        history_row.addWidget(self.history_state, 1)
        btn_history = QPushButton("清空")
        btn_history.setFixedHeight(30)
        btn_history.setMinimumWidth(58)
        btn_history.clicked.connect(self._clear_history)
        history_row.addWidget(btn_history)
        form_ui.addRow("搜索历史", history_row)

        # 藏在这里：普通用户不会误点，出问题时能一步打开现场
        dev_row = QHBoxLayout()
        dev_row.setSpacing(8)
        dev_hint = QLabel("运行步骤、实时日志、错误详情")
        dev_hint.setObjectName("muted")
        dev_row.addWidget(dev_hint, 1)
        btn_dev = QPushButton("开发者面板")
        btn_dev.setFixedHeight(30)
        btn_dev.setMinimumWidth(96)
        btn_dev.setToolTip(
            "实时查看搜索 / 缓存扫描 / 下载 / 播放的每一步耗时和错误，\n"
            "可以复制诊断信息或导出诊断包"
        )
        btn_dev.clicked.connect(self._open_devtools)
        dev_row.addWidget(btn_dev)
        form_ui.addRow("开发者", dev_row)

        tabs.setCurrentIndex(0)
        self._refresh_dir_text()
        self._refresh_cache_text()

        self.name_box.currentIndexChanged.connect(self._refresh_preview)
        self.folder_box.currentIndexChanged.connect(self._refresh_preview)
        self._refresh_preview()

        hint = QLabel(
            "请求以客户端身份发出，因此能用上账号的客户端权益（例如看广告换免费听）。"
            "实际音质由权益决定：免费曲目最高 320k，VIP 曲目通常是 128k～192k，"
            "无损 / Hi-Res 需要会员。转 mp3 只是换容器，不会提升音质。"
        )
        hint.setObjectName("muted")
        hint.setWordWrap(True)
        form_download.addRow(hint)

        # 便携版的配置、日志、缓存都在程序目录，反馈问题时要能一键找到
        link_row = QHBoxLayout()
        link_row.setSpacing(12)
        btn_open_data = QPushButton("打开配置目录")
        btn_open_data.setFlat(True)
        btn_open_data.setCursor(Qt.PointingHandCursor)
        btn_open_data.setStyleSheet("color:#7aa7d8;text-align:left;")
        btn_open_data.clicked.connect(self._open_data_dir)
        link_row.addWidget(btn_open_data)
        link_row.addStretch(1)
        form_ui.addRow(link_row)

        buttons = QDialogButtonBox(
            QDialogButtonBox.Ok | QDialogButtonBox.Cancel, self
        )
        ok = buttons.button(QDialogButtonBox.Ok)
        ok.setText("保存")
        ok.setObjectName("primary")
        # objectName 改在样式应用之后，必须重新 polish 才会命中 #primary 规则
        ok.style().unpolish(ok)
        ok.style().polish(ok)
        buttons.button(QDialogButtonBox.Cancel).setText("取消")
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

        self._refresh_account()
        # 分了四页之后每页都短了，框不用开那么高；小屏幕上仍可滚动
        self.make_scrollable(560)

    def _refresh_account(self) -> None:
        if not auth.load_cookie():
            self.account_label.setText("未登录（匿名身份）")
            self.account_label.setStyleSheet(f"color: {MUTED};")
            self.btn_logout.setVisible(False)
            return
        account = auth.saved_account()
        name = account.nickname or "已登录账号"
        self.account_label.setText(f"{name} · {account.vip_text}")
        self.account_label.setStyleSheet("")
        self.btn_logout.setVisible(True)

    def _login(self) -> None:
        # qrcode 是打包时最容易漏的依赖：漏了这里会 import 失败，
        # 异常在 Qt 槽里被吞掉，用户看到的就是「点了没反应」
        try:
            from gui.login_dialog import LoginDialog
        except ImportError as exc:
            MessageDialog.info(
                self, "无法扫码登录",
                f"缺少扫码所需的组件：{exc}\n\n"
                "源码运行：pip install qrcode pillow\n"
                "打包版：需要用装好 qrcode 的环境重新打包",
            )
            return

        dialog = LoginDialog(self)
        if dialog.exec_() == QDialog.Accepted:
            self.changed = True
            self._refresh_account()

    def _logout(self) -> None:
        auth.clear_login()
        self.changed = True
        # 让主窗口知道登录态没了，好把上一个账号的结果清掉
        self.logged_out = True
        self._refresh_account()

    def _refresh_vip(self) -> None:
        """重新查一次账号信息：买了会员、改了昵称，不用重新扫码。"""
        cookie = auth.load_cookie()
        if not cookie:
            MessageDialog.info(self, "还没登录", "先扫码登录，再刷新会员状态。")
            return
        self.btn_refresh_account.setEnabled(False)
        self.btn_refresh_account.setText("查询中…")

        def work() -> None:
            account = auth.fetch_account(cookie)
            if account.user_id:
                auth.save_login(cookie, account)
                self.sig_account.emit(account)
            else:
                self.sig_account.emit(None)

        threading.Thread(target=work, daemon=True).start()

    def _on_account_refreshed(self, account) -> None:
        self.btn_refresh_account.setEnabled(True)
        self.btn_refresh_account.setText("刷新")
        if account is None:
            MessageDialog.info(
                self, "刷新失败",
                "没能从服务器读到账号信息，可能是网络问题，或者登录状态已经失效。",
            )
            return
        self._refresh_account()
        self.changed = True

    def _refresh_preview(self) -> None:
        name_key = self.name_box.currentData()
        folder_key = self.folder_box.currentData()
        template = build_template(name_key, folder_key)
        demo = Song(0, "够钟", ["周柏豪"], "Follow")
        text = f"示例：{render_template(template, demo)}.mp3"
        if folder_key != "none" and name_key in ("artist_title", "title_artist"):
            text += "　歌手重复，可改用「歌曲名」"
        self.preview.setText(text)

    def _clear_history(self) -> None:
        self._settings.setValue("search_history", [])
        self.history_state.setText("已清空")
        self.history_state.setStyleSheet("color:#4caf7d;")

    def _refresh_ffmpeg_state(self) -> None:
        exe = ffmpeg_path()
        if exe:
            name = Path(exe).name
            where = "内置" if "imageio_ffmpeg" in exe.replace("\\", "/") else "系统"
            self.ffmpeg_state.setText(f"转码引擎：已就绪（{where} {name}）")
            self.ffmpeg_state.setStyleSheet("color:#4caf7d;")
            self.ffmpeg_state.setToolTip(exe)
        else:
            self.ffmpeg_state.setText("转码引擎：未找到，转 mp3 不可用")
            self.ffmpeg_state.setStyleSheet("color:#d9a13b;")
            self.ffmpeg_state.setToolTip(
                "把 ffmpeg.exe 放到程序目录，或安装后加入 PATH"
            )

    def _refresh_dir_text(self) -> None:
        text = str(self.out_dir)
        if len(text) > 30:
            text = "…" + text[-29:]
        self.dir_value.setText(text)
        self.dir_value.setToolTip(str(self.out_dir))

    def _pick_dir(self) -> None:
        chosen = QFileDialog.getExistingDirectory(
            self, "选择保存目录", str(self.out_dir)
        )
        if chosen:
            self.out_dir = Path(chosen)
            self._refresh_dir_text()

    def _refresh_local_text(self) -> None:
        if self.local_dir is None:
            self.local_value.setText("只扫下载目录")
            self.local_value.setToolTip("选一个放音乐的文件夹，会和下载目录一起列出来")
            return
        text = str(self.local_dir)
        if len(text) > 28:
            text = "…" + text[-27:]
        self.local_value.setText(text)
        self.local_value.setToolTip(f"{self.local_dir}\n只读扫描，不会改动里面的文件")

    def _pick_local(self) -> None:
        start = str(self.local_dir or self.out_dir)
        chosen = QFileDialog.getExistingDirectory(self, "选择本地音乐目录", start)
        if chosen:
            self.local_dir = Path(chosen)
            self._refresh_local_text()

    def _clear_local(self) -> None:
        self.local_dir = None
        self._refresh_local_text()

    def _refresh_cache_text(self) -> None:
        path = self.cache_dir
        if path is None or not Path(path).is_dir():
            self.cache_value.setText("未找到，请手动指定")
            self.cache_value.setToolTip(
                "客户端「设置 → 下载设置」里能看到缓存位置"
            )
            return
        text = str(path)
        if len(text) > 30:
            text = "…" + text[-29:]
        self.cache_value.setText(text)
        # 选错目录时给个提示，不然「仅缓存」一直是空的没人知道原因
        if cache_mod.looks_like_cache_dir(path):
            self.cache_value.setToolTip(str(path))
        else:
            self.cache_value.setToolTip(
                f"{path}\n这个目录里没有 .uc 缓存文件，可能选错了"
            )

    def _clear_play_cache(self) -> None:
        from ncm import cache as cache_mod

        count, total = cache_mod.clear_player_cache()
        if count:
            self.play_cache_state.setText(
                f"已清理 {count} 个文件，释放 {total / 1048576:.1f} MB"
            )
            self.play_cache_state.setStyleSheet("color:#4caf7d;")
        else:
            self.play_cache_state.setText("没有可清理的播放缓存")
            self.play_cache_state.setStyleSheet("")
        self.changed = True

    def _open_data_dir(self) -> None:
        from ncm import paths

        target = paths.data_dir()
        target.mkdir(parents=True, exist_ok=True)
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(target)))

    def _refresh_store_state(self) -> None:
        from ncm import archive as archive_mod

        total = archive_mod.total_bytes()
        if total:
            self.cache_store_state.setText(f"{total / 1048576:.0f} MB")
        else:
            self.cache_store_state.setText("空")

    def _open_devtools(self) -> None:
        # 设置是模态的，直接在这里开面板会压在它后面、既看不见也点不到。
        # 先把自己的改动提交掉再关闭，由主窗口在 exec_() 返回后打开面板
        self.dev_requested = True
        self.accept()

    def _show_cache_report(self) -> None:
        dlg = self._build_cache_report()
        if dlg is not None:
            dlg.exec_()

    def _build_cache_report(self) -> MessageDialog | None:
        """构建诊断窗口但不显示——单独拿出来方便截图和测试。"""
        from ncm import cache as cache_mod

        root = self.cache_dir or cache_mod.default_cache_dir()
        if not root:
            dlg = MessageDialog(
                self,
                "缓存诊断",
                "还没找到缓存目录。先点「自动检测」，或者手动指定客户端缓存所在的文件夹。",
                tone="warn",
            )
            dlg.add_button("好", primary=True)
            dlg.finish()
            return dlg

        stats = cache_mod.report(root)
        exists = bool(stats["exists"])
        files = int(stats["files"])
        parsed = int(stats["parsed"])
        complete = int(stats["complete"])
        partial = int(stats["partial"])
        tiny = int(stats["tiny"])
        unparsed = list(stats["unparsed"])
        recent = list(stats["recent"])
        dirs = list(stats.get("dirs") or [])

        # 先给一句结论：大多数人是想知道「为什么列表里没歌」
        extra = max(0, files - parsed)
        if not exists:
            tone = "warn"
            summary = "这个目录不存在。可能还没在客户端下过歌，或者指定的位置不对。"
        elif parsed == 0:
            tone = "warn"
            summary = (
                f"目录里有 {files} 个 .uc 文件，但没有一个能解析，多半不是客户端的缓存目录。"
            )
        elif partial or tiny or extra:
            tone = "warn"
            reasons = []
            if partial:
                reasons.append(f"{partial} 首没下完")
            if tiny:
                reasons.append(f"{tiny} 个文件过小")
            if extra:
                reasons.append(f"{extra} 个文件名不符合规则")
            summary = f"{parsed} 首可解析，" + "、".join(reasons) + "。"
        else:
            tone = "ok"
            summary = f"{parsed} 首缓存文件都能解析，且已缓存完整。"

        dlg = MessageDialog(self, "缓存诊断", summary, tone=tone, width=560)

        dlg.add_heading("目录")
        card = dlg.add_card()
        # 路径单独占一行：塞进「名称 + 数值」两列会被挤成奇怪的折行
        dlg.add_text(str(stats["root"]), mono=True, layout=card)
        dlg.add_row(
            card,
            "状态",
            "目录存在" if exists else "目录不存在",
            color="#7fd0a2" if exists else "#e0b357",
        )

        if exists:
            dlg.add_heading("文件统计")
            card = dlg.add_card()
            dlg.add_row(card, ".uc 文件", f"{files} 个", value_width=56)
            dlg.add_row(card, "可解析", f"{parsed} 个", value_width=56)
            dlg.add_row(
                card,
                "已缓存完",
                str(complete),
                color="#7fd0a2" if complete else "",
                value_width=56,
            )
            dlg.add_row(
                card,
                "未缓存完",
                str(partial),
                "仍会列出来，导出可能只有片段",
                color="#e0b357" if partial else "#6f6f78",
                value_width=56,
            )
            dlg.add_row(
                card,
                "小于 100 KB",
                str(tiny),
                "碎片，列表里会略过",
                color="#e0b357" if tiny else "#6f6f78",
                value_width=56,
            )

            if dirs:
                dlg.add_heading("按子目录分布")
                card = dlg.add_card()
                for rel, count in dirs[:6]:
                    where = "缓存根目录" if rel in (".", "") else rel
                    dlg.add_row(card, where, f"{count} 个")

            if unparsed:
                dlg.add_heading("文件名不符合 <id>-<档位>-<hash>.uc")
                card = dlg.add_card()
                for name in unparsed:
                    dlg.add_text(name, mono=True, layout=card)

            if recent:
                dlg.add_heading("最近改动的文件")
                card = dlg.add_card()
                for name in recent:
                    dlg.add_text(name, mono=True, layout=card)

        dlg.add_button("打开缓存目录", action=self._open_cache_dir)
        dlg.add_button("好", primary=True)
        dlg.finish()
        return dlg

    def _open_cache_dir(self) -> None:
        from ncm import cache as cache_mod

        root = self.cache_dir or cache_mod.default_cache_dir()
        if not root:
            return
        target = Path(root)
        try:
            target.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(target)))

    def _clear_parts(self) -> None:
        """删掉保存目录里没下完的 .part。先算清楚再问，别一声不响删。"""
        try:
            files = list(self.out_dir.rglob("*.part")) if self.out_dir.exists() else []
        except OSError:
            files = []
        if not files:
            self.part_state.setText("没有残留文件")
            return
        total = 0
        for path in files:
            try:
                total += path.stat().st_size
            except OSError:
                continue
        ok = MessageDialog.ask(
            self,
            "清理下载残留",
            f"找到 {len(files)} 个未完成的临时文件，共 {total / 1048576:.1f} MB。\n"
            "删掉后这些歌下次要重新下载，确定清理吗？",
            yes="清理",
            tone="warn",
        )
        if not ok:
            return
        removed = 0
        freed = 0
        for path in files:
            try:
                size = path.stat().st_size
                path.unlink()
            except OSError:
                continue
            removed += 1
            freed += size
        self.part_state.setText(f"已清理 {removed} 个，释放 {freed / 1048576:.1f} MB")
        self.part_state.setStyleSheet("color:#4caf7d;")

    def _clear_cache_store(self) -> None:
        from ncm import archive as archive_mod

        count, total = archive_mod.clear()
        if count:
            self.cache_store_state.setText(
                f"已清理 {count} 个，释放 {total / 1048576:.0f} MB"
            )
            self.cache_store_state.setStyleSheet("color:#4caf7d;")
        else:
            self.cache_store_state.setText("本来就没有")
            self.cache_store_state.setStyleSheet("")
        self.changed = True

    def _detect_cache(self) -> None:
        self.cache_dir = cache_mod.default_cache_dir()
        self._refresh_cache_text()

    def _pick_cache(self) -> None:
        start = str(self.cache_dir) if self.cache_dir else ""
        chosen = QFileDialog.getExistingDirectory(self, "选择网易云缓存目录", start)
        if chosen:
            self.cache_dir = Path(chosen)
            self._refresh_cache_text()


def _playable(rate: int) -> int:
    """这个档位本机能不能解码。

    沉浸声在 .uc 头里是 6999 这种标记位，Qt 和 ffmpeg 都没有 av3a 解码器；
    同一首歌既有沉浸声又有 128k 时，优先选能播的那个，别上去就失败。
    """
    return 0 if rate >= 1000 else 1


class MainWindow(QMainWindow):
    SHADOW = 12    # 圆角窗口外留出的阴影/缩放边距
    RADIUS = 12
    EDGE = 6       # 边缘多少像素内触发缩放

    # 扫描/拖拽都在工作线程里做，结果必须用信号封送回主线程：
    # QTimer.singleShot 在普通 Python 线程里没有事件循环，回调永远不触发
    local_ready = pyqtSignal(object, object)  # tracks, error
    drop_ready = pyqtSignal(object)  # tracks

    def __init__(self) -> None:
        super().__init__()
        self.local_ready.connect(self._local_ready)
        self.drop_ready.connect(self._drop_ready)
        # Qt 默认的占位文字是纯黑，深色输入框上等于看不见——搜索框的
        # 「搜索歌名或粘贴链接」就是这样。统一调成中性灰
        app = QApplication.instance()
        if app is not None:
            palette = app.palette()
            palette.setColor(QPalette.PlaceholderText, QColor("#7d7d86"))
            app.setPalette(palette)
        _migrate_legacy_config()
        self.settings = _open_settings()
        # 旧版本会记住窗口几何，现在改成每次居中打开，把残留键清掉
        for dead_key in ("geometry", "mini_geometry"):
            if self.settings.contains(dead_key):
                self.settings.remove(dead_key)
        self.backend = LocalBackend(cookie=auth.load_cookie())
        self.workers = self.settings.value("workers", 4, type=int)
        self.to_mp3 = self.settings.value("to_mp3", False, type=bool)
        self.name_pattern = self.settings.value("name_pattern", "artist_title", type=str)
        self.folder_pattern = self.settings.value(
            "folder_pattern", "artist_album", type=str
        )
        self.songs: list[Song] = []
        # 每个音源各存一份结果，切换音源互不覆盖
        # source -> (完整列表, 标题, 是否缓存视图)
        self._pools: dict[str, tuple[list[Song], str, bool]] = {}
        self.sort_key = self.settings.value("sort_key", "default", type=str)
        self.sort_desc = self.settings.value("sort_desc", False, type=bool)
        # 搜索结果翻页：记住关键词与下一页偏移，只对接口搜索有效
        self._search_keyword = ""
        self._search_offset = 0
        self._has_more = False
        # 缓存扫描状态：用于表里那句「正在扫描…」以及失败后停掉自动刷新
        self._scanning_cache = False
        self._cache_scan_failed = False
        self._list_cleared = False
        self._mini = False
        self._full_geometry = None
        self._shadow_px = 12
        self.SHADOW = 12
        self.playlist: list[Song] = []
        self.play_index = -1
        self._repeat = self.settings.value("repeat", "list", type=str)
        # 已经因为「解不了这个编码」自动改走联网播放过的歌，别来回重试
        self._codec_fallback: set[int] = set()
        self._playing_id: int | None = None
        self._queue_songs: list[Song] = []
        self._batch_done = 0
        self._batch_total = 0
        # 暂停/继续：记住这批有哪些歌、已经跑完哪些
        self._batch_songs: list[Song] = []
        self._done_ids: set[int] = set()
        self._paused = False
        self._audio_store: Store | None = None
        self._cache_entries: dict[int, object] | None = None
        self._shadow: QPixmap | None = None
        self._shadow_timer = QTimer(self)
        self._shadow_timer.setSingleShot(True)
        self._shadow_timer.setInterval(150)
        self._shadow_timer.timeout.connect(self._rebuild_shadow)
        # 本地 / 缓存列表边打字边过滤：列表大时逐字重建表格会卡，
        # 停手 180ms 再筛一次
        self._filter_timer = QTimer(self)
        self._filter_timer.setSingleShot(True)
        self._filter_timer.setInterval(180)
        self._filter_timer.timeout.connect(self._apply_view)
        self._row_paths: dict[int, Path] = {}
        self._cache_rates: dict[int, str] = {}
        # 缓存没下完的曲目 id，列表里要标注，免得用户以为能直接导出
        self._cache_partial: set[int] = set()
        # 缓存进度：{song_id: (covered_bytes, total_bytes)}，用于显示百分比
        self._cache_progress: dict[int, tuple[int, int]] = {}
        # 曲目详情的内存缓存：缓存自动刷新很频繁，避免反复请求接口
        self._detail_cache: dict[int, Song] = {}
        # 活着的后台任务：只靠 self.task 一个引用不够，旧任务的 finished
        # 会把槽位清空，正在跑的新任务若没人引用就会被 GC，QThread 析构直接 abort
        self._live_tasks: set = set()
        self._dev_window = None
        from ncm import transcode as transcode_mod
        from ncm.paths import settings_path as _settings_path

        _store = QSettings(str(_settings_path()), QSettings.IniFormat)
        transcode_mod.set_ffmpeg_override(
            _store.value("ffmpeg_path", "", type=str) or None
        )
        self._dl_progress: dict[int, int] = {}
        self._dl_totals: dict[int, int] = {}
        self._dl_sample = None
        self._scan_log_sig = None
        # 紧凑模式的队列：折叠面板的展开状态、当前形态、待联网补下的曲目
        self._mini_queue_open = True
        self._mini_queue_mode = "panel"
        self._cache_missing: list[Song] = []
        self._mini_q_ts = 0.0
        # 进紧凑模式前的分栏比例；_mini_transition 用于挡住切换过程中的
        # resize 事件，不然「恢复标准窗口」会被当成用户把窗口拉宽而重入
        self._splitter_sizes: list[int] | None = None
        # 队列空的时候收成一行提示，这里记「有任务时的分栏比例」用于还原
        self._queue_sizes: list[int] | None = None
        self._queue_collapsed = False
        self._mini_transition = False
        self._pending_query = ""
        # 切到「仅本地缓存」时若正有任务在跑，扫描请求排队等任务槽空出来；
        # 以前直接丢掉，界面会停在「音源=缓存但列表还是搜索结果」的死状态
        self._pending_cache_scan = False
        self.store: Store | None = None
        self.downloader: Downloader | None = None
        self.task: Task | None = None
        self.batch: BatchTask | None = None
        self.queue_rows: dict[int, int] = {}
        self.bars: dict[int, QProgressBar] = {}
        self._failed: list[Song] = []
        self._partial_skipped: list[Song] = []
        self.out_dir = self._load_out_dir()
        # 缓存目录：设置里指定过就用它，否则自动探测客户端默认位置
        self.cache_dir = self._load_cache_dir()
        # 本地音乐：下载目录 + 设置里选的一个目录；id -> 文件路径在扫描后填
        self._local_dir = self._load_local_dir()
        self._local_paths: dict[int, Path] = {}
        self._local_scanning = False
        self._local_error = ""

        # 旧版本把播放缓存放在系统临时目录，这里顺手清一次
        try:
            cache_mod.purge_legacy_player_cache()
        except Exception:  # noqa: BLE001
            pass

        self.setWindowTitle("网易云音乐下载器")
        icon = Path(__file__).parent / "assets" / "app.ico"
        self._app_icon = QIcon(str(icon)) if icon.exists() else QIcon()
        if icon.exists():
            self.setWindowIcon(self._app_icon)
        # 无边框自绘：圆角、阴影、标题栏按钮都由自己控制
        self.setWindowFlags(Qt.Window | Qt.FramelessWindowHint)
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.setMouseTracking(True)
        # 拖音频文件 / 文件夹到窗口上直接播放（见 dropEvent）
        self.setAcceptDrops(True)
        self.setMinimumSize(840, 600)
        # 窗口位置不再记忆：每次都在主屏居中，固定 1000×740。
        # 记住位置在多显示器切换、改分辨率之后经常把窗口丢到屏幕外，
        # 用户既找不到也没法拉回来，索性每次从固定位置开始。
        self._center_window(1000, 740)
        self.setStyleSheet(QSS)
        # 常驻记录：从这里开始（窗口还没建完）就有日志和事件进环形缓冲，
        # 面板晚点再打开也能看到之前发生了什么
        runlog.install(version=APP_VERSION)
        runlog.window = self
        app = QApplication.instance()
        if app is not None:
            app.aboutToQuit.connect(runlog.mark_clean_exit)
        self._build_ui()
        # 命令行：独立窗口 + 开发者面板共用同一份输出与历史
        self.console = CommandConsole(self)
        self._console_window = None
        # 开发者面板的模拟数据（假搜索/假队列/假缓存）。只改界面，不落盘
        self._mock = MockData(self)
        self._refresh_account_label()
        # 盯着缓存目录：在客户端边听边缓存时列表要跟着变，攒 2.5 秒再扫一次，
        # 因为播放过程中 .uc/.idx 是连续写入的，每次都扫会一直重排表格
        self._cache_watcher = QFileSystemWatcher(self)
        self._cache_watcher.directoryChanged.connect(self._on_cache_dir_changed)
        self._cache_timer = QTimer(self)
        self._cache_timer.setSingleShot(True)
        self._cache_timer.setInterval(2500)
        self._cache_timer.timeout.connect(self._auto_refresh_cache)
        self._watch_cache_dir(self.cache_dir)
        # QFileSystemWatcher 在 Windows 上遇到大量增删会静默失效（缓存目录正好
        # 是边播边写边删），所以再加一道轮询兜底：定时比一下目录指纹，变了就重扫
        self._cache_signature: tuple[int, float] | None = None
        # 进度刷新定时器：每 1.5 秒刷新一次进度列，显示缓存写入进度
        self._progress_timer = QTimer(self)
        self._progress_timer.setInterval(1500)
        self._progress_timer.timeout.connect(self._refresh_progress_column)
        self._progress_timer.start()
        self._cache_poll = QTimer(self)
        self._cache_poll.setInterval(1000)  # 从 2 秒改为 1 秒，更实时
        self._cache_poll.timeout.connect(self._poll_cache_dir)
        self._cache_poll.start()
        # 启动视图为紧凑模式：先记下完整窗口的几何（Ctrl+M 要还原到这儿），
        # 再把窗口缩到紧凑尺寸，避免 show 出来先大后小闪一下。
        # 真正的状态切换放到事件循环里做，那时窗口已有的几何才是有效的。
        if self.settings.value("startup_view", "full", type=str) == "mini":
            self._full_geometry = self.geometry()
            # 先换成紧凑的边距与最小尺寸，否则 resize 会被 840 的最小宽顶回去，
            # show 出来先 840 再跳到 400，会明显闪一下
            self._shadow_px = 8
            self.SHADOW = 8
            self.setMinimumSize(360, 420)
            self._apply_window_frame()
            self.resize(400, 620)
            QTimer.singleShot(0, self._enter_mini_from_startup)
        # 上次停在「仅本地缓存」时，启动就把列表载入
        self._update_compact_mode()
        # 空队列启动时也要收成一行；分栏尺寸要等布局算完，所以推迟一拍
        QTimer.singleShot(0, self._apply_queue_layout)
        if self._current_source() == "cache":
            self.on_load_cache()

    # ---------------- 界面搭建 ----------------

    def _build_ui(self) -> None:
        # 外壳透明，只为给圆角窗口留出阴影边距
        shell = QWidget()
        shell.setObjectName("shell")
        shell.setMouseTracking(True)
        shell.installEventFilter(self)
        self.setCentralWidget(shell)
        self._shell_layout = QVBoxLayout(shell)
        self._shell_layout.setContentsMargins(
            self._shadow_px, self._shadow_px, self._shadow_px, self._shadow_px
        )
        self._shell_layout.setSpacing(0)

        self._root = QWidget()
        self._root.setObjectName("windowRoot")
        self._root.setMouseTracking(True)
        self._root.installEventFilter(self)
        self._shell_layout.addWidget(self._root)

        stack = QVBoxLayout(self._root)
        stack.setContentsMargins(0, 0, 0, 0)
        stack.setSpacing(0)

        self.topbar = TopBar(self, "网易云音乐下载器", self._root)
        stack.addWidget(self.topbar)

        body = QWidget()
        body.setObjectName("body")
        self._body = body          # 悬浮播放条挂在内容区上，不压顶栏和状态栏
        outer = QVBoxLayout(body)
        # 底部必须留白：操作栏是最后一个元素，留 0 会直接压在状态栏分隔线上，
        # 与上方 spacing 不对称，看着整体下坠
        outer.setContentsMargins(14, 10, 14, 10)
        outer.setSpacing(10)

        outer.addLayout(self._build_search_bar())

        self.splitter = QSplitter(Qt.Vertical)
        self.splitter.setChildrenCollapsible(False)
        self.splitter.addWidget(self._build_result_panel())
        self.queue_panel = self._build_queue_panel()
        self.splitter.addWidget(self.queue_panel)
        self.splitter.setSizes(self.DEFAULT_SPLITTER_SIZES)
        outer.addWidget(self.splitter, 1)

        # 紧凑模式才用得到的两种轻量队列（标准窗口全部隐藏）
        self.queue_dock = MiniQueueDock(body)
        self.queue_dock.clicked.connect(self._toggle_queue_sheet)
        self.queue_dock.hide()
        outer.addWidget(self.queue_dock)
        self.queue_sheet = QueueSheet(body)

        outer.addLayout(self._build_action_bar())
        stack.addWidget(body, 1)
        stack.addWidget(self._build_status_bar())
        self._apply_window_frame()
        self._setup_shortcuts()
        self._init_player()
        self._init_tray()
        # 边缘缩放靠事件冒泡到 _root 来判定，中间任何一层不开 mouseTracking，
        # 鼠标掠过时就不会产生 MouseMove，边缘带等于失效
        for child in self.findChildren(QWidget):
            child.setMouseTracking(True)
        # 建完界面先按当前音源渲染一次：否则「音质」列会一直显到第一次搜索为止
        # 音源是直接 setCurrentIndex 恢复的，那时信号还没连上，所以这里也要过一遍形态
        self._apply_source_chrome()
        if self._is_local_view():
            self.on_load_local()
        else:
            self._apply_view()

    def _init_tray(self) -> None:
        """托盘 + 媒体键。放最后初始化：winId 这时候才是有效的 HWND。"""
        from gui.tray import Tray

        self.tray = Tray(self, self._app_icon)
        self.tray.play_pause.connect(self.player.toggle)
        self.tray.previous.connect(self._play_prev)
        self.tray.next.connect(self._play_next)
        self.tray.show_window.connect(self._restore_from_tray)
        self.tray.console.connect(self.toggle_console)
        self.tray.quit_app.connect(self._quit_from_tray)

    def _restore_from_tray(self) -> None:
        # 收进托盘前是最大化的，回来还是最大化；否则按普通窗口恢复
        if getattr(self, "_hidden_maximized", False):
            self.showMaximized()
        else:
            self.showNormal()
        self.raise_()
        self.activateWindow()
        # 面板是独立窗口，收进托盘时一起藏了，恢复时按原状态带回来
        if getattr(self, "_dev_was_visible", False):
            self._dev_was_visible = False
            dev = getattr(self, "_dev_window", None)
            if dev is not None:
                dev.show()
                dev.raise_()
        if getattr(self, "_console_was_visible", False):
            self._console_was_visible = False
            con = getattr(self, "_console_window", None)
            if con is not None:
                con.show()
                con.raise_()

    def toggle_console(self) -> None:
        """开关独立命令行窗口。Esc 只是隐藏，输出和历史都留着。"""
        win = self._console_window
        if win is None:
            win = ConsoleWindow(self.console)
            self._console_window = win
        if win.isVisible():
            win.hide()
            return
        win.show()
        win.raise_()
        win.activateWindow()
        win.focus_input()

    def refresh_dev_components(self) -> None:
        """命令行改了设置时，开发者面板开着就顺手刷新组件页。"""
        dev = getattr(self, "_dev_window", None)
        if dev is not None:
            dev._refresh_components()

    def _hide_dev_with_window(self) -> None:
        """主窗口收进托盘时，把独立出去的开发者面板一并藏起来。"""
        dev = getattr(self, "_dev_window", None)
        self._dev_was_visible = bool(dev is not None and dev.isVisible())
        if self._dev_was_visible:
            dev.hide()
        con = getattr(self, "_console_window", None)
        self._console_was_visible = bool(con is not None and con.isVisible())
        if self._console_was_visible:
            con.hide()

    def _should_hide_on_close(self) -> bool:
        """点 × 时是否收进托盘。

        只有「关闭」可能进托盘；最小化永远是普通最小化。退出流程会先把
        ``_quitting`` 置真，避免托盘菜单的「退出」又被这里拦下来。
        """
        if getattr(self, "_quitting", False):
            return False
        if self.settings.value("close_action", "quit", type=str) != "tray":
            return False
        tray = getattr(self, "tray", None)
        return tray is not None and tray.available

    def _hide_to_tray(self) -> None:
        """收进托盘：主窗口和独立窗口一起藏，后台继续下载 / 播放。"""
        self._hidden_maximized = self.isMaximized()
        self._hide_dev_with_window()
        self.hide()
        tray = getattr(self, "tray", None)
        if tray is not None and not getattr(self, "_tray_hinted", False):
            # 只提示第一次，之后每次关闭都弹一条会烦
            self._tray_hinted = True
            tray.notify("仍在后台运行", "点托盘图标打开主窗口；退出用托盘菜单")

    def _quit_from_tray(self) -> None:
        # 走 close() 而不是 QApplication.quit()：批量下载收尾、设置落盘、
        # 播放器关闭、热键注销都在 closeEvent 里，直接 quit 会整段跳过
        self._quitting = True
        self.close()

    def changeEvent(self, event) -> None:  # noqa: N802
        if event.type() == QEvent.WindowStateChange:
            if hasattr(self, "_root"):
                self._apply_window_frame()
            if hasattr(self, "topbar"):
                self.topbar.sync_window()
            # 最小化就是普通最小化，不进托盘：托盘只跟「关闭」绑定。
            # 命令行 / 开发者面板是独立顶层窗口，主窗口最小化时它们不动。
        super().changeEvent(event)

    def _apply_window_frame(self) -> None:
        """最大化时去掉边距和圆角，否则四角会露出桌面。"""
        maxed = self.isMaximized()
        margin = 0 if maxed else self.SHADOW
        self._shell_layout.setContentsMargins(margin, margin, margin, margin)
        radius = 0 if maxed else self.RADIUS
        border = "transparent" if maxed else "#2c2c33"
        self._root.setStyleSheet(
            f"QWidget#windowRoot {{ background: {BG};"
            f" border-radius: {radius}px; border: 1px solid {border}; }}"
        )

    def paintEvent(self, event) -> None:
        super().paintEvent(event)
        if self.isMaximized():
            return
        if self._shadow is None:
            self._rebuild_shadow()
        if self._shadow is None:
            return
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing, True)
        clip_outside_window(painter, self.rect(), self.SHADOW, self.RADIUS)
        self._paint_shadow(painter)
        painter.end()

    def _paint_shadow(self, painter: QPainter) -> None:
        """把阴影贴到窗口外圈。

        尺寸一致就直接贴位图；拖动改大小期间位图与当前窗口对不上，九宫格
        在接缝处仍会漏出未绘制区域（横向拉伸时表现为白条），所以这段时间
        改用四条实心半透明边兜底——形状不完美，但每一帧都必定覆盖满。
        """
        pixmap = self._shadow
        width, height = self.width(), self.height()
        if pixmap.width() == width and pixmap.height() == height:
            painter.drawPixmap(0, 0, pixmap)
            return

        margin = self.SHADOW
        # 比真实阴影最外缘略深一点，拖动时边缘更清楚；松手后会被真阴影替换
        tint = QColor(0, 0, 0, 50)
        painter.fillRect(QRectF(0, 0, width, margin), tint)
        painter.fillRect(QRectF(0, height - margin, width, margin), tint)
        painter.fillRect(QRectF(0, margin, margin, height - margin * 2), tint)
        painter.fillRect(
            QRectF(width - margin, margin, margin, height - margin * 2), tint
        )

    def _rebuild_shadow(self) -> None:
        self._shadow = render_shadow(
            self.width(), self.height(), self.SHADOW, self.RADIUS
        )
        # 只刷外圈：阴影只在窗口四边可见，整窗 update 会让表格跟着重绘一次，
        # 拖动改完尺寸时看起来就是"闪一下"
        margin = self.SHADOW
        ring = QRegion(self.rect()).subtracted(
            QRegion(self.rect().adjusted(margin, margin, -margin, -margin))
        )
        self.update(ring)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        # 透明窗口在尺寸变化时只失效新露出的区域，而系统 resize 与 Qt 重绘
        # 是异步的，中间会有一帧没内容——表现为拖动时闪出白条。
        # 这里同步重绘一次，把「尺寸已变、内容未画」的窗口期直接消掉。
        self.repaint()
        if hasattr(self, "_shadow_timer"):
            self._shadow_timer.start()
        if hasattr(self, "_compact_mode"):
            self._update_compact_mode()
        # 紧凑模式被用户拉宽（或最大化）：窗口已经是标准尺寸了，队列却还是
        # 折叠面板那套——必须一起还原，否则标准窗口里的下载队列「变了样」
        if (
            getattr(self, "_mini", False)
            and not getattr(self, "_mini_transition", False)
            and self.width() >= self.MIN_STANDARD_WIDTH
        ):
            self._exit_mini(restore_geometry=False)
        # 紧凑队列卡的可见行数跟着窗口高度走（3 / 4 / 5 行），高度跨过
        # 阈值时要重新摆一次；行数没变就不动，免得拖动窗口时反复重排
        if (
            getattr(self, "_mini", False)
            and getattr(self, "_mini_queue_mode", "") == "panel"
            and not getattr(self, "_mini_transition", False)
        ):
            self._sync_mini_queue_rows()

    def _sync_mini_queue_rows(self) -> None:
        if self._is_local_view() or not (self._mini and self._mini_queue_mode == "panel"):
            return
        if getattr(self, "_queue_rows_shown", 0) == self._mini_queue_rows():
            return
        self._apply_mini_queue_collapse()

    # 7 列完整布局的最小总宽约 764px（30+160+160+200+64+70+80），
    # 阈值要盖住它，否则 700~764 之间会出现横向滚动条
    COMPACT_WIDTH = 780
    # 标准窗口的最小宽度（构造里的 setMinimumSize）。紧凑模式被拉到这个宽度
    # 就说明用户想用标准窗口了，队列形态要跟着换回来
    MIN_STANDARD_WIDTH = 840
    # 结果区 / 队列区的默认高度比例（QSplitter 按总量等比缩放）
    DEFAULT_SPLITTER_SIZES = (340, 300)

    def _update_compact_mode(self) -> None:
        """窗口过窄时切到紧凑列布局，变宽后切回完整 7 列。

        只在状态翻转时动作；紧凑与否不影响列结构和数据，切换即重填。
        """
        compact = self.width() < self.COMPACT_WIDTH
        if compact == self._compact_mode:
            return
        self._compact_mode = compact
        self._apply_compact_columns()
        # 时长列文本（是否并音质）随模式变化，重建一次内容
        self._fill_result_table()

    def _apply_compact_columns(self) -> None:
        """按紧凑/完整模式显隐列、调行高、换曲名列的绘制代理。"""
        t = self.result_table
        c = self._compact_mode
        t.setColumnHidden(2, c)
        t.setColumnHidden(3, c)
        header_item = t.horizontalHeaderItem(4)
        if header_item is not None:
            # 只有缓存视图在紧凑模式里会把码率并进时长列
            merged = c and self._current_source() == "cache"
            header_item.setText("时长 · 音质" if merged else "时长")
        vh = t.verticalHeader()
        if c:
            vh.setDefaultSectionSize(self._compact_row_h)
            # 时长并了音质，64px 放不下「2:35 · 320k」；还要关 wordWrap，
            # 否则这个宽度下 Qt 会把合并文本折成两行
            t.setColumnWidth(4, 88 if merged else 64)
            t.setWordWrap(False)
            t.setItemDelegateForColumn(1, self._name_delegate)
            # 曲名列保底让到 116px：mini 窗口视口 ~358px，若保底 160，
            # 「30+88+80+160」会超出视口，最右侧的进度列被裁得只剩半截
            t.min_fluid = 116
        else:
            vh.setDefaultSectionSize(self._normal_row_h)
            t.setColumnWidth(4, 64)
            t.min_fluid = 160
            t.setItemDelegateForColumn(1, None)
        # 列宽是手动 set 的，不会自动触发弹性列重算，收尾补一次
        t.refit()

    def _center_window(self, width: int, height: int) -> None:
        """在主屏可用区域居中，尺寸超出时退回屏幕尺寸。"""
        screen = QApplication.primaryScreen()
        area = screen.availableGeometry() if screen else None
        if area is None:
            self.resize(width, height)
            return
        w = min(width, area.width())
        h = min(height, area.height())
        x = area.x() + (area.width() - w) // 2
        y = area.y() + (area.height() - h) // 2
        self.setGeometry(x, y, w, h)

    def _edges_at(self, pos) -> Qt.Edges:
        if self.isMaximized():
            return Qt.Edges()
        edges = Qt.Edges()
        # 视觉上的窗口边缘在阴影边距之内（_shadow_px），不是窗口矩形的 0。
        # 命中区以这条边为基准内外各留 EDGE，否则得把鼠标移到窗口外才有缩放光标。
        m = self._shadow_px
        if pos.x() <= m + self.EDGE:
            edges |= Qt.LeftEdge
        elif pos.x() >= self.width() - m - self.EDGE:
            edges |= Qt.RightEdge
        if pos.y() <= m + self.EDGE:
            edges |= Qt.TopEdge
        elif pos.y() >= self.height() - m - self.EDGE:
            edges |= Qt.BottomEdge
        return edges

    @staticmethod
    def _cursor_for(edges: Qt.Edges) -> QCursor:
        left = bool(edges & Qt.LeftEdge)
        right = bool(edges & Qt.RightEdge)
        top = bool(edges & Qt.TopEdge)
        bottom = bool(edges & Qt.BottomEdge)
        if (left and top) or (right and bottom):
            return QCursor(Qt.SizeFDiagCursor)
        if (right and top) or (left and bottom):
            return QCursor(Qt.SizeBDiagCursor)
        if left or right:
            return QCursor(Qt.SizeHorCursor)
        if top or bottom:
            return QCursor(Qt.SizeVerCursor)
        return QCursor(Qt.ArrowCursor)

    def eventFilter(self, obj, event) -> bool:
        """无边框后边缘缩放要自己处理。

        阴影边距和视觉窗口本体是两个控件（shell / _root），事件只会发给命中的那一个，
        所以两边都要装过滤器，判之前先把坐标换算到窗口坐标系。
        """
        # 构造期间 shell 先装过滤器、_root 还没建好，这里必须容错：
        # PyQt 的虚函数里抛出未捕获异常会直接 abort 进程
        root = getattr(self, "_root", None)
        if obj is self.centralWidget() or (root is not None and obj is root):
            kind = event.type()
            # 只有鼠标事件有 pos()，别的事件（Leave/Resize 等）先取坐标会抛异常
            if kind == QEvent.MouseMove and not self.isMaximized():
                pos = obj.mapTo(self, event.pos())
                self.setCursor(self._cursor_for(self._edges_at(pos)))
            elif kind == QEvent.Leave:
                self.unsetCursor()
            elif kind == QEvent.MouseButtonPress and event.button() == Qt.LeftButton:
                pos = obj.mapTo(self, event.pos())
                edges = self._edges_at(pos)
                if edges:
                    handle = self.windowHandle()
                    if handle is not None and hasattr(handle, "startSystemResize"):
                        if handle.startSystemResize(edges):
                            return True
        return super().eventFilter(obj, event)

    # ---------------- 播放 ----------------

    def _init_player(self) -> None:
        self.player = PlayerEngine(self)
        self.player.local_provider = self._local_audio
        self.player.remote_provider = self._remote_audio
        self.player.compat_play = self.settings.value("compat_play", False, type=bool)
        self.player.started.connect(self._on_play_started)
        self.player.state_changed.connect(self.topbar.set_state)
        self.player.state_changed.connect(self._on_play_state)
        self.player.position.connect(self.topbar.set_position)
        self.player.cover_ready.connect(self.topbar.set_cover)
        self.player.finished.connect(self._on_play_finished)
        self.player.failed.connect(self._on_play_failed)
        self.player.notice.connect(lambda msg: self.status_label.setText(msg))
        self._init_taskbar_pill()

        bar = self.topbar
        bar.play_pause.connect(self.player.toggle)
        bar.prev.connect(self._play_prev)
        bar.next.connect(self._play_next)
        bar.seeked.connect(self.player.seek)
        bar.volume_changed.connect(self._on_volume_changed)
        bar.repeat_changed.connect(self._on_repeat_changed)
        bar.toggle_mini.connect(self.toggle_mini)
        bar.stop_requested.connect(self._stop_playback)

        volume = self.settings.value("volume", 70, type=int)
        bar.set_volume(volume)
        bar.set_repeat(self._repeat)
        self.player.set_volume(volume)

    def _load_out_dir(self) -> Path:
        """保存目录：设置里那个路径必须在这台机器上说得通。

        settings.ini 会跟着程序文件夹一起被拷来拷去，里面的绝对路径未必还在。
        照着一个不存在的路径一路 mkdir，会凭空造出整条目录（踩过：
        ``C:\\Users\\Administrator\\WorkBuddy\\...`` 被建出来，用户根本找不到歌）。
        所以父目录不存在就退回默认目录，并把设置改回来。
        """
        fallback = default_download_dir()
        raw = self.settings.value("out_dir", str(fallback), type=str) or ""
        path = Path(raw) if raw else fallback
        if path.is_dir() or path.parent.is_dir():
            return path
        log.warning("保存目录 %s 不可用，改用默认 %s", path, fallback)
        self.settings.setValue("out_dir", str(fallback))
        return fallback

    def _load_cache_dir(self) -> Path | None:
        """设置里指定过就用它，否则自动探测；失效时再探测一次。"""
        saved = self.settings.value("cache_dir", "", type=str)
        if saved and Path(saved).is_dir():
            return Path(saved)
        return cache_mod.default_cache_dir()

    def _load_local_dir(self) -> Path | None:
        """可选的本地音乐目录；目录不在了就当没设置，下载目录始终会扫。"""
        saved = self.settings.value("local_dir", "", type=str)
        if saved and Path(saved).is_dir():
            return Path(saved)
        return None

    def _watch_cache_dir(self, path) -> None:
        """只盯当前缓存目录，换目录时先把旧的摘掉。"""
        existing = self._cache_watcher.directories()
        if existing:
            self._cache_watcher.removePaths(existing)
        target = Path(path) if path else cache_mod.default_cache_dir()
        if target and Path(target).is_dir():
            self._cache_watcher.addPath(str(target))
        self._cache_dir_path = target
        self._cache_signature = None  # 换了目录，指纹作废

    def _cache_dir_signature(self) -> tuple[int, float, int] | None:
        """缓存目录的指纹：文件数 + 最新修改时间 + 总大小，用来判断有没有新歌进来或正在下载。"""
        root = getattr(self, "_cache_dir_path", None)
        if not root or not Path(root).is_dir():
            return None
        count = 0
        latest = 0.0
        total_size = 0
        try:
            # 递归扫描，确保子目录里的缓存变化也能被检测到
            for path in Path(root).rglob("*.uc"):
                try:
                    stat = path.stat()
                    count += 1
                    latest = max(latest, stat.st_mtime)
                    total_size += stat.st_size
                except OSError:
                    continue
        except OSError:
            return None
        return (count, round(latest, 1), total_size)

    def _poll_cache_dir(self) -> None:
        """兜底轮询：只比指纹，不扫内容。"""
        # 模拟数据期间不能扫盘，否则真扫描会把假的缓存列表覆盖掉
        if getattr(self, "_mock", None) is not None and self._mock.fake_cache:
            return
        # 只要有缓存目录就检测，不管当前是否在缓存视图
        if self.task is not None:
            return  # 有任务在跑，等会儿再说
        signature = self._cache_dir_signature()
        if signature is None:
            return
        if self._cache_signature is None:
            self._cache_signature = signature
            return
        if signature != self._cache_signature:
            self._cache_signature = signature
            self._rescan_pending = True
        # pending 交给 _auto_refresh_cache 决定：节流没到点就保持 pending，
        # 下个 tick 再试，重扫请求不会被丢掉
        if self._rescan_pending and self._current_source() == "cache":
            self._auto_refresh_cache()

    def _on_cache_dir_changed(self, _path: str) -> None:
        # 监听器偶发失效后就再也不触发了，这里顺手重新挂一次当作自愈
        if _path and Path(_path).is_dir() and _path not in self._cache_watcher.directories():
            self._cache_watcher.addPath(_path)
        # 使用固定间隔轮询，而不是防抖，避免网易云边听边写时定时器被无限重置
        # 如果定时器已经在跑，就不重置，让它按原计划触发
        if not self._cache_timer.isActive():
            self._cache_timer.start()

    def _has_unchecked_rows(self) -> bool:
        """表格里是否有未勾选的行。

        表格重建时默认全勾；出现未勾选行说明用户手动取消过——重扫重建
        会把这个勾选状态抹掉，自动刷新要为它让路。默认全勾不阻断。
        （之前直接用 _selected_songs() 判断，而列表默认全勾，结果自动
        刷新被永久挡住，一次都不会触发。）
        """
        for row in range(self.result_table.rowCount()):
            item = self.result_table.item(row, 0)
            if item and item.checkState() != Qt.Checked:
                return True
        return False

    def _auto_refresh_cache(self) -> None:
        """缓存目录变了就静默重扫，但不打断用户正在做的事。"""
        if getattr(self, "_mock", None) is not None and self._mock.fake_cache:
            return
        if self.task is not None or self._current_source() != "cache":
            return
        if self._cache_scan_failed:
            return  # 上次就失败了，等用户手动点「本地缓存」再试
        if self._has_unchecked_rows():
            return  # 用户手动取消过勾选，重排会清掉勾选，等恢复全勾
        # 节流：播放中指纹每秒都在变，全量重扫最快 2 秒一次；
        # 窗口内置 pending，轮询下个 tick 会带着 pending 重试
        now = time.monotonic()
        if now - self._last_auto_rescan < 2.0:
            self._rescan_pending = True
            return
        self._rescan_pending = False
        self._last_auto_rescan = now
        self._auto_rescanning = True
        try:
            self.on_load_cache()
        finally:
            self._auto_rescanning = False

    def _cache_map(self) -> dict[int, object]:
        if self._cache_entries is None:
            entries: dict[int, object] = {}
            root = self.cache_dir
            if root is None or not Path(root).is_dir():
                root = cache_mod.default_cache_dir()
            if root and Path(root).is_dir():
                for entry in cache_mod.scan(root):
                    if entry.size <= 200_000:
                        continue
                    # 半截缓存也要收：右键「打开缓存目录」、播放前的 recheck
                    # 都依赖它。之前只收 complete 的，缓存在 60% 的歌右键
                    # 直接置灰、连目录都不给开
                    old = entries.get(entry.song_id)
                    better = old is None or (
                        (_playable(entry.rate), entry.complete, entry.covered)
                        > (_playable(old.rate), old.complete, old.covered)
                    )
                    if better:
                        entries[entry.song_id] = entry
            self._cache_entries = entries
        return self._cache_entries

    def _ensure_audio_store(self) -> None:
        if self._audio_store is not None:
            return
        db = self.out_dir / ".ncm-index.db"
        if not db.exists():
            return
        try:
            self._audio_store = Store(db)
        except Exception:  # noqa: BLE001
            self._audio_store = None

    def _local_audio(self, song: Song) -> Path | None:
        """按「已下载 → 缓存存档 → 客户端缓存 → 没有」的顺序找本地文件。"""
        self._ensure_audio_store()
        if self._audio_store is not None:
            row = self._audio_store.get(song.id)
            if row:
                path = Path(row["path"])
                if path.exists():
                    return path

        # 客户端可能已经把这份缓存删了，先看我们自己留的那份
        if self.settings.value("keep_cache", False, type=bool):
            item = archive_mod.load().get(song.id)
            if item:
                stored = archive_mod.path_of(item)
                if stored is not None:
                    # 记一次访问，否则淘汰按写入时间算，常听的歌反而先被删
                    archive_mod.touch(song.id)
                    return stored

        from ncm import cache as cache_mod

        entry = self._cache_map().get(song.id)
        if entry is None:
            return None

        # 缓存可能还在写（客户端边听边缓存），扫描时的判断会过时；
        # 半截的解出来断断续续，Qt 播几秒就「正常结束」，也不报错。
        complete, covered, size = cache_mod.recheck(entry)
        if not complete:
            return None

        # 未登录时听 VIP 歌，客户端只缓存 30 秒试听片段；之后登录了再播，
        # 吃的还是这段残片。用「码率 × 体积」估一下时长，明显短于歌曲时长
        # 就当作试听片段跳过，让调用方走网络取完整版。
        # 999 是无损的标记位、不是真实码率，按它估会算出离谱的时长，直接跳过判断。
        real_size = covered or size
        if entry.rate and entry.rate < 900 and real_size and song.duration_ms:
            cached_ms = real_size * 8 / (entry.rate * 1000) * 1000
            if cached_ms < song.duration_ms * 0.6:
                return None

        target_dir = cache_mod.player_cache_dir()
        target_dir.mkdir(parents=True, exist_ok=True)
        # 同一份缓存解密过一次就够了：产物大小和 .uc 对得上、比 .uc 新就直接复用。
        # 以前每次都重新解密，10 MB 的歌要白等半秒左右
        try:
            uc_mtime = entry.path.stat().st_mtime
        except OSError:
            uc_mtime = 0
        for hint in ("m4a", "mp3", "flac", "wav"):
            cand = target_dir / f"{song.id}.{hint}"
            try:
                st = cand.stat()
            except OSError:
                continue
            if st.st_mtime < uc_mtime or st.st_size <= 0:
                continue
            if size and abs(st.st_size - size) > 1024:
                continue
            return cand

        scratch = target_dir / f"{song.id}.bin"
        try:
            ext = cache_mod.decode(entry.path, scratch)
        except Exception:  # noqa: BLE001
            # 缓存文件半截、被占用、或换了客户端版本解不开——别直接失败，
            # 交回上层走网络，用户至少还能听
            scratch.unlink(missing_ok=True)
            return None
        final = target_dir / f"{song.id}.{ext}"
        try:
            os.replace(scratch, final)
        except OSError:
            # 同名文件可能还被播放器占着（上一首的 setMedia 还没释放句柄）。
            # 这份 final 是之前完整解码出来的同一首歌，内容一样，直接用；
            # 以前这里直接放弃 → 上层以为没缓存，静默改走网络
            scratch.unlink(missing_ok=True)
            if final.exists() and final.stat().st_size > 0:
                return final
            return None
        return final

    def _remote_audio(self, song: Song) -> tuple[str, str] | None:
        try:
            src = self.backend.song_url(song.id, self.level_box.currentData())
        except Exception:  # noqa: BLE001
            return None
        if not src.url:
            return None
        return (src.url, src.ext or "mp3")

    def _play_from_list(self, songs: list[Song], index: int) -> None:
        if not songs or not (0 <= index < len(songs)):
            return
        mock = getattr(self, "_mock", None)
        if mock is not None and mock.covers(songs[index : index + 1]):
            self.status_label.setText("这是模拟数据，没有真实音频可播；先执行「模拟数据 清除」")
            return
        self.playlist = list(songs)
        self.play_index = index
        self._play_current()

    def _play_current(self, force_remote: bool = False) -> None:
        if 0 <= self.play_index < len(self.playlist):
            song = self.playlist[self.play_index]
            # 本地曲目（含拖进来的文件）直接播磁盘上的文件，不走取地址
            path = self._local_paths.get(song.id)
            if path is not None and path.exists():
                self.player.play_local(song, path)
                return
            self.player.play_song(song, force_remote=force_remote)

    def _play_row(self, index) -> None:
        row = index.row() if hasattr(index, "row") else int(index)
        self._play_from_list(self.songs, row)

    # ---------------- 拖拽播放 ----------------

    def _drop_paths(self, mime, limit: int = 300) -> list[Path]:
        """把拖进来的 URL 展开成音频文件：文件夹递归找，最多 limit 个。"""
        if mime is None or not mime.hasUrls():
            return []
        found: list[Path] = []
        for url in mime.urls():
            if not url.isLocalFile():
                continue
            path = Path(url.toLocalFile())
            if path.is_dir():
                for sub in local_mod.iter_audio(path):
                    found.append(sub)
                    if len(found) >= limit:
                        break
            elif local_mod.is_audio(path):
                found.append(path)
            if len(found) >= limit:
                break
        seen: set[str] = set()
        unique: list[Path] = []
        for path in found:
            key = str(path).lower()
            if key in seen:
                continue
            seen.add(key)
            unique.append(path)
        return unique

    def dragEnterEvent(self, event) -> None:  # noqa: N802
        if self._drop_paths(event.mimeData(), limit=1):
            event.acceptProposedAction()
            return
        super().dragEnterEvent(event)

    def dragMoveEvent(self, event) -> None:  # noqa: N802
        if self._drop_paths(event.mimeData(), limit=1):
            event.acceptProposedAction()
            return
        super().dragMoveEvent(event)

    def dropEvent(self, event) -> None:  # noqa: N802
        paths = self._drop_paths(event.mimeData())
        if not paths:
            return
        event.acceptProposedAction()
        self.status_label.setText(f"正在读取 {len(paths)} 个文件…")
        threading.Thread(
            target=self._drop_worker, args=(paths,), daemon=True
        ).start()

    def _drop_worker(self, paths: list[Path]) -> None:
        tracks = local_mod.read_files(paths)
        self.drop_ready.emit(tracks)

    def _drop_ready(self, tracks) -> None:
        if not tracks:
            self.status_label.setText("拖进来的文件里没有能播放的音频")
            return
        songs = [
            Song(track.id, track.name, list(track.artists), track.album, track.duration)
            for track in tracks
        ]
        # 拖进来的文件可能不在扫描目录里，先把 id → 路径记上，播放时直接走本地
        self._local_paths.update({track.id: track.path for track in tracks})
        self.playlist = songs
        self.play_index = 0
        self._play_current()
        first = songs[0]
        self.status_label.setText(
            f"拖入 {len(songs)} 首，开始播放：{first.name}（{first.artist_text}）"
        )

    def _stop_playback(self) -> None:
        """停止当前播放，回到「没有在播」的干净状态。"""
        player = getattr(self, "player", None)
        if player is None:
            return
        previous = self._playing_id
        player.stop()
        self._playing_id = None
        self.playlist = []
        self.play_index = 0
        self.topbar.set_song(None)
        self.topbar.set_state("stopped")
        self.topbar.set_position(0, 0)
        self._refresh_playing_rows(previous)
        self.status_label.setText("已停止播放")

    def _play_next(self) -> None:
        if not self.playlist:
            return
        nxt = self.play_index + 1
        if nxt >= len(self.playlist):
            nxt = 0 if self._repeat == "list" else len(self.playlist) - 1
        self.play_index = nxt
        self._play_current()

    def _play_prev(self) -> None:
        if not self.playlist:
            return
        # 播放超过 3 秒时先回到开头，符合常见播放器习惯
        if self.player and self.topbar.seek._value > 3000:
            self.player.seek(0)
            return
        prev = self.play_index - 1
        if prev < 0:
            prev = len(self.playlist) - 1 if self._repeat == "list" else 0
        self.play_index = prev
        self._play_current()

    def _refresh_playing_rows(self, previous: int | None) -> None:
        """只重绘受影响的两行，保留用户的勾选状态。"""
        from PyQt5.QtGui import QBrush

        for row, item_song in enumerate(self.songs):
            if item_song.id not in (previous, self._playing_id):
                continue
            active = item_song.id == self._playing_id
            for col in range(6):
                cell = self.result_table.item(row, col)
                if cell is not None:
                    cell.setBackground(
                        QColor("#2c2c36") if active else QBrush()
                    )
            name = self.result_table.item(row, 1)
            if name is not None:
                name.setForeground(
                    QColor("#ffffff") if active else QColor("#d8d8dc")
                )
                font = name.font()
                font.setBold(active)
                name.setFont(font)

    def _init_taskbar_pill(self) -> None:
        """任务栏快捷播控。开关在主界面顶栏的图标上，状态存 settings。"""
        self.pill = None
        self.topbar.pill_toggled.connect(self._on_pill_toggled)
        on = self.settings.value("taskbar_pill", False, type=bool)
        self.topbar.set_pill_checked(on)
        if on:
            self._create_pill()

    def _on_pill_toggled(self, on: bool) -> None:
        self.settings.setValue("taskbar_pill", on)
        self.topbar.set_pill_checked(on)
        if on:
            self._create_pill()
            if self.pill is not None:
                self.pill.show_now()      # 开了就立刻看得见，不用等播放
            self.status_label.setText("已开启任务栏快捷播控")
        else:
            self._destroy_pill()
            self.status_label.setText("已关闭任务栏快捷播控")

    def _create_pill(self) -> None:
        if self.pill is not None:
            return
        from gui.taskbar_pill import TaskbarPill

        self.pill = TaskbarPill(self)
        self.pill.closed.connect(lambda: self._on_pill_toggled(False))
        # 上次拖到桌面上的位置
        saved = self.settings.value("pill_pos", "", type=str)
        if saved and "," in saved:
            try:
                px, py = (int(v) for v in saved.split(",", 1))
                self.pill.set_custom_pos(px, py)
            except ValueError:
                pass
        self.player.started.connect(self._on_pill_song)
        self.player.cover_ready.connect(self.pill.set_cover)
        self.player.state_changed.connect(self._on_pill_state)
        if self.player.song is not None:
            self._on_pill_song(self.player.song)

    def _destroy_pill(self) -> None:
        if self.pill is None:
            return
        pill, self.pill = self.pill, None
        pill.hide()
        for sig, slot in (
            (self.player.started, self._on_pill_song),
            (self.player.cover_ready, pill.set_cover),
            (self.player.state_changed, self._on_pill_state),
        ):
            try:
                sig.disconnect(slot)
            except TypeError:
                pass
        pill.deleteLater()

    def _on_pill_song(self, song: Song) -> None:
        if self.pill is None:
            return
        self.pill.set_song(song)
        self.pill.show_now()

    def _on_pill_state(self, state: str) -> None:
        if self.pill is None:
            return
        self.pill.set_playing(state == PLAYING)
        # 开了开关就一直留着（没歌时显示「未在播放」），只有关开关才收起来
        if state != STOPPED:
            self.pill.show_now()

    def _on_play_started(self, song: Song) -> None:
        previous = self._playing_id
        self._playing_id = song.id
        self.topbar.set_song(song)
        tray = getattr(self, "tray", None)
        if tray is not None:
            tray.set_now_playing(f"{song.name} - {song.artist_text}")
        self._refresh_playing_rows(previous)
        row = next((i for i, s in enumerate(self.songs) if s.id == song.id), -1)
        if row >= 0:
            self.result_table.scrollToItem(
                self.result_table.item(row, 1), QAbstractItemView.PositionAtCenter
            )
        # 状态栏文案不在这写「正在播放」：started 在拿到音频前就发，
        # 真实状态（获取/缓冲/播放中）由 _on_play_state 按播放器回报驱动

    def _on_play_state(self, state: str) -> None:
        """播放状态 → 状态栏文案。只有真正出声才写「正在播放」。"""
        song = self.player.song
        if song is None:
            return
        label = f"{song.name} - {song.artist_text}"
        if state == PLAYING:
            self.status_label.setText(f"正在播放 {label}")
        elif state == BUFFERING:
            self.status_label.setText(f"缓冲中 {label}（音频数据加载中）")
        elif state == LOADING:
            self.status_label.setText(f"正在获取 {label}")
        elif state == PAUSED:
            self.status_label.setText(f"已暂停 {label}")
        # STOPPED 不覆盖：失败/结束的信息更有价值

    def _on_play_finished(self) -> None:
        if self._repeat == "one" and self.player.song is not None:
            self.player.play_song(self.player.song)
            return
        nxt = self.play_index + 1
        if nxt < len(self.playlist):
            self.play_index = nxt
            self._play_current()
            return
        if self._repeat == "list" and self.playlist:
            self.play_index = 0
            self._play_current()
            return
        previous = self._playing_id
        self._playing_id = None
        self.topbar.set_state("stopped")
        self._refresh_playing_rows(previous)

    # 播放失败文案：说清「怎么了 + 能做什么」，不出现异常名、路径、错误码
    _PLAY_FAIL_TEXT = {
        "format": "这首歌的音频格式系统不支持，暂时无法直接播放",
        "file": "音频文件无法读取，可能没有下载完整",
        "convert": "转换没有成功，文件可能不完整",
        "codec": "这首歌是沉浸声等特殊编码，本机没有对应解码器",
        "network": "没能拿到播放地址，可能是网络中断或需要会员",
    }

    def _on_play_failed(self, _message: str, kind: str = "network") -> None:
        previous = self._playing_id
        self._playing_id = None
        song = self.player.song
        # 沉浸声这类编码本机根本解不了，转码也救不回来：直接改走联网播放，
        # 别让用户对着「转换没有成功」发呆
        if kind == "codec" and song is not None and song.id not in self._codec_fallback:
            self._codec_fallback.add(song.id)
            self.player.play_song(song, force_remote=True)
            self.status_label.setText("这个音质本机解不了，已改用联网播放")
            self._refresh_playing_rows(previous)
            return
        text = self._PLAY_FAIL_TEXT.get(kind, "播放没能成功")
        link = 'style="color:#7aa7d8;text-decoration:none"'
        actions = []
        if kind == "format" and not self.player.compat_play:
            actions.append(f'<a href="compat" {link}>开启兼容播放</a>')
        if kind == "network":
            actions.append(f'<a href="retry" {link}>重试</a>')
        else:
            actions.append(f'<a href="remote" {link}>联网播放</a>')
        self.status_label.setText(f"{text}。　" + "　".join(actions))
        self._refresh_playing_rows(previous)

    def _on_volume_changed(self, value: int) -> None:
        self.player.set_volume(value)
        self.settings.setValue("volume", value)

    def _on_repeat_changed(self, mode: str) -> None:
        self._repeat = mode
        self.settings.setValue("repeat", mode)
        self.status_label.setText(f"播放模式：{ {'list': '列表循环', 'one': '单曲循环', 'off': '顺序播放'}[mode] }")

    # ---------------- 紧凑模式 ----------------

    def toggle_mini(self) -> None:
        if self._mini:
            self._exit_mini()
        else:
            self._enter_mini()

    def _enter_mini(self, keep_full_geometry: bool = False) -> None:
        if self._mini:
            return
        self._was_maximized = self.isMaximized()
        # 启动即紧凑时，_full_geometry 在构造里已经记好，这里不能再覆盖成紧凑尺寸
        if not keep_full_geometry:
            self._full_geometry = self.geometry()
        # 记住标准窗口里「结果 / 队列」的分栏比例：退出时要原样还回去，
        # 否则队列会被紧凑模式那段死高度带走，只剩两行半还被裁掉。
        # 启动即紧凑时窗口已经是 400px，此刻量到的是紧凑尺寸，得用默认比例
        sizes = self.splitter.sizes()
        if keep_full_geometry or sum(sizes) <= 0 or sum(sizes) < 200:
            sizes = list(self.DEFAULT_SPLITTER_SIZES)
        self._splitter_sizes = sizes
        if self._was_maximized:
            self.showNormal()
        self._mini = True
        self._mini_transition = True

        for col in (2, 3):
            self.result_table.setColumnHidden(col, True)
        self.result_table.setColumnWidth(4, 56)
        # 400px 放不下队列的「大小」列，留着只会出横向滚动条；
        # 表头也收掉，省下的 24px 刚好能多显示一行
        self.queue_table.setColumnHidden(3, True)
        self.queue_table.setColumnWidth(1, 52)
        self.queue_table.setColumnWidth(2, 84)
        # 紧凑窗口里进度条放前面、状态词收在右边缘，和结果表一样「先看进度再看结果」
        self._reorder_queue_columns([0, 2, 1, 3])
        self.queue_table.horizontalHeader().setVisible(False)
        self.queue_table.verticalHeader().setDefaultSectionSize(QUEUE_ROW_H)
        self.result_table.refit()
        # 窗口尺寸还在收尾，等布局稳定后再拉一次，否则会差出一个滚动条的宽度
        QTimer.singleShot(80, self.result_table.refit)
        # 音源/音质只留选择器本身，标签藏起来省宽度
        self.level_label.hide()
        self.source_label.hide()
        for box, width in (
            (self.level_box, MINI_LEVEL_W),
            (self.source_box, MINI_SOURCE_W),
        ):
            box.setStyleSheet(_NARROW_COMBO_QSS)
            box.setFixedWidth(width)
        self._action_layout.setSpacing(6)
        self.btn_settings.setFixedSize(32, ACTION_BTN_H)
        self._update_download_button()
        self.btn_search.setText("")
        self.btn_search.setIcon(icons.icon("search", "#ffffff", 16))
        self.btn_search.setFixedWidth(38)
        self.btn_rescan.setText("")
        self.btn_rescan.setFixedWidth(38)
        self.input.setPlaceholderText(
            "在本地音乐中筛选" if self._is_local_view() else "搜索歌名或粘贴链接"
        )
        # 状态栏三段并排会挤到截字，紧凑时让账号信息让位
        self.account_label.hide()
        self.btn_help.hide()
        self.btn_folder.hide()
        self.topbar.set_compact(True)

        self._shadow_px = 8
        self.SHADOW = 8
        self.setMinimumSize(360, 420)
        self._apply_window_frame()
        self._rebuild_shadow()
        self.resize(400, max(520, min(self.height(), 620)))
        self._apply_mini_queue()
        self._mini_transition = False
        self.status_label.setText("紧凑模式 · Ctrl+M 还原")

    def _enter_mini_from_startup(self) -> None:
        """设置里选了「启动视图 = 紧凑模式」时走这条路径。"""
        self._enter_mini(keep_full_geometry=True)
        self._center_window(self.width(), self.height())

    def _exit_mini(self, restore_geometry: bool = True) -> None:
        """退出紧凑模式。

        ``restore_geometry=False`` 用于「用户把窗口拉宽/最大化」这种被动退出：
        窗口尺寸是他自己定的，再塞回原来的几何会跟拖拽打架。
        """
        if not self._mini:
            return
        self._mini = False
        self._mini_transition = True

        self.queue_panel.show()
        self.queue_table.setColumnHidden(3, False)
        self.queue_table.setColumnWidth(1, 84)
        self.queue_table.setColumnWidth(2, 170)
        # 紧凑时把「状态」挪到了「进度」后面，退出要挪回去
        self._reorder_queue_columns([0, 1, 2, 3])
        self.queue_table.horizontalHeader().setVisible(True)
        self.queue_table.verticalHeader().setDefaultSectionSize(30)
        self.queue_table.setMinimumHeight(0)
        self.queue_table.setMaximumHeight(16777215)
        self.queue_table.show()
        for col in (2, 3):
            self.result_table.setColumnHidden(col, False)
        self.result_table.setColumnWidth(2, 160)
        self.result_table.setColumnWidth(3, 200)
        self.result_table.setColumnWidth(4, 88)
        self.result_table.refit()
        QTimer.singleShot(80, self.result_table.refit)
        self.level_label.show()
        self.source_label.show()
        # 本地视图没有音质选择，别在还原标准窗口时把标签放回来
        if self._is_local_view():
            self.level_label.hide()
            self.level_box.hide()
        # 解除紧凑时的定宽与样式覆盖，回到 QSS 的 min-width 与内容自适应
        for box in (self.level_box, self.source_box):
            box.setStyleSheet("")
            box.setMinimumWidth(0)
            box.setMaximumWidth(16777215)
        self.source_box.setMinimumWidth(84)
        self._action_layout.setSpacing(8)
        self.btn_settings.setFixedSize(36, ACTION_BTN_H)
        self._update_download_button()
        self.btn_search.setText("搜索")
        self.btn_search.setIcon(icons.icon("search", "#ffffff", 18))
        self.btn_search.setMinimumWidth(88)
        self.btn_search.setMaximumWidth(16777215)
        self.btn_rescan.setText("重新扫描")
        self.btn_rescan.setMinimumWidth(0)
        self.btn_rescan.setMaximumWidth(16777215)
        self.input.setPlaceholderText(
            "在本地音乐中筛选"
            if self._is_local_view()
            else "搜索歌名，或粘贴歌曲 / 歌单链接"
        )
        self.account_label.show()
        self.btn_help.show()
        self.btn_folder.show()
        self.topbar.set_compact(False)

        self._shadow_px = 12
        self.SHADOW = 12
        self.setMinimumSize(840, 600)
        self._apply_window_frame()
        if restore_geometry:
            if self._full_geometry is not None:
                self.setGeometry(self._full_geometry)
            if getattr(self, "_was_maximized", False):
                self.showMaximized()
        self._rebuild_shadow()
        self._apply_mini_queue()
        # 队列列宽是紧凑模式按 400px 算过的，回到宽窗口必须重新拉一次弹性列，
        # 否则「大小」列会被挤出可视区
        self.queue_table.refit()
        self._restore_splitter_sizes()
        QTimer.singleShot(0, self.queue_table.refit)
        # 分栏要在布局把窗口尺寸算完之后再摆一次，否则会被这次 resize 覆盖
        QTimer.singleShot(0, self._restore_splitter_sizes)
        self._mini_transition = False
        self.status_label.setText("已还原窗口")

    def _restore_splitter_sizes(self) -> None:
        """把进紧凑模式前记录的结果/队列分栏比例还原回去。"""
        sizes = getattr(self, "_splitter_sizes", None)
        if not sizes or len(sizes) != 2 or sum(sizes) <= 0:
            return
        if self.splitter.height() > 0:
            self.splitter.setSizes(sizes)
        # 还原的是「有任务时」的比例；队列空着就还是收成一行
        if self._queue_is_empty():
            self._apply_queue_std_layout()

    def _toggle_play(self) -> None:
        self.player.toggle()

    def _setup_shortcuts(self) -> None:
        QShortcut(QKeySequence("Ctrl+F"), self, activated=self._focus_search)
        QShortcut(QKeySequence("F1"), self, activated=self._open_help)
        QShortcut(QKeySequence("Esc"), self, activated=self._escape)
        QShortcut(QKeySequence("Ctrl+M"), self, activated=self.toggle_mini)
        # Ctrl+` 开关命令行（和终端一致的键位）
        QShortcut(QKeySequence("Ctrl+`"), self, activated=self.toggle_console)
        QShortcut(QKeySequence("Ctrl+Left"), self, activated=self._play_prev)
        QShortcut(QKeySequence("Ctrl+Right"), self, activated=self._play_next)

    def keyPressEvent(self, event) -> None:
        # 空格只在焦点不在输入类控件时才切播放，避免打不出空格
        if event.key() == Qt.Key_Space and not isinstance(
            QApplication.focusWidget(), (HistoryLineEdit, QSpinBox, QComboBox)
        ):
            self.player.toggle()
            event.accept()
            return
        super().keyPressEvent(event)

    def _focus_search(self) -> None:
        self.input.setFocus()
        self.input.selectAll()

    def _escape(self) -> None:
        if self.input.text():
            self.input.clear()
        else:
            self.result_table.clearSelection()

    def _build_search_bar(self) -> QHBoxLayout:
        bar = QHBoxLayout()
        bar.setSpacing(8)

        self.input = HistoryLineEdit()
        self.input.setPlaceholderText("搜索歌名，或粘贴歌曲 / 歌单链接")
        self.input.setClearButtonEnabled(True)
        self.input.returnPressed.connect(self.on_search)
        self.input.textChanged.connect(self._on_input_changed)
        self.input.set_history(self._load_history())
        bar.addWidget(self.input, 1)

        self.btn_search = QPushButton("搜索")
        self.btn_search.setObjectName("primary")
        self.btn_search.setIcon(icons.icon("search", "#ffffff", 18))
        self.btn_search.setIconSize(QSize(15, 15))
        self.btn_search.setMinimumWidth(88)
        self.btn_search.setFocusPolicy(Qt.NoFocus)
        self.btn_search.clicked.connect(self.on_search)
        bar.addWidget(self.btn_search)
        return bar

    def _build_result_panel(self) -> QWidget:
        panel = QWidget()
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)

        self.result_info = QLabel("输入关键词开始搜索")
        self.result_info.setObjectName("muted")
        info_row = QHBoxLayout()
        info_row.setContentsMargins(0, 0, 0, 0)
        info_row.setSpacing(8)
        info_row.addWidget(self.result_info, 1)
        # 接口一次最多给 50 条，热门歌手得靠这个继续往下翻
        self.btn_more = QPushButton("加载更多")
        self.btn_more.setObjectName("moreButton")
        self.btn_more.setFixedHeight(24)
        self.btn_more.setFocusPolicy(Qt.NoFocus)
        self.btn_more.setCursor(Qt.PointingHandCursor)
        self.btn_more.clicked.connect(self._load_more)
        self.btn_more.hide()
        info_row.addWidget(self.btn_more)
        layout.addLayout(info_row)

        # 所有列都能拖动；窗口变宽时余量给曲名（见 FluidTable）
        self.result_table = FluidTable(0, 7, fluid_col=1)
        # 紧凑模式的队列卡要和这张表焊成一块，接缝靠这个 ID 单独调圆角
        self.result_table.setObjectName("resultTable")
        self.result_table.setHorizontalHeaderLabels(HEADERS)
        self._style_table(self.result_table)
        header = self.result_table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.Fixed)
        header.setSectionResizeMode(4, QHeaderView.Fixed)
        header.setSectionResizeMode(5, QHeaderView.Fixed)
        header.setSectionResizeMode(6, QHeaderView.Fixed)
        self.result_table.setColumnWidth(0, 30)
        self.result_table.setColumnWidth(1, 300)
        self.result_table.setColumnWidth(2, 160)
        self.result_table.setColumnWidth(3, 200)
        # 时长与音质分开：挤在一列时右对齐会把时长截掉，只剩「320k」
        self.result_table.setColumnWidth(4, 64)
        self.result_table.setColumnWidth(5, 70)
        self.result_table.setColumnWidth(6, 80)
        self._align_header(self.result_table, {4, 5, 6})
        # 排序挂在表头：点第一列切全选，点其余列排序（升 → 降 → 取消）
        header.setSectionsClickable(True)
        header.setSortIndicatorShown(False)
        header.sectionClicked.connect(self._on_header_clicked)
        self.result_table.itemChanged.connect(self._update_download_button)
        self.result_table.doubleClicked.connect(self._play_row)
        self.result_table.setTextElideMode(Qt.ElideRight)
        self.result_table.setContextMenuPolicy(Qt.CustomContextMenu)
        self.result_table.customContextMenuRequested.connect(self._show_context_menu)

        # 紧凑模式：窗口过窄时曲名列双行（艺人·专辑沉到第二行）、时长并音质，
        # 艺人/专辑列隐藏，进度列常驻。列结构与数据不变，只是显隐+自绘
        self._compact_mode = False
        self._compact_row_h = 44
        self._normal_row_h = self.result_table.verticalHeader().defaultSectionSize()
        self._name_delegate = TwoLineNameDelegate(self, self.result_table)

        # 空列表时表格就是一块黑，盖一层居中说明告诉用户下一步做什么
        self.empty_hint = QLabel("输入歌名、歌手开始搜索\n也可以直接粘贴歌曲 / 歌单链接")
        self.empty_hint.setObjectName("emptyHint")
        self.empty_hint.setAlignment(Qt.AlignCenter)
        self.empty_hint.setWordWrap(True)
        grid = QGridLayout()
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setSpacing(0)
        grid.addWidget(self.result_table, 0, 0)
        grid.addWidget(self.empty_hint, 0, 0, Qt.AlignCenter)
        layout.addLayout(grid, 1)

        self._restore_column_widths()
        self._update_header_sort_style()
        return panel

    def _on_header_clicked(self, col: int) -> None:
        if col == 0:
            self._toggle_all()
            return
        key = {1: "title", 2: "artist", 3: "album", 4: "duration"}.get(col)
        if key is None:
            return

        if self.sort_key == key and not self.sort_desc:
            self.sort_desc = True
        elif self.sort_key == key and self.sort_desc:
            self.sort_key = "default"
            self.sort_desc = False
        else:
            self.sort_key = key
            self.sort_desc = False

        self.settings.setValue("sort_key", self.sort_key)
        self.settings.setValue("sort_desc", self.sort_desc)
        # 没有数据时 _apply_view 会提前返回，箭头状态必须单独刷新
        self._update_header_sort_style()
        self._apply_view()

    def _update_header_sort_style(self) -> None:
        """排序箭头直接写在表头文字里，跟着列宽走，不会被挤压或错位。"""
        col_of = {"title": 1, "artist": 2, "album": 3, "duration": 4}
        active = col_of.get(self.sort_key, -1)
        arrow = ""
        if active >= 0:
            arrow = "\u25bc" if self.sort_desc else "\u25b2"
        # 本地视图第 5 列是文件大小，不是音质；紧凑模式只有缓存会把码率并进时长
        labels = list(HEADERS)
        if self._is_local_view():
            labels[5] = "大小"
        if self._compact_mode and self._current_source() == "cache":
            labels[4] = "时长 · 音质"
        for col, base in enumerate(labels):
            item = self.result_table.horizontalHeaderItem(col)
            if item is None:
                item = QTableWidgetItem()
                self.result_table.setHorizontalHeaderItem(col, item)
            item.setText(f"{base} {arrow}" if col == active else base)
            font = item.font()
            font.setBold(col == active)
            font.setPointSizeF(9.0 if col == active else 9.0)
            item.setFont(font)
            item.setForeground(QColor("#e8e8ea" if col == active else MUTED))

    def _fade_in(self, widget, duration: int = 170, start: float = 0.5) -> None:
        """数据刷新时做一次淡入，避免内容硬切换。"""
        effect = QGraphicsOpacityEffect(widget)
        widget.setGraphicsEffect(effect)
        anim = QPropertyAnimation(effect, b"opacity", widget)
        anim.setDuration(duration)
        anim.setStartValue(start)
        anim.setEndValue(1.0)
        anim.setEasingCurve(QEasingCurve.OutCubic)
        anim.finished.connect(lambda: widget.setGraphicsEffect(None))
        self._anim = anim
        anim.start(QPropertyAnimation.DeleteWhenStopped)

    def _toggle_all(self) -> None:
        if not self.songs:
            return
        checked = sum(
            1
            for row in range(self.result_table.rowCount())
            if self.result_table.item(row, 0)
            and self.result_table.item(row, 0).checkState() == Qt.Checked
        )
        self._set_all(checked < len(self.songs))

    def _build_queue_panel(self) -> QWidget:
        panel = QWidget()
        panel.setObjectName("queuePanel")
        # 紧凑模式下这块面板本身就是队列卡（圆角 + 边框），必须让它画 QSS 底色
        panel.setAttribute(Qt.WA_StyledBackground, True)
        panel.setProperty("card", "off")
        layout = QVBoxLayout(panel)
        self._queue_layout = layout
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)

        head = QHBoxLayout()
        head.setContentsMargins(0, 0, 0, 0)
        head.setSpacing(6)
        self.queue_info = QLabel("下载队列")
        self.queue_info.setObjectName("muted")
        head.addWidget(self.queue_info, 1)
        # 紧凑模式专用：红色徽标 + 「2/5 · 62%」+ 小三角，整行可点
        self.mini_header = QueueHeader(panel)
        self.mini_header.clicked.connect(self._toggle_mini_queue)
        self.mini_header.cleared.connect(self._clear_queue)
        self.mini_header.hide()
        head.addWidget(self.mini_header, 1)
        layout.addLayout(head)

        # 空队列时只显示这一句，不画空表格（之前那个空圆角框就是这么来的）
        self.queue_hint = QLabel("暂无下载任务 · 搜索后点下载即可")
        self.queue_hint.setStyleSheet(_QUEUE_HINT_STD_QSS)
        self.queue_hint.setAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        self.queue_hint.hide()
        layout.addWidget(self.queue_hint)

        self.queue_table = FluidTable(0, 4, fluid_col=0)
        self.queue_table.setHorizontalHeaderLabels(["曲名", "状态", "进度", "大小"])
        self._style_table(self.queue_table)
        header = self.queue_table.horizontalHeader()
        header.setSectionResizeMode(1, QHeaderView.Fixed)
        header.setSectionResizeMode(2, QHeaderView.Fixed)
        header.setSectionResizeMode(3, QHeaderView.Fixed)
        self.queue_table.setColumnWidth(0, 300)
        self.queue_table.setColumnWidth(1, 84)
        self.queue_table.setColumnWidth(2, 170)
        self.queue_table.setColumnWidth(3, 80)
        self._align_header(self.queue_table, {3})
        self.queue_table.verticalHeader().setDefaultSectionSize(30)
        self.queue_table.setContextMenuPolicy(Qt.CustomContextMenu)
        self.queue_table.customContextMenuRequested.connect(self._show_queue_menu)
        # 结果表双击能播，队列也该能，两边交互保持一致
        self.queue_table.doubleClicked.connect(self._play_queue_row)
        layout.addWidget(self.queue_table, 1)
        return panel

    # ---------------- 紧凑模式的队列 ----------------

    def _reorder_queue_columns(self, order: list[int]) -> None:
        """把队列表格的可视列顺序摆成 order（逻辑列号列表）。

        QHeaderView.moveSection 的 from/to 都是可视位置，直接写死数字在
        反复进出紧凑模式时会错位，这里按目标顺序逐个摆正。
        """
        header = self.queue_table.horizontalHeader()
        for position, section in enumerate(order):
            current = header.visualIndex(section)
            if current != position:
                header.moveSection(current, position)

    def _apply_mini_queue(self) -> None:
        """按设置切换紧凑模式的队列形态：折叠面板 / 单行停靠 / 不显示。"""
        if self._is_local_view():
            # 本地音乐没有下载队列，紧凑模式也不摆
            self.queue_sheet.hide()
            self.queue_dock.hide()
            self.queue_panel.hide()
            return
        mode = self.settings.value("mini_queue", "panel", type=str)
        if mode not in ("panel", "dock", "off"):
            mode = "panel"
        self._mini_queue_mode = mode

        if not self._mini:
            # 标准窗口里永远是那个完整表格
            self.queue_sheet.hide()
            self.queue_dock.hide()
            self.mini_header.hide()
            self.queue_info.show()
            self.queue_panel.show()
            # 卡片形态是紧凑模式专用的，回到标准窗口必须整套还回去
            self._set_queue_card("off")
            self._set_queue_body(False)
            self._reset_queue_metrics()
            self._apply_queue_std_layout()
            return

        if mode == "off":
            self.queue_sheet.hide()
            self.queue_dock.hide()
            self.mini_header.hide()
            self.queue_panel.hide()
            # 没有卡片了，结果表的底角要恢复圆角
            self._set_queue_card("off")
            return

        if mode == "dock":
            self.queue_panel.hide()
            self.mini_header.hide()
            self.queue_panel.setMaximumHeight(16777215)
            self._set_queue_card("off")
            self.queue_dock.show()
            self._update_mini_queue(force=True)
            return

        # panel：标题 + 列表合成一张卡，贴在窗口底部
        self.queue_dock.hide()
        self.queue_sheet.hide()
        self.queue_panel.show()
        self.queue_info.hide()
        self.mini_header.show()
        # 卡里的表格只是内容载体：去掉自己的边框，行高收紧，状态贴右，
        # 滚动条往里缩 6px 不压圆角
        self._set_queue_body(True)
        self.queue_table.verticalHeader().setDefaultSectionSize(QUEUE_ROW_H)
        self.queue_table.setColumnWidth(1, 52)
        self.queue_table.scroll_right = 6
        self.queue_table._place_corner()
        self._align_queue_status()
        self.splitter.setHandleWidth(0)
        self._apply_mini_queue_collapse()
        self._update_mini_queue(force=True)

    # ---------------- 紧凑队列卡的尺寸与样式 ----------------

    def _set_queue_card(self, mode: str) -> None:
        """卡片的三种形态：on（有任务）/ empty（空队列）/ off（标准窗口）。"""
        panel = self.queue_panel
        if panel.property("card") != mode:
            panel.setProperty("card", mode)
            panel.style().unpolish(panel)
            panel.style().polish(panel)
            panel.update()
        # 有卡时结果表的下半截也改直角：接缝两侧都是直角，才对得上那一条线
        seam = "on" if mode == "on" else "off"
        table = self.result_table
        if table.property("seam") != seam:
            table.setProperty("seam", seam)
            table.style().unpolish(table)
            table.style().polish(table)
            table.update()

    def _set_queue_body(self, compact: bool) -> None:
        """卡内表格用 queueCardBody 这个 ID 去掉 QSS 的边框和圆角。"""
        name = "queueCardBody" if compact else ""
        table = self.queue_table
        if table.objectName() == name:
            return
        table.setObjectName(name)
        table.style().unpolish(table)
        table.style().polish(table)
        table.update()

    def _set_panel_margins(self, l: int, t: int, r: int, b: int, spacing: int) -> None:
        layout = self._queue_layout
        m = layout.contentsMargins()
        if (
            (m.left(), m.top(), m.right(), m.bottom()) == (l, t, r, b)
            and layout.spacing() == spacing
        ):
            return
        layout.setContentsMargins(l, t, r, b)
        layout.setSpacing(spacing)

    def _reset_queue_metrics(self) -> None:
        """还原被紧凑卡改过的尺寸/样式，标准窗口照旧是「标题 + 独立表格」。"""
        self.queue_panel.setMinimumHeight(0)
        self.queue_panel.setMaximumHeight(16777215)
        self.queue_hint.setMinimumHeight(0)
        self.queue_hint.setMaximumHeight(16777215)
        self.queue_hint.setStyleSheet(_QUEUE_HINT_STD_QSS)
        self.queue_table.setMinimumHeight(0)
        self.queue_table.setMaximumHeight(16777215)
        self.queue_table.verticalHeader().setDefaultSectionSize(30)
        self.queue_table.setColumnWidth(1, 84)
        if getattr(self.queue_table, "scroll_right", 2) != 2:
            self.queue_table.scroll_right = 2
            self.queue_table._place_corner()
        self._set_panel_margins(0, 0, 0, 0, 6)
        self.splitter.setHandleWidth(6)
        self._align_queue_status()

    def _align_queue_status(self) -> None:
        """紧凑窗口里状态贴右边缘，不再和进度条之间空出一大截。"""
        align = (Qt.AlignRight if self._mini else Qt.AlignLeft) | Qt.AlignVCenter
        for row in range(self.queue_table.rowCount()):
            item = self.queue_table.item(row, 1)
            if item is not None:
                item.setTextAlignment(align)

    def _mini_queue_rows(self) -> int:
        """卡里放几行：按窗口高度给 3 / 4 / 5，再多就滚动。

        以前写死 3 行，窗口拉高也不多给一行，旁边全是空白。
        """
        cap = 3 if self.height() <= 540 else 4 if self.height() <= 660 else 5
        return max(1, min(cap, len(self._queue_songs) or 1))

    def _fit_queue_pane(self, h: int) -> None:
        """把队列卡钉在 h 像素，剩下的高度全给上面的结果区。

        面板已经是固定高，这里 setSizes 只是让分栏自己也算清楚一次；
        哪怕总数对不上，多出来的空间也进不到卡里。
        """
        total = self.splitter.height()
        if total <= 0:
            return
        self.splitter.setSizes([max(160, total - h), h])

    def _queue_is_empty(self) -> bool:
        return self.queue_table.rowCount() == 0 and self.batch is None

    def _refresh_queue_hint_text(self) -> None:
        # 缓存视图的动作叫「导出」，别在提示里写死「下载」
        self.queue_hint.setText(f"队列是空的 · 搜索后点「{self._verb()}」开始")

    def _queue_hint_height(self) -> int:
        """收起态的高度：标题一行 + 那句提示。用 sizeHint 算，别写死。"""
        self.queue_hint.show()
        self.queue_table.hide()
        hint = self.queue_panel.sizeHint().height()
        return max(42, hint)

    def _apply_queue_layout(self) -> None:
        """队列行数变了（开始下载 / 清空 / 批次结束）之后重排一次。

        空队列收起成「标题 + 一句提示」，有任务时还原之前记住的分栏比例。
        """
        self._refresh_queue_hint_text()
        if self._is_local_view():
            # 本地视图不显示队列，别把它又摆回来
            return
        if self._mini:
            if self._mini_queue_mode == "panel":
                self._apply_mini_queue_collapse()
            return
        self._apply_queue_std_layout()

    def _apply_queue_std_layout(self) -> None:
        """标准窗口：空队列压到一行，有任务还原比例。"""
        total = sum(self.splitter.sizes()) or self.height()
        if self._queue_is_empty():
            if not self._queue_collapsed:
                sizes = self.splitter.sizes()
                if len(sizes) == 2 and sizes[1] > 80:
                    self._queue_sizes = sizes
                self._queue_collapsed = True
            h = self._queue_hint_height()
            self.queue_hint.show()
            self.splitter.setSizes([max(200, total - h), h])
            return

        self.queue_hint.hide()
        self.queue_table.show()
        if self._queue_collapsed:
            self._queue_collapsed = False
            sizes = getattr(self, "_queue_sizes", None)
            if not sizes or len(sizes) != 2 or sizes[1] < 80:
                sizes = [max(200, int(total * 0.55)), max(160, int(total * 0.45))]
            self.splitter.setSizes(sizes)

    def _apply_mini_queue_collapse(self) -> None:
        """紧凑模式：标题和列表是同一张卡，高度按窗口算行数并固定住。

        以前这里靠 ``splitter.height() or 430`` 分空间：布局还没结算时读到 0
        就退回 430，实际比 430 高，QSplitter 会把多出来的高度全给最后一个
        面板；面板里标题和表格都是固定高，多余空间被 QVBoxLayout 均分成
        「上 / 中 / 下」三段，表现就是标题悬在半空、列表浮在中间。现在面板
        自己 setFixedHeight，多出来的高度只能留给上面的结果区。
        """
        if self._is_local_view():
            # 本地视图没有队列：批次结束、窗口改高都不能再动分栏比例
            return
        if self._queue_is_empty():
            # 空队列只留一句提示：不画框，也不占一个空标题行
            self._queue_rows_shown = 0
            self._set_queue_card("empty")
            self.mini_header.hide()
            self.queue_table.hide()
            self._set_panel_margins(0, 0, 0, 0, 0)
            self.queue_hint.setStyleSheet(_QUEUE_HINT_CARD_QSS)
            self.queue_hint.setFixedHeight(QUEUE_EMPTY_H)
            self.queue_hint.show()
            self.queue_panel.setFixedHeight(QUEUE_EMPTY_H)
            self._fit_queue_pane(QUEUE_EMPTY_H)
            return

        self._set_queue_card("on")
        self._set_panel_margins(1, 0, 1, QUEUE_CARD_PAD_BOTTOM, 0)
        self.queue_hint.hide()
        self.mini_header.show()
        rows = self._mini_queue_rows()
        self._queue_rows_shown = rows
        table_h = rows * QUEUE_ROW_H
        self.queue_table.setFixedHeight(table_h)
        head_h = QUEUE_HEAD_H + QUEUE_CARD_PAD_TOP
        if self._mini_queue_open:
            self.queue_table.show()
            self.mini_header.set_open(True)
            h = head_h + table_h + QUEUE_CARD_PAD_BOTTOM
        else:
            # 表格高度是固定的，收起时只压面板高度会让子控件溢出到操作栏上
            self.queue_table.hide()
            self.mini_header.set_open(False)
            h = head_h + QUEUE_CARD_PAD_BOTTOM
        self.queue_panel.setFixedHeight(h)
        self._fit_queue_pane(h)

    def _toggle_mini_queue(self) -> None:
        if not (self._mini and self._mini_queue_mode == "panel"):
            return
        self._mini_queue_open = not self._mini_queue_open
        self._apply_mini_queue_collapse()

    def _toggle_queue_sheet(self) -> None:
        if not (self._mini and self._mini_queue_mode == "dock"):
            return
        if self.queue_sheet.isVisible():
            self.queue_sheet.hide()
            self.queue_dock.set_open(False)
            return
        self.queue_sheet.show_for(self.queue_dock, self._queue_snapshot())
        self.queue_dock.set_open(True)

    def _queue_snapshot(self) -> list[dict]:
        """把队列表格里的状态抄成浮层要用的轻量结构。"""
        rows: list[dict] = []
        for song in self._queue_songs:
            row = self.queue_rows.get(song.id)
            text, tone = "等待", "muted"
            if row is not None:
                item = self.queue_table.item(row, 1)
                if item is not None:
                    text = item.text() or "等待"
                    tone = _status_tone(text)
            pct = None
            bar = self.bars.get(song.id)
            if bar is not None and bar.maximum() > 0:
                pct = int(bar.value() * 100 / bar.maximum())
            rows.append({"name": song.name, "pct": pct, "status": text, "tone": tone})
        return rows

    def _update_mini_queue(self, force: bool = False) -> None:
        """刷新停靠条/折叠标题。进度回调很密，这里按 0.25 秒节流。"""
        if not self._mini:
            return
        now = time.monotonic()
        if not force and now - self._mini_q_ts < 0.25:
            return
        self._mini_q_ts = now

        total = self._batch_total or len(self._queue_songs)
        done = self._batch_done
        busy = self.batch is not None
        current = ""
        active = 0
        for song in self._queue_songs:
            bar = self.bars.get(song.id)
            if bar is not None and bar.maximum() > 0 and 0 < bar.value() < bar.maximum():
                active += 1
                if not current:
                    current = song.name
        if busy and not active:
            # 刚起任务、还没收到第一段进度：徽标至少显示 1，别看起来像没在跑
            active = 1
        pct = 0
        if total:
            pct = int(done * 100 / total)
            # 只把「正在跑的那一首」的字节算成小数部分。以前是把所有出现过的
            # 字节相加，已完成的那几首本来就算进 done 了，会算出「2/6 · 100%」
            # 这种自相矛盾的百分比。
            for sid, tot in self._dl_totals.items():
                if tot <= 0:
                    continue
                got = self._dl_progress.get(sid, 0)
                if 0 <= got < tot:
                    pct = min(100, int((done + got / tot) * 100 / total))
                    break

        if self._mini_queue_mode == "dock":
            self.queue_dock.update_state(current, pct, done, total, busy)
        elif self._mini_queue_mode == "panel":
            # 全跑完了就切汇总态：绿勾 + 「N 首已完成」+ 清空，别再逐行重复「完成」
            if total and done >= total and not busy and not self._failed and not self._paused:
                self.mini_header.set_summary(done)
            else:
                self.mini_header.update_state(
                    done, total, pct, active, self._mini_queue_open
                )

        if self.queue_sheet.isVisible():
            self.queue_sheet.refresh(self._queue_snapshot())

    def _play_queue_row(self, index) -> None:
        row = index.row()
        if not (0 <= row < len(self._queue_songs)):
            return
        path = self._row_paths.get(row)
        if not path or not path.exists():
            self.status_label.setText("这首歌还没下载完")
            return
        self.playlist = list(self._queue_songs)
        self.play_index = row
        self.player.play_local(self._queue_songs[row], path)

    def _build_action_bar(self) -> QHBoxLayout:
        bar = QHBoxLayout()
        bar.setSpacing(8)
        self._action_layout = bar

        self.level_label = QLabel("音质")
        self.level_label.setObjectName("muted")
        bar.addWidget(self.level_label)

        self.level_box = QComboBox()
        for level in QUALITY_ORDER:
            badge = QUALITY_BADGE.get(level, "")
            self.level_box.addItem(
                f"{QUALITY_LABEL[level]}{badge}", level
            )
            self.level_box.setItemData(
                self.level_box.count() - 1, QUALITY_HINT.get(level, ""),
                Qt.ToolTipRole,
            )
        # 老版本存过 higher（192k，现在没有这档）之类，别静默掉到「标准」
        saved = normalize_level(self.settings.value("level", "exhigh", type=str))
        self.level_box.setCurrentIndex(QUALITY_ORDER.index(saved))
        self.level_box.setToolTip("音质")
        self.level_box.setFixedHeight(ACTION_BTN_H)
        style_combo(self.level_box)
        self.level_box.currentIndexChanged.connect(self._on_level_changed)
        bar.addWidget(self.level_box)

        bar.addSpacing(10)
        self.source_label = QLabel("音源")
        self.source_label.setObjectName("muted")
        bar.addWidget(self.source_label)

        self.source_box = QComboBox()
        for key in GUI_SOURCES:
            self.source_box.addItem(SOURCE_SHORT[key], key)
        self.source_box.setMinimumWidth(84)
        saved_src = self.settings.value("source", "client", type=str)
        if saved_src not in GUI_SOURCES:
            saved_src = "client"
        self.source_box.setCurrentIndex(GUI_SOURCES.index(saved_src))
        self.source_box.setToolTip(
            "客户端接口：以桌面客户端身份发起请求，能使用账号在客户端享有的权益；"
            "移动端开启免费听歌后，VIP 音乐也能下载。\n"
            "网页接口：以网页身份请求，区别在于音质和无法使用免费听歌，"
            "不是 VIP 无法下载完整版。\n"
            "仅本地缓存：完全不发请求，只列出客户端已经缓存的歌曲，没网络也能用。\n"
            "本地：列出下载目录和本地音乐目录里的音频文件，只负责播放，没有下载队列。"
        )
        style_combo(self.source_box)
        self.source_box.setFixedHeight(ACTION_BTN_H)
        self.source_box.currentIndexChanged.connect(self._on_source_changed)
        bar.addWidget(self.source_box)

        # 本地音乐专用：目录里刚加了文件时手动重扫，不用来回切音源
        self.btn_rescan = QPushButton("重新扫描")
        self.btn_rescan.setIcon(icons.icon("refresh-cw", "#c8c8d0", 15))
        self.btn_rescan.setIconSize(QSize(15, 15))
        self.btn_rescan.setFixedHeight(ACTION_BTN_H)
        self.btn_rescan.setFocusPolicy(Qt.NoFocus)
        self.btn_rescan.setToolTip("重新读取本地音乐目录（有索引，通常很快）")
        self.btn_rescan.clicked.connect(self.on_load_local)
        self.btn_rescan.hide()
        bar.addWidget(self.btn_rescan)

        bar.addStretch(1)

        self.btn_settings = QPushButton()
        self.btn_settings.setObjectName("iconOnly")
        self.btn_settings.setIcon(icons.icon("settings"))
        self.btn_settings.setIconSize(QSize(18, 18))
        # 高度与「下载选中」严格一致，宽度收到 36 才不至于比图标胖一圈
        self.btn_settings.setFixedSize(36, ACTION_BTN_H)
        self.btn_settings.setToolTip("设置")
        self.btn_settings.clicked.connect(self._open_settings)
        bar.addWidget(self.btn_settings)

        self.btn_download = QPushButton("下载选中")
        self.btn_download.setObjectName("primary")
        self.btn_download.setIcon(icons.icon("download", "#ffffff", 18))
        self.btn_download.setIconSize(QSize(16, 16))
        self.btn_download.setMinimumWidth(126)
        self.btn_download.setFixedHeight(ACTION_BTN_H)
        self.btn_download.setEnabled(False)
        # 不抢焦点：点过按钮后按空格应该切播放，而不是把按钮再点一遍
        self.btn_download.setFocusPolicy(Qt.NoFocus)
        self.btn_download.clicked.connect(self.on_download)
        bar.addWidget(self.btn_download)
        return bar

    def _restore_column_widths(self) -> None:
        raw = self.settings.value("col_widths", "", type=str)
        if not raw:
            return
        try:
            widths = [int(x) for x in raw.split(",")]
        except ValueError:
            return
        if len(widths) != self.result_table.columnCount():
            return
        # 只还原用户可能手动调整过的两列；曲名是弹性列，时长列由界面固定
        for col in (2, 3):
            if col < len(widths) and widths[col] > 0:
                self.result_table.setColumnWidth(col, widths[col])

    def _save_column_widths(self) -> None:
        widths = [
            self.result_table.columnWidth(c)
            for c in range(self.result_table.columnCount())
        ]
        self.settings.setValue("col_widths", ",".join(str(w) for w in widths))

    def _build_status_bar(self) -> QWidget:
        panel = QWidget()
        panel.setObjectName("statusBar")
        panel.setFixedHeight(28)
        bar = QHBoxLayout(panel)
        bar.setContentsMargins(8, 0, 8, 0)
        bar.setSpacing(4)
        self.status_label = QLabel("就绪")
        self.summary_label = QLabel("")
        self.account_label = QLabel("")
        self.account_label.setObjectName("muted")
        bar.addWidget(self.status_label, 1)
        # 命令行入口和小图标按钮保持一致（图标 + 22×20 + helpBtn 样式），
        # 不用「>_」文字：字号和旁边图标对不齐，看着像漏排的字符
        self.btn_console = QPushButton()
        self.btn_console.setObjectName("helpBtn")
        self.btn_console.setIcon(icons.stateful("terminal", "#8b8b95", "#ffffff", 14))
        self.btn_console.setIconSize(QSize(14, 14))
        self.btn_console.setFixedSize(22, 20)
        self.btn_console.setToolTip("命令行（Ctrl+`）")
        self.btn_console.setCursor(Qt.PointingHandCursor)
        self.btn_console.setFocusPolicy(Qt.NoFocus)
        self.btn_console.clicked.connect(self.toggle_console)
        bar.addWidget(self.btn_console)
        bar.addWidget(self.account_label)
        bar.addWidget(self.summary_label)
        # 汇总里的「完成 N」「失败 N」是可点的
        self.summary_label.setOpenExternalLinks(False)
        self.summary_label.linkActivated.connect(self._on_summary_link)
        # 状态栏里的「缓存目录缺失」也做成可点，直接跳设置
        self.status_label.setOpenExternalLinks(False)
        self.status_label.linkActivated.connect(self._on_status_link)

        self.btn_refresh = QPushButton()
        self.btn_refresh.setObjectName("helpBtn")
        self.btn_refresh.setIcon(icons.stateful("rotate-ccw", "#8b8b95", "#ffffff", 14))
        self.btn_refresh.setIconSize(QSize(14, 14))
        self.btn_refresh.setFixedSize(22, 20)
        self.btn_refresh.setToolTip("刷新当前列表（缓存视图下重新扫描）")
        self.btn_refresh.setFocusPolicy(Qt.NoFocus)
        self.btn_refresh.clicked.connect(self._refresh_current)
        bar.addWidget(self.btn_refresh)

        # 自动刷新开关：开启时按钮点亮成强调色胶囊 + 图标持续旋转
        self.btn_auto_refresh = QPushButton()
        self.btn_auto_refresh.setObjectName("autoRefreshBtn")
        self.btn_auto_refresh.setIcon(icons.stateful("refresh-cw", "#8b8b95", "#ffffff", 14))
        self.btn_auto_refresh.setIconSize(QSize(14, 14))
        self.btn_auto_refresh.setFixedSize(22, 20)
        self.btn_auto_refresh.setToolTip("自动刷新：关\n点击开启：每 0.5 秒检测一次缓存")
        self.btn_auto_refresh.setFocusPolicy(Qt.NoFocus)
        self.btn_auto_refresh.setCheckable(True)
        self.btn_auto_refresh.setChecked(False)
        self.btn_auto_refresh.clicked.connect(self._toggle_auto_refresh)
        bar.addWidget(self.btn_auto_refresh)
        self._auto_refresh_enabled = False
        # 旋转动画：独立 QTimer 驱动图标旋转，开启时常转
        self._ar_angle = 0
        self._ar_spin = QTimer(self)
        self._ar_spin.setInterval(33)  # ~30fps，一圈约 0.8 秒
        self._ar_spin.timeout.connect(self._spin_auto_refresh)
        # 自动刷新节流与静默标志：播放时缓存文件一直在写，指纹秒秒变，
        # 全量重扫 + 重建表格很重，节流到最快 2 秒一次
        self._last_auto_rescan = 0.0
        self._auto_rescanning = False
        self._rescan_pending = False

        # 排序切换：只对缓存视图生效，默认按缓存时间（最新在前）
        self.btn_sort = QPushButton()
        self.btn_sort.setObjectName("sortBtn")
        self.btn_sort.setIcon(icons.stateful("arrow-down-wide-narrow", "#8b8b95", "#ffffff", 14))
        self.btn_sort.setIconSize(QSize(14, 14))
        self.btn_sort.setFixedSize(22, 20)
        self.btn_sort.setToolTip("排序：最新缓存在前\n点击改为按曲名")
        self.btn_sort.setFocusPolicy(Qt.NoFocus)
        self.btn_sort.setCheckable(True)
        self.btn_sort.setChecked(True)
        self.btn_sort.setVisible(False)
        self.btn_sort.clicked.connect(self._toggle_sort)
        bar.addWidget(self.btn_sort)
        self._sort_by_time = True
        # song_id -> 缓存时间（文件 mtime 或存档 at，同单位），切换排序时免重扫
        self._cache_sort_key: dict[int, float] = {}

        self.btn_clear = QPushButton()
        self.btn_clear.setObjectName("helpBtn")
        self.btn_clear.setIcon(icons.stateful("trash-2", "#8b8b95", "#ffffff", 14))
        self.btn_clear.setIconSize(QSize(14, 14))
        self.btn_clear.setFixedSize(22, 20)
        self.btn_clear.setToolTip("清空当前列表")
        self.btn_clear.setFocusPolicy(Qt.NoFocus)
        self.btn_clear.clicked.connect(self._clear_list)
        bar.addWidget(self.btn_clear)

        self.btn_help = QPushButton()
        self.btn_help.setObjectName("helpBtn")
        self.btn_help.setIcon(icons.stateful("circle-help", "#8b8b95", "#ffffff", 14))
        self.btn_help.setIconSize(QSize(14, 14))
        self.btn_help.setFixedSize(22, 20)
        self.btn_help.setToolTip("帮助（F1）")
        self.btn_help.setFocusPolicy(Qt.NoFocus)
        self.btn_help.clicked.connect(self._open_help)
        bar.addWidget(self.btn_help)

        self.btn_folder = QPushButton()
        self.btn_folder.setObjectName("helpBtn")
        self.btn_folder.setIcon(icons.stateful("folder-open", "#8b8b95", "#ffffff", 14))
        self.btn_folder.setIconSize(QSize(14, 14))
        self.btn_folder.setFixedSize(22, 20)
        self.btn_folder.setToolTip("打开下载目录")
        self.btn_folder.setFocusPolicy(Qt.NoFocus)
        self.btn_folder.clicked.connect(self._open_dir)
        bar.addWidget(self.btn_folder)
        return panel

    def _open_help(self) -> None:
        HelpDialog(self).exec_()

    def open_devtools(self) -> None:
        """打开开发者面板（入口在设置里，不占主界面）。"""
        from gui.devtools import DevWindow

        win = getattr(self, "_dev_window", None)
        if win is None:
            win = DevWindow(self)
            self._dev_window = win
        # 面板是独立窗口，不会自动跟着主窗口居中，第一次打开时手动摆到中间
        if not win.property("placed"):
            geo = self.frameGeometry()
            win.move(
                geo.center().x() - win.width() // 2,
                geo.center().y() - win.height() // 2,
            )
            win.setProperty("placed", True)
        win.show()
        win.raise_()
        win.activateWindow()

    def _replay_song(self, force_remote: bool = False) -> None:
        """重播刚才那首。

        不能直接用 playlist[play_index]：队列里双击播放走的是 play_local，
        那儿记的列表可能早就被换掉了，按索引重播会放成另一首歌。
        """
        song = self.player.song
        if song is None:
            self._play_current(force_remote=force_remote)
            return
        self.player.play_song(song, force_remote=force_remote)

    def _on_status_link(self, link: str) -> None:
        if link == "cache":
            self._open_settings()
        elif link == "retry":
            # 重试直接联网取：失败大多出在本地文件上，原路再走一遍没用
            self._replay_song(force_remote=True)
        elif link == "remote":
            self._replay_song(force_remote=True)
        elif link == "netdl":
            self._redownload_missing_cache()
        elif link == "compat":
            # 用户点了「开启兼容播放」：写回设置并立刻重试当前这首。
            # 该格式已经在失败时记进 _bad_formats，重试会直接转换，不再失败一次
            self.settings.setValue("compat_play", True)
            self.player.compat_play = True
            self.status_label.setText("已开启兼容播放，正在重试…")
            self._replay_song()

    def _redownload_missing_cache(self) -> None:
        """把「缓存没有 / 缓存不完整」的那些歌改用联网音源重下一遍。

        只重下这几首，不碰整批；音源选择器跟着切到「自动」，免得界面上还写着
        「仅本地缓存」，下次点下载又是一样的结果。
        """
        songs = list(getattr(self, "_cache_missing", []))
        if not songs:
            return
        if self.batch is not None:
            self.status_label.setText("还有下载任务在跑，等它结束再补齐")
            return
        # 界面下拉里只有 客户端 / 网页 / 仅缓存，没有「自动」；从缓存切走时落到客户端
        if self._current_source() == "cache":
            idx = self.source_box.findData("client")
            if idx >= 0:
                # 不触发 on_source_changed：那会把列表切回搜索结果，正在看的缓存列表就没了
                self.source_box.blockSignals(True)
                self.source_box.setCurrentIndex(idx)
                self.source_box.blockSignals(False)
                self.settings.setValue("source", "client")
                self._update_download_button()
        self._cache_missing = []
        self.status_label.setText(f"正在联网补齐 {len(songs)} 首…")
        self._start_batch(songs)

    def _on_summary_link(self, link: str) -> None:
        if link == "retry":
            self._retry_failed()
        elif link == "open":
            self._open_dir()

    @staticmethod
    def _style_table(table: QTableWidget) -> None:
        table.verticalHeader().setVisible(False)
        table.setShowGrid(False)
        table.setAlternatingRowColors(False)
        # 单元格文本一律省略号截断，绝不折行：紧凑模式的「时长 · 音质」
        # 合并文本靠这个保持单行
        table.setWordWrap(False)
        table.setSelectionBehavior(QAbstractItemView.SelectRows)
        table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        table.setFocusPolicy(Qt.NoFocus)
        # hover 高亮需要鼠标跟踪
        table.setMouseTracking(True)
        table.viewport().setMouseTracking(True)
        # 滚动条由 FluidTable 自己管：有内容时常驻（否则出现/消失会让列宽来回跳），
        # 空表时隐藏（范围为 0 时滑块会铺满整条，看着像根竖线）
        # 横向滚动条绝不能出现：往回拖窄时列宽还没跟上（有防抖），列宽总和会
        # 短暂超过视口，一冒出横向滚动条就挤掉一行高度、整块重排，看着就是闪
        table.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        table.horizontalHeader().setHighlightSections(False)
        # viewport 在尺寸变化时会用 palette.base 填新露出的区域，默认是白底，
        # 横向拖动时若有一帧没跟上就是一条白条；显式压成面板色
        palette = table.viewport().palette()
        palette.setColor(QPalette.Base, QColor(PANEL))
        table.viewport().setPalette(palette)
        table.viewport().setAutoFillBackground(True)

    @staticmethod
    def _align_header(table: QTableWidget, right_cols: set[int]) -> None:
        """表头默认居中，与左对齐的内容对不齐，这里按列手动指定。"""
        for col in range(table.columnCount()):
            item = table.horizontalHeaderItem(col)
            if item is None:
                item = QTableWidgetItem("")
                table.setHorizontalHeaderItem(col, item)
            if col in right_cols:
                item.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
            else:
                item.setTextAlignment(Qt.AlignLeft | Qt.AlignVCenter)
            item.setForeground(QColor(MUTED))

    # ---------------- 搜索 / 解析 ----------------

    def _current_source(self) -> str:
        return self.source_box.currentData()

    def _pool(self) -> tuple[list[Song], str, bool] | None:
        return self._pools.get(self._current_source())

    def _is_local_view(self) -> bool:
        box = getattr(self, "source_box", None)
        return box is not None and box.currentData() == "local"

    def _is_cache_view(self) -> bool:
        return self._current_source() == "cache"

    def _is_inplace_view(self) -> bool:
        """缓存 / 本地这类「数据已在本地、只需原地筛选」的视图。"""
        pool = self._pool()
        return bool(pool and pool[2])

    def on_search(self) -> None:
        text = self.input.text().strip()
        # 回车立刻筛，别等防抖那 180ms
        self._filter_timer.stop()
        if self.task is not None:
            if self._scanning_cache:
                # 扫描只写缓存池，不冲突；先记下这次输入，扫完自动接着办
                self._pending_query = text
                self.status_label.setText("正在扫描本地缓存，完成后自动解析")
            else:
                self.status_label.setText("正在处理上一个任务，稍等一下再回车")
            return
        if not text:
            self._apply_view()
            return
        if self._is_local_view():
            # 本地音乐不发请求：输入框就是筛选器
            self._apply_view()
            return
        if self._looks_like_link(text):
            self._resolve(text)
            return
        pool = self._pool()
        if pool is not None and pool[2]:
            # 缓存视图下不发请求，只在本地列表里筛
            self._apply_view()
            return
        if self._current_source() == "cache" and pool is None:
            # 音源是纯缓存但还没载入列表，先载入再按关键词筛
            self.on_load_cache()
            return
        self._search(text)

    def _sorted(self, songs: list[Song]) -> list[Song]:
        key = SORT_KEYS.get(self.sort_key)
        if not key:
            return list(songs)
        return sorted(songs, key=key, reverse=self.sort_desc)

    def _apply_view(self) -> None:
        """按当前关键词与排序方式，把当前音源的数据渲染到表格。"""
        pool = self._pool()
        if pool is None:
            self.songs = []
            self._fill_result_table()
            self.result_info.setText("输入关键词开始搜索")
            # 表头也要跟着音源还原（本地视图第 5 列叫「大小」）
            self._update_header_sort_style()
            self._update_empty_hint()
            self._update_download_button()
            return

        songs, title, in_place = pool
        self._list_cleared = False
        kw = self.input.text().strip().lower()
        # 缓存 / 本地这类本地列表才按关键词筛：接口搜索的结果本来就是匹配过的，
        # 再筛一遍会把「搜到的但标题里没这个词」的歌误删
        filtering = in_place and bool(kw) and not self._looks_like_link(kw)
        items = songs
        if filtering:
            items = [
                song
                for song in songs
                if kw in song.name.lower()
                or kw in song.artist_text.lower()
                or kw in song.album.lower()
            ]
        items = self._sorted(items)

        self.songs = items
        self._fill_result_table()
        if filtering:
            self.result_info.setText(f"{title} · 匹配 {len(items)} 首")
        else:
            self.result_info.setText(f"{title} · 共 {len(items)} 首")
        # 「加载更多」只对接口搜索有意义：本地列表和链接解析出来的结果是完整的
        self.btn_more.setVisible(self._has_more and not in_place and not filtering)
        if hasattr(self, "queue_hint"):
            self._refresh_queue_hint_text()
        self._update_empty_hint()
        self._update_header_sort_style()
        self._update_download_button()

    def _update_empty_hint(self) -> None:
        # 先看有没有数据：有行在就必须收起提示，否则会压在行上面
        if self.songs:
            self.empty_hint.hide()
            return
        if self._scanning_cache and self._current_source() == "cache":
            self.empty_hint.setText("正在扫描本地缓存…")
            self.empty_hint.show()
            return
        if self._pending_cache_scan and self._current_source() == "cache":
            self.empty_hint.setText("正在等待上一个任务结束…\n完成后自动扫描缓存")
            self.empty_hint.show()
            return
        keyword = self.input.text().strip()
        if self._list_cleared and not keyword:
            self.empty_hint.setText("列表已清空\n点状态栏的刷新按钮重新载入")
            self.empty_hint.show()
            return
        if self._is_local_view():
            if self._local_scanning:
                self.empty_hint.setText("正在扫描本地音乐…\n第一次会慢一点，之后走索引")
            elif self._local_error:
                self.empty_hint.setText(
                    f"扫描本地音乐失败\n{self._local_error}\n"
                    "到「设置 → 本地音乐」确认目录还在不在"
                )
            else:
                self.empty_hint.setText(
                    "本地音乐还是空的\n"
                    "到「设置 → 本地音乐目录」选一个目录，或者把音频文件拖进窗口"
                )
        elif self._is_cache_view():
            if self._cache_scan_failed:
                self.empty_hint.setText(
                    "没能读到本地缓存\n"
                    "到「设置 → 缓存目录」确认路径是否正确"
                )
            else:
                self.empty_hint.setText(
                    "客户端里还没有可用的缓存\n"
                    "在网易云播放几首，这里会自动出现"
                )
        elif keyword and not self._looks_like_link(keyword):
            self.empty_hint.setText(
                f"没搜到「{keyword}」\n换个关键词，或者换个音源试试"
            )
        else:
            self.empty_hint.setText(
                "输入歌名、歌手开始搜索\n也可以直接粘贴歌曲 / 歌单链接"
            )
        self.empty_hint.show()

    def _load_history(self) -> list[str]:
        value = self.settings.value("search_history", [], type=list)
        return [str(x) for x in value][:10]

    def _record_history(self, keyword: str) -> None:
        if not keyword or self._looks_like_link(keyword):
            return
        history = [keyword] + [h for h in self._load_history() if h != keyword]
        history = history[:10]
        self.settings.setValue("search_history", history)
        self.input.set_history(history)

    def _on_input_changed(self, text: str) -> None:
        # 缓存 / 本地视图边打字边过滤，接口搜索结果不这么做
        if not self._is_inplace_view():
            return
        if self._looks_like_link(text.strip()):
            return
        self._filter_timer.start()

    def _clear_current(self) -> None:
        """清空当前音源的结果，不影响其他音源已载入的内容。"""
        source = self._current_source()
        self._pools.pop(source, None)
        # 和「清空列表」保持同一套状态：不置位的话空提示会回落成
        # 「输入关键词开始搜索」，看起来像没清干净
        self._list_cleared = True
        self.input.blockSignals(True)
        self.input.clear()
        self.input.blockSignals(False)
        self._apply_view()
        if not self.songs:
            self.result_info.setText("")
        self.status_label.setText(f"已清空 {SOURCE_LABEL.get(source, source)} 的结果")

    def _toggle_auto_refresh(self) -> None:
        """切换自动刷新开关：开启时按钮点亮、图标常转。"""
        self._auto_refresh_enabled = self.btn_auto_refresh.isChecked()
        if self._auto_refresh_enabled:
            # 开启自动刷新：进度刷新和目录轮询都加快到 0.5 秒
            self._progress_timer.setInterval(500)
            self._cache_poll.setInterval(500)
            self.btn_auto_refresh.setToolTip("自动刷新：开（每 0.5 秒检测一次）\n点击关闭")
            self.status_label.setText("自动刷新已开启：每 0.5 秒检测缓存")
            self._ar_angle = 0
            self._ar_spin.start()
        else:
            # 关闭自动刷新：恢复正常间隔
            self._progress_timer.setInterval(1500)
            self._cache_poll.setInterval(1000)
            self.btn_auto_refresh.setToolTip("自动刷新：关\n点击开启：每 0.5 秒检测一次缓存")
            self.status_label.setText("自动刷新已关闭")
            self._ar_spin.stop()
            self._ar_angle = 0
            self.btn_auto_refresh.setIcon(icons.stateful("refresh-cw", "#8b8b95", "#ffffff", 14))

    def _spin_auto_refresh(self) -> None:
        """旋转自动刷新图标（开启状态下白图标常转）。"""
        self._ar_angle = (self._ar_angle + 15) % 360
        pm = icons.pixmap("refresh-cw", "#ffffff", 14)
        if pm.isNull():
            return
        rotated = QPixmap(pm.size())
        rotated.setDevicePixelRatio(pm.devicePixelRatio())
        rotated.fill(Qt.transparent)
        painter = QPainter(rotated)
        painter.setRenderHint(QPainter.SmoothPixmapTransform)
        painter.translate(pm.width() / 2 / pm.devicePixelRatio(), pm.height() / 2 / pm.devicePixelRatio())
        painter.rotate(self._ar_angle)
        painter.translate(-pm.width() / 2 / pm.devicePixelRatio(), -pm.height() / 2 / pm.devicePixelRatio())
        painter.drawPixmap(0, 0, pm)
        painter.end()
        self.btn_auto_refresh.setIcon(QIcon(rotated))

    def _toggle_sort(self) -> None:
        """切换缓存列表排序：最新缓存在前 <-> 按曲名。"""
        self._sort_by_time = self.btn_sort.isChecked()
        # 表头排序在 _apply_view 里排在最后，会把这个按钮的结果盖掉；
        # 点过表头后按钮看起来就完全没反应，这里显式清掉表头排序
        self.sort_key = "default"
        self.sort_desc = False
        self.settings.setValue("sort_key", self.sort_key)
        self.settings.setValue("sort_desc", self.sort_desc)
        self._update_header_sort_style()
        if self._sort_by_time:
            self.btn_sort.setToolTip("排序：最新缓存在前\n点击改为按曲名")
            self.status_label.setText("缓存列表：最新缓存在前")
        else:
            self.btn_sort.setToolTip("排序：按曲名\n点击改为最新缓存在前")
            self.status_label.setText("缓存列表：按曲名排序")
        # 就在缓存视图且有数据时原地重排，不用重扫
        if self._current_source() == "cache" and "cache" in self._pools:
            songs, title, flag = self._pools["cache"]
            if songs:
                self._pools["cache"] = (self._sorted_cache_songs(songs), title, flag)
                self._apply_view()

    def _sorted_cache_songs(self, songs: list[Song]) -> list[Song]:
        """按当前排序模式排列缓存歌曲：时间（新→旧）或曲名。"""
        if not self._sort_by_time:
            return sorted(songs, key=lambda s: s.name)
        return sorted(songs, key=lambda s: -self._cache_sort_key.get(s.id, 0.0))

    @staticmethod
    def _looks_like_link(text: str) -> bool:
        return text.isdigit() or "music.163.com" in text or "163cn.tv" in text

    def _search(self, keyword: str) -> None:
        # 真搜索一开始，之前在调试里灌的模拟数据就作废，别让人分不清
        mock = getattr(self, "_mock", None)
        if mock is not None:
            mock.on_real_action()
        self._record_history(keyword)
        self._search_keyword = keyword
        self._search_offset = 0
        self._has_more = False
        self.btn_more.hide()
        self._set_busy(True, f"搜索「{keyword}」…")
        # 结果落进「发起请求时」的音源池：用户中途切走，也不能把搜索结果
        # 塞进缓存池，否则缓存视图会出现一堆导出必失败的歌
        source = self._current_source()
        trace("搜索", "开始", "run", detail={"keyword": keyword, "source": source})
        self.task = Task(
            lambda: (source, "搜索结果", self.backend.search(keyword, limit=PAGE_SIZE))
        )
        self._keep_task(self.task)
        self.task.ok.connect(self._on_songs_loaded)
        self.task.fail.connect(self._on_task_error)
        self.task.finished.connect(lambda: self._set_busy(False, None))
        self.task.start()

    def _load_more(self) -> None:
        if self.task is not None or not self._search_keyword:
            return
        keyword, offset = self._search_keyword, self._search_offset
        self.btn_more.setText("加载中…")
        self.btn_more.setEnabled(False)
        source = self._current_source()
        self.task = Task(
            lambda: (
                source,
                self.backend.search(keyword, limit=PAGE_SIZE, offset=offset),
            )
        )
        self.task.ok.connect(self._on_more_loaded)
        self.task.fail.connect(self._on_more_failed)
        self.task.finished.connect(lambda: self._set_busy(False, None))
        self.task.start()

    def _on_more_loaded(self, payload: tuple[str, list[Song]]) -> None:
        source, songs = payload
        pool = self._pools.get(source)
        if pool is None or not songs:
            self._has_more = False
        else:
            existing, title, _ = pool
            seen = {song.id for song in existing}
            added = [song for song in songs if song.id not in seen]
            self._pools[source] = (existing + added, title, False)
            self._search_offset += len(songs)
            self._has_more = len(songs) >= PAGE_SIZE
        self.btn_more.setText("加载更多")
        self.btn_more.setEnabled(True)
        # 结果属于另一个音源时只更新它的池子，别把当前视图抢过来
        if source == self._current_source():
            self._apply_view()

    def _on_more_failed(self, message: str) -> None:
        self.btn_more.setText("加载更多")
        self.btn_more.setEnabled(True)
        self._on_task_error(message)

    def _expand_and_resolve(self, url: str) -> None:
        """163cn.tv 短链里没有 id，得先跟一次跳转。"""
        self._set_busy(True, "展开短链…")

        def load() -> str:
            return self.backend.expand_link(url)

        task = Task(load)
        self._keep_task(task)
        task.ok.connect(self._on_link_expanded)
        task.fail.connect(self._on_task_error)
        task.finished.connect(lambda: self._set_busy(False, None))
        self.task = task
        task.start()

    def _on_link_expanded(self, final: str) -> None:
        self.task = None
        if "163cn.tv" in final or "id=" not in final:
            self.status_label.setText("短链没能展开出目标，请粘贴完整链接")
            return
        self.input.setText(final)
        self._resolve(final)

    def _resolve(self, text: str) -> None:
        if "163cn.tv" in text and "id=" not in text:
            self._expand_and_resolve(text)
            return
        try:
            kind, ident = parse_target(text)
        except ValueError as exc:
            self.status_label.setText(str(exc))
            return

        # 链接来自接口，解析结果不是本地缓存：还留在「仅缓存」音源的话，
        # 按钮会显示「导出」、音质列还会串进缓存的码率，点下去多半是 CACHE_MISS
        if self._current_source() == "cache":
            idx = GUI_SOURCES.index("client")
            self.source_box.blockSignals(True)
            self.source_box.setCurrentIndex(idx)
            self.source_box.blockSignals(False)
            self.settings.setValue("source", "client")

        # 链接/歌单解析出来的列表是完整的，没有下一页可翻
        self._search_keyword = ""
        self._has_more = False
        self.btn_more.hide()
        source = self._current_source()

        if kind == "song":

            def load() -> tuple[str, str, list[Song]]:
                song = self.backend.song_detail(ident)
                return (source, "单曲", [song] if song else [])

            self._set_busy(True, "解析歌曲…")
        elif kind == "album":

            def load() -> tuple[str, str, list[Song]]:
                album = self.backend.album(ident)
                return (source, album.name, album.songs)

            self._set_busy(True, "解析专辑…")
        else:

            def load() -> tuple[str, str, list[Song]]:
                playlist = self.backend.playlist(ident)
                return (source, playlist.name, playlist.songs)

            self._set_busy(True, "解析歌单…")

        self.task = Task(load)
        self._keep_task(self.task)
        self.task.ok.connect(self._on_songs_loaded)
        self.task.fail.connect(self._on_task_error)
        self.task.finished.connect(lambda: self._set_busy(False, None))
        self.task.start()

    def _on_songs_loaded(self, payload: tuple[str, str, list[Song]]) -> None:
        source, title, songs = payload
        # 落到发起请求时的音源池，而不是「到达时的音源」：中途切走也不会
        # 把接口结果塞进缓存池（那会让缓存视图出现导出必失败的歌）
        self._pools[source] = (list(songs), title, False)
        trace("搜索", "完成", "ok", detail={"count": len(songs), "title": title})
        if source != self._current_source():
            self.status_label.setText(
                f"已载入 {len(songs)} 首到「{SOURCE_LABEL.get(source, source)}」，切回去即可查看"
            )
            return
        # 只有关键词搜索才有下一页；链接/歌单解析出来的是全量
        if self._search_keyword:
            self._search_offset = len(songs)
            self._has_more = len(songs) >= PAGE_SIZE
        self._apply_view()
        self._fade_in(self.result_table)
        if songs:
            self.status_label.setText(f"已载入 {len(songs)} 首")
        else:
            self.result_info.setText("没有结果")

    def _refresh_current(self) -> None:
        """刷新当前视图：缓存重扫，搜索结果重搜，其它情况提示。"""
        if self.task is not None:
            self.status_label.setText("正在处理上一个任务，稍等一下")
            return
        if self._current_source() == "cache":
            self.on_load_cache()
            return
        keyword = self.input.text().strip()
        if keyword:
            self.on_search()
        else:
            self.status_label.setText("当前列表不是搜索来的，没有可刷新的内容")

    def _clear_list(self) -> None:
        """清空当前视图的列表，不动下载队列和磁盘文件。"""
        key = self._current_source()
        self._pools.pop(key, None)
        self.songs = []
        self._has_more = False
        self._list_cleared = True
        self.btn_more.hide()
        self.result_info.setText("")
        self._fill_result_table()
        self._update_empty_hint()
        self._update_download_button()
        self.status_label.setText("列表已清空")

    # ---------------- 本地音乐 ----------------

    def _local_dirs(self) -> list[Path]:
        dirs = [self.out_dir]
        if self._local_dir is not None:
            dirs.append(self._local_dir)
        return dirs

    def _apply_source_chrome(self) -> None:
        """本地音乐：收掉下载队列和下载相关控件；切回在线 / 缓存再还原。"""
        local = self._is_local_view()
        if local:
            self.queue_sheet.hide()
            self.queue_dock.hide()
            self.queue_panel.hide()
            self.level_label.hide()
            self.level_box.hide()
            self.btn_download.hide()
            self.btn_rescan.show()
            self.input.setPlaceholderText("在本地音乐中筛选")
            return
        self.btn_download.show()
        self.btn_rescan.hide()
        if self._is_cache_view():
            # 缓存里是什么音质就是什么，选下拉没有意义
            self.level_label.hide()
            self.level_box.hide()
        else:
            self.level_box.show()
            if not self._mini:
                self.level_label.show()
        self.input.setPlaceholderText(
            "搜索歌名或粘贴链接" if self._mini else "搜索歌名，或粘贴歌曲 / 歌单链接"
        )
        # 队列按当前模式和设置重新摆一次（本地视图期间它是被强制藏起来的）
        self._apply_mini_queue()

    def on_load_local(self) -> None:
        """扫描下载目录 + 本地音乐目录，结果放进 local 池。"""
        if self._local_scanning:
            return
        self._local_scanning = True
        self._local_error = ""
        self._pools.pop("local", None)
        self.songs = []
        self._fill_result_table()
        self.result_info.setText("本地音乐 · 正在扫描")
        self.btn_more.hide()
        self._update_empty_hint()
        self._update_download_button()
        self.status_label.setText("正在扫描本地音乐…（第一次会慢一点）")
        threading.Thread(
            target=self._local_worker, args=(self._local_dirs(),), daemon=True
        ).start()

    def _local_worker(self, dirs: list[Path]) -> None:
        from ncm.paths import data_dir

        try:
            tracks = local_mod.scan(dirs, local_mod.index_path(data_dir()))
        except Exception as exc:  # noqa: BLE001
            self.local_ready.emit([], f"{type(exc).__name__}: {exc}")
            return
        self.local_ready.emit(tracks, None)

    def _local_ready(self, tracks, error) -> None:
        self._local_scanning = False
        if error is not None:
            self._local_error = str(error)
            self.status_label.setText(f"扫描本地音乐失败：{error}")
            self._update_empty_hint()
            return
        self._local_error = ""
        songs = [
            Song(track.id, track.name, list(track.artists), track.album, track.duration)
            for track in tracks
        ]
        self._local_paths = {track.id: track.path for track in tracks}
        self._pools["local"] = (songs, "本地音乐", True)
        if self._is_local_view():
            self._apply_view()
            self.status_label.setText(
                f"本地音乐 · {len(songs)} 首"
                + ("" if self._local_dir is None else f"（含 {self._local_dir.name}）")
            )

    def on_load_cache(self) -> None:
        """扫描客户端缓存并列出结果。

        这里自己负责把音源切到「仅缓存」，并且屏蔽信号——否则 setCurrentIndex
        会再触发一次 _on_source_changed → on_load_cache，变成一次点击跑两个
        扫描任务，看起来就是「一直在扫缓存」。
        """
        if self.task is not None:
            if self._scanning_cache:
                # 已经在扫了：把旧结果清掉、保持扫描态就行，别让用户以为没反应
                self._pools.pop("cache", None)
                self.songs = []
                self._fill_result_table()
                self.status_label.setText("正在扫描本地缓存…")
                self._update_empty_hint()
                self._update_download_button()
                return
            self.status_label.setText("上一个任务还没结束，完成后自动扫描缓存")
            self._pending_cache_scan = True
            # 音源已经切到缓存了，旧音源的结果不能留在表里冒充缓存
            self.songs = []
            self._fill_result_table()
            self._update_empty_hint()
            self._update_download_button()
            return

        idx = GUI_SOURCES.index("cache")
        if self.source_box.currentIndex() != idx:
            self.source_box.blockSignals(True)
            self.source_box.setCurrentIndex(idx)
            self.source_box.blockSignals(False)
            self.settings.setValue("source", "cache")

        # 先把上一个音源的结果清干净，再进扫描态，避免旧结果和「扫描中」同屏
        self._pools.pop("cache", None)
        self.songs = []
        self._fill_result_table()
        self._scanning_cache = True
        self._cache_scan_failed = False
        self._update_empty_hint()
        self._update_download_button()

        self._set_busy(True, "扫描本地缓存…", lock_input=False)
        self.task = Task(self._scan_cache, wants_progress=True)
        self._keep_task(self.task)
        self.task.progress.connect(lambda msg: self.status_label.setText(msg))
        self.task.ok.connect(self._on_cache_loaded)
        self.task.fail.connect(self._on_cache_failed)
        self.task.finished.connect(lambda: self._set_busy(False, None))
        self.task.start()

    def _drain_pending(self) -> None:
        """扫描/搜索期间排队的请求，等任务槽空出来再执行。"""
        if self.task is not None:
            # 旧任务还在收尾，过一会儿再试，别硬抢任务槽
            QTimer.singleShot(40, self._drain_pending)
            return
        if self._pending_cache_scan:
            self._pending_cache_scan = False
            # 排队期间用户可能又切回别的音源了，只在还停在缓存视图时扫
            if self._current_source() == "cache":
                self.on_load_cache()
                return
        text = getattr(self, "_pending_query", "")
        if not text:
            return
        self._pending_query = ""
        if self._looks_like_link(text):
            self._resolve(text)
        else:
            self._search(text)

    def _on_cache_loaded(self, payload: tuple[str, list[Song]]) -> None:
        title, songs = payload
        trace("缓存", "列表就绪", "ok", detail={"count": len(songs)})
        self._scanning_cache = False
        # 刚扫过盘，之前那份「id → 缓存文件」的快照已经过期了；
        # 不置空的话，新缓存的歌播放时会按旧快照找不到文件，白走一趟网络
        self._cache_entries = None
        self._pools["cache"] = (list(songs), title, True)
        self._has_more = False
        self.btn_more.hide()
        # 扫描是异步的：用户可能已经切回别的音源了，这时别再把缓存列表顶上来
        QTimer.singleShot(0, self._drain_pending)
        if self._current_source() != "cache":
            return
        self._apply_view()
        # 静默重扫（自动刷新触发）不做淡入：列表频繁重建时动画只会闪
        if not self._auto_rescanning:
            self._fade_in(self.result_table)
        if songs:
            self.status_label.setText(
                f"已载入本地缓存 {len(songs)} 首，搜索框只会在缓存内筛选"
            )
        else:
            self.status_label.setText("本地缓存里没有可用的曲目")

    def _on_cache_failed(self, message: str) -> None:
        trace("缓存", "扫描失败", "fail", detail={"error": message[:80]})
        # 扫描失败后停掉自动刷新，否则缓存目录一有写入就重试，变成刷屏
        self._scanning_cache = False
        self._cache_scan_failed = True
        self._update_empty_hint()
        self._on_task_error(message)

    def _scan_cache(self, progress=None) -> tuple[str, list[Song]]:
        root = self.cache_dir
        if root is None or not Path(root).is_dir():
            root = cache_mod.default_cache_dir()
            self.cache_dir = root
        if root is None or not Path(root).is_dir():
            # 客户端目录没了也别报错，存档还在就能继续用
            archived = archive_mod.load() if self.settings.value(
                "keep_cache", False, type=bool
            ) else {}
            if archived:
                songs = [self._song_from_archive(i, item) for i, item in archived.items()]
                return (f"缓存存档（{len(songs)} 首，客户端目录未找到）", songs)
            raise RuntimeError(
                "没找到客户端缓存目录，请在「设置 → 缓存目录」里指定"
            )

        # 不完整也要列出来：客户端是边听边缓存，没听完的歌 zone 覆盖不满，
        # 以前一律过滤，表现就是「明明有缓存文件，列表只剩一首」。
        # 阈值只用来挡碎片文件，不用来挡没下完的歌。
        all_entries = [e for e in cache_mod.scan(root) if e.size > 100_000]
        # 按 mtime 降序遍历：同一首歌多档位时，「未识别曲目」等去重逻辑
        # 会取第一个遇到的条目，最近播过的档位排在前面正合适
        all_entries.sort(key=lambda e: e.mtime, reverse=True)
        entries = all_entries
        # 每首歌取最新的缓存文件时间，给排序按钮用（存档歌补上存档时间）
        sort_key: dict[int, float] = {}
        for e in entries:
            if e.mtime > sort_key.get(e.song_id, 0.0):
                sort_key[e.song_id] = e.mtime
        self._cache_partial = {e.song_id for e in entries if not e.complete}
        # 记录每个缓存条目的进度（covered, total, complete），用于显示状态
        self._cache_progress = {}
        for e in entries:
            covered, total = cache_mod.coverage(e)
            # 即使没有 idx 文件，也记录完成状态
            self._cache_progress[e.song_id] = (covered, total, e.complete)
        # 每次扫描都留一条记录：以后出现「有文件却不显示」时，翻日志就能看出
        # 是文件根本没被扫到，还是被哪一步过滤掉了
        try:
            raw_files = len([p for p in Path(root).rglob("*.uc") if p.is_file()])
        except OSError:
            raw_files = -1
        # 自动刷新每两秒扫一次。结果没变化就不写日志，否则 app.log 和开发者
        # 面板会被「缓存扫描」刷满，想找别的问题反而翻不到
        summary = (str(root), raw_files, len(entries), len(self._cache_partial))
        if summary != getattr(self, "_scan_log_sig", None):
            self._scan_log_sig = summary
            log.info(
                "缓存扫描 %s：.uc 文件 %s 个，解析 %d，完整 %d，未完成 %d",
                root,
                raw_files,
                len(entries),
                len(entries) - len(self._cache_partial),
                len(self._cache_partial),
            )
        ids = [e.song_id for e in entries]

        # 详情走内存缓存：自动刷新每几秒就可能重扫一次，全量重请求接口太浪费，
        # 歌多的时候还容易被限流。只补缺失的 id。
        details: dict[int, Song] = {}
        cache = self._detail_cache
        if len(cache) > 4000:
            cache.clear()
        missing = [sid for sid in ids if sid not in cache]
        for start in range(0, len(missing), 50):
            chunk = missing[start : start + 50]
            try:
                for song in self.backend.song_details(chunk):
                    cache[song.id] = song
            except Exception:  # noqa: BLE001
                continue
        for sid in ids:
            song = cache.get(sid)
            if song is not None:
                details[sid] = song

        # 客户端只保留很少的缓存，换歌就删上一首；扫到就顺手存一份，
        # 否则列表永远只剩当前在播的那一首。默认关闭，由「设置 → 缓存存档」开启。
        keep = self.settings.value("keep_cache", False, type=bool)
        index = archive_mod.load() if keep else {}
        if keep:
            # 只留完整的：半截缓存解出来也是半截，白占空间。
            # 已在存档里的也不全跳过——后来听到更高码率的版本要能替换
            pending = [
                e
                for e in entries
                if e.complete
                and (
                    e.song_id not in index
                    or (
                        archive_mod.path_of(index[e.song_id]) is not None
                        and index[e.song_id].get("rate", 0) < e.rate
                    )
                )
            ]
            for done, entry in enumerate(pending, 1):
                archive_mod.store(entry, details.get(entry.song_id), index)
                if progress and (done % 3 == 0 or done == len(pending)):
                    progress(f"整理缓存 {done}/{len(pending)}")
            if pending:
                archive_mod.save(index)
                archive_mod.prune()

        ordered: list[Song] = []
        seen: set[int] = set()
        for song_id, item in sorted(
            index.items(), key=lambda kv: kv[1].get("at", 0), reverse=True
        ):
            if archive_mod.path_of(item) is None:
                continue
            ordered.append(details.get(song_id) or self._song_from_archive(song_id, item))
            seen.add(song_id)
        for entry in entries:
            if entry.song_id in seen:
                continue
            seen.add(entry.song_id)      # 同一首歌可能有多个档位的 .uc，不记下来就会重复
            ordered.append(
                details.get(entry.song_id)
                or Song(entry.song_id, f"未识别曲目 {entry.song_id}", [], "")
            )

        if not ordered:
            return ("本地缓存", [])

        self._cache_rates = {
            song_id: (
                cache_mod.RATE_LABEL.get(item.get("rate", 0), f"{item.get('rate', 0)}k")
                if song_id in index
                else next(
                    (e.rate_label for e in entries if e.song_id == song_id), ""
                )
            )
            for song_id, item in index.items()
        }
        # 音质列显示「实际会播的那个文件」的档位：同一首歌同时有沉浸声和 128k 时，
        # 我们播的是能解码的那个，列表就不该标沉浸声
        playing_map = self._cache_map()
        for entry in entries:
            picked = playing_map.get(entry.song_id) or entry
            self._cache_rates.setdefault(entry.song_id, picked.rate_label)

        # 存档歌文件可能已不在客户端目录，用存档时间参与排序（与 mtime 同单位）
        for song_id, item in index.items():
            at = float(item.get("at") or 0)
            if at and at > sort_key.get(song_id, 0.0):
                sort_key[song_id] = at
        self._cache_sort_key = sort_key
        ordered = self._sorted_cache_songs(ordered)

        partial = len([s for s in ordered if s.id in self._cache_partial])
        # 数量由 _apply_view 统一追加「共 N 首」，这里只补充额外说明
        extras = []
        if keep and index:
            extras.append(f"已存档 {len(index)}")
        if partial:
            extras.append(f"{partial} 首未缓存完")
        title = "本地缓存" + (f" · {' · '.join(extras)}" if extras else "")
        return (title, ordered)

    def _song_from_archive(self, song_id: int, item: dict) -> Song:
        return Song(
            song_id,
            item.get("name") or f"未识别曲目 {song_id}",
            list(item.get("artists") or []),
            item.get("album") or "",
            int(item.get("duration_ms") or 0),
            0,
        )

    def _on_task_error(self, message: str) -> None:
        log.warning("任务失败：%s", message)
        trace("任务", "失败", "fail", detail={"error": message[:80]})
        if "缓存目录" in message:
            # 光在状态栏说一句没用，给个能点的入口
            self.status_label.setText(
                '没找到客户端缓存目录，'
                '<a href="cache" style="color:#e8554a;text-decoration:none">点此指定</a>'
            )
            return
        # 异常原文只进日志：状态栏给一句能看懂、能行动的话
        low = message.lower()
        if "timeout" in low or "timed out" in low or "超时" in message:
            text = "网络超时了，检查一下网络再试"
        elif "403" in message or "401" in message or "登录" in message:
            text = "登录状态可能失效了，重新扫码登录再试"
        elif any(k in message for k in ("502", "503", "504")) or "服务器" in message:
            text = "服务器暂时不可用，稍后再试"
        elif any(k in low for k in ("connection", "ssl", "proxy")) or "连接" in message:
            text = "连不上服务器，可能是网络或代理的问题"
        else:
            text = "这一步没有完成，详情记在日志里了"
        self.status_label.setText(text)

    def _keep_task(self, task) -> None:
        self._live_tasks.add(task)
        task.finished.connect(lambda: self._live_tasks.discard(task))

    def _set_busy(
        self, busy: bool, message: str | None = None, lock_input: bool = True
    ) -> None:
        """lock_input=False 用于后台维护类任务（扫缓存），别把搜索框一起锁了。

        缓存扫描是自动触发的、每几秒可能来一次，一锁输入框用户就粘贴不了链接，
        看起来像「按回车没反应」。
        """
        if lock_input:
            self.btn_search.setEnabled(not busy)
            self.input.setEnabled(not busy)
        if busy and message:
            self.status_label.setText(message)
        if not busy:
            self.task = None
            # 任务槽空了：排队中的搜索/缓存扫描在这里接上。
            # 只靠 _on_cache_loaded 触发的话，搜索结束后的排队请求永远等不到
            if self._pending_query or self._pending_cache_scan:
                QTimer.singleShot(0, self._drain_pending)

    # ---------------- 结果表 ----------------

    def _fill_result_table(self) -> None:
        table = self.result_table
        # 音质列：缓存视图常驻（空表也留着，否则列宽会跟着有没有数据来回跳），
        # 其它音源没有码率信息，就别占一列空的
        # 只看音源：缓存视图常驻（空表也留着，避免列宽跳动）；
        # 别用「有没有码率」判断，否则解析歌单时撞上缓存里的同 id 会串味
        # 紧凑模式下音质并入时长列，音质列一律隐藏；进度列仍只看音源
        compact = self._compact_mode
        is_cache = self._current_source() == "cache"
        is_local = self._current_source() == "local"
        show_quality = is_cache and not compact
        show_size = is_local and not compact
        table.setColumnHidden(5, not (show_quality or show_size))
        table.setColumnHidden(6, not is_cache)
        # 本地音乐没有勾选/批量下载，勾选列直接收掉，曲名从最左边开始
        table.setColumnHidden(0, is_local)
        btn_sort = getattr(self, "btn_sort", None)
        if btn_sort is not None:
            btn_sort.setVisible(show_quality)  # 排序按钮同理
        if is_local:
            # 本地曲目用负数 id 和在线/缓存隔开，没必要去查下载索引
            store = None
        else:
            self._ensure_audio_store()
            store = self._audio_store
        table.blockSignals(True)
        table.setRowCount(len(self.songs))
        for row, song in enumerate(self.songs):
            check = QTableWidgetItem()
            check.setFlags(Qt.ItemIsUserCheckable | Qt.ItemIsEnabled | Qt.ItemIsSelectable)
            check.setCheckState(Qt.Checked)
            table.setItem(row, 0, check)

            # 已落盘的加个 ✓：搜索时一眼能看出哪些不用再下
            done_before = store is not None and store.done(song.id)
            name = QTableWidgetItem(f"\u2713 {song.name}" if done_before else song.name)
            name.setToolTip(
                f"{song.name}\n{song.artist_text} · {song.album}\nid {song.id}"
                + ("\n已下载" if done_before else "")
            )
            if done_before:
                name.setForeground(QColor("#7fbf9a"))
            elif song.id in self._cache_partial:
                # 缓存没下完：还能看到，但别让用户以为能整首导出
                name.setToolTip(name.toolTip() + "\n缓存未下完，导出可能只有片段")
                name.setForeground(QColor("#c9a86a"))
            table.setItem(row, 1, name)

            artist = QTableWidgetItem(song.artist_text)
            artist.setForeground(QColor("#8fb8d8"))
            artist.setToolTip(song.artist_text)
            table.setItem(row, 2, artist)

            album = QTableWidgetItem(song.album)
            album.setForeground(QColor(MUTED))
            album.setToolTip(song.album)
            table.setItem(row, 3, album)

            # 音质单列：缓存视图是码率；本地视图这一列改成文件大小
            rate_text = self._cache_rates.get(song.id, "")
            size_text = ""
            if is_local:
                local_path = self._local_paths.get(song.id)
                try:
                    size_text = _fmt_size(local_path.stat().st_size) if local_path else ""
                except OSError:
                    size_text = ""
            cell_text = size_text if is_local else rate_text
            quality = QTableWidgetItem(cell_text)
            quality.setForeground(QColor(MUTED))
            quality.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
            if is_local:
                quality.setToolTip(f"文件大小 {size_text}" if size_text else "")
            else:
                quality.setToolTip(f"缓存音质 {rate_text}" if rate_text else "")
            table.setItem(row, 5, quality)

            # 时长列：紧凑模式下缓存视图把音质并进来（完整模式另有独立列）。
            # 本地视图不并：88px 放不下「4:18 · 4.5 MB」，会截成半截
            if compact and is_cache and rate_text:
                duration = QTableWidgetItem(f"{song.duration_text} · {rate_text}")
                duration.setToolTip(f"缓存音质 {rate_text}")
            else:
                duration = QTableWidgetItem(song.duration_text)
            duration.setForeground(QColor(MUTED))
            duration.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
            table.setItem(row, 4, duration)

            # 进度列：缓存视图显示完成百分比，其它视图留空
            progress = QTableWidgetItem()
            progress.setTextAlignment(Qt.AlignCenter)
            if self._current_source() == "cache":
                if done_before:
                    # 已导出：导出走的是联网补齐，不会回写客户端那份 .uc，
                    # 再显示 61%/16% 会和左边的 ✓ 矛盾（用户以为导出没完成）
                    progress.setText("已导出")
                    progress.setForeground(QColor("#4caf50"))
                    progress.setToolTip(
                        "已导出到下载目录，无需再关心客户端缓存进度"
                    )
                elif song.id in self._cache_progress:
                    covered, total, complete = self._cache_progress[song.id]
                    if total > 0:
                        # 有 idx 文件，显示百分比
                        pct = covered / total * 100
                        progress.setText(f"{pct:.0f}%")
                        # 颜色：完成=绿色，进行中=蓝色，未开始=灰色
                        if pct >= 98:
                            progress.setForeground(QColor("#4caf50"))
                        elif pct > 0:
                            progress.setForeground(QColor("#2196f3"))
                        else:
                            progress.setForeground(QColor(MUTED))
                    else:
                        # 没有 idx 文件，根据 complete 状态显示
                        if complete:
                            progress.setText("完成")
                            progress.setForeground(QColor("#4caf50"))
                        else:
                            progress.setText("未完成")
                            progress.setForeground(QColor("#ff9800"))
                else:
                    # 没有缓存条目
                    progress.setText("-")
                    progress.setForeground(QColor(MUTED))
            table.setItem(row, 6, progress)

            if song.id == self._playing_id:
                for col in range(7):
                    cell = table.item(row, col)
                    if cell is not None:
                        cell.setBackground(QColor("#2c2c36"))
                name.setForeground(QColor("#ffffff"))
                bold = name.font()
                bold.setBold(True)
                name.setFont(bold)
        table.blockSignals(False)
        # 表格内容变了，空状态提示也要跟着收/放，否则会压在行上面
        if hasattr(self, "empty_hint"):
            self._update_empty_hint()

    def _set_all(self, checked: bool) -> None:
        self.result_table.blockSignals(True)
        state = Qt.Checked if checked else Qt.Unchecked
        for row in range(self.result_table.rowCount()):
            item = self.result_table.item(row, 0)
            if item:
                item.setCheckState(state)
        self.result_table.blockSignals(False)
        self._update_download_button()

    def _selected_songs(self) -> list[Song]:
        picked: list[Song] = []
        for row, song in enumerate(self.songs):
            item = self.result_table.item(row, 0)
            if item and item.checkState() == Qt.Checked:
                picked.append(song)
        return picked

    def _verb(self) -> str:
        """缓存视图其实是把本地 .uc 解密复制出来，全程不联网，叫「导出」更准确。"""
        return "导出" if self._current_source() == "cache" else "下载"

    def _update_download_button(self, *_args) -> None:
        # 本地音乐没有下载动作，主按钮整只收起来（下载中的批次仍可在别的音源里取消）
        if self._is_local_view():
            self.btn_download.hide()
            return
        self.btn_download.show()
        if self.batch is not None:
            return
        # 暂停后主按钮接着下：以前这里会变回「下载选中」，点下去把整批
        # （含已下完的）重新排一遍，真正的续传藏在右键菜单里
        rest = self._resume_rest() if self._paused else []
        if rest:
            # 缓存视图下这批是「导出」，继续时文案也要跟着走
            verb = "导出" if self._current_source() == "cache" else "下载"
            text = f"继续 ({len(rest)})" if self._mini else f"继续{verb} ({len(rest)})"
            self.btn_download.setText(text)
            self.btn_download.setMinimumWidth(84 if self._mini else 126)
            self.btn_download.setIcon(icons.icon("play", "#ffffff", 18))
            self.btn_download.setIconSize(QSize(16, 16))
            self.btn_download.setEnabled(True)
            return
        count = len(self._selected_songs())
        # 紧凑模式一行要塞下两个选择器，文案缩到「导出 (n)」
        verb = self._verb() if self._mini else f"{self._verb()}选中"
        self.btn_download.setText(f"{verb} ({count})" if count else verb)
        self.btn_download.setMinimumWidth(84 if self._mini else 126)
        self.btn_download.setIcon(icons.icon("download", "#ffffff", 18))
        self.btn_download.setIconSize(QSize(16, 16))
        self.btn_download.setEnabled(count > 0)

    def _download_single(self, row: int) -> None:
        """只勾选并下载指定行。"""
        self.result_table.blockSignals(True)
        for r in range(self.result_table.rowCount()):
            item = self.result_table.item(r, 0)
            if item:
                item.setCheckState(Qt.Checked if r == row else Qt.Unchecked)
        self.result_table.blockSignals(False)
        self._update_download_button()
        self.on_download()

    def _build_context_menu(self, song: Song) -> QMenu:
        if self._is_local_view():
            return self._build_local_menu(song)
        menu = QMenu(self)
        picked = len(self._selected_songs())
        idle = self.batch is None

        for text, key, enabled in (
            ("播放", "play", True),
            ("仅播放此曲", "play_one", True),
            ("歌曲详情…", "detail", True),
        ):
            action = menu.addAction(text)
            action.setData(key)
            action.setEnabled(enabled)

        # 「停止播放」不放这儿：右键某一首时它看起来像是「停这一首」，
        # 实际停的是全局播放。播放条上已经有独立的停止按钮了。
        menu.addSeparator()
        for text, key, enabled in (
            (f"{self._verb()}选中（{picked} 首）", "download", picked > 0 and idle),
            (f"仅{self._verb()}此曲", "one", idle),
        ):
            action = menu.addAction(text)
            action.setData(key)
            action.setEnabled(enabled)

        menu.addSeparator()
        target = self._song_path(song)
        has_file = target is not None
        # 只有客户端原始 .uc 时没有可「显示」的音频文件，只能开缓存目录并
        # 选中那个哈希文件；有成品文件则用资源管理器的标准说法
        is_raw_cache = has_file and target.suffix.lower() == ".uc"
        act_reveal = menu.addAction(
            "打开缓存目录" if is_raw_cache else "在文件夹中显示"
        )
        act_reveal.setData("reveal")
        act_reveal.setEnabled(has_file)
        menu.addSeparator()
        for text, key in (
            ("复制歌曲链接", "copy_link"),
            ("复制「歌名 - 歌手」", "copy_text"),
            ("复制歌曲 ID", "copy_id"),
        ):
            menu.addAction(text).setData(key)

        menu.addSeparator()
        menu.addAction("全选").setData("all")
        menu.addAction("取消全选").setData("none")
        menu.addAction("清空当前结果").setData("clear")
        menu.addSeparator()
        menu.addAction("在浏览器打开").setData("open")
        return menu

    def _build_local_menu(self, song: Song) -> QMenu:
        """本地音乐没有下载/链接/ID 这些在线概念，只留播放和文件操作。"""
        menu = QMenu(self)
        menu.addAction("播放").setData("play")
        menu.addAction("仅播放此曲").setData("play_one")
        menu.addSeparator()
        act_reveal = menu.addAction("在文件夹中显示")
        act_reveal.setData("reveal")
        act_reveal.setEnabled(bool(self._song_path(song)))
        menu.addAction("复制「歌名 - 歌手」").setData("copy_text")
        act_path = menu.addAction("复制文件路径")
        act_path.setData("copy_path")
        act_path.setEnabled(bool(self._song_path(song)))
        menu.addSeparator()
        menu.addAction("清空当前结果").setData("clear")
        return menu

    def _show_context_menu(self, pos) -> None:
        index = self.result_table.indexAt(pos)
        if not index.isValid():
            return
        row = index.row()
        if not (0 <= row < len(self.songs)):
            return
        song = self.songs[row]

        menu = self._build_context_menu(song)
        chosen = menu.exec_(self.result_table.viewport().mapToGlobal(pos))
        if chosen is None:
            return

        key = chosen.data()
        if key == "detail":
            self._show_song_details(song)
        elif key == "play":
            self._play_from_list(self.songs, row)
        elif key == "play_one":
            self._play_from_list([song], 0)
        elif key == "download":
            self.on_download()
        elif key == "one":
            self._download_single(row)
        elif key == "reveal":
            self._reveal_song(song)
        elif key == "copy_link":
            QApplication.clipboard().setText(f"https://music.163.com/song?id={song.id}")
            self.status_label.setText("已复制歌曲链接")
        elif key == "copy_text":
            QApplication.clipboard().setText(f"{song.name} - {song.artist_text}")
            self.status_label.setText("已复制歌名与歌手")
        elif key == "copy_path":
            path = self._song_path(song)
            if path is not None:
                QApplication.clipboard().setText(str(path))
                self.status_label.setText("已复制文件路径")
        elif key == "copy_id":
            QApplication.clipboard().setText(str(song.id))
            self.status_label.setText(f"已复制 ID {song.id}")
        elif key == "all":
            self._set_all(True)
        elif key == "none":
            self._set_all(False)
        elif key == "clear":
            self._clear_current()
        elif key == "open":
            QDesktopServices.openUrl(
                QUrl(f"https://music.163.com/song?id={song.id}")
            )

    # ---------------- 下载 ----------------

    def on_download(self) -> None:
        if self.batch is not None:
            # 下载中：主按钮原地变「取消」
            self.batch.cancel()
            self.btn_download.setEnabled(False)
            self.status_label.setText("正在取消…")
            return
        if self._paused and self._resume_rest():
            # 暂停态下按钮已是「继续下载」，走续传而不是重新排整批
            self._resume_batch()
            return
        songs = self._selected_songs()
        if not songs:
            return
        self._start_batch(songs)

    def _has_disk_space(self, songs: list[Song]) -> bool:
        """粗估一下够不够放，不够就别开始，免得每首都失败一遍。"""
        probe = self.out_dir
        while not probe.exists() and probe != probe.parent:
            probe = probe.parent
        try:
            free = shutil.disk_usage(probe).free
        except OSError:
            return True
        # 按当前音质估单曲体积：以前统一按 12 MB，无损实际 30-50 MB，
        # 估少一半会「检查通过但下到一半失败」，还不如按档位分开算
        per_song = {
            "standard": 8,
            "exhigh": 16,
            "lossless": 38,
            "hires": 60,
            "jyeffect": 66,      # 实测 2.6 Mbps / 3 分半的歌 65 MB 左右
            "dolby": 22,         # av3a 832k，约 20 MB
            "sky": 66,
            "jymaster": 110,     # 4.4 Mbps，同样时长 108 MB
        }.get(self.level_box.currentData() or "", 16)
        need = len(songs) * per_song * 1024 * 1024 + 256 * 1024 * 1024
        if free >= need:
            return True
        MessageDialog.info(
            self,
            "空间不够",
            f"目标盘剩余 {free / 1073741824:.1f} GB，按当前音质"
            f"（每首约 {per_song} MB）大约需要 {need / 1073741824:.1f} GB。\n"
            "请清理空间或换个保存目录。",
            tone="warn",
        )
        self.status_label.setText("空间不足，已取消下载")
        return False

    def _start_batch(self, songs: list[Song]) -> None:
        # 模拟数据只在界面上存在：真去下载/导出只会拿一堆「失败」，先拦住
        mock = getattr(self, "_mock", None)
        if mock is not None and mock.covers(songs):
            self.status_label.setText("当前是模拟数据，不能真的下载/导出；先执行「模拟数据 清除」")
            return
        if not self._has_disk_space(songs):
            return
        source = self.source_box.currentData()
        log.info(
            "开始下载 %d 首：音源=%s 音质=%s 转码=%s 目录=%s",
            len(songs), source, self.level_box.currentData(), self.to_mp3, self.out_dir,
        )
        # 音源决定身份：web 用网页 UA，其余用客户端 UA
        self.backend = LocalBackend(
            cookie=auth.load_cookie(), client_mode=(source != "web")
        )

        self.out_dir.mkdir(parents=True, exist_ok=True)
        self.store = Store(self.out_dir / ".ncm-index.db")
        self.downloader = Downloader(
            backend=self.backend,
            store=self.store,
            out_dir=self.out_dir,
            template=build_template(self.name_pattern, self.folder_pattern),
            level=self.level_box.currentData(),
            workers=self.workers,
            source=source,
            to_mp3=self.to_mp3,
            cache_dir=self.cache_dir,
            partial_fallback=bool(
                self.settings.value("partial_fallback", True, type=bool)
            ),
        )

        # 半截缓存要么联网补齐、要么跳过，先说清楚，免得用户以为歌被吞了
        partial_count = sum(1 for song in songs if song.id in self._cache_partial)
        if partial_count:
            if self.settings.value("partial_fallback", True, type=bool):
                self.status_label.setText(
                    f"{partial_count} 首缓存未下完，正在联网补齐完整版"
                )
            else:
                self.status_label.setText(
                    f"{partial_count} 首缓存未下完，将按设置跳过"
                )

        trace("下载", "批次开始", "run",
              detail={"count": len(songs), "source": source,
                      "level": self.level_box.currentData(), "workers": self.workers})
        self._prepare_queue(songs)
        self._batch_songs = list(songs)
        self._done_ids = set()
        self._paused = False
        self._dl_progress = {}
        self._dl_totals = {}
        self._dl_sample = None
        self.batch = BatchTask(self.downloader, songs)
        self.batch.on_start_song.connect(self._on_song_start)
        self.batch.on_progress_song.connect(self._on_song_progress)
        self.batch.on_result.connect(self._on_song_result)
        self.batch.finished_all.connect(self._on_batch_done)
        self.batch.fail.connect(self._on_task_error)
        self.batch.start()

        self.btn_download.setText("取消")
        self.btn_download.setIcon(icons.icon("x", "#ffffff", 18))
        self.btn_download.setIconSize(QSize(13, 13))
        self.btn_download.setEnabled(True)
        self.status_label.setText(f"开始下载 {len(songs)} 首…")

    def _show_queue_menu(self, pos) -> None:
        """队列右键：定位文件、重试、清空。"""
        index = self.queue_table.indexAt(pos)
        row = index.row() if index.isValid() else -1
        path = self._row_paths.get(row)

        menu = QMenu(self)
        act_play = menu.addAction("播放")
        act_play.setEnabled(bool(path and path.exists() and 0 <= row < len(self._queue_songs)))
        menu.addSeparator()
        act_reveal = menu.addAction("在文件夹中显示")
        act_reveal.setEnabled(bool(path and path.exists()))
        act_copy = menu.addAction("复制文件路径")
        act_copy.setEnabled(bool(path))
        menu.addSeparator()
        act_cancel_one = menu.addAction("取消这首")
        # 只对还没结束的行可用：已完成/已跳过的再点一次没有任何反馈，
        # 用户会以为按钮坏了
        status_item = (
            self.queue_table.item(row, 1) if 0 <= row < self.queue_table.rowCount() else None
        )
        pending = status_item is not None and status_item.text() in ("等待", "解析")
        act_cancel_one.setEnabled(self.batch is not None and pending)
        act_retry = menu.addAction(f"重试失败（{len(self._failed)}）")
        act_retry.setEnabled(bool(self._failed) and self.batch is None)
        menu.addSeparator()
        rest = self._resume_rest()
        act_pause = menu.addAction("暂停整批")
        act_pause.setEnabled(self.batch is not None)
        act_resume = menu.addAction(f"继续剩余（{len(rest)} 首）")
        act_resume.setEnabled(self.batch is None and bool(rest))
        menu.addSeparator()
        act_clear = menu.addAction("清空队列")
        act_clear.setEnabled(self.batch is None)

        chosen = menu.exec_(self.queue_table.viewport().mapToGlobal(pos))
        if chosen is None:
            return
        if chosen is act_play and path and 0 <= row < len(self._queue_songs):
            self.playlist = list(self._queue_songs)
            self.play_index = row
            self.player.play_local(self._queue_songs[row], path)
        elif chosen is act_reveal and path:
            try:
                subprocess.Popen(["explorer", "/select,", str(path)])
            except OSError:
                QDesktopServices.openUrl(QUrl.fromLocalFile(str(path.parent)))
        elif chosen is act_copy and path:
            QApplication.clipboard().setText(str(path))
            self.status_label.setText("已复制文件路径")
        elif chosen is act_cancel_one and 0 <= row < len(self._queue_songs):
            song = self._queue_songs[row]
            self.downloader.cancel_song(song.id)
            self.status_label.setText(f"已请求取消「{song.name}」，其余继续")
        elif chosen is act_retry:
            self._retry_failed()
        elif chosen is act_pause:
            self._pause_batch()
        elif chosen is act_resume:
            self._resume_batch()
        elif chosen is act_clear:
            self._clear_queue()

    def _clear_queue(self) -> None:
        if self.batch is not None:
            self.status_label.setText("正在下载，队列暂时不能清空")
            return
        self.queue_table.setRowCount(0)
        self.queue_rows.clear()
        self.bars.clear()
        self._failed = []
        # 清空队列等于放弃这批的续传资格，否则主按钮会一直挂着「继续下载」
        self._paused = False
        self._batch_songs = []
        self._done_ids.clear()
        self.queue_info.setText("下载队列")
        self.summary_label.setText("")
        self.status_label.setText("已清空下载队列")
        # 紧凑模式的停靠条/折叠标题是独立渲染的，不跟着归零就会一直挂
        # 着上一批的「6/6 · 100%」
        self._batch_total = 0
        self._batch_done = 0
        self._dl_progress = {}
        self._dl_totals = {}
        self._close_queue_sheet()
        self._update_mini_queue(force=True)
        self._apply_queue_layout()
        self._update_download_button()

    def _close_queue_sheet(self) -> None:
        """队列清空后把浮层收起：留一个空面板在屏幕上没有意义。"""
        if self.queue_sheet.isVisible():
            self.queue_sheet.hide()
        self.queue_dock.set_open(False)

    def _resume_rest(self) -> list[Song]:
        """这批里还没跑完的曲目（取消掉的多半是没来得及开始的）。"""
        done = set(self._done_ids)
        return [song for song in self._batch_songs if song.id not in done]

    def _pause_batch(self) -> None:
        if self.batch is None:
            return
        self._paused = True
        self.batch.cancel()
        self.btn_download.setEnabled(False)
        self.status_label.setText("正在暂停…")

    def _resume_batch(self) -> None:
        if self.batch is not None:
            return
        rest = self._resume_rest()
        if not rest:
            self.status_label.setText("没有待继续的曲目")
            return
        self.status_label.setText(f"继续下载剩余 {len(rest)} 首…")
        self._start_batch(rest)

    def _retry_failed(self) -> None:
        if not self._failed or self.batch is not None:
            return
        songs = list(self._failed)
        self._failed = []
        self.status_label.setText(f"重试 {len(songs)} 首…")
        self._start_batch(songs)

    def _close_pending_rows(self, text: str) -> int:
        """把队列里还挂着「等待」的行改成给定状态，返回改了多少行。"""
        changed = 0
        color = QColor(MUTED)
        for row in range(self.queue_table.rowCount()):
            item = self.queue_table.item(row, 1)
            if item is None or item.text() != "等待":
                continue
            item.setText(text)
            item.setForeground(color)
            holder = self.queue_table.cellWidget(row, 2)
            bar = holder.findChild(QProgressBar) if holder is not None else None
            if bar is not None:
                # 等待时是无限滚动的忙碌条，收尾后要停成空条
                bar.setRange(0, 1000)
                bar.setValue(0)
            changed += 1
        return changed

    def _prepare_queue(self, songs: list[Song]) -> None:
        table = self.queue_table
        table.setRowCount(0)
        self.queue_rows.clear()
        self.bars.clear()
        self._row_paths.clear()
        self._queue_songs = list(songs)
        self._batch_done = 0
        self._batch_total = len(songs)
        self._failed = []
        table.setRowCount(len(songs))

        for row, song in enumerate(songs):
            self.queue_rows[song.id] = row

            name = QTableWidgetItem(song.name)
            name.setToolTip(f"{song.name} - {song.artist_text}")
            table.setItem(row, 0, name)

            status = QTableWidgetItem("等待")
            status.setForeground(QColor(MUTED))
            # 紧凑卡里状态贴右边缘，标准表格里跟在进度条后面左对齐
            status.setTextAlignment(
                (Qt.AlignRight if self._mini else Qt.AlignLeft) | Qt.AlignVCenter
            )
            table.setItem(row, 1, status)

            bar = QProgressBar()
            # 等待中的行是空条，不要跑马灯：一排红色滑块看着像同时在下载
            bar.setRange(0, 1000)
            bar.setValue(0)
            bar.setTextVisible(False)
            bar.setFixedHeight(6)
            holder = QWidget()
            # 不加这行会继承 QWidget 的实色底，在行里糊出一块深色矩形
            holder.setObjectName("barHolder")
            holder_layout = QHBoxLayout(holder)
            holder_layout.setContentsMargins(10, 0, 10, 0)
            holder_layout.addWidget(bar)
            table.setCellWidget(row, 2, holder)
            self.bars[song.id] = bar

            size = QTableWidgetItem("")
            size.setForeground(QColor(MUTED))
            size.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
            table.setItem(row, 3, size)

        self.queue_info.setText(f"下载队列 · {len(songs)} 首")
        self.summary_label.setText("")
        self._cache_missing = []
        # 有任务了：从「空态一行」展开回正常高度
        self._apply_queue_layout()
        # 开始下载时把折叠面板拉开，别让用户以为没在动
        if self._mini and self._mini_queue_mode == "panel" and not self._mini_queue_open:
            self._mini_queue_open = True
            self._apply_mini_queue_collapse()
        self._update_mini_queue(force=True)

    def _row_of(self, song_id: int) -> int | None:
        return self.queue_rows.get(song_id)

    def _on_song_start(self, song: Song) -> None:
        self._update_mini_queue()
        row = self._row_of(song.id)
        if row is None:
            return
        item = self.queue_table.item(row, 1)
        if item:
            item.setText("解析")
            item.setForeground(QColor(MUTED))

    def _on_song_progress(self, song_id: int, done: int, total: int) -> None:
        bar = self.bars.get(song_id)
        if bar is None:
            return
        if total:
            bar.setRange(0, total)
            bar.setValue(done)
            self._dl_progress[song_id] = done
            self._dl_totals[song_id] = total
            self._update_speed_text()
        else:
            bar.setRange(0, 0)
        self._update_mini_queue()

    def _update_speed_text(self) -> None:
        """按 0.8 秒采样算总速度和剩余时间；只改状态栏，不碰表格。"""
        now = time.monotonic()
        moved = sum(self._dl_progress.values())
        if self._dl_sample is None:
            self._dl_sample = (now, moved)
            return
        t0, m0 = self._dl_sample
        span = now - t0
        if span < 0.8:
            return
        speed = max(0.0, (moved - m0) / span)
        self._dl_sample = (now, moved)
        if not self._batch_total:
            return
        if speed >= 1048576:
            text = f"下载中 {self._batch_done}/{self._batch_total} · {speed / 1048576:.1f} MB/s"
        elif speed >= 1024:
            text = f"下载中 {self._batch_done}/{self._batch_total} · {speed / 1024:.0f} KB/s"
        else:
            text = f"下载中 {self._batch_done}/{self._batch_total}"
        remain = max(0, sum(self._dl_totals.values()) - moved)
        if speed > 0 and remain:
            sec = int(remain / speed)
            text += f" · 剩 {sec // 60}:{sec % 60:02d}"
        self.status_label.setText(text)

    def _on_song_result(self, res: TaskResult) -> None:
        self._batch_done += 1
        # 记下已经处理完的，暂停后「继续」只补没跑完的那些；
        # 被取消的多半是还没轮到，不能算完成，否则继续时会漏掉
        if res.status != CANCELLED:
            self._done_ids.add(res.song.id)
        if self._batch_total:
            self.status_label.setText(
                f"下载中 {self._batch_done}/{self._batch_total} · {res.song.name}"
            )
        row = self._row_of(res.song.id)
        if row is None:
            return
        status = self.queue_table.item(row, 1)
        if status:
            text = STATUS_TEXT[res.status]
            tip = res.message or ""
            if res.status == CACHE_MISS:
                # 「无缓存」太笼统：一种是根本没有，一种是只写了一半，解法不一样
                if "未下完" in tip:
                    text = "缓存不完整"
                    tip = "客户端只写了半截缓存。底部「联网下载补齐」可以取完整版。"
                else:
                    text = "缓存没有"
                    tip = "客户端缓存里没有这首歌，可能没在客户端播放过。底部「联网下载补齐」可以联网取。"
            status.setText(text)
            status.setForeground(QColor(STATUS_COLOR.get(res.status, MUTED)))
            if tip:
                status.setToolTip(tip)
        self._update_mini_queue(force=True)

        bar = self.bars.get(res.song.id)
        if bar is not None:
            bar.setRange(0, 1000)
            if res.status == OK:
                bar.setValue(1000)
                bar.setStyleSheet(_bar_qss("#4caf7d"))
            elif res.status == TRIAL:
                # 只拿到片段，进度条故意不走满
                bar.setValue(300)
                bar.setStyleSheet(_bar_qss(STATUS_COLOR[TRIAL]))
            elif res.status in (NO_COPYRIGHT, FAILED):
                bar.setValue(1000)
                bar.setStyleSheet(_bar_qss(STATUS_COLOR[res.status]))
            else:
                bar.setValue(1000)
                bar.setStyleSheet(_bar_qss(MUTED))

        size = self.queue_table.item(row, 3)
        if res.path and res.path.exists():
            self._row_paths[row] = res.path
            if size:
                size.setText(_fmt_size(res.path.stat().st_size))

    @staticmethod
    def _failure_hint(failed: list) -> str:
        """把失败原因归个类，别让用户对着一堆「失败」自己猜。"""
        if not failed:
            return ""
        buckets: Counter[str] = Counter()
        for res in failed:
            text = (res.message or "").lower()
            if any(k in text for k in ("播放地址", "试听", "vip", "会员", "无版权")):
                buckets["需会员或已下架"] += 1
            elif any(k in text for k in ("空间", "no space")):
                buckets["磁盘空间不足"] += 1
            elif any(k in text for k in ("超时", "timeout", "connection", "网络", "中断")):
                buckets["网络问题"] += 1
            elif "缓存未下完" in text:
                buckets["缓存未下完"] += 1
            elif "不完整" in text:
                buckets["下载不完整"] += 1
            else:
                buckets["其它原因"] += 1
        detail = "、".join(f"{name} {n}" for name, n in buckets.most_common())
        return f"失败原因：{detail}"

    def _on_batch_done(self, results: list[TaskResult]) -> None:
        cancelled = sum(1 for r in results if r.status == CANCELLED)
        self._dl_progress = {}
        self._dl_totals = {}
        self._dl_sample = None
        trace("下载", "批次结束", "ok",
              detail={"total": len(results), "cancelled": cancelled,
                      "failed": sum(1 for r in results if r.status == FAILED)})
        self.batch = None
        if self.store:
            self.store.close()
            self.store = None
        self.btn_download.setEnabled(True)
        self._update_download_button()

        # 记下失败项，可通过汇总里的「失败 N」重试
        self._failed = [r.song for r in results if r.status == FAILED]
        # 因缓存没下完被跳过的：开关补上后可以一键补回，单独记一份
        self._partial_skipped = [
            r.song
            for r in results
            if r.status == CACHE_MISS and "缓存未下完" in (r.message or "")
        ]

        # 取消/暂停时，还在排队（甚至正在跑）的曲目不会有结果回调：把还写着
        # 「等待」的行收个尾，否则队列永远停在等待，看着像还在下
        pending = self._close_pending_rows("已暂停" if self._paused else "已取消")
        if pending and not self._paused:
            cancelled += pending

        stats = Counter(r.status for r in results)
        total_bytes = sum(
            r.path.stat().st_size
            for r in results
            if r.ok and r.path and r.path.exists()
        )
        done_n = stats.get(OK, 0)
        parts = [
            f'<a href="open" style="color:#4caf7d;text-decoration:none">完成 {done_n}</a>',
            f"跳过 {stats.get(SKIPPED, 0)}",
        ]
        if stats.get(NO_COPYRIGHT):
            parts.append(f"无版权 {stats[NO_COPYRIGHT]}")
        if stats.get(TRIAL):
            parts.append(f"试听 {stats[TRIAL]}")
        if stats.get(FAILED):
            # 紧凑模式一行放不下提示语，只留可点的「失败 N」
            tail = "" if self._mini else "，点此重试"
            parts.append(
                f'<a href="retry" style="color:#e8554a;text-decoration:none">'
                f"失败 {stats[FAILED]}{tail}</a>"
            )
        if cancelled:
            parts.append(f"取消 {cancelled}")

        size_text = (
            f" · {total_bytes / 1048576:.1f} MB"
            if total_bytes and not self._mini
            else ""
        )
        self.summary_label.setText(" · ".join(parts) + size_text)
        self._fade_in(self.summary_label, duration=220, start=0.3)

        # 缓存没拿到 / 只拿到半截：状态栏给一句能照着做的提示，点一下就能联网补齐
        cache_miss = [r for r in results if r.status == CACHE_MISS]
        self._cache_missing = [r.song for r in cache_miss]
        cache_link = ""
        if cache_miss:
            partial_n = sum(1 for r in cache_miss if "缓存未下完" in (r.message or ""))
            plain_n = len(cache_miss) - partial_n
            if partial_n == 0:
                core = f"{len(cache_miss)} 首缓存没有"
            elif plain_n == 0:
                core = f"{len(cache_miss)} 首缓存不完整"
            else:
                core = f"{len(cache_miss)} 首缓存不完整或没有缓存"
            tail = " · 联网补齐" if self._mini else "，切换联网下载补齐"
            cache_link = (
                f'<a href="netdl" style="color:#d9a13b;text-decoration:none">'
                f"{core}{tail}</a>"
            )

        failed = [r for r in results if r.status == FAILED]
        reason = self._failure_hint(failed)
        if self._paused:
            left = len(self._resume_rest())
            verb = "导出" if self._current_source() == "cache" else "下载"
            self.status_label.setText(
                f"已暂停 · 剩 {left} 首未完成，点「继续{verb}」接着下"
            )
        else:
            text = f"本批 {len(results)} 首处理完毕" + (f"　{reason}" if reason else "")
            if cache_link:
                # 紧凑模式一行放不下两句，只留可点的缓存提示
                text = cache_link if self._mini else text + "　" + cache_link
            self.status_label.setText(text)
        self.queue_info.setText(f"下载队列 · 已完成 {len(results)} 首")
        # 全部跑完又没有失败：明细已经没什么可看的，卡片自动收成
        # 「N 首已完成 · 清空」；想看明细节点击顶栏还能展开
        if (
            self._mini
            and self._mini_queue_mode == "panel"
            and not self._failed
            and not self._paused
            and not cancelled
        ):
            self._mini_queue_open = False
            self._apply_mini_queue_collapse()
        self._update_mini_queue(force=True)

        log.info("批量完成：%s，共 %.1f MB", dict(stats), total_bytes / 1048576)
        # 增量更新结果表：只动本批成功的行，不重建表格（不丢勾选与滚动位置）。
        # 之前不刷新，✓ 和「已导出」要等下一次自动重扫才出现
        if self._current_source() == "cache":
            for res in results:
                if res.status not in (OK, SKIPPED):
                    continue
                row = next(
                    (i for i, s in enumerate(self.songs) if s.id == res.song.id), -1
                )
                if row < 0:
                    continue
                name_item = self.result_table.item(row, 1)
                if name_item is not None and not name_item.text().startswith("\u2713 "):
                    name_item.setText(f"\u2713 {name_item.text()}")
                    name_item.setForeground(QColor("#7fbf9a"))
                prog = self.result_table.item(row, 6)
                if prog is not None:
                    prog.setText("已导出")
                    prog.setForeground(QColor("#4caf50"))
                    prog.setToolTip("已导出到下载目录，无需再关心客户端缓存进度")
        # 窗口不在前台时闪一下任务栏，批量下歌切走了也知道结束
        if not self.isActiveWindow():
            QApplication.alert(self, 3000)
            if getattr(self, "tray", None) is not None:
                self.tray.notify(
                    "下载完成",
                    f"完成 {done_n} 首 · 失败 {stats.get(FAILED, 0)} 首"
                    f" · 跳过 {stats.get(SKIPPED, 0)} 首",
                )
        for res in failed:
            log.warning(
                "下载失败 %s - %s：%s",
                res.song.name, res.song.artist_text, res.message or "无详细信息",
            )

    # ---------------- 其他 ----------------

    def _choose_dir(self) -> None:
        chosen = QFileDialog.getExistingDirectory(
            self, "选择保存目录", str(self.out_dir)
        )
        if chosen:
            self.out_dir = Path(chosen)
            self.settings.setValue("out_dir", str(self.out_dir))
    
    def _drop_account_state(self) -> None:
        """退出登录后清掉上一个账号留下的结果，避免看着还能下、点下去全失败。"""
        self._detail_cache.clear()
        self._pools.clear()
        self.songs = []
        self._list_cleared = False
        self._fill_result_table()
        self._update_empty_hint()
        self._update_download_button()
        self.status_label.setText("已退出登录")

    def _open_settings(self) -> None:
        dialog = SettingsDialog(
            self.settings,
            self.out_dir,
            self.cache_dir,
            self,
            busy=self.batch is not None,
        )
        accepted = dialog.exec_() == QDialog.Accepted
        # 登录状态和「保存」是两件事：扫码成功就已经写进配置了，
        # 用户点不点保存都该在状态栏立刻反映出来
        self._refresh_account_label()
        if dialog.logged_out:
            self._drop_account_state()
        if not accepted:
            if dialog.changed:
                self.status_label.setText("登录状态已更新")
                self._cache_entries = None  # 权限变了，缓存的可用性要重判
            return
        if accepted:
            self.workers = dialog.workers.value()
            self.to_mp3 = dialog.to_mp3.isChecked()
            self.name_pattern = dialog.name_box.currentData()
            self.folder_pattern = dialog.folder_box.currentData()
            partial_before = bool(
                self.settings.value("partial_fallback", True, type=bool)
            )
            partial_after = dialog.partial_fallback.isChecked()
            self.settings.setValue("partial_fallback", partial_after)
            partial_turned_on = partial_after and not partial_before
            if dialog.out_dir != self.out_dir:
                self.out_dir = dialog.out_dir
                # 索引是按目录存的，换了目录必须换库，否则「已下载」永远查的是老地方
                if self._audio_store is not None:
                    self._audio_store.close()
                    self._audio_store = None
            self.settings.setValue("workers", self.workers)
            self.settings.setValue("to_mp3", self.to_mp3)
            self.settings.setValue("name_pattern", self.name_pattern)
            self.settings.setValue("folder_pattern", self.folder_pattern)
            self.settings.setValue("out_dir", str(self.out_dir))
            keep_before = self.settings.value("keep_cache", False, type=bool)
            self.settings.setValue("startup_view", dialog.startup_view.currentData())
            self.settings.setValue("mini_queue", dialog.mini_queue.currentData())
            self.settings.setValue(
                "close_action", "tray" if dialog.close_tray.isChecked() else "quit"
            )
            if self._mini:
                # 形态换了立刻生效，不用退出紧凑模式
                self._apply_mini_queue()
            self.settings.setValue("keep_cache", dialog.keep_cache.isChecked())
            self.settings.setValue("compat_play", dialog.compat_play.isChecked())
            self.player.compat_play = dialog.compat_play.isChecked()
            if keep_before != dialog.keep_cache.isChecked() and self._current_source() == "cache":
                self.on_load_cache()  # 开关变了，列表内容也要跟着变
            if dialog.cache_dir != self.cache_dir:
                self.cache_dir = dialog.cache_dir
                # 换目录后旧的扫描结果作废，「容量/缓存」相关判断要重来
                self._cache_entries = None
                self._watch_cache_dir(self.cache_dir)
                if self.cache_dir is None:
                    self.status_label.setText("已清空缓存目录")
                elif cache_mod.looks_like_cache_dir(self.cache_dir):
                    self.status_label.setText(f"缓存目录已切到 {self.cache_dir}")
                else:
                    self.status_label.setText(
                        "缓存目录里没找到 .uc 文件，请确认是否选对"
                    )
            self.settings.setValue(
                "cache_dir", str(self.cache_dir) if self.cache_dir else ""
            )
            # 本地音乐目录：换了目录且正停在本地视图，立刻重扫
            local_before = self._local_dir
            self._local_dir = dialog.local_dir
            self.settings.setValue(
                "local_dir", str(self._local_dir) if self._local_dir else ""
            )
            if self._local_dir != local_before and self._is_local_view():
                self.on_load_local()
            # 设置里可能刚清空过搜索历史，回去要立刻反映出来
            self.input.set_history(self._load_history())
            if dialog.changed:
                self.backend = LocalBackend(cookie=auth.load_cookie())
                self._refresh_account_label()
                account = auth.saved_account()
                self.status_label.setText(
                    f"已登录 {account.nickname}（{account.vip_text}）"
                    if auth.load_cookie()
                    else "已退出登录，当前为匿名身份"
                )
            if partial_turned_on:
                self._offer_complete_partials()
            # 设置是模态的，面板要等它关掉再开，否则会压在后面看不见
            if getattr(dialog, "dev_requested", False):
                self.open_devtools()

    def _offer_complete_partials(self) -> None:
        """刚打开「联网补齐」，问一句要不要把上一批跳过的歌补回来。"""
        songs = list(getattr(self, "_partial_skipped", []))
        if not songs:
            return
        if self.batch is not None:
            self.status_label.setText(
                f"已开启联网补齐；上一批有 {len(songs)} 首未缓存完，重新导出即可"
            )
            return
        ok = MessageDialog.ask(
            self,
            "联网补齐",
            f"上一批有 {len(songs)} 首因为缓存没下完被跳过了。\n"
            "现在联网补齐这些歌吗？",
            yes="补齐",
        )
        if not ok:
            return
        self._partial_skipped = []
        self._start_batch(songs)

    def _refresh_progress_column(self) -> None:
        """定期刷新进度列，显示缓存写入进度。

        idx 的 JSON 字段是 size/zone（zone 是区间列表），没有 covered/total
        这样的直读字段；之前按后者取值永远取不到，进度列等于从没更新过。
        这里直接用 scan() 的结果——它解析 idx 时已经把 covered/declared/
        complete 都算好了，不再逐个重读 idx 文件。
        """
        if self._current_source() != "cache":
            return
        table = self.result_table
        if table.isColumnHidden(6):  # 进度列隐藏时不刷新
            return
        root = self.cache_dir
        if root is None or not Path(root).is_dir():
            return
        if not self._cache_progress:
            return

        # 同一首歌可能有多档位条目，取 idx 声明最全（覆盖最多）的那份
        best: dict[int, object] = {}
        for e in cache_mod.scan(root):
            cur = best.get(e.song_id)
            if cur is None or e.covered > cur.covered:
                best[e.song_id] = e

        for song_id, entry in best.items():
            if entry.declared > 0:
                self._cache_progress[song_id] = (
                    entry.covered, entry.declared, entry.complete
                )
            # declared == 0（没有可用 idx）时保持原值：既没有进度可读，
            # 也不能拿 .uc 文件大小冒充总长假装 100%

        # 更新进度列显示
        for row in range(table.rowCount()):
            item = table.item(row, 1)
            if not item:
                continue
            tooltip = item.toolTip()
            if not tooltip or "id " not in tooltip:
                continue
            try:
                song_id = int(tooltip.split("id ")[-1].split("\n")[0])
            except (ValueError, IndexError):
                continue
            if song_id not in self._cache_progress:
                continue
            # 已导出的行显示「已导出」，不要用缓存百分比覆盖回去
            row_song = self.songs[row] if 0 <= row < len(self.songs) else None
            if (
                row_song is not None
                and self._audio_store is not None
                and self._audio_store.done(row_song.id)
            ):
                continue
            covered, total, complete = self._cache_progress[song_id]
            progress = table.item(row, 6)
            if not progress:
                continue

            if total > 0:
                pct = covered / total * 100
                progress.setText(f"{pct:.0f}%")
                if pct >= 98:
                    progress.setText("100%")
                    progress.setForeground(QColor("#4caf50"))
                elif pct > 0:
                    progress.setForeground(QColor("#2196f3"))
                else:
                    progress.setForeground(QColor(MUTED))
            else:
                # 没有 idx：统一显示"100%"或"未完成"，避免混淆
                if complete:
                    progress.setText("100%")
                    progress.setForeground(QColor("#4caf50"))
                else:
                    progress.setText("未完成")
                    progress.setForeground(QColor("#ff9800"))

    def _refresh_account_label(self) -> None:
        if auth.load_cookie():
            account = auth.saved_account()
            name = account.nickname or "已登录"
            self.account_label.setText(f"{name} · {account.vip_text}")
            self.account_label.setToolTip(
                f"{name} · {account.vip_text}\n在「设置」里可扫码登录或退出"
            )
        else:
            self.account_label.setText("未登录")
            self.account_label.setToolTip("在「设置」里扫码登录")

    def _show_song_details(self, song: Song) -> None:
        """右键「歌曲详情」：曲目信息 + 本机文件 + 音质，能复制。"""
        from datetime import datetime

        from gui.dialog import MessageDialog
        from ncm.models import QUALITY_FLOOR, QUALITY_LABEL

        path = self._song_path(song)
        entry = self._cache_map().get(song.id)
        row = None
        try:
            self._ensure_audio_store()
            if self._audio_store is not None:
                row = self._audio_store.get(song.id)
        except Exception:  # noqa: BLE001
            row = None

        lines: list[str] = []
        dlg = MessageDialog(self, "歌曲详情", "参数来自本机文件与下载记录，只读。", width=580)

        # 路径没有空格，QLabel 会在任意字符处断行（「C:」后面就断），
        # 在每个分隔符后插零宽空格，换行只发生在目录边界上
        shown_path = ""
        if path is not None:
            shown_path = str(path).replace("\\", "\\" + "\u200b")

        def block(title: str, pairs: list[tuple]):
            dlg.add_heading(title)
            card = dlg.add_card()
            for item in pairs:
                key, value = item[0], item[1]
                hint = item[2] if len(item) > 2 else ""
                opts = item[3] if len(item) > 3 else {}
                if value in ("", None):
                    continue
                # value_width 一旦给了就不开自动换行，长路径才不会被折成两行
                dlg.add_row(card, key, value, hint or "", **opts)
                lines.append(f"{key}: {value}")
            return card

        block("曲目", [
            ("曲名", song.name, ""),
            ("歌手", song.artist_text, ""),
            ("专辑", song.album or "", ""),
            ("时长", song.duration_text, ""),
            ("歌曲 ID", str(song.id), "music.163.com/song?id=" + str(song.id)),
        ])

        source = "—"
        fmt = br_text = size_text = ""
        if path is not None:
            suffix = path.suffix.lower()
            if suffix == ".uc":
                source = "客户端缓存"
            elif row is not None and Path(row.get("path", "")) == path:
                source = "已下载"
            elif self._local_paths.get(song.id) == path:
                source = "本地音乐目录"
            else:
                source = "缓存存档"
            fmt = suffix.lstrip(".")
            if suffix == ".uc" and entry is not None:
                try:
                    fmt = f"{cache_mod.peek(entry.path)}（解密后）"
                except Exception:  # noqa: BLE001
                    pass
            try:
                size_text = _fmt_size(path.stat().st_size)
            except OSError:
                pass
        elif entry is not None:
            source = "客户端缓存"
            fmt = entry.path.suffix.lstrip(".")

        if row is not None and row.get("br"):
            br_text = f"{int(row['br']) // 1000} kbps"
        elif entry is not None and 0 < entry.rate < 999:
            br_text = f"{entry.rate} kbps"

        quality = ""
        if entry is not None:
            quality = entry.rate_label
        elif row is not None and row.get("br"):
            best = ""
            best_floor = 0.0
            for level in QUALITY_ORDER:
                need = QUALITY_FLOOR[level] * 0.9
                if int(row["br"]) >= need and need >= best_floor:
                    best, best_floor = level, need
            quality = QUALITY_LABEL[best] if best else ""

        card_file = block("音质与文件", [
            ("音质", quality, "按 .uc 头或下载记录判定"),
            ("码率", br_text, ""),
            ("格式", fmt, ""),
            ("大小", size_text, ""),
            ("来源", source, "未解密" if str(path).lower().endswith(".uc") else ""),
        ])
        if shown_path:
            val = dlg.add_row(card_file, "文件", shown_path, "")
            val.setToolTip(str(path))
            lines.append(f"文件: {path}")

        if entry is not None:
            covered, total = cache_mod.coverage(entry)
            pct = f"已缓存 {covered / total * 100:.0f}%" if total else ""
            block("客户端缓存", [
                ("状态", "完整" if entry.complete else "未完成", pct),
                ("文件", entry.path.name, ""),
                ("修改时间",
                 datetime.fromtimestamp(entry.mtime).strftime("%Y-%m-%d %H:%M")
                 if entry.mtime else "", ""),
            ])

        if lines:
            dlg.add_button("复制全部",
                           action=lambda: QApplication.clipboard().setText("\n".join(lines)))
        dlg.add_button("好", primary=True)
        dlg.finish()
        dlg.exec_()

    def _song_path(self, song: Song) -> Path | None:
        """这首歌在本机的文件：本地音乐 → 已下载 → 缓存存档 → 客户端缓存。

        缓存列表里的歌大多只有客户端那份 .uc，之前只查下载记录，
        右键「在文件夹中显示」永远是灰的。
        """
        local = self._local_paths.get(song.id)
        if local is not None and local.exists():
            return local
        self._ensure_audio_store()
        if self._audio_store is not None:
            row = self._audio_store.get(song.id)
            if row:
                path = Path(row["path"])
                if path.exists():
                    return path

        if self.settings.value("keep_cache", False, type=bool):
            item = archive_mod.load().get(song.id)
            if item:
                stored = archive_mod.path_of(item)
                if stored is not None:
                    return stored

        entry = self._cache_map().get(song.id)
        if entry is not None and entry.path.exists():
            return entry.path
        return None

    def _reveal_song(self, song: Song) -> None:
        path = self._song_path(song)
        if path is None:
            return
        # explorer /select 会把文件选中并在资源管理器里打开，比只开目录准确
        try:
            subprocess.Popen(["explorer", "/select,", str(path)])
        except OSError as exc:  # noqa: BLE001
            self.status_label.setText(f"打不开资源管理器：{exc}")
            return
        if path.suffix.lower() == ".uc":
            # 客户端缓存文件名是一串哈希，直接选中会让人以为找错了
            self.status_label.setText(
                f"已定位客户端缓存文件（{path.name}）：这是加密的缓存，不是可播放文件"
            )
        else:
            self.status_label.setText(f"已在资源管理器中定位：{path.name}")

    def _open_dir(self) -> None:
        self.out_dir.mkdir(parents=True, exist_ok=True)
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(self.out_dir)))

    def _on_level_changed(self) -> None:
        level = self.level_box.currentData()
        self.settings.setValue("level", level)
        if level in UNDECODABLE:
            # 这两档是 av3a，能下不能本机播，先说清楚，别等下完才发现
            self.status_label.setText(
                f"{QUALITY_LABEL.get(level, level)}是 av3a 编码：能下载，本机播放会自动改走联网"
            )

    def _on_source_changed(self) -> None:
        key = self.source_box.currentData()
        self.settings.setValue("source", key)
        self.status_label.setText(f"音源：{SOURCE_LABEL.get(key, key)}")
        # 本地音乐没有下载队列，先把界面切成对应的形态
        self._apply_source_chrome()
        self._update_download_button()
        # 每次切到「仅本地缓存」都重扫：客户端那边可能刚缓存了新歌，
        # 或者用户清过缓存，吃旧结果会显示已经不存在的东西
        if key == "cache":
            self.on_load_cache()
            return
        if key == "local":
            self.on_load_local()
            return
        self._apply_view()

    def closeEvent(self, event) -> None:  # noqa: N802
        # 设成「关闭到托盘」时，点 × 只是收起来，不退出
        if self._should_hide_on_close():
            event.ignore()
            self._hide_to_tray()
            return
        dev = getattr(self, "_dev_window", None)
        if dev is not None:
            dev.close()
            self._dev_window = None
        con = getattr(self, "_console_window", None)
        if con is not None:
            con.close()
            self._console_window = None
        if self.batch is not None:
            self.batch.wait(3000)
        self.settings.setValue("out_dir", str(self.out_dir))
        # 位置和尺寸不再持久化：每次都从固定位置居中打开
        self._save_column_widths()
        player = getattr(self, "player", None)
        if player is not None:
            player.shutdown()
        # 退出前注销全局热键，否则媒体键会被一个已经退出的进程占着
        tray = getattr(self, "tray", None)
        if tray is not None:
            tray.detach()
        super().closeEvent(event)
