"""数据模型与音质定义。"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

# 档位按网易云客户端的实际分级排（标准免费；三档 VIP；三档 SVIP）。
# 网易云的 Hi-Res 只有部分专辑有，没有时服务端会回落到无损
# （AudioSource.degraded 会标出来，下载备注里写「这首歌没有 Hi-Res」）。
QUALITY_ORDER = ["standard", "exhigh", "lossless", "hires", "jyeffect",
                 "dolby", "sky", "jymaster"]

QUALITY_LABEL = {
    "standard": "标准",
    "exhigh": "极高",
    "lossless": "无损",
    "hires": "Hi-Res",
    "jyeffect": "高清臻音",
    "dolby": "臻音全景声",
    "sky": "沉浸环绕声",
    "jymaster": "超清母带",
}

# 各档位「合格」的最低实际码率，用于识别服务端静默降级
QUALITY_FLOOR = {
    "standard": 96_000,
    "exhigh": 256_000,
    "lossless": 900_000,
    "hires": 1_200_000,      # 24bit FLAC；很多专辑没有这一档，会回落到无损
    "jyeffect": 1_500_000,
    "dolby": 600_000,
    "sky": 1_500_000,
    "jymaster": 3_000_000,
}

# 反推标签时用的门槛：无损的「合格线」是 900k，但 692k 的 FLAC 也是无损，
# 标成「极高」会让人以为自己下错了
LABEL_FLOOR = dict(QUALITY_FLOOR, lossless=600_000)

# 这几种编码 Qt / ffmpeg 解不了（av3a），能下不能本机播，播放时会自动改走联网
UNDECODABLE = {"dolby", "sky"}


def rank(level: str) -> int:
    return QUALITY_ORDER.index(level) if level in QUALITY_ORDER else -1


def normalize_level(level: str) -> str:
    level = (level or "").strip().lower()
    return level if level in QUALITY_ORDER else "exhigh"


@dataclass(slots=True)
class Song:
    id: int
    name: str
    artists: list[str]
    album: str
    duration_ms: int = 0
    track_no: int = 0
    cover_url: str = ""
    publish_time: int = 0

    @property
    def artist_text(self) -> str:
        # 接口偶尔给出 name: null，join 会直接抛 TypeError 把界面带崩
        names = [str(a) for a in self.artists if a]
        return " / ".join(names) if names else "未知艺人"

    @property
    def duration_text(self) -> str:
        total = self.duration_ms // 1000
        return f"{total // 60}:{total % 60:02d}"

    @classmethod
    def from_api(cls, raw: dict[str, Any]) -> "Song":
        # /api/song/detail 用 artists/album/duration，/api/v3/song/detail 用 ar/al/dt
        artists_raw = raw.get("ar") or raw.get("artists") or []
        album_raw = raw.get("al") or raw.get("album") or {}
        cover = album_raw.get("picUrl") or raw.get("picUrl") or ""
        if cover.startswith("http://"):
            cover = "https://" + cover[len("http://"):]
        # 接口偶发返回非数字的脏字段；列表解析里一条抛错会毁掉整批结果，
        # 所以数值一律走安全转换
        def to_int(value: Any) -> int:
            try:
                return int(value or 0)
            except (TypeError, ValueError):
                return 0
        return cls(
            id=to_int(raw.get("id")),
            name=raw.get("name") or "未知曲目",
            artists=[
                str(a.get("name")).strip()
                for a in artists_raw
                if isinstance(a, dict) and a.get("name")
            ],
            album=album_raw.get("name") or "",
            duration_ms=to_int(raw.get("dt") or raw.get("duration")),
            track_no=to_int(raw.get("no")),
            cover_url=cover,
            publish_time=to_int(raw.get("publishTime")),
        )


@dataclass(slots=True)
class AudioSource:
    """一次取地址的结果。level 是请求档位，br/type 才代表真实到手的东西。"""

    song_id: int
    url: str
    br: int
    ext: str
    size: int = 0
    req_level: str = "exhigh"
    trial: bool = False
    free_trial: dict[str, Any] | None = None
    expi: int = 1200

    @property
    def ok(self) -> bool:
        return bool(self.url) and not self.trial

    @property
    def degraded(self) -> bool:
        """实际码率没达到请求档位，说明被服务端降级了。"""
        floor = QUALITY_FLOOR.get(self.req_level, 0)
        return self.br > 0 and self.br < floor

    @property
    def quality_label(self) -> str:
        # 请求档位就是最准的答案：按码率反推会串档
        # （高清臻音 3.04 Mbps 会被判成超清母带，因为母带门槛更低）
        if self.req_level in QUALITY_LABEL and not self.degraded:
            return QUALITY_LABEL[self.req_level]
        # 降级了才按实际码率反推，挑「码率门槛最高且达标」的那一档。
        # 沉浸声那两档是编码差异不是码率差异，不参与反推
        best = ""
        best_floor = 0.0
        for level in QUALITY_ORDER:
            if level in UNDECODABLE:
                continue
            need = LABEL_FLOOR[level] * 0.9
            if self.br >= need and need >= best_floor:
                best, best_floor = level, need
        return QUALITY_LABEL[best] if best else "低码率"

    @classmethod
    def from_api(cls, raw: dict[str, Any], req_level: str) -> "AudioSource":
        trial_info = raw.get("freeTrialInfo")
        return cls(
            song_id=int(raw.get("id") or 0),
            url=raw.get("url") or "",
            br=int(raw.get("br") or 0),
            ext=(raw.get("type") or "").lower(),
            size=int(raw.get("size") or 0),
            req_level=req_level,
            trial=trial_info is not None,
            free_trial=trial_info,
            expi=int(raw.get("expi") or 1200),
        )


@dataclass(slots=True)
class Playlist:
    id: int
    name: str
    creator: str
    songs: list[Song] = field(default_factory=list)
    track_count: int = 0
