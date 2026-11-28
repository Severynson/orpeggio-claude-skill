"""Beat cleaning, downbeat alignment and grid checks (synthetic beat lists, no audio)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import numpy as np

import arpeggio
from arpeggio.analysis.beatgrid import align_bars, clean_beats, clean_rhythm, regular_grid
from arpeggio.analysis.quantize import quantize
from arpeggio.schema import (
    ChordSegment, Chords, LyricLine, Lyrics, Provenance, Rhythm, Source, TimedNote, Track,
    Transcription, Word,
)


def _grid(n: int, period: float = 0.5, t0: float = 0.3) -> np.ndarray:
    return t0 + period * np.arange(n)


def test_clean_beats_drops_doubled_and_duplicate_beats_and_fills_gaps():
    rng = np.random.default_rng(0)
    ideal = _grid(120) + rng.normal(0, 0.004, 120)
    beats = list(ideal)
    beats += [t + 0.25 + rng.normal(0, 0.01) for t in ideal[40:56]]  # doubled passage
    beats.append(ideal[70] + 0.03)  # near-duplicate detection
    beats.append(ideal[100])  # exact duplicate
    del beats[90:92]  # two missed beats
    clean, rep = clean_beats(sorted(beats))
    assert len(clean) == 120
    assert np.max(np.abs(clean - ideal)) < 0.02
    assert rep["dropped"] == 16 + 2 and rep["inserted"] == 2
    assert rep["inserted_at"] == [round(float(t), 3) for t in clean[90:92]]
    lo, hi = rep["regions"][0]
    assert 20.0 < lo and hi < 31.0  # the doubled passage is reported as one region


def test_clean_beats_keeps_clean_grid_with_tempo_changes():
    rng = np.random.default_rng(1)
    periods = np.concatenate([np.linspace(0.5, 0.6, 80), np.full(40, 0.45)])  # ritardando, then faster
    beats = 0.2 + np.concatenate([[0], np.cumsum(periods)]) + rng.normal(0, 0.006, 121)
    clean, rep = clean_beats(beats)
    assert rep["dropped"] == 0 and rep["inserted"] == 0
    assert np.allclose(clean, beats)
    again, rep2 = clean_beats(clean)  # idempotent
    assert rep2["dropped"] == rep2["inserted"] == 0 and np.allclose(again, clean)


def test_clean_rhythm_moves_downbeats_onto_kept_beats():
    beats = list(_grid(40))
    beats.insert(9, beats[8] + 0.03)  # duplicate right after the downbeat at beats[8]
    clean, dbs, rep = clean_rhythm(beats, [beats[0], beats[4], beats[9], beats[13]])
    assert rep["dropped"] == 1 and len(clean) == 40
    assert np.allclose(dbs, _grid(40)[[0, 4, 8, 12]], atol=0.05)


def _true_bars() -> list[int]:
    """4/4 bar lines with a 3-beat bar from beat 32 (bar 9)."""
    return list(range(0, 33, 4)) + list(range(35, 80, 4))


def test_align_bars_odd_bar_half_bar_downbeats_and_forcing():
    true = _true_bars()
    n = 80
    half_bar = [a + 2 for a in true if 47 <= a <= 67]  # Beat This!-style half-bar downbeats
    noise = [17]  # one spurious off-phase downbeat
    dbs = sorted(set(true + half_bar + noise))
    assert align_bars(n, 4, dbs) == true
    # chord changes alone also find the bars
    assert align_bars(n, 4, [], true) == true
    # forcing a bar line moves the short bar one bar later
    forced = align_bars(n, 4, dbs, forced=[36])
    assert 36 in forced and 35 not in forced and forced[-4:] == true[-4:]
    assert np.diff(forced).tolist().count(3) == 1


def test_regular_grid_pads_short_and_squeezes_long_bars():
    b = np.arange(30, dtype=float)
    bars = [1, 5, 8, 12, 17, 21]  # bar lengths 4, 3, 4, 5, 4
    g, first, odd = regular_grid(b, bars, 4)
    assert first == 1 and g[0] == 0.0
    assert [g[first + 4 * k] for k in range(6)] == [1, 5, 8, 12, 17, 21]
    assert list(g[5:9]) == [5.0, 5.5, 6.0, 7.0]  # 3-beat bar: first beat lasts two grid beats
    assert list(g[13:17]) == [12.0, 13.0, 14.0, 15.0]  # 5-beat bar: 4th grid beat spans 15-17
    assert [(o["bar"], o["beats"]) for o in odd] == [(1, 3), (3, 5)]
    assert odd[0]["grid"].startswith("padded") and odd[1]["grid"].startswith("squeezed")
    assert np.all(np.diff(g) > 0)


def _odd_bar_song():
    """120 bpm 4/4 song, one chord per bar, a 3-beat bar 9, drums before the first downbeat."""
    beats = _grid(84, t0=0.0)  # first downbeat on beat 2 (1.0 s)
    true = [a + 2 for a in _true_bars()]
    src = Source(path="odd.wav")
    rh = Rhythm(source=src, provenance=Provenance(backend="test"), tempo_bpm=120, beats_per_bar=4,
                time_signature="4/4", beats=[round(float(t), 3) for t in beats],
                downbeats=[float(beats[a]) for a in true])
    names = ["C", "G", "Am", "F"]
    segs = [ChordSegment(chord=names[k % 4], start=float(beats[a]), end=float(beats[a2]))
            for k, (a, a2) in enumerate(zip(true, true[1:]))]
    mel = [TimedNote(pitch=64 + k % 5, start=float(beats[i]), end=float(beats[i]) + 0.4)
           for k, i in enumerate(range(2, 82))]
    drums = [TimedNote(pitch=42, start=float(t), end=float(t) + 0.1) for t in beats[:40]]
    tr = Transcription(source=src, provenance=Provenance(backend="test"),
                       tracks=[Track(id="voice", instrument="voice", notes=mel),
                               Track(id="drums", instrument="drums", is_drum=True, notes=drums)])
    words = [Word(text=w, start=float(beats[true[11]]) + 0.5 * i, end=float(beats[true[11]]) + 0.5 * i + 0.4)
             for i, w in enumerate(["la", "la", "la"])]
    ly = Lyrics(source=src, provenance=Provenance(backend="test"),
                lines=[LyricLine(text="la la la", start=words[0].start, end=words[-1].end, words=words)])
    return tr, rh, Chords(source=src, provenance=Provenance(backend="test"), chords=segs), ly, beats, true


def test_quantize_reports_drift_and_aligns_odd_bars():
    tr, rh, ch, ly, beats, true = _odd_bar_song()
    sc = quantize(tr, rh, chords=ch, lyrics=ly)
    assert sc.measure_starts[0] == 1.0  # drum hits before the first downbeat make no pickup bar
    gc = sc.grid_check
    assert gc["bar_lines"] == "counted" and "--align-downbeats" in gc["warning"]
    # bar 9 is the short bar; from measure 10 the counted bar lines are one beat late
    assert gc["drift"][0]["measures"][0] == 10 and gc["drift"][0]["downbeat_at_beat"] == 3
    assert len(gc["drift"]) == 1 and gc["drift"][0]["detected_downbeats"]["on_counted_bar_lines"] == 0
    assert [(o["measure"], o["beats"]) for o in gc["odd_bars"]] == [(9, 3)]
    assert gc["downbeats_on_bar_lines"] < 0.6 < gc["downbeats_on_aligned_bar_lines"] == 1.0
    assert {c.beat for c in sc.chords if c.measure > 9} == {3.0}  # the drift the report describes

    al = quantize(tr, rh, chords=ch, lyrics=ly, align_downbeats=True)
    g = al.grid_check
    assert g["bar_lines"] == "aligned" and not g.get("warning") and "--bar-lines" in g["hint"]
    assert [(o["measure"], o["beats"]) for o in g["odd_bars"]] == [(9, 3)]
    assert g["odd_bars"][0]["chords"] == "C" and g["odd_bars"][0]["grid"] == "padded: 1 virtual beat"
    assert g["odd_bars"][0]["move_with_bar_lines"] == {"one_bar_later": 19.0, "one_bar_earlier": 16.5}
    assert all(c.beat == 0 for c in al.chords) and [c.measure for c in al.chords] == list(range(1, 21))
    assert al.measure_starts[:20] == [round(float(beats[a]), 3) for a in true[:20]]
    m9 = sorted(n.beat for n in al.tracks[0].notes if n.measure == 9)
    assert m9 == [0.0, 2.0, 3.0]  # the short bar's first beat is held for two grid beats
    assert (al.lyrics[0]["measure"], al.lyrics[0]["beat"]) == (12, 0.0)

    forced = quantize(tr, rh, chords=ch, bar_lines=[float(beats[true[9]] + 0.5)])
    assert [(o["measure"], o["beats"]) for o in forced.grid_check["odd_bars"]] == [(10, 3)]
    assert forced.grid_check["forced_bar_lines"] == [round(float(beats[true[9]] + 0.5), 3)]


def test_quantize_cli_align_downbeats(tmp_path: Path):
    tr, rh, ch, _, beats, true = _odd_bar_song()
    for name, obj in [("notes.json", tr), ("rhythm.json", rh), ("chords.json", ch)]:
        (tmp_path / name).write_text(obj.model_dump_json())

    # run the CLI from the same source tree as this test process (not whatever is installed)
    env = {**os.environ, "PYTHONPATH": os.pathsep.join(
        [str(Path(arpeggio.__file__).resolve().parents[1]), os.environ.get("PYTHONPATH", "")])}

    def run(*args):
        r = subprocess.run([sys.executable, "-m", "arpeggio.cli", "quantize", tmp_path / "notes.json",
                            "--rhythm", tmp_path / "rhythm.json", "--chords", tmp_path / "chords.json", *args],
                           capture_output=True, text=True, cwd=tmp_path, env=env)
        assert r.returncode == 0, r.stdout + r.stderr
        return json.loads(r.stdout)

    out = run()
    assert out["grid_check"]["drift"] and "warning" in out
    out = run("--align-downbeats", "-o", tmp_path / "aligned.json")
    assert out["grid_check"]["bar_lines"] == "aligned" and "warning" not in out
    assert out["grid_check"]["odd_bars"][0]["measure"] == 9
    out = run("--bar-lines", f"{beats[true[9]] + 0.5:.2f}")
    assert out["grid_check"]["odd_bars"][0]["measure"] == 10
