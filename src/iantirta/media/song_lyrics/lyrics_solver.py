
import logging
import re
import warnings
from collections.abc import Iterator
from dataclasses import dataclass, field, fields

import iantirta.text as text_utils
import requests.exceptions
import yaml

from .. import BaseHTTP, __version__
from .errors import LyricIsInstrumental, LyricNotFound

__all__ = [
    "LyricMetadata",
    "LyricsSolver",
    "LyricSolver",
    "get_lyric",
]

_logger = logging.getLogger(__name__)


TITLE_OR_ARTIST_RE = re.compile(r"^(?P<first>.+?)\s*[-–—]\s*(?P<second>.+?)$")

YOUTUBE_TRANSLATE_RE = re.compile(r"\s*(?:\/\/\/|\/\/|｜|\|)\s*.*$")

YOUTUBE_NOISE_WORDS = [
    "official", "official audio", "official video",
    "official music video", "music video", "lyrics",
    "lyric video", "lirik", "video", "audio", "visualizer",
    "performance", "live", "live-performance", "mv", "hd",
    "4k", "8k", "remastered", "remaster", "karaoke", "instrumental",
    "cover", "speed up", "slowed", "reverb", "nightcore"
]


@dataclass(slots=True, frozen=True)
class LyricFile:
    version: float
    metadata: dict
    lines: list = field(default_factory=list)
    plain: str = field(default='', repr=False)


@dataclass(slots=True, frozen=True)
class LyricCandidate:
    """
    Used for data clearance for lyric from api.
    """
    id: int
    trackName: str
    artistName: str
    albumName: str
    duration: float
    name: str
    plainLyrics: str

    instrumental: bool
    hasWordSync: bool
    lyricsfile: str

    @classmethod
    def from_dict(cls, **datas):
        valid_keys = {f.name for f in fields(cls)}
        valid_datas = {k: v for k, v in datas.items() if k in valid_keys}
        
        return cls(**valid_datas)


def _duration_score(
    source: float,
    candidate: float,
) -> float:
    """
    Calculate a duration similarity score.

    Args:
        source: Source duration in seconds.
        candidate: Candidate duration in seconds.

    Returns:
        Score between 0.0 and 1.0.
    """
    if source <= 0 or candidate <= 0:
        return 0.0

    difference = abs(source - candidate)

    if difference <= 2:
        return 1.0
    if difference <= 5:
        return 0.8
    if difference <= 10:
        return 0.5
    if difference <= 20:
        return 0.2

    return 0.0


@dataclass
class LyricMetadata:

    score: float | None = None
    title_score: float | None = None
    artist_score: float | None = None
    duration_score: float | None = None

    def make_score(self, title: str, artist: str, duration: float, *, logger=None) -> None:
        from iantirta.text import similarity
        (logger or _logger).debug(f"Making Score between: {title} {artist} {duration}")
        self.title_score = similarity(
            self.trackName,
            title,
            normalize={"punctuation": True},
        )
        self.artist_score = similarity(
            self.artistName,
            artist,
            normalize={"punctuation": True},
        )
        self.duration_score = _duration_score(
            self.duration,
            duration,
        )
        self.score = (
            (self.title_score * 45)
            + (self.artist_score * 25)
            + (self.duration_score * 10)
        )


def clean_title(title: str) -> str:
    import iantirta.text as text_utils

    title = title.strip()

    YOUTUBE_TRANSLATE_RE.sub("", title)

    title = text_utils.normalize(title, kaldi=True)
    title = text_utils.filter_text(title, YOUTUBE_NOISE_WORDS)

    return title.strip(" -–—")


def _iter_title(title: str) -> Iterator[str]:
    tokens = title.split()

    for size in range(len(tokens), 0, -1):
        yield " ".join(tokens[:size])


@dataclass
class LyricCandidates:
    candidates: list[LyricCandidate]
    expected_artists: list[str]
    expected_duration: float
    logger: logging.Logger

    def __post_init__(self):
        self.logger.debug(
            "Total LyricsCandidates: %d",
            len(self.candidates)
        )
        self._resolve_best()

    def _resolve_best(self):
        # This could still be used to add language,
        # word duration per LRCLIB api
        points = {}
        for i, can in enumerate(self.candidates):
            points[i] = 0
            for artist in self.expected_artists:
                points[i] += text_utils.similarity(
                    artist, text_utils.normalize(
                        can.artistName, kaldi=True
                    )
                )
            if can.instrumental:
                self.logger.warning(
                    "Skipping %d because its instrumental",
                    can.id
                )
                points[i] = 0
                continue
            if can.duration == self.expected_duration:
                points[i] = 0.5
            if can.hasWordSync:
                lf = LyricFile(**yaml.safe_load(can.lyricsfile))
                has_word_start_end_ts = False
                for line in lf.lines:
                    for word in line['words']:
                        if word.get('start_ms') and word.get('end_ms'):
                            has_word_start_end_ts = True
                        else:
                            # since we're not entirely sure if
                            # end_ms is available for each words
                            # and we wanna only add a duration out of it
                            # we set it to False if its not exist
                            has_word_start_end_ts = False
                if has_word_start_end_ts:
                    points[i] += 0.5

        best_can_idx = max((
            k for k, v in points.items()
            if v > 0
            and not self.candidates[k].instrumental
        ), key=points.get, default=None)
        best_can = self.candidates[best_can_idx]
        return best_can


@dataclass
class LyricSolver:
    title: str
    artist: str
    duration: float

    threshold: float = 70.0

    _resolved: str | None = None

    logger: logging.Logger | None = None

    def __post_init__(self):
        if not self.logger:
            self.logger = _logger

        self.http_api = BaseHTTP()
        app_user_agent = f'iantirta.media ({__version__}) https://iantirta.com'
        self.http_api.session.headers["Lrclib-Client"] = app_user_agent
        self.http_api.session.headers["Lrclib-Client"] = app_user_agent
        self.http_api.session.headers['Lrclib-App-Id'] = '4MctqNgAeIZ_dt8u6P8qPbyz7U-OqrSdJAWRj79dMmU' 

    def _lrclib_search(self, params):
        """Lrclib api search

        Supported parameters:
            the same as get without id and duration

            q: str (conditional)
        """
        url = "https://lrclib.net/api/search"
        res = self.http_api.request("get", url, params=params)
        self.http_api.raise_for_status(res)

        return res.json()

    def _lrclib_get(self, params):
        """Lrclib api get
        
        Supported parameters:
            track_name: str (required)
            artist_name: str (required)
            album_name: str
            duration: float

            **or**
            id: str
        """
        url = "https://lrclib.net/api/get"
        res = self.http_api.request("get", url, params=params)
        self.http_api.raise_for_status(res)

        return res.json()

    def _resolved_lyrics(self) -> str:
        
        match = TITLE_OR_ARTIST_RE.match(self.title)

        title = clean_title(self.title)
        self.logger.debug(f"Clean Title: {title}")

        title_candidates = []
        artist_candidates = []

        if match:
            first = match.group("first").strip()
            second = match.group("second").strip()

            first = clean_title(first)
            second = clean_title(second)

            if first.lower() in self.artist.lower() or self.artist.lower() in first.lower():
                # first is artist and artist is artist
                artist_candidates.append(self.artist)
                title_candidates.append(second)

            elif second.lower() in self.artist.lower() or self.artist.lower() in second.lower():
                # second is artist and artist is artist
                artist_candidates.append(self.artist)
                title_candidates.append(first)

            else:
                # artist is a channel name or first and second is not artist
                # we can't possibly know from this.
                artist_candidates.extend([first, second])
                title_candidates.extend([first, second, title])
        else:
            # means that title doesnt have any artist name in it.
            title_candidates.append(title)
            artist_candidates.append(self.artist)

        res = self._lrclib_search({'q': title})
        if res:
            cans = LyricCandidates(
                candidates=[
                    LyricCandidate.from_dict(**r)
                    for r in res
                ],
                expected_artists=artist_candidates,
                expected_duration=self.duration,
                logger=self.logger
            )

            return cans._resolve_best()
        self.logger.debug(
            'No direct search for `%s` is not found.',
            title
        )
        raise LyricNotFound("No lyric have been found")

        self.logger.debug(f"Title candidates={title_candidates}, Artist candidates={artist_candidates}")

        seen: set[tuple[str, str]] = set()
        candidates: list[tuple[str, str]] = []
        for _artist in artist_candidates:
            for _title in title_candidates:
                key = (
                    _title.casefold(),
                    _artist.casefold(),
                )
                if key in seen:
                    continue

                seen.add(key)
                candidates.append(
                    (_title, _artist)
                )

        self.logger.debug(f"Get candidates={candidates}")
        for _title, _artist in candidates:
            for __title in _iter_title(_title):
                params = {"track_name": __title, "artist_name": _artist, "duration": self.duration}
                param_variations = [
                    {"track_name": __title, "artist_name": _artist, "duration": self.duration},
                    {"track_name": __title, "artist_name": _artist}
                ]
                for params in param_variations:
                    try:
                        res = self._lrclib_get(params)
                        return LyricMetadata.from_dict(**res)
    
                    except requests.exceptions.HTTPError as e:
                        if e.response.status_code == 404:
                            self.logger.warning(f"Lyric not found using params={params}")
                            continue
                        raise


        #         lyric.make_score(self.title, self.lyrics)

        #         if lyric.score > self.threshold:
        #             return lyric.lyric
        #         else:
        #             _logger.warning(f"Dropping lyrics as its score doesnt meet the threshold.")

        # _logger.debug("Cannot get from direct api get, trying to search...")
        # for _title in title_candidates:
        #     titles = _iter_title(_title)
        #     for __title in titles:
        #         params = {"track_name": __title}
        #         self.logger.debug(f"Searching for: {params}")
        #         try:
        #             res = self._lrclib_search(params)
        #         except NotFound:
        #             continue

        #         for r in res:
        #             r_artist = str(r.get("artistName", "")).lower()
        #             r_album = str(r.get("albumName", "")).lower()
        #             r_name = str(r.get("name", "")).lower()
        #             r_track = str(r.get("trackName", "")).lower()

        #             lyric_debug_str = (
        #                 f'title=`{r.get("name")}` '
        #                 f'artistName=`{r.get("artistName")}` '
        #                 f'albumName=`{r.get("albumName")}` '
        #                 f'duration=`{r.get("duration")}` '
        #                 f'trackName=`{r.get("trackName")}` '
        #             )
        #             exact_match = (
        #                 r_artist in artist_candidates or 
        #                 r_album in artist_candidates or 
        #                 r_name in title_candidates or 
        #                 r_track in title_candidates
        #             )
        #             partial_artist = any(cand.lower() in r_artist for cand in artist_candidates)
        #             partial_title = any(cand.lower() in r_name for cand in title_candidates)

        #             if exact_match or partial_artist or partial_title:
        #                 lyric = LyricMetadata.from_dict(**r)
        #                 lyric.make_score(self.title, self.artist, self.duration)
        #                 if lyric.score > self.threshold:
        #                     return lyric.plainLyrics
        #                 else:
        #                     self.logger.warning(f"Dropping lyrics as its score doesnt meet the threshold ({lyric.score}/{self.threshold}). {lyric_debug_str}")
        #             else:
        #                 self.logger.warning(f"Dropping result as the artist name doesnt really match with ours, {lyric_debug_str}")
        #             # if r["artistName"] in artist_candidates:
        #             #     lyric = LrcLibLyric.from_dict(r)

        #             #     lyric.make_score(self.title, self.lyrics)
        #             #     if lyric.score > self.threshold:
        #             #         return lyric.lyric

        #             #     else:
        #             #         self.logger.warning(f"Dropping lyrics as its score doesnt meet the threshold.")
        #             # else:
        #             #     self.logger.warning(f"Dropping result as the artist name doesnt really match with ours, {r}")

        raise LyricNotFound("No lyric have been found")
            
    @property
    def resolved(self) -> LyricMetadata:
        if self._resolved is None:
            self._resolved = self._resolved_lyrics()

        return self._resolved


@dataclass
class LyricsSolver(LyricSolver):
    def __post_init__(self):
        super().__post_init__()
        warnings.warn(
            f"{self.__class__!r} has been deprecated since 0.1.3 and is completely "
            "empty, new class is `LyricSolver`",
            DeprecationWarning,
            stacklevel=2,
        )


def get_lyric(title: str, artist: str, duration: float, *, logger=None) -> LyricMetadata:
    return LyricSolver(title=title, artist=artist, duration=duration, logger=logger).resolved


if __name__ == "__main__":
    from iantirta.telemetry.netsvc import setup_logger
    setup_logger("iantirta")
    _logger.setLevel(logging.DEBUG)

    # lyric = LyricsSolver(
    #     "MAHALINI - MENCINTAIMU (OST. 2ND MIRACLE IN CELL NO.7) OFFICIAL LYRIC VIDEO",
    #     "HITS Records",
    #     286
    # )
    # lyric = LyricsSolver(
    #     "Naura Ayu - Jalan Tengah | Official Music Video",
    #     "Trinity Optima Production",
    #     349
    # )
    lyric = LyricsSolver(
        'Unknown Brain & Steve Andreas - Slow (feat. Laurell & Haj) [Official Lyric Video]',
        "Spinnin' Records",
        131
    )
    print(
        lyric.resolved
    )
