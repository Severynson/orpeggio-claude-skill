"""Beat-grid repair: clean tracked beats and put bar lines on consistent downbeats.

Beat trackers (Beat This!) are good but real recordings trip them in typical ways:

* busy passages come out with *doubled* beats (an extra beat at about half the
  spacing) or near-duplicate beats a few hundredths of a second apart;
* quiet passages *miss* beats;
* downbeats come out at half-bar spacing for long stretches;
* songs contain odd-length bars (a 2- or 3-beat bar in a 4/4 song), so counting
  `beats_per_bar` beats from the first downbeat shifts every later bar line.

`clean_beats` repairs the beat list (dynamic programming over the detected
beats, scored against the local beat period). `align_bars` picks bar lines on
the clean beats that collect the most detected downbeats (and, weaker, chord
changes) while keeping bars `beats_per_bar` long unless the evidence says
otherwise for several bars. `regular_grid` turns those bars into a beat grid
with exactly `beats_per_bar` beats per bar — short bars get virtual beats, long
bars have beats merged — because scores and arrangements have one time
signature. `BarGrid.report` compares the bar lines a score uses with the
aligned ones (the drift report shown by `quantize` / `analyze-audio`).
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field

import numpy as np

from arpeggio.schema import Chords, Rhythm

# clean_beats: cost of a squared log-deviation from the local period, of each
# inserted (missing) beat, and of each dropped detection
_DEV, _INSERT, _DROP = 20.0, 2.0, 2.0
_LOOKBACK = 8  # detections an edge may skip over
_WINDOW = 6  # intervals on each side for the running-median period

# align_bars: evidence per detected downbeat / chord change on a bar line, and
# penalty per bar that is 1 (or 2) beats shorter/longer than beats_per_bar
_W_DOWNBEAT, _W_CHORD = 1.0, 0.5
_ODD_BAR, _ODD_BAR_FAR = 3.0, 3.5
_FORCED = 1e4
SNAP = 0.35  # a time belongs to the nearest beat if within this fraction of the period


def _dedupe(beats) -> np.ndarray:
    b = np.sort(np.asarray(beats, float))
    if len(b) < 2:
        return b
    return b[np.concatenate([[True], np.diff(b) > 1e-3])]


def interval_periods(b: np.ndarray, window: int = _WINDOW) -> np.ndarray:
    """Local beat period for every inter-beat interval.

    Each interval is first folded by a power of two onto the median interval of
    the song (a doubled stretch's 0.4 s becomes 0.8 s), then a running median is
    taken — so the estimate keeps the song's tempo octave through doubled or
    halved passages but follows real tempo changes.
    """
    ibi = np.diff(np.asarray(b, float))
    if len(ibi) == 0:
        return ibi
    g = float(np.median(ibi))
    fold = ibi * 2.0 ** np.round(-np.log2(ibi / g))
    return np.array([np.median(fold[max(0, i - window): i + window + 1]) for i in range(len(fold))])


def beat_periods(b: np.ndarray) -> np.ndarray:
    """Local period at every beat (mean of the two adjacent intervals)."""
    per = interval_periods(b)
    if len(per) == 0:
        return np.full(len(b), 0.5)
    return (np.concatenate([per[:1], per]) + np.concatenate([per, per[-1:]])) / 2


def _regions(times: list[float], gap: float = 4.0) -> list[list[float]]:
    out: list[list[float]] = []
    for t in sorted(times):
        if out and t - out[-1][1] <= gap:
            out[-1][1] = t
        else:
            out.append([t, t])
    return [[round(a, 2), round(b, 2)] for a, b in out]


def clean_beats(beats) -> tuple[np.ndarray, dict]:
    """Drop spurious beats and fill missing ones.

    Chooses the subsequence of detected beats (plus evenly spaced fill-ins in
    gaps of ~k periods) whose intervals best match the local period: a beat much
    closer than the local period to its neighbours (doubled passages,
    near-duplicates) is dropped, a gap of about two or more periods gets beats
    inserted. A clean beat list comes back unchanged.
    """
    raw = np.asarray(beats, float)
    b = _dedupe(raw)
    dupes = len(raw) - len(b)
    n = len(b)
    if n < 4:
        return b, {"detected": len(raw), "beats": n, "dropped": dupes, "inserted": 0,
                   "regions": [], "dropped_at": [], "inserted_at": []}
    per = interval_periods(b)
    cost = _DROP * np.arange(n, dtype=float)  # starting at beat j drops the j before it
    prev = np.full(n, -1)
    span = np.ones(n, dtype=int)  # beat periods covered by the edge into j
    for j in range(1, n):
        for i in range(max(0, j - _LOOKBACK), j):
            d = b[j] - b[i]
            p = float(per[i:j].mean())
            best, k_best = math.inf, 1
            for k in {max(1, int(d // p)), int(d // p) + 1}:
                dev = math.log(d / (k * p))
                c = _DEV * dev * dev + _INSERT * (k - 1)
                if c < best:
                    best, k_best = c, k
            c = cost[i] + best + _DROP * (j - i - 1)
            if c < cost[j] - 1e-12:
                cost[j], prev[j], span[j] = c, i, k_best
    j = int(np.argmin(cost + _DROP * (n - 1 - np.arange(n))))
    path = []
    while j != -1:
        path.append(j)
        j = int(prev[j])
    path.reverse()
    out, inserted = [float(b[path[0]])], []
    for i, j in zip(path, path[1:]):
        if span[j] > 1:
            fill = [float(t) for t in np.linspace(b[i], b[j], span[j] + 1)[1:-1]]
            out += fill
            inserted += fill
        out.append(float(b[j]))
    kept = set(path)
    dropped = [float(b[i]) for i in range(n) if i not in kept]
    return np.asarray(out), {
        "detected": len(raw), "beats": len(out), "dropped": len(dropped) + dupes, "inserted": len(inserted),
        "regions": _regions(dropped + inserted),
        "dropped_at": [round(t, 3) for t in dropped], "inserted_at": [round(t, 3) for t in inserted]}


def clean_rhythm(beats, downbeats) -> tuple[np.ndarray, np.ndarray, dict]:
    """`clean_beats`, with the detected downbeats moved onto the clean beats
    (a downbeat on a dropped beat goes to the nearest kept beat, if close)."""
    b, rep = clean_beats(beats)
    return b, b[snap(downbeats, b)], rep


def snap(times, b: np.ndarray, periods: np.ndarray | None = None, tol: float = SNAP) -> list[int]:
    """Indices of the beats nearest to `times` (only those within tol × period)."""
    if len(b) == 0:
        return []
    per = beat_periods(b) if periods is None else periods
    out = set()
    for t in times:
        j = int(np.argmin(np.abs(b - t)))
        if abs(b[j] - t) <= tol * per[j]:
            out.add(j)
    return sorted(out)


def chord_changes(chords: Chords | None) -> list[float]:
    """Start times of chord changes (no-chord segments ignored)."""
    out, last = [], None
    for c in chords.chords if chords else []:
        if c.chord == "N":
            continue
        if c.chord != last:
            out.append(c.start)
        last = c.chord
    return out


def align_bars(n_beats: int, bpb: int, downbeats=(), changes=(), forced=()) -> list[int]:
    """Bar lines (beat indices into a clean beat list).

    Dynamic programming: maximise the detected downbeats (and chord changes,
    weaker) that fall on bar lines minus a penalty for every bar whose length is
    not `bpb` (lengths bpb-2 … bpb+2 are allowed). Half-bar or missing downbeats
    give both phases the same evidence, so bars stay regular; changing the phase
    (an odd-length bar) needs evidence over about three bars. `forced` beats are
    always bar lines.
    """
    if n_beats == 0:
        return []
    e = np.zeros(n_beats)
    for j in downbeats:
        e[j] += _W_DOWNBEAT
    for j in changes:
        e[j] += _W_CHORD
    for j in forced:
        e[j] += _FORCED
    lengths = [bpb] + [L for L in range(max(1, bpb - 2), bpb + 3) if L != bpb]
    score = np.full(n_beats, -np.inf)
    prev = np.full(n_beats, -1)
    score[:bpb] = e[:bpb]  # first bar line inside the first bar (earlier beats = pickup)
    for j in range(1, n_beats):
        for L in lengths:
            i = j - L
            if i < 0 or score[i] == -np.inf:
                continue
            v = score[i] + e[j] - (0.0 if L == bpb else _ODD_BAR if abs(L - bpb) == 1 else _ODD_BAR_FAR)
            if v > score[j] + 1e-9:
                score[j], prev[j] = v, i
    tail = range(max(0, n_beats - bpb), n_beats)
    j = max(tail, key=lambda k: (score[k], -k))
    bars = []
    while j != -1:
        bars.append(int(j))
        j = int(prev[j])
    return bars[::-1]


def regular_grid(b: np.ndarray, bars: list[int], bpb: int) -> tuple[np.ndarray, int, list[dict]]:
    """Beat grid with exactly `bpb` beats in every bar between `bars`.

    A short bar's first beats are split evenly (virtual beats: e.g. a 3-beat
    bar's first beat lasts two grid beats); a long bar's last beats are merged
    (e.g. in a 5-beat bar the 4th grid beat spans two recorded beats). Beats
    before the first and after the last bar line are kept as they are.
    Returns (grid times, grid index of the first bar line, odd bars).
    """
    b = np.asarray(b, float)
    if not bars:
        return b.copy(), 0, []
    out = [float(t) for t in b[:bars[0]]]
    first = len(out)
    odd = []
    for k, (a0, a1) in enumerate(zip(bars, bars[1:])):
        L = a1 - a0
        seg = b[a0:a1 + 1]
        if L == bpb:
            out += [float(t) for t in seg[:-1]]
            continue
        if L < bpb:
            extra = bpb - L
            for r in range(L):
                parts = 1 + extra // L + (1 if r < extra % L else 0)
                out += [float(t) for t in np.linspace(seg[r], seg[r + 1], parts + 1)[:-1]]
            fix = f"padded: {extra} virtual beat{'s' if extra > 1 else ''}"
        else:
            order = list(range(L - 1, 0, -2)) + [r for r in range(L - 1, 0, -1) if (L - 1 - r) % 2]
            merged = set(order[:L - bpb])
            out += [float(seg[r]) for r in range(L) if r not in merged]
            fix = f"squeezed: {L - bpb} beat{'s' if L - bpb > 1 else ''} merged"
        odd.append({"bar": k, "start": round(float(seg[0]), 2), "beats": int(L), "grid": fix})
    out += [float(t) for t in b[bars[-1]:]]
    return np.asarray(out), first, odd


@dataclass
class BarGrid:
    """The beat grid a score is quantized on, plus the evidence to check it."""

    beats: np.ndarray  # grid beat times the score uses
    first_bar: float  # grid index of the first bar line
    mode: str  # "counted" | "aligned"
    clean: np.ndarray  # cleaned beat times (index space of the fields below)
    bpb: int
    downbeats: list[int] = field(default_factory=list)  # detected downbeats (clean-beat indices)
    changes: list[int] = field(default_factory=list)  # chord changes (clean-beat indices)
    bars: list[int] = field(default_factory=list)  # aligned bar lines (clean-beat indices)
    odd: list[dict] = field(default_factory=list)  # odd-length aligned bars
    cleaning: dict | None = None
    forced: list[float] = field(default_factory=list)

    def report(self, m0: float, measure_count: int, chords: Chords | None = None) -> dict | None:
        """Grid check for a score whose measure 1 starts at grid index m0."""
        if not self.downbeats and not self.changes:
            rep: dict = {"bar_lines": self.mode, "downbeats": 0}
            if self.cleaning:
                rep["beats"] = _beats_summary(self.cleaning)
            return rep
        bpb, n = self.bpb, len(self.clean)
        aligned = set(self.bars)
        dbs, chg = set(self.downbeats), set(self.changes)
        lo, hi = (min(dbs), max(dbs)) if dbs else (0, n - 1)
        rep = {"bar_lines": self.mode}
        if self.cleaning:
            rep["beats"] = _beats_summary(self.cleaning)

        def lines_with_downbeat(lines: set[int]) -> float | None:
            """Share of bar lines (inside the detected-downbeat span) that carry a downbeat."""
            ls = [x for x in lines if lo <= x <= hi]
            return round(sum(1 for x in ls if x in dbs) / len(ls), 2) if ls and dbs else None

        def changes_on(lines: set[int]) -> float:
            """Share of chord changes that fall on a bar line."""
            return round(sum(1 for x in chg if x in lines) / len(chg), 2)

        if self.mode == "counted":
            first = int(round(m0))
            counted = [first + k * bpb for k in range(measure_count) if 0 <= first + k * bpb < n]
            cset = set(counted)
            rep["downbeats_on_bar_lines"] = lines_with_downbeat(cset)
            rep["downbeats_on_aligned_bar_lines"] = lines_with_downbeat(aligned)
            if chg:
                rep["chord_changes_on_bar_lines"] = changes_on(cset)
                rep["chord_changes_on_aligned_bar_lines"] = changes_on(aligned)
            rep["drift"] = self._drift(first, counted, aligned, dbs)

            def measure_of(i: int) -> int:
                return (i - first) // bpb + 1
        else:
            rep["downbeats_on_bar_lines"] = lines_with_downbeat(aligned)
            if chg:
                rep["chord_changes_on_bar_lines"] = changes_on(aligned)
            pos = {a: k for k, a in enumerate(self.bars)}

            def measure_of(i: int) -> int:
                return int(round((self.first_bar + pos[i] * bpb - m0) / bpb)) + 1
        odd = []
        for o in self.odd:
            k = o["bar"]
            a0, a1 = self.bars[k], self.bars[k + 1]
            item = {"measure": measure_of(a0), "start": o["start"], "beats": o["beats"]}
            if chords:
                item["chords"] = _chords_between(chords, self.clean[a0], self.clean[a1])
            if self.mode == "aligned":
                item["grid"] = o["grid"]
            # bar line to force (--bar-lines) to make the neighbouring regular bar the odd one instead
            alt = {}
            if k + 2 < len(self.bars) and self.bars[k + 2] - a1 == bpb:
                alt["one_bar_later"] = round(float(self.clean[a0 + bpb]), 2)
            if k >= 1 and a0 - self.bars[k - 1] == bpb:
                alt["one_bar_earlier"] = round(float(self.clean[a0 - bpb + o["beats"]]), 2)
            if alt:
                item["move_with_bar_lines"] = alt
            odd.append(item)
        rep["odd_bars"] = odd
        if self.forced:
            rep["forced_bar_lines"] = self.forced
        drift = rep.get("drift")
        hints = []
        if drift:
            d = drift[0]
            rep["warning"] = (
                f"bar lines drift from the detected downbeats from measure {d['measures'][0]} "
                f"({d['start']:.1f} s): downbeats fall on beat {d['downbeat_at_beat']} there"
                + (f" ({len(drift)} drifting stretches)" if len(drift) > 1 else "")
                + ". Likely odd-length bars (see odd_bars). Re-run quantize with --align-downbeats "
                  "and check those bars by ear.")
        elif self.mode == "aligned" and odd:
            hints.append(
                f"bar lines follow the detected downbeats; {len(odd)} odd-length bar(s) kept in "
                f"{bpb}/4 (short bars padded with virtual beats, long bars squeezed). Check them by ear "
                "(get-section shows the chords around them): if an odd bar belongs one bar later or earlier, "
                "re-run with --bar-lines <time from its move_with_bar_lines>.")
        rate_now = rep.get("downbeats_on_bar_lines")
        if not drift and rate_now is not None and rate_now < 0.5 and len(dbs) >= 8:
            hints.append("few detected downbeats fall on bar lines: the meter (--beats-per-bar) or the "
                         "first downbeat may be wrong.")
        if hints:
            rep["hint"] = " ".join(hints)
        return rep

    def _drift(self, first: int, counted: list[int], aligned: set[int], dbs: set[int]) -> list[dict]:
        """Stretches of counted measures whose aligned bar line is not on beat 0."""
        bpb = self.bpb
        rows = []
        for c in counted:
            inside = [a - c for a in range(c, c + bpb) if a in aligned]
            rows.append((c, inside[0] if inside else None))
        out: list[dict] = []
        k = 0
        while k < len(rows):
            c, x = rows[k]
            if x in (0, None):
                k += 1
                continue
            k2 = k
            while k2 + 1 < len(rows) and rows[k2 + 1][1] in (x, None):
                k2 += 1
            c_end = rows[k2][0] + bpb
            seg = [d for d in dbs if c <= d < c_end]
            out.append({"measures": [(c - first) // bpb + 1, (rows[k2][0] - first) // bpb + 1],
                        "start": round(float(self.clean[c]), 2), "downbeat_at_beat": x,
                        "detected_downbeats": {"on_counted_bar_lines": sum(1 for d in seg if (d - first) % bpb == 0),
                                               "on_aligned_bar_lines": sum(1 for d in seg if d in aligned)}})
            k = k2 + 1
        return out


def _beats_summary(cleaning: dict) -> dict:
    return {k: cleaning[k] for k in ("detected", "beats", "dropped", "inserted", "regions") if k in cleaning}


def _chords_between(chords: Chords, t0: float, t1: float) -> str:
    seq: list[str] = []
    for c in chords.chords:
        if c.chord == "N" or c.end <= t0 + 0.05 or c.start >= t1 - 0.05:
            continue
        if not seq or seq[-1] != c.chord:
            seq.append(c.chord)
    return " ".join(seq)


def build_grid(rhythm: Rhythm, chords: Chords | None = None, clean: bool = True, align: bool = False,
               bar_lines: list[float] | None = None) -> BarGrid:
    """Clean the beats, align bars on the evidence, and pick the grid to quantize on.

    Counted (default): the clean beats, bar lines every `beats_per_bar` beats from
    the first detected downbeat. Aligned (`align` or `bar_lines`): bar lines on
    consistent detected downbeats / chord changes (`bar_lines` forced), odd bars
    regularised to the meter by `regular_grid`.
    """
    from arpeggio.transcription.rhythm import beat_position

    bpb = rhythm.beats_per_bar
    if clean:
        b, cleaning = clean_beats(rhythm.beats)
    else:
        b, cleaning = _dedupe(rhythm.beats), None
    per = beat_periods(b)
    dbs = snap(rhythm.downbeats, b, per)
    changes = snap(chord_changes(chords), b, per)
    forced: list[int] = []
    for t in bar_lines or []:
        f = snap([t], b, per, tol=0.5)
        if not f:
            raise ValueError(f"--bar-lines {t}: no beat near {t} s")
        forced += f
    forced = sorted(set(forced))
    if any(y - x < max(1, bpb - 2) for x, y in zip(forced, forced[1:])):
        raise ValueError("--bar-lines: two forced bar lines are closer than the shortest allowed bar")
    bars = align_bars(len(b), bpb, dbs, changes, forced)
    grid = BarGrid(beats=b, first_bar=0.0, mode="counted", clean=b, bpb=bpb, downbeats=dbs, changes=changes,
                   bars=bars, cleaning=cleaning, forced=[round(float(b[i]), 3) for i in forced])
    if align or bar_lines:
        g, first, odd = regular_grid(b, bars, bpb)
        grid.beats, grid.first_bar, grid.mode = g, float(first), "aligned"
        grid.odd = odd
    else:
        if rhythm.downbeats:
            grid.first_bar = float(np.round(beat_position(rhythm.downbeats[0], b, rhythm.tempo_bpm)))
        _, _, grid.odd = regular_grid(b, bars, bpb)
    return grid
