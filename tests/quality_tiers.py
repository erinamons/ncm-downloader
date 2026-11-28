"""档位 / 缓存列表 / 任务栏播控的回归测试。

用法：python tests/quality_tiers.py
不开窗口（offscreen），网络部分失败只记 SKIP，不算错。
"""
from __future__ import annotations

import os
import sys
import time
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from PyQt5.QtCore import Qt  # noqa: E402
from PyQt5.QtWidgets import QApplication  # noqa: E402

from gui import style  # noqa: E402
from gui.main import MainWindow  # noqa: E402
from ncm import cache as cache_mod  # noqa: E402
from ncm.models import (  # noqa: E402
    QUALITY_LABEL, QUALITY_ORDER, UNDECODABLE, normalize_level,
)

app = QApplication(sys.argv)
app.setStyleSheet(style.QSS)

fails: list[str] = []
skips: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    print(f"{'PASS' if ok else 'FAIL'}  {name}  {detail}")
    if not ok:
        fails.append(name)


def skip(name: str, why: str) -> None:
    print(f"SKIP  {name}  {why}")
    skips.append(name)


def pump(sec: float, cond=None) -> bool:
    end = time.time() + sec
    while time.time() < end:
        app.processEvents()
        time.sleep(0.03)
        if cond and cond():
            return True
    return False


def test_tiers() -> None:
    print("\n== 档位定义 ==")
    check("每档都有名称", all(lv in QUALITY_LABEL for lv in QUALITY_ORDER),
          str([lv for lv in QUALITY_ORDER if lv not in QUALITY_LABEL]))
    badges = __import__("gui.main", fromlist=["x"]).QUALITY_BADGE
    hints = __import__("gui.main", fromlist=["x"]).QUALITY_HINT
    check("徽标只出现在已知档位", set(badges) <= set(QUALITY_ORDER), str(set(badges) - set(QUALITY_ORDER)))
    check("每档都有说明", all(lv in hints for lv in QUALITY_ORDER),
          str([lv for lv in QUALITY_ORDER if lv not in hints]))
    check("av3a 档位登记在案", UNDECODABLE <= set(QUALITY_ORDER), str(UNDECODABLE))
    check("normalize 保留新档", normalize_level("jymaster") == "jymaster")
    check("normalize 大写能认", normalize_level("DOLBY") == "dolby")
    check("normalize 旧档回落", normalize_level("higher") == "exhigh")
    check("normalize 空值回落", normalize_level("") == "exhigh")


def test_quality_labels() -> None:
    print("\n== 档位标签（按码率反推） ==")
    from ncm.models import AudioSource
    cases = [
        ("jyeffect", 3042043, "高清臻音"),   # 3.04M 不能被判成超清母带
        ("jymaster", 4407920, "超清母带"),
        ("hires", 2832352, "Hi-Res"),
        ("hires", 692621, "无损"),           # 降级：按实际码率反推
        ("exhigh", 320000, "极高"),
        ("standard", 128000, "标准"),
        ("dolby", 832042, "臻音全景声"),
    ]
    for level, br, want in cases:
        src = AudioSource(song_id=1, url="x", br=br, ext="flac", req_level=level)
        check(f"{level}@{br // 1000}k → {want}", src.quality_label == want, src.quality_label)


def test_rate_labels() -> None:
    print("\n== 缓存码率标签 ==")
    cases = {96: "标准", 128: "标准", 320: "极高", 999: "无损", 6999: "沉浸声", 48000: "未知音质"}
    for rate, want in cases.items():
        entry = cache_mod.CacheEntry(Path("x.uc"), 1, rate, 1, True, 1)
        check(f"{rate} → {want}", entry.rate_label == want, entry.rate_label)


def test_network_tiers() -> None:
    print("\n== 各档取流（真实接口） ==")
    win = MainWindow()
    cookie = ""
    try:
        from ncm import auth
        cookie = auth.load_cookie()
    except Exception:
        pass
    if not cookie:
        skip("各档取流", "没有登录态")
        win.close()
        return
    win.backend = __import__("ncm.backend", fromlist=["x"]).LocalBackend(cookie=cookie)
    ok = 0
    for level in QUALITY_ORDER:
        try:
            src = win.backend.song_url(1330348068, level)
            ok += 1
            print(f"      {QUALITY_LABEL[level]:6s} {src.ext:5s} br={src.br:8d} 降级={src.degraded}")
        except Exception as exc:
            check(f"取流 {level}", False, str(exc))
    check("八档全部能取到地址", ok == len(QUALITY_ORDER), f"{ok}/{len(QUALITY_ORDER)}")
    win.close()


def test_gui() -> None:
    print("\n== 界面 ==")
    win = MainWindow()
    app.processEvents()

    items = [win.level_box.itemText(i) for i in range(win.level_box.count())]
    check("下拉档位数与定义一致", len(items) == len(QUALITY_ORDER), f"{len(items)} 项")
    check("下拉顺序与定义一致",
          [win.level_box.itemData(i) for i in range(win.level_box.count())] == QUALITY_ORDER,
          str(items))

    # 缓存视图不该有音质选择
    idx = [i for i in range(win.source_box.count()) if win.source_box.itemData(i) == "cache"]
    if idx:
        win.source_box.setCurrentIndex(idx[0])
        app.processEvents()
        check("仅缓存视图隐藏音质框", win.level_box.isHidden())
        win.source_box.setCurrentIndex(0)
        app.processEvents()
        check("切回在线后音质框回来", not win.level_box.isHidden())
    else:
        skip("仅缓存视图", "音源里没有 cache")

    # 缓存列表去重 + 音质列与播放文件一致（先切回缓存视图，否则加载的是搜索视图）
    if idx:
        win.source_box.setCurrentIndex(idx[0])
        app.processEvents()
    win.on_load_cache()
    pump(20, lambda: bool(win.songs))
    ids = [s.id for s in win.songs]
    check("缓存列表非空", bool(ids), f"{len(ids)} 首")
    check("缓存列表没有重复歌曲", len(ids) == len(set(ids)),
          f"{len(ids)} 首 / {len(set(ids))} 个 id")
    playing = win._cache_map()
    mismatch = [sid for sid in ids
                if sid in playing and win._cache_rates.get(sid) != playing[sid].rate_label]
    check("音质列 = 实际会播的档位", not mismatch, f"不一致 {len(mismatch)} 首")
    win.close()


def test_pill_toggle() -> None:
    print("\n== 快捷播控开关（顶栏图标） ==")
    win = MainWindow()
    win.setAttribute(Qt.WA_DontShowOnScreen, True)
    win.resize(1100, 720)
    win.show()
    pump(0.6)
    # 上一次跑可能把开关留在开着的状态，先归零再测
    win.settings.setValue("taskbar_pill", False)
    win.settings.setValue("pill_pos", "")
    win._destroy_pill()
    win.topbar.set_pill_checked(False)
    check("默认不带播控", win.pill is None and not win.topbar.btn_pill.isChecked())
    win.topbar.btn_pill.click()
    app.processEvents()
    check("点图标后创建播控", win.pill is not None and win.topbar.btn_pill.isChecked())
    check("开关状态写进设置", win.settings.value("taskbar_pill", None) is True)
    slot = win.pill._slot()
    check("停靠位算得出来", slot is not None, str(slot.getRect()) if slot else "")
    win.topbar.btn_pill.click()
    app.processEvents()
    check("再点一次关掉", win.pill is None and win.settings.value("taskbar_pill", None) is False)

    # 开了就该立刻看见，不用等播放
    win.topbar.btn_pill.click()
    app.processEvents()
    check("开启即显示（没歌也显示）", win.pill is not None and win.pill.isVisible())
    check("空状态有文案", win.pill.lbl.text() != "", win.pill.lbl.text())

    # 拖出去固定：位置要记住，双击回贴能清掉
    win.pill.set_custom_pos(420, 360)
    win.pill._save_pos(win.pill.pos())
    saved = win.settings.value("pill_pos", "", type=str)
    check("拖出去后记住位置", "," in saved, saved)
    win.pill.unpin()
    check("双击回贴清掉位置", win.settings.value("pill_pos", "", type=str) == "")
    # 还原现场，别影响下一次跑
    win.settings.setValue("taskbar_pill", False)
    win.settings.setValue("pill_pos", "")
    win.close()


def test_settings_tabs() -> None:
    print("\n== 设置分页 ==")
    from PyQt5.QtCore import QSettings
    from PyQt5.QtWidgets import QTabWidget

    from gui.main import SettingsDialog

    dlg = SettingsDialog(QSettings("ncm-test", "settings"), ROOT / "downloads", None, None)
    dlg.setAttribute(Qt.WA_DontShowOnScreen, True)
    dlg.show()
    pump(0.4)

    tabs = dlg.findChild(QTabWidget)
    titles = [tabs.tabText(i) for i in range(tabs.count())] if tabs else []
    check("四个标签且顺序对", titles == ["账号", "下载", "缓存与播放", "界面"], str(titles))

    need = ["account_label", "workers", "to_mp3", "name_box", "folder_box", "dir_value",
            "cache_value", "local_value", "compat_play", "keep_cache",
            "partial_fallback", "startup_view", "mini_queue", "close_tray",
            "close_quit", "history_state"]
    missing = [n for n in need if not hasattr(dlg, n)]
    check("控件一个不少", not missing, str(missing))
    check("快捷播控不再占设置项", not hasattr(dlg, "taskbar_pill"))

    # 切标签页不能丢改动
    dlg.workers.setValue(6)
    dlg.to_mp3.setChecked(True)
    for i in range(tabs.count()):
        tabs.setCurrentIndex(i)
        app.processEvents()
    check("切页后数值还在", dlg.workers.value() == 6 and dlg.to_mp3.isChecked())
    dlg.close()


def test_download_naming() -> None:
    print("\n== 下载命名 ==")
    from ncm.downloader import Downloader
    from ncm.models import AudioSource, Song

    dl = object.__new__(Downloader)
    dl.template = "{artist}/{album}/{track:02d} - {title}"
    dl.out_dir = ROOT / "_test_out"
    dl.to_mp3 = True

    song = Song(1, "测试曲", ["某歌手"], "某专辑")
    av3a = AudioSource(song_id=1, url="http://x", br=832042, ext="av3a",
                       req_level="dolby")
    path = dl._target_path(song, av3a)
    check("av3a 存成 .m4a 而不是 .av3a", path.suffix == ".m4a", path.name)

    flac = AudioSource(song_id=1, url="http://x", br=2668328, ext="flac",
                       req_level="jyeffect")
    check("flac 保持 .flac", dl._target_path(song, flac).suffix == ".flac")

    keep, note = dl._maybe_transcode(ROOT / "_test_out" / "a.m4a", "av3a")
    check("av3a 不尝试转 mp3", keep.suffix == ".m4a" and "av3a" in note, note)


def test_codec_fallback() -> None:
    print("\n== 沉浸声兜底 ==")
    win = MainWindow()
    app.processEvents()
    calls: list[bool] = []

    class _Song:
        id = 424242
        name = "测试"
        artist_text = ""

    win.player._song = _Song()
    win.player.play_song = lambda song, force_remote=False: calls.append(force_remote)

    win._on_play_failed("no decoder found", "codec")
    first_text = win.status_label.text()
    check("第一次自动改联网", calls == [True], str(calls))
    check("状态栏说明已改联网", "联网播放" in first_text, first_text)
    win._on_play_failed("no decoder found", "codec")
    check("同一首歌不重复兜底", calls == [True], str(calls))
    check("兜底用尽后给原因", "解码器" in win.status_label.text(), win.status_label.text())
    win.close()


def main() -> int:
    test_tiers()
    test_quality_labels()
    test_rate_labels()
    test_gui()
    test_pill_toggle()
    test_settings_tabs()
    test_download_naming()
    test_codec_fallback()
    test_network_tiers()
    print()
    if fails:
        print(f"失败 {len(fails)} 项：{fails}")
        if skips:
            print(f"跳过 {len(skips)} 项：{skips}")
        return 1
    print(f"全部通过（跳过 {len(skips)} 项）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
