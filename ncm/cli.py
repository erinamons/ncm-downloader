"""命令行入口：ncm search / ncm dl / ncm url。"""
from __future__ import annotations

import configparser
import json
import os
import sys
import threading
import time
from collections import Counter
from pathlib import Path

import typer
from rich.console import Console
from rich.progress import (
    BarColumn,
    DownloadColumn,
    Progress,
    SpinnerColumn,
    TextColumn,
    TransferSpeedColumn,
)
from rich.table import Table

from . import downloader as dl
from .backend import BackendError, LocalBackend
from .models import QUALITY_LABEL, QUALITY_ORDER, Song, normalize_level
from .store import (
    DEFAULT_TEMPLATE,
    TEMPLATE_HELP,
    Store,
    build_template,
    render_template,
)
from .targets import parse_target

app = typer.Typer(
    add_completion=False,
    help="网易云音乐下载工具",
    no_args_is_help=True,
)
console = Console()

# --json 模式下 stdout 只留一行 JSON，过程提示全部改走 stderr。
# 这样外部的自动化（脚本、助手）可以直接 json.loads(stdout)，不会被进度条和历史遗留的
# 中文提示干扰。
_JSON = False
# 已经往 stdout 写过 JSON 吗：用法错误兜底时不能补第二行，否则不再是单行 JSON
_EMITTED = False


def _use_json(enabled: bool) -> None:
    global _JSON, console
    _JSON = bool(enabled)
    if _JSON:
        console = Console(stderr=True)


def _emit(payload: dict) -> None:
    """输出结构化结果；非 --json 模式下静默，由人类可读的表格负责。"""
    global _EMITTED
    if not _JSON:
        return
    sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
    sys.stdout.flush()
    _EMITTED = True


def _json_error(exc: Exception | str, code: int = 2, **extra) -> typer.Exit:
    """失败时两类读者都要照顾到：人看得到原因，程序拿得到 JSON。

    只打印不返回 JSON，外部程序 json.loads(stdout) 会直接炸——之前不存在的
    歌曲 id 就是这么漏的。
    """
    message = str(exc) or type(exc).__name__
    console.print(f"[red]{message}[/red]")
    _emit({"ok": False, "error": message, **extra})
    return typer.Exit(code)


def _gui_settings() -> dict[str, str]:
    """读图形界面的 settings.ini（QSettings 写的 INI，值里的反斜杠被转义过）。"""
    from . import paths

    path = paths.settings_path()
    if not path.is_file():
        return {}
    try:
        parser = configparser.ConfigParser(interpolation=None)
        parser.read(path, encoding="utf-8")
        if not parser.has_section("General"):
            return {}
        return dict(parser.items("General"))
    except (OSError, configparser.Error):
        return {}


def _gui_value(key: str, default: str = "") -> str:
    raw = (_gui_settings().get(key) or "").strip()
    if not raw:
        return default
    if len(raw) >= 2 and raw[0] == raw[-1] == '"':
        raw = raw[1:-1]
    return raw.replace("\\\\", "\\").strip() or default


def _gui_out_dir() -> Path | None:
    """图形界面里设置的保存目录。

    CLI 和界面必须落到同一个目录，否则同一个下载记录库（.ncm-index.db）对不上，
    同一首歌会被两边各下一遍。
    """
    raw = _gui_value("out_dir")
    return Path(raw) if raw else None


def _default_out() -> Path:
    """未指定 --out 时的输出目录：与界面一致；设置里的路径不可用则回退。"""
    from . import paths

    candidate = _gui_out_dir()
    if candidate is not None:
        # 只在父目录已经存在时接受它。设置文件可能是从别的电脑带过来的，
        # 里面的绝对路径在这台机器上并不存在——照着建会造出一整条幽灵目录
        # （踩过：C:\Users\Administrator\WorkBuddy\... 被凭空创建出来）
        if candidate.is_dir():
            return candidate
        if candidate.parent.is_dir():
            try:
                candidate.mkdir()
                return candidate
            except OSError:
                pass
    fallback = paths.downloads_dir()
    fallback.mkdir(parents=True, exist_ok=True)
    return fallback


def _init_level(value: str) -> str:
    """音质：命令行给了就用它，没给就跟随图形界面里的选择。"""
    return normalize_level(value or _gui_value("level", "exhigh"))


def _init_template(value: str) -> str:
    """命名模板：没显式指定时用界面的「歌手-歌曲名 / 按歌手专辑」组合。"""
    if value:
        return value
    if not _gui_settings():
        # 没有界面配置（比如从命令行第一次用），用带音轨号的完整模板
        return DEFAULT_TEMPLATE
    return build_template(
        _gui_value("name_pattern", "artist_title"),
        _gui_value("folder_pattern", "artist_album"),
    )


def _backend(cookie: str = "", source: str = "client") -> LocalBackend:
    """未显式传 Cookie 时用本地保存的登录态；web 音源退回网页身份。"""
    from . import auth

    return LocalBackend(
        cookie=cookie or auth.load_cookie(), client_mode=(source != "web")
    )


def _probe_sources(cookie: str) -> list[dict]:
    """对比两种接口身份与本地缓存，告诉用户每种音源能拿到什么。"""
    free_id, vip_id = 501468000, 1945894789
    table = Table(show_header=True, header_style="bold", box=None, pad_edge=False)
    table.add_column("音源", width=11, no_wrap=True)
    table.add_column("免费曲目", width=11, no_wrap=True)
    table.add_column("VIP 曲目", width=11, no_wrap=True)
    table.add_column("说明", style="dim")
    rows: list[dict] = []

    for label, mode, desc in (
        ("客户端接口", True, "伪装客户端，可用账号的客户端权益"),
        ("网页接口", False, "网页访客身份，VIP 曲目只有试听"),
    ):
        backend = LocalBackend(cookie=cookie, client_mode=mode)
        cells: list[str] = []
        for sid in (free_id, vip_id):
            try:
                src = backend.song_url(sid, "exhigh")
            except Exception:  # noqa: BLE001
                cells.append("失败")
                continue
            if not src.url:
                cells.append("无地址")
            elif src.trial:
                span = src.free_trial or {}
                span_len = int(span.get("end") or 0) - int(span.get("start") or 0)
                cells.append(f"试听 {span_len}s")
            else:
                cells.append(f"{src.br // 1000}k 完整")
        while len(cells) < 2:
            cells.append("-")
        table.add_row(label, cells[0], cells[1], desc)
        rows.append(
            {"source": label, "free": cells[0], "vip": cells[1], "note": desc}
        )

    from . import cache as cm

    root = cm.default_cache_dir()
    cached = 0
    if root:
        cached = sum(1 for e in cm.scan(root) if e.complete and e.size > 200_000)
    table.add_row("自动", "缓存优先", "缓存优先", "命中缓存零请求，否则回退客户端接口")
    rows.append(
        {"source": "自动", "free": "缓存优先", "vip": "缓存优先",
         "note": "命中缓存零请求，否则回退客户端接口"}
    )
    cache_cell = f"{cached} 首" if cached else "无"
    table.add_row("仅本地缓存", cache_cell, "-", "只处理客户端缓存里已有的曲目")
    rows.append(
        {"source": "仅本地缓存", "free": cache_cell, "vip": "-",
         "note": "只处理客户端缓存里已有的曲目"}
    )
    console.print(table)
    console.print("[dim]转 mp3 加 --to-mp3，需要系统装有 ffmpeg[/dim]")
    return rows


@app.command("login")
def cmd_login(
    timeout: int = typer.Option(180, "--timeout", help="等待扫码的秒数"),
    png: bool = typer.Option(False, "--png", help="同时把二维码存成图片"),
) -> None:
    """扫码登录，登录态保存在本地。"""
    from . import auth

    qr = auth.QrLogin()
    with console.status("申请二维码…"):
        try:
            qr.start()
        except Exception as exc:  # noqa: BLE001
            console.print(f"[red]{exc}[/red]")
            raise typer.Exit(1) from exc

    url = qr.url
    if png:
        try:
            import qrcode

            path = Path.cwd() / "login-qrcode.png"
            qrcode.make(url).save(path)
            console.print(f"[dim]二维码图片：{path}[/dim]")
        except Exception:  # noqa: BLE001
            pass

    console.print("用网易云音乐 App 扫码登录：\n")
    try:
        import qrcode

        box = qrcode.QRCode(border=1)
        box.add_data(url)
        box.make(fit=True)
        box.print_ascii(invert=True)
    except Exception:  # noqa: BLE001
        pass
    console.print(f"[dim]扫码地址：{url}[/dim]\n")

    deadline = time.time() + timeout
    last = -1
    ok = False
    while time.time() < deadline:
        try:
            code = qr.poll()
        except Exception:  # noqa: BLE001
            code = last
        if code != last:
            if code == auth.SCANNED:
                console.print("[cyan]已扫描，请在手机上点确认[/cyan]")
            elif code == auth.EXPIRED:
                console.print("[red]二维码已过期，请重新执行 login[/red]")
                break
            last = code
        if code == auth.CONFIRMED:
            ok = True
            break
        time.sleep(2)

    if not ok:
        console.print("[yellow]未完成登录[/yellow]")
        raise typer.Exit(1)

    cookie = auth.cookie_string(qr.session)
    if "MUSIC_U" not in cookie:
        console.print("[red]登录返回里没有 MUSIC_U，可能被风控[/red]")
        raise typer.Exit(1)

    account = auth.fetch_account(cookie)
    auth.save_login(cookie, account)
    console.print(
        f"\n[green]已登录[/green] {account.nickname or '(未取到昵称)'} "
        f"· {account.vip_text} · uid {account.user_id}"
    )
    console.print(f"[dim]登录态已保存到 {auth.config_path()}[/dim]")
    console.print("\n[dim]各音源实测…[/dim]")
    _probe_sources(cookie)


@app.command("logout")
def cmd_logout(
    json_out: bool = typer.Option(False, "--json", help="输出 JSON"),
) -> None:
    """清除本地登录态。"""
    _use_json(json_out)
    from . import auth

    if not auth.load_cookie():
        console.print("[dim]当前未登录[/dim]")
        _emit({"ok": True, "logged_in": False, "note": "本来就没登录"})
        raise typer.Exit()
    auth.clear_login()
    console.print("已清除本地登录态")
    _emit({"ok": True, "logged_in": False, "note": "已清除登录态"})


@app.command("whoami")
def cmd_whoami(
    json_out: bool = typer.Option(False, "--json", help="输出 JSON"),
) -> None:
    """查看当前登录账号与音质权限。"""
    _use_json(json_out)
    from . import auth

    cookie = auth.load_cookie()
    if not cookie:
        console.print("[yellow]尚未登录[/yellow]，执行 [bold]ncm login[/bold] 扫码")
        _emit({"ok": False, "logged_in": False, "error": "尚未登录"})
        raise typer.Exit(1)

    try:
        account = auth.fetch_account(cookie)
    except Exception as exc:  # noqa: BLE001
        raise _json_error(exc, logged_in=None) from exc
    if not account.user_id:
        console.print("[red]登录态已失效[/red]，请重新执行 [bold]ncm login[/bold]")
        _emit({"ok": False, "logged_in": False, "error": "登录态已失效"})
        raise typer.Exit(1)

    console.print(
        f"[bold]{account.nickname}[/bold] · {account.vip_text} · uid {account.user_id}"
    )
    console.print()
    rows = _probe_sources(cookie)
    _emit(
        {
            "ok": True,
            "logged_in": True,
            "nickname": account.nickname,
            "vip": account.vip_text,
            "user_id": account.user_id,
            "sources": rows,
        }
    )


def _song_dict(song: Song) -> dict:
    return {
        "id": song.id,
        "name": song.name,
        "artists": song.artist_text,
        "album": song.album,
        "duration_ms": song.duration_ms,
        "duration": song.duration_text,
    }


def _print_songs(songs: list[Song]) -> None:
    # 窄终端下丢掉专辑列，优先保证曲名、艺人、id 不被压缩
    wide = console.width >= 100
    table = Table(show_header=True, header_style="bold", box=None, pad_edge=False)
    table.add_column("#", justify="right", width=3, style="dim", no_wrap=True)
    table.add_column(
        "曲名", overflow="ellipsis", max_width=40 if wide else 26, no_wrap=True
    )
    table.add_column(
        "艺人", overflow="ellipsis", max_width=18, style="cyan", no_wrap=True
    )
    if wide:
        table.add_column(
            "专辑", overflow="ellipsis", max_width=22, style="dim", no_wrap=True
        )
    table.add_column("时长", justify="right", width=5, style="dim", no_wrap=True)
    table.add_column("id", justify="right", width=10, style="dim", no_wrap=True)

    for i, song in enumerate(songs, 1):
        cells = [str(i), song.name, song.artist_text]
        if wide:
            cells.append(song.album)
        cells.extend([song.duration_text, str(song.id)])
        table.add_row(*cells)
    console.print(table)


def _add_unique(target: list[Song], seen: set[int], batch: list[Song]) -> None:
    for song in batch:
        if song.id not in seen:
            seen.add(song.id)
            target.append(song)


@app.command("search")
def cmd_search(
    keyword: str = typer.Argument(..., help="关键词"),
    limit: int = typer.Option(20, "--limit", "-n", help="返回条数"),
    cookie: str = typer.Option("", "--cookie", help="登录 Cookie（可提升音质）"),
    json_out: bool = typer.Option(False, "--json", help="输出 JSON，便于外部程序解析"),
) -> None:
    """按关键词搜索歌曲。"""
    _use_json(json_out)
    backend = _backend(cookie)
    try:
        with console.status("搜索中…"):
            songs = backend.search(keyword, limit=limit)
    except Exception as exc:  # noqa: BLE001
        raise _json_error(exc) from exc
    if not songs:
        console.print("[yellow]没有找到结果[/yellow]")
        _emit({"ok": True, "keyword": keyword, "count": 0, "songs": []})
        raise typer.Exit(1)
    _print_songs(songs)
    console.print(
        f"[dim]共 {len(songs)} 条。下载单曲：ncm dl <id>[/dim]", highlight=False
    )
    _emit(
        {
            "ok": True,
            "keyword": keyword,
            "count": len(songs),
            "songs": [_song_dict(s) for s in songs],
        }
    )


@app.command("url")
def cmd_url(
    target: str = typer.Argument(..., help="歌曲链接或 id"),
    level: str = typer.Option("exhigh", "--level", "-q", help="standard/exhigh/lossless/hires/jyeffect/dolby/sky/jymaster"),
    cookie: str = typer.Option("", "--cookie"),
    json_out: bool = typer.Option(False, "--json", help="输出 JSON"),
) -> None:
    """只解析播放地址，供排查用。"""
    _use_json(json_out)
    try:
        _, song_id = parse_target(target)
        backend = _backend(cookie)
        level = normalize_level(level)
        src = backend.song_url(song_id, level)
    except Exception as exc:  # noqa: BLE001
        raise _json_error(exc, id=None) from exc
    table = Table(box=None, show_header=False, pad_edge=False)
    table.add_column(style="dim", width=12)
    table.add_column()
    table.add_row("url", src.url or "[red]空[/red]")
    table.add_row("实际码率", f"{src.br} ({src.br // 1000}k)")
    table.add_row("容器", src.ext or "-")
    table.add_row("大小", f"{src.size / 1048576:.2f} MB" if src.size else "-")
    table.add_row("音质判定", src.quality_label + ("（已降级）" if src.degraded else ""))
    table.add_row("试听片段", "是" if src.trial else "否")
    table.add_row("有效期", f"{src.expi}s")
    console.print(table)
    _emit(
        {
            "ok": bool(src.url),
            "id": song_id,
            "url": src.url or "",
            "ext": src.ext or "",
            "br": src.br,
            "size": src.size,
            "quality": src.quality_label,
            "degraded": bool(src.degraded),
            "trial": bool(src.trial),
            "expires_in": src.expi,
        }
    )
    if not src.url:
        # 拿不到地址属于失败：退出码要能区分，外部脚本不会只盯着 ok 字段
        raise typer.Exit(1)


@app.command("dl")
def cmd_download(
    targets: list[str] = typer.Argument(..., help="歌曲/歌单链接或 id，可多个"),
    out: Path = typer.Option(None, "--out", "-o", help="输出目录，默认跟界面里的保存目录一致"),
    level: str = typer.Option("", "--level", "-q", help="目标音质，留空跟随界面设置"),
    template: str = typer.Option(
        "", "--template", "-t", help="命名模板，留空跟随界面设置；--template-help 查看变量"
    ),
    workers: int = typer.Option(3, "--workers", "-w", help="并发数，建议不超过 5"),
    limit: int = typer.Option(0, "--limit", "-n", help="只下前 N 首，0 为全部"),
    cookie: str = typer.Option("", "--cookie", help="登录 Cookie，可解锁更高音质"),
    no_cover: bool = typer.Option(False, "--no-cover", help="不写入封面"),
    no_lyric: bool = typer.Option(False, "--no-lyric", help="不写入歌词"),
    force: bool = typer.Option(False, "--force", "-f", help="忽略已下载记录，强制重下"),
    search_mode: bool = typer.Option(
        False, "--search", "-s", help="把参数当作关键词，搜索后批量下载"
    ),
    source: str = typer.Option(
        "auto", "--source", help="音源：auto(缓存优先) / client / web / cache"
    ),
    to_mp3: bool = typer.Option(
        False, "--to-mp3", help="下载后把 m4a/flac 转成 mp3（需要 ffmpeg）"
    ),
    mp3_bitrate: str = typer.Option("auto", "--mp3-bitrate", help="转 mp3 码率，auto 表示跟随源码率"),
    dry_run: bool = typer.Option(False, "--dry-run", help="只列出待下载曲目"),
    template_help: bool = typer.Option(False, "--template-help", help="打印命名模板变量说明"),
    json_out: bool = typer.Option(False, "--json", help="输出 JSON 结果"),
) -> None:
    """下载歌曲或整个歌单。"""
    _use_json(json_out)
    if template_help:
        console.print(TEMPLATE_HELP)
        raise typer.Exit()

    out = Path(out).expanduser() if out else _default_out()
    level = _init_level(level)
    template = _init_template(template)
    source = (source or "auto").lower()
    if source not in dl.SOURCES:
        raise _json_error(
            f"未知音源 {source}，可选：{' / '.join(dl.SOURCES)}"
        )
    backend = _backend(cookie, source)
    songs: list[Song] = []
    seen: set[int] = set()

    for raw in targets:
        if search_mode:
            try:
                with console.status(f"搜索「{raw}」…"):
                    found = backend.search(raw, limit=limit or 20)
            except Exception as exc:  # noqa: BLE001
                raise _json_error(exc, target=raw) from exc
            console.print(f"[dim]「{raw}」命中 {len(found)} 首[/dim]")
            for song in found:
                if song.id not in seen:
                    seen.add(song.id)
                    songs.append(song)
            continue

        try:
            kind, ident = parse_target(raw)
        except ValueError as exc:
            raise _json_error(exc, target=raw) from exc

        if kind == "song":
            try:
                with console.status("读取歌曲信息…"):
                    song = backend.song_detail(ident)
            except Exception as exc:  # noqa: BLE001
                raise _json_error(exc, target=raw) from exc
            if song is not None:
                _add_unique(songs, seen, [song])
                continue
            # 纯数字无法从链接判断类型，单曲取不到时按歌单再试一次
            try:
                with console.status(f"按歌单读取 {ident}…"):
                    playlist = backend.playlist(ident)
            except BackendError:
                console.print(f"[red]{ident} 既不是歌曲也不是歌单[/red]")
                continue
            console.print(
                f"[bold]{playlist.name}[/bold] "
                f"[dim]{playlist.creator} · {playlist.track_count} 首[/dim]"
            )
            _add_unique(songs, seen, playlist.songs)
        elif kind == "album":
            # 专辑必须走 /album 接口；拿专辑 id 查歌单只会得到空结果
            try:
                with console.status(f"读取专辑 {ident}…"):
                    playlist = backend.album(ident)
            except BackendError as exc:
                console.print(f"[red]{exc}[/red]")
                continue
            console.print(
                f"[bold]{playlist.name}[/bold] "
                f"[dim]{playlist.creator} · {playlist.track_count} 首[/dim]"
            )
            _add_unique(songs, seen, playlist.songs)
        else:
            try:
                with console.status(f"读取歌单 {ident}…"):
                    playlist = backend.playlist(ident)
            except BackendError as exc:
                console.print(f"[red]{exc}[/red]")
                continue
            console.print(
                f"[bold]{playlist.name}[/bold] "
                f"[dim]{playlist.creator} · {playlist.track_count} 首[/dim]"
            )
            _add_unique(songs, seen, playlist.songs)

    if not songs:
        console.print("[yellow]没有可下载的曲目[/yellow]")
        _emit({"ok": False, "error": "没有可下载的曲目", "count": 0})
        raise typer.Exit(1)

    if limit > 0 and not search_mode:
        songs = songs[:limit]

    console.print(
        f"目标 [bold]{len(songs)}[/bold] 首 · 音质 "
        f"[bold]{QUALITY_LABEL[level]}[/bold]({level}) · "
        f"音源 [bold]{dl.SOURCE_LABEL[source]}[/bold] · 并发 {workers}"
    )

    if dry_run:
        _print_songs(songs)
        _emit(
            {
                "ok": True,
                "dry_run": True,
                "out_dir": str(out.resolve()),
                "count": len(songs),
                "songs": [_song_dict(s) for s in songs],
            }
        )
        raise typer.Exit()

    store = Store(out / ".ncm-index.db")
    engine = dl.Downloader(
        backend=backend,
        store=store,
        out_dir=out,
        template=template,
        level=level,
        workers=workers,
        with_cover=not no_cover,
        with_lyric=not no_lyric,
        force=force,
        source=source,
        to_mp3=to_mp3,
        mp3_bitrate=mp3_bitrate,
    )

    lock = threading.Lock()
    progress = Progress(
        SpinnerColumn(style="cyan"),
        TextColumn("{task.description}", justify="left"),
        BarColumn(bar_width=None),
        DownloadColumn(),
        TransferSpeedColumn(),
        console=console,
        transient=True,
        disable=_JSON,
    )
    tasks: dict[int, int] = {}
    finished = [0]

    with progress:

        def on_start(song: Song) -> None:
            with lock:
                tasks[song.id] = progress.add_task(
                    song.name[:26], total=None, start=False
                )

        def on_progress(song: Song, done: int, total: int) -> None:
            with lock:
                tid = tasks.get(song.id)
                if tid is None:
                    return
                progress.update(tid, completed=done, total=total or None)

        def on_result(res: dl.TaskResult) -> None:
            with lock:
                tid = tasks.get(res.song.id)
                if tid is not None:
                    progress.update(tid, visible=False)
                finished[0] += 1

                color = {
                    dl.OK: "green",
                    dl.SKIPPED: "dim",
                    dl.NO_COPYRIGHT: "yellow",
                    dl.TRIAL: "yellow",
                    dl.CACHE_MISS: "yellow",
                    dl.FAILED: "red",
                }[res.status]
                suffix = f" [dim]{res.message}[/dim]" if res.message else ""
                line = (
                    f"[dim]{finished[0]:>3}/{len(songs)}[/dim] "
                    f"[{color}]{dl.STATUS_TEXT[res.status]:<4}[/{color}] "
                    f"{res.song.name} [dim]- {res.song.artist_text}[/dim]"
                )
                if res.br:
                    line += f" [dim]{res.br // 1000}k {res.quality}[/dim]"
                console.print(line + suffix, highlight=False)

        try:
            results = engine.run(
                songs, on_result=on_result, on_start=on_start, on_progress=on_progress
            )
        finally:
            # 中途异常也要把记录库关掉，不然留下的连接会锁住 .ncm-index.db
            store.close()

    stats = Counter(r.status for r in results)
    total_bytes = sum(
        r.path.stat().st_size for r in results if r.ok and r.path and r.path.exists()
    )
    table = Table(box=None, show_header=False, pad_edge=False, title="汇总")
    table.add_column(style="dim", width=10)
    table.add_column(justify="right")
    for status, text in dl.STATUS_TEXT.items():
        table.add_row(text, str(stats.get(status, 0)))
    table.add_row("合计", f"{len(results)} 首 · {total_bytes / 1048576:.1f} MB")
    console.print(table)

    failed = stats.get(dl.FAILED, 0)
    _emit(
        {
            "ok": failed == 0,
            "out_dir": str(out.resolve()),
            "total": len(results),
            "failed": failed,
            "total_bytes": total_bytes,
            "counts": {dl.STATUS_TEXT[s]: c for s, c in stats.items()},
            "results": [
                {
                    "id": r.song.id,
                    "name": r.song.name,
                    "artists": r.song.artist_text,
                    "status": r.status,
                    "status_text": dl.STATUS_TEXT.get(r.status, r.status),
                    "path": str(r.path) if r.path else "",
                    "size": r.path.stat().st_size if r.path and r.path.exists() else 0,
                    "br": r.br,
                    "quality": r.quality,
                    "message": r.message,
                }
                for r in results
            ],
        }
    )
    if failed:
        console.print(f"[red]{failed} 首失败[/red]，可重复执行，已完成的会自动跳过")
        raise typer.Exit(1)


@app.command("cache")
def cmd_cache(
    cache_dir: str = typer.Option("", "--dir", help="客户端缓存目录，留空自动定位"),
    out: Path = typer.Option(None, "--out", "-o", help="输出目录，默认跟界面里的保存目录一致"),
    min_rate: int = typer.Option(
        128, "--min-rate", help="只处理不低于该档位的缓存（128/320/999）"
    ),
    template: str = typer.Option(
        "", "--template", "-t", help="命名模板，留空跟随界面设置"
    ),
    cookie: str = typer.Option("", "--cookie", help="登录 Cookie，用于补齐元数据与歌词"),
    no_cover: bool = typer.Option(False, "--no-cover", help="不写入封面"),
    no_lyric: bool = typer.Option(False, "--no-lyric", help="不写入歌词"),
    force: bool = typer.Option(False, "--force", "-f", help="覆盖已存在的文件"),
    to_mp3: bool = typer.Option(
        False, "--to-mp3", help="解码后转成 mp3（需要 ffmpeg）"
    ),
    mp3_bitrate: str = typer.Option("auto", "--mp3-bitrate", help="转 mp3 码率，auto 表示跟随源码率"),
    dry_run: bool = typer.Option(False, "--dry-run", help="只列出，不解码"),
    limit: int = typer.Option(0, "--limit", "-n", help="只处理前 N 首"),
    json_out: bool = typer.Option(False, "--json", help="输出 JSON"),
) -> None:
    """把客户端播放缓存解码成音频文件。"""
    _use_json(json_out)
    out = Path(out).expanduser() if out else _default_out()
    template = _init_template(template)

    from . import cache as cache_mod
    from . import transcode
    from .downloader import fetch_cover, fetch_lyrics
    from .tagger import write_tags

    root = Path(cache_dir).expanduser() if cache_dir else cache_mod.default_cache_dir()
    if root is None or not root.is_dir():
        console.print("[red]没找到客户端缓存目录[/red]，请用 --dir 指定具体路径")
        raise typer.Exit(2)
    console.print(f"[dim]缓存目录 {root}[/dim]")

    entries = cache_mod.scan(root)
    if not entries:
        console.print("[yellow]目录里没有可解析的 .uc 缓存文件[/yellow]")
        raise typer.Exit(1)

    # 小于 200KB 的多半是试听片段或没写开的残留
    usable = [
        e for e in entries if e.complete and e.rate >= min_rate and e.size >= 200_000
    ]
    best: dict[int, cache_mod.CacheEntry] = {}
    for entry in usable:
        current = best.get(entry.song_id)
        if current is None or entry.rate > current.rate:
            best[entry.song_id] = entry

    partial = sum(1 for e in entries if not e.complete)
    low = sum(1 for e in entries if e.complete and e.rate < min_rate)
    console.print(
        f"扫描 {len(entries)} 个 · 完整 {len(entries) - partial} · "
        f"写到一半 {partial} · 低于 {min_rate} 档 {low} · 去重后 {len(best)} 首"
    )

    items = sorted(best.values(), key=lambda e: e.song_id)
    if limit > 0:
        items = items[:limit]
    if not items:
        console.print("[yellow]没有符合条件的目标[/yellow]")
        raise typer.Exit(1)

    backend = _backend(cookie)
    details: dict[int, Song] = {}
    ids = [e.song_id for e in items]
    with console.status("查询歌曲信息…"):
        for start in range(0, len(ids), 50):
            chunk = ids[start : start + 50]
            try:
                for song in backend.song_details(chunk):
                    details[song.id] = song
            except BackendError:
                # 整批失败就逐首补：以前直接 continue，一批 50 首全变
                # 「未识别 <id>」，导出文件名也跟着废掉
                for one in chunk:
                    try:
                        song = backend.song_detail(one)
                    except BackendError:
                        continue
                    if song is not None:
                        details[song.id] = song

    if dry_run:
        table = Table(show_header=True, header_style="bold", box=None, pad_edge=False)
        table.add_column("曲名", overflow="ellipsis", max_width=36, no_wrap=True)
        table.add_column("艺人", overflow="ellipsis", max_width=20, style="cyan", no_wrap=True)
        table.add_column("档位", width=6, style="dim")
        table.add_column("大小", justify="right", width=9, style="dim")
        for entry in items:
            song = details.get(entry.song_id)
            table.add_row(
                song.name if song else f"未识别 {entry.song_id}",
                song.artist_text if song else "-",
                entry.rate_label,
                f"{entry.size / 1048576:.1f} MB",
            )
        console.print(table)
        console.print("[dim]以上为待解码清单，去掉 --dry-run 开始转换[/dim]")
        _emit(
            {
                "ok": True,
                "dry_run": True,
                "out_dir": str(out.resolve()),
                "count": len(items),
                "items": [
                    {
                        "id": e.song_id,
                        "name": details[e.song_id].name if e.song_id in details else "",
                        "artists": details[e.song_id].artist_text if e.song_id in details else "",
                        "rate": e.rate,
                        "rate_label": e.rate_label,
                        "size": e.size,
                    }
                    for e in items
                ],
            }
        )
        raise typer.Exit()

    out.mkdir(parents=True, exist_ok=True)
    done = skipped = failed = trial = 0
    written = 0
    records: list[dict] = []

    from mutagen import File as MutagenFile

    for index, entry in enumerate(items, 1):
        song = details.get(entry.song_id) or Song(
            entry.song_id, f"未识别曲目 {entry.song_id}", [], ""
        )
        tag = f"[dim]{index:>3}/{len(items)}[/dim]"
        try:
            scratch = out / f".ncm-cache-{entry.song_id}.bin"
            ext = cache_mod.decode(entry.path, scratch)
            rel = render_template(template, song, entry.rate_label)
            target = out / f"{rel}.{ext}"
            if target.exists() and not force:
                scratch.unlink(missing_ok=True)
                skipped += 1
                records.append(
                    {"id": song.id, "name": song.name, "status": "skipped",
                     "path": str(target), "rate_label": entry.rate_label}
                )
                console.print(f"{tag} [dim]跳过 {song.name}[/dim]", highlight=False)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            os.replace(scratch, target)

            # 试听片段的缓存也会完整落盘，只能靠时长识别
            try:
                probe = MutagenFile(target)
                duration = probe.info.length if probe and probe.info else 0
            except Exception:  # noqa: BLE001
                duration = 0
            if 0 < duration < 30:
                target.unlink(missing_ok=True)
                trial += 1
                records.append(
                    {"id": song.id, "name": song.name, "status": "trial",
                     "path": "", "rate_label": entry.rate_label,
                     "message": f"仅 {duration:.0f}s 试听片段"}
                )
                console.print(
                    f"{tag} [yellow]仅试听[/yellow] {song.name} "
                    f"[dim]{duration:.0f}s，已丢弃[/dim]",
                    highlight=False,
                )
                continue

            converted = ""
            if to_mp3 and target.suffix.lower() != ".mp3":
                try:
                    target = transcode.to_mp3(target, bitrate=mp3_bitrate)
                    out_br = transcode.probe_bitrate(target) // 1000
                    converted = f" → mp3 {out_br}k"
                except Exception as exc:  # noqa: BLE001
                    converted = f"（转码失败：{exc}）"

            lyrics = "" if no_lyric else fetch_lyrics(backend, song)
            cover = b"" if no_cover else fetch_cover(song)
            try:
                write_tags(target, song, lyrics, cover)
            except Exception:  # noqa: BLE001
                pass

            done += 1
            written += target.stat().st_size
            records.append(
                {"id": song.id, "name": song.name, "status": "ok",
                 "path": str(target), "size": target.stat().st_size,
                 "rate_label": entry.rate_label}
            )
            console.print(
                f"{tag} [green]解码[/green] {song.name} "
                f"[dim]- {song.artist_text} · {entry.rate_label}{converted} · "
                f"{target.stat().st_size / 1048576:.1f} MB[/dim]",
                highlight=False,
            )
        except Exception as exc:  # noqa: BLE001
            failed += 1
            records.append(
                {"id": song.id, "name": song.name, "status": "failed",
                 "path": "", "rate_label": entry.rate_label, "message": str(exc)}
            )
            console.print(f"{tag} [red]失败[/red] {song.name}: {exc}", highlight=False)

    table = Table(box=None, show_header=False, pad_edge=False, title="汇总")
    table.add_column(style="dim", width=10)
    table.add_column(justify="right")
    table.add_row("解码完成", str(done))
    table.add_row("已存在", str(skipped))
    if trial:
        table.add_row("仅试听", str(trial))
    table.add_row("失败", str(failed))
    table.add_row("合计", f"{done + skipped + failed + trial} 首 · {written / 1048576:.1f} MB")
    console.print(table)
    _emit(
        {
            "ok": failed == 0 and done + skipped > 0,
            "out_dir": str(out.resolve()),
            "decoded": done,
            "skipped": skipped,
            "trial": trial,
            "failed": failed,
            "total_bytes": written,
            "items": records,
        }
    )


@app.command("qualities")
def cmd_qualities(
    json_out: bool = typer.Option(False, "--json", help="输出 JSON"),
) -> None:
    """列出可选音质档位。"""
    _use_json(json_out)
    table = Table(box=None, show_header=True, header_style="bold")
    table.add_column("档位")
    table.add_column("名称")
    table.add_column("说明")
    notes = {
        "standard": "96k-128k，免费",
        "exhigh": "极高 HQ，256k-320k，普通会员",
        "lossless": "无损 SQ，FLAC，普通会员",
        "hires": "Hi-Res 24bit FLAC，普通会员；只有部分专辑有，没有时回落无损",
        "jyeffect": "高清臻音 Spatial Audio，2.6 Mbps FLAC，普通会员",
        "dolby": "臻音全景声 Audio Vivid，av3a，SVIP；能下不能本机播",
        "sky": "沉浸环绕声 Surround Audio，av3a，SVIP；能下不能本机播",
        "jymaster": "超清母带 Master，4.4 Mbps FLAC，SVIP",
    }
    for level in QUALITY_ORDER:
        table.add_row(level, QUALITY_LABEL[level], notes[level])
    console.print(table)
    _emit(
        {
            "ok": True,
            "levels": [
                {"level": level, "label": QUALITY_LABEL[level], "note": notes[level]}
                for level in QUALITY_ORDER
            ],
        }
    )


def main() -> None:
    # 只要命令行里出现 --json，stdout 就保证是 JSON：连「命令/参数写错」这种
    # 框架级错误也补一行 {"ok": false}，外部脚本不必区分来源。
    request_json = "--json" in sys.argv[1:]
    if request_json:
        _use_json(True)
    try:
        app()
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else 2
        if request_json and code and not _EMITTED:
            _emit({"ok": False, "error": "命令或参数不正确，用 --help 查看用法"})
        raise


if __name__ == "__main__":
    main()
