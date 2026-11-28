#!/usr/bin/env python3
"""Prepares the songs in music/ for Vocal Quest. For every "Artist - Title.mp3" it creates:

  Artist - Title.vocals.wav   isolated vocals                         (Mel-Band RoFormer)
  Artist - Title.notes.json   the melody to sing                      (see below)
  Artist - Title.lrc          lyrics with word-by-word timing

Where the notes come from, best first:
  1. A hand-made UltraStar chart next to the song ("Artist - Title.txt"), fitted to your audio file.
  2. A chart downloaded from USDB (usdb.animux.de), if USDB_USER and USDB_PASS are set. Also fitted.
     A chart is only used if it really lines up with the singing in your file; otherwise it is ignored.
  3. Generated: lead vocals isolated (karaoke model), pitch tracked with SwiftF0, then cleaned up.

Anything that already exists is skipped, so you can run it again after adding songs.

    python tools/prepare.py                       # everything in music/
    python tools/prepare.py --song "Artist - Title"   # one song (exact name, no extension)
    python tools/prepare.py --only "katy"         # songs whose name contains "katy"
    python tools/prepare.py --redo-notes          # rebuild notes.json only (fast, reuses stems)
    python tools/prepare.py --force               # redo everything
"""
import argparse
import importlib.util
import json
import os
import re
import shutil
import sys
import unicodedata
import urllib.parse
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import ultrastar  # noqa: E402

AUDIO = {".mp3", ".m4a", ".aac", ".ogg", ".opus", ".wav", ".flac"}
STAMP = re.compile(r"\[(\d+):(\d+(?:\.\d+)?)\]")
WORDTAG = re.compile(r"<(\d+):(\d+(?:\.\d+)?)>")
VOCAL_MODEL = "model_mel_band_roformer_ep_3005_sdr_11.4360.ckpt"
LEAD_MODEL = "mel_band_roformer_karaoke_aufr33_viperx_sdr_10.1956.ckpt"
SR = 16000
CACHE_VERSION = 2


def log(msg):
    print(msg, flush=True)


# ---------------------------------------------------------------- stems
_SEPS = {}


def separator(args, model, out_dir, single):
    from audio_separator.separator import Separator

    if model not in _SEPS:
        Path(args.models_dir).mkdir(parents=True, exist_ok=True)
        s = Separator(model_file_dir=str(args.models_dir), output_dir=str(out_dir), output_format="WAV",
                      output_single_stem=single)
        s.load_model(model_filename=model)
        _SEPS[model] = s
    s = _SEPS[model]
    s.output_dir = str(out_dir)
    if hasattr(s, "model_instance") and s.model_instance is not None:
        s.model_instance.output_dir = str(out_dir)
    return s


def _abs(p, d):
    p = Path(p)
    return p if p.is_absolute() else d / p


def find_stem(f: Path):
    return next((p for e in AUDIO if (p := f.parent / f"{f.stem}.vocals{e}").exists()), None)


def separate_vocals(f: Path, args):
    target = f.parent / f"{f.stem}.vocals.wav"
    tmp = cache_dir(f) / "sep"
    tmp.mkdir(parents=True, exist_ok=True)
    outs = separator(args, args.model, tmp, "Vocals").separate(str(f))
    if not outs or not _abs(outs[0], tmp).exists():
        return None
    shutil.move(str(_abs(outs[0], tmp)), str(target))
    return target


def separate_lead(f: Path, stem: Path, args):
    """Splits the vocal stem into lead and backing vocals so harmonies don't confuse the pitch tracker.
    Falls back to the full vocal stem if the model is unavailable or the result looks wrong."""
    import numpy as np
    import librosa

    target = cache_dir(f) / "lead.wav"
    if target.exists():
        return target
    tmp = cache_dir(f) / "sep"
    tmp.mkdir(parents=True, exist_ok=True)
    try:
        outs = [_abs(o, tmp) for o in separator(args, args.lead_model, tmp, None).separate(str(stem))]
    except Exception as e:
        log(f"  lead/backing split unavailable ({e}); using all vocals")
        return None
    lead = None
    for o in outs:
        n = o.name.lower()
        if any(k in n for k in ("(vocals)", "(lead)", "(karaoke)", "(main")):
            lead = o
    lead = lead or (outs[0] if outs else None)
    if not lead or not lead.exists():
        return None
    v, _ = librosa.load(str(stem), sr=SR, mono=True)
    l, _ = librosa.load(str(lead), sr=SR, mono=True)
    ratio = float(np.sqrt(np.mean(l ** 2)) / (np.sqrt(np.mean(v ** 2)) + 1e-9))
    for o in outs:
        if o != lead and o.exists():
            o.unlink()
    if ratio < 0.25:  # model removed nearly everything: lead was probably classified wrong
        log(f"  lead split looked wrong (kept {ratio:.0%} of the level); using all vocals")
        lead.unlink()
        return None
    shutil.move(str(lead), str(target))
    return target


def cache_dir(f: Path):
    d = f.parent / ".cache" / f.stem
    d.mkdir(parents=True, exist_ok=True)
    return d


# ---------------------------------------------------------------- pitch (SwiftF0)
_F0 = None


def pitch_track(f: Path, src: Path):
    """SwiftF0 pitch per 16 ms frame. Cached, since it is reused by both chart fitting and note generation."""
    import numpy as np

    cp = cache_dir(f) / "pitch.npz"
    if cp.exists() and cp.stat().st_mtime >= src.stat().st_mtime:
        d = np.load(cp)
        if int(d["v"]) == CACHE_VERSION and str(d["src"]) == src.name:
            return {k: d[k] for k in ("timestamps", "pitch_hz", "confidence", "loudness_db")}
    global _F0
    import librosa
    from swift_f0 import SwiftF0

    _F0 = _F0 or SwiftF0()
    y, _ = librosa.load(str(src), sr=SR, mono=True)
    peak = float(np.abs(y).max()) if len(y) else 0
    if peak > 0:
        y = y / peak * 0.7  # SwiftF0 does not normalise level itself
    r = _F0.detect(y, SR, fmin=65.0, fmax=1400.0)
    out = {"timestamps": r.timestamps, "pitch_hz": r.pitch_hz, "confidence": r.confidence, "loudness_db": r.loudness_db}
    np.savez(cp, v=CACHE_VERSION, src=src.name, **out)
    return out


def voiced_midi(p, conf=0.5, quiet_db=30.0):
    """MIDI per frame, nan where unvoiced or too quiet (separation bleed sits far below the real singing)."""
    import numpy as np

    v = p["confidence"] >= conf
    if v.any():
        ref = np.percentile(p["loudness_db"][v], 95)
        v &= p["loudness_db"] > ref - quiet_db
    m = np.full(len(v), np.nan)
    m[v] = 69 + 12 * np.log2(np.maximum(p["pitch_hz"][v], 1e-6) / 440)
    return m


# ---------------------------------------------------------------- generated notes
def generate_notes(p, hold_ms=110):
    import numpy as np
    from swift_f0 import PitchResult, segment_notes

    m = voiced_midi(p)
    conf = np.where(np.isnan(m), 0.0, np.maximum(p["confidence"], 0.5)).astype(np.float32)
    res = PitchResult(timestamps=p["timestamps"], pitch_hz=p["pitch_hz"], confidence=conf, loudness_db=p["loudness_db"])
    raw = segment_notes(res, pitch_hold_ms=hold_ms)
    notes = [{"s": float(n.start), "e": float(n.end), "m": int(round(69 + 12 * np.log2(n.pitch_hz / 440)))}
             for n in raw if n.end - n.start >= 0.06 and n.pitch_hz > 0]
    notes = drop_bleed(notes, p)
    notes = absorb_short(notes)
    notes = fix_outliers(notes)
    return [{"s": round(n["s"], 3), "e": round(n["e"], 3), "m": n["m"]} for n in notes]


def drop_bleed(notes, p, local_db=20.0, global_db=32.0, window=6.0):
    """Drops notes much quieter than the singing around them: leftovers of instruments or backing vocals
    in the stem, which otherwise show up as stray blocks in the gaps between phrases."""
    import numpy as np

    ts, ld = p["timestamps"], p["loudness_db"]
    voiced = p["confidence"] >= 0.5
    if not voiced.any():
        return notes
    gref = np.percentile(ld[voiced], 95)
    out = []
    for n in notes:
        a, b = np.searchsorted(ts, [n["s"], n["e"]])
        lvl = float(np.median(ld[a:max(b, a + 1)]))
        wa, wb = np.searchsorted(ts, [n["s"] - window, n["e"] + window])
        w = ld[wa:wb][voiced[wa:wb]]
        lref = float(np.percentile(w, 90)) if len(w) else gref
        if lvl >= lref - local_db and lvl >= gref - global_db:
            out.append(n)
    return out


def absorb_short(notes, min_len=0.14, max_gap=0.12):
    """A very short note right next to a longer one a step or two away is a scoop or slide into that note."""
    notes = [dict(n) for n in notes]
    changed = True
    while changed:
        changed = False
        for i, n in enumerate(notes):
            if n["e"] - n["s"] >= min_len:
                continue
            nb = [k for k in (i - 1, i + 1) if 0 <= k < len(notes) and abs(n["m"] - notes[k]["m"]) <= 2
                  and (n["s"] - notes[k]["e"] if k < i else notes[k]["s"] - n["e"]) <= max_gap]
            if nb:
                j = max(nb, key=lambda k: notes[k]["e"] - notes[k]["s"])
                notes[j]["s"], notes[j]["e"] = min(notes[j]["s"], n["s"]), max(notes[j]["e"], n["e"])
                del notes[i]
                changed = True
                break
    return [n for n in notes if n["e"] - n["s"] >= 0.08]


def fix_outliers(notes, window=4.0):
    """SwiftF0 rarely makes octave errors, so this only touches notes an octave or more away from everything
    around them: short ones near an exact octave are folded back, very short strays are dropped. Normal leaps
    (up to an 11th) are left alone."""
    import numpy as np

    out = []
    for n in notes:
        mid, dur = (n["s"] + n["e"]) / 2, n["e"] - n["s"]
        nb = [k["m"] for k in notes if k is not n and abs((k["s"] + k["e"]) / 2 - mid) <= window]
        if len(nb) < 4:
            out.append(n)
            continue
        d = n["m"] - float(np.median(nb))
        near = min(abs(n["m"] - k) for k in nb)
        if abs(d) < 11 or near <= 5:
            out.append(n)
            continue
        k = int(round(d / 12))
        if k and abs(d - 12 * k) <= 1 and dur < 0.5:
            out.append({**n, "m": n["m"] - 12 * k})
        elif dur >= 0.25:
            out.append(n)
    return out


def attach_syllables(notes, lrc_text):
    """Writes each lyric word on the first note that starts during it, so blocks show what to sing."""
    words = []
    for l in lrc_text.splitlines():
        ws = [(int(a) * 60 + float(b), w.strip()) for a, b, w in re.findall(r"<(\d+):(\d+(?:\.\d+)?)>([^<]*)", l)]
        words += [(t, w, ws[i + 1][0] if i + 1 < len(ws) else t + 1) for i, (t, w) in enumerate(ws) if w]
    j = 0
    for t, w, e in words:
        while j < len(notes) and notes[j]["s"] < t - 0.15:
            j += 1
        if j < len(notes) and notes[j]["s"] < e:
            notes[j]["t"] = w
    return notes


# ---------------------------------------------------------------- charts
def local_chart(f: Path):
    for name in (f"{f.stem}.txt", f"{f.stem}.usdb.txt"):
        p = f.parent / name
        if p.exists():
            txt = ultrastar.read_text(p)
            if ultrastar.looks_like_ultrastar(txt):
                return txt, ("usdb" if name.endswith(".usdb.txt") else "ultrastar")
    return None, None


def usdb_charts(f: Path, args):
    if not (args.usdb_user and args.usdb_pass):
        return []
    artist, title = ultrastar.split_name(f.stem)
    log(f"  searching USDB for '{artist} - {title}'...")
    try:
        return ultrastar.USDB(args.usdb_user, args.usdb_pass).find(artist, title)
    except Exception as e:
        log(f"  USDB search failed: {e}")
        return []


def fit_chart(txt, p):
    _, notes = ultrastar.parse(txt)
    m = voiced_midi(p)
    ts = p["timestamps"]
    hop = float(ts[1] - ts[0])
    fit = ultrastar.align(notes, m, hop, float(ts[0]))
    if not fit or not fit["ok"]:
        return None, fit
    sh = fit["transpose"] + fit["octave"]
    out = [{"s": round(n["s"] + fit["offset"], 3), "e": round(n["e"] + fit["offset"], 3), "m": n["m"] + sh,
            "t": n["t"].strip(), "k": n["k"], "ln": n["ln"]} for n in notes]
    for n in out:
        if not n["t"]:
            del n["t"]
    shifted = [{**n, "s": n["s"] + fit["offset"], "e": n["e"] + fit["offset"]} for n in notes]
    return {"notes": out, "lrc": ultrastar.chart_to_lrc(shifted), "fit": fit}, fit


# ---------------------------------------------------------------- lyrics (when there is no chart)
def stamp_fmt(t):
    return ultrastar.stamp(t)


def parse_lines(text):
    out = []
    for l in text.splitlines():
        body = re.sub(r"\[[^\]]*\]|<[^>]*>", "", l)
        txt = re.sub(r"\s+", " ", body).strip()
        for m in STAMP.finditer(l):
            if txt:
                out.append((int(m.group(1)) * 60 + float(m.group(2)), txt))
    return sorted(out)


def build_line(words, end):
    return f"[{stamp_fmt(words[0][0])}]" + "".join(f"<{stamp_fmt(t)}>{w} " for t, w in words) + f"<{stamp_fmt(end)}>"


def fetch_lrc(name):
    artist, title = ultrastar.split_name(name)
    q = {"track_name": title}
    if artist:
        q["artist_name"] = artist
    try:
        req = urllib.request.Request("https://lrclib.net/api/search?" + urllib.parse.urlencode(q),
                                     headers={"User-Agent": ultrastar.UA})
        with urllib.request.urlopen(req, timeout=20) as r:
            return next((x["syncedLyrics"] for x in json.load(r) if x.get("syncedLyrics")), None)
    except Exception as e:
        log(f"  lyrics lookup failed: {e}")
        return None


_FA = {}


def align_lyrics(stem: Path, text: str, device: str):
    """Forced alignment of each lyric line against the vocal stem (torchaudio MMS_FA). Returns enhanced LRC text."""
    import librosa
    import numpy as np
    import torch
    import torchaudio

    if not _FA:
        bundle = torchaudio.pipelines.MMS_FA
        _FA.update(bundle=bundle, dict=bundle.get_dict(star=None),
                   model=bundle.get_model(with_star=False).to(device).eval())
    bundle, dic, model = _FA["bundle"], _FA["dict"], _FA["model"]
    sr = bundle.sample_rate
    y, _ = librosa.load(str(stem), sr=sr, mono=True)
    dur = len(y) / sr
    fhop = 0.02
    rms = librosa.feature.rms(y=y, frame_length=int(2 * fhop * sr), hop_length=int(fhop * sr))[0]
    ref = np.percentile(rms, 95)

    def extend_end(end, limit):  # CTC marks held vowels as ending almost at once; follow the actual sound
        i, lim = int(end / fhop), min(len(rms) - 1, int(limit / fhop))
        while i < lim and rms[i] > 0.15 * ref:
            i += 1
        return max(end, i * fhop)

    lines = parse_lines(text)
    result = []
    for i, (t, txt) in enumerate(lines):
        nxt = lines[i + 1][0] if i + 1 < len(lines) else t + 12
        a, b = max(0.0, t - 1.0), min(dur, nxt + 0.3)
        items = []
        for w in txt.split():
            n = "".join(c for c in unicodedata.normalize("NFKD", w.lower().replace("’", "'")) if c in dic and c != "-")
            if n or not items:
                items.append([w, n])
            else:
                items[-1][0] += " " + w
        try:
            items = [it for it in items if it[1]]
            seg = torch.from_numpy(y[int(a * sr):int(b * sr)]).float()[None].to(device)
            with torch.inference_mode():
                emission, _ = model(seg)
            lp = torch.log_softmax(emission, -1)
            ids = [dic[c] for _, n in items for c in n]
            targets = torch.tensor([ids], dtype=torch.int32, device=device)
            aligned, scores = torchaudio.functional.forced_align(lp, targets, blank=0)
            spans = torchaudio.functional.merge_tokens(aligned[0], scores[0].exp())
            if len(spans) != len(ids):
                raise RuntimeError("alignment length mismatch")
            ratio = seg.size(1) / lp.size(1) / sr
            words, k = [], 0
            for raw, n in items:
                sp = spans[k:k + len(n)]
                k += len(n)
                words.append((a + sp[0].start * ratio, raw, a + sp[-1].end * ratio))
            end = extend_end(words[-1][2], (lines[i + 1][0] if i + 1 < len(lines) else dur) - 0.05)
            result.append(build_line([(s, w) for s, w, _ in words], end))
        except Exception as e:
            log(f"  line {i + 1} could not be aligned ({e}); keeping line timing")
            result.append(f"[{stamp_fmt(t)}]{txt}")
    return "\n".join(result) + "\n"


# ---------------------------------------------------------------- main
def songs(music: Path, only: str, song: str):
    for f in sorted(music.iterdir()):
        if not f.is_file() or f.suffix.lower() not in AUDIO or f.stem.lower().endswith(".vocals"):
            continue
        if song and f.stem != song:
            continue
        if only and only.lower() not in f.stem.lower():
            continue
        yield f


def write_lrc(lrc_p: Path, text: str):
    if lrc_p.exists():
        bak = lrc_p.with_name(lrc_p.stem + ".lrc.orig")
        if not bak.exists():
            shutil.copy(lrc_p, bak)
    lrc_p.write_text(text, encoding="utf-8")


def process(f: Path, args, device_fn):
    notes_p, lrc_p = f.parent / f"{f.stem}.notes.json", f.parent / f"{f.stem}.lrc"
    old_lrc = lrc_p.read_text(encoding="utf-8", errors="ignore") if lrc_p.exists() else None
    need_notes = args.force or args.redo_notes or not notes_p.exists()
    need_lyrics = not args.no_lyrics and (args.force or old_lrc is None or not WORDTAG.search(old_lrc))
    if not (need_notes or need_lyrics):
        log("  already prepared")
        return True

    stem = None if args.force else find_stem(f)
    if not stem:
        log("  separating vocals (the slow part)...")
        stem = separate_vocals(f, args)
        if not stem:
            log("  vocal separation failed")
            return False
    src = (None if args.no_lead else separate_lead(f, stem, args)) or stem
    log(f"  tracking pitch with SwiftF0 ({'lead vocal' if src != stem else 'all vocals'})...")
    p = pitch_track(f, src)

    # 1+2: a hand-made chart, local or from USDB
    result = None
    if need_notes and not args.no_charts:
        txt, kind = local_chart(f)
        cands = [(kind, None, txt)] if txt else []
        if not cands and not args.no_download:
            cands = [("usdb", sid, t) for _, sid, t in usdb_charts(f, args)]
        for kind, sid, txt in cands:
            try:
                res, fit = fit_chart(txt, p)
            except Exception as e:
                log(f"  chart could not be read ({e})")
                continue
            label = f"USDB #{sid}" if sid else f"{kind} chart"
            if res:
                fi = res["fit"]
                log(f"  {label} fits this audio: offset {fi['offset']:+.2f}s, "
                    f"{fi['score']:.0%} of notes match the singer (random: {fi['background']:.0%})"
                    + (f", key {fi['transpose']:+d}" if fi["transpose"] else ""))
                if sid:
                    (f.parent / f"{f.stem}.usdb.txt").write_text(txt, encoding="utf-8")
                result = {"source": kind, "usdb_id": sid, "fit": fi, **res}
                break
            sc = f"{fit['score']:.0%} match" if fit else "too few notes"
            log(f"  {label} does not fit this recording ({sc}); not using it")

    if result:
        notes_p.write_text(json.dumps({"version": 2, "source": result["source"], "usdb_id": result["usdb_id"],
                                       "fit": result["fit"], "notes": result["notes"]}), encoding="utf-8")
        log(f"  {len(result['notes'])} notes written from the chart")
        if not args.no_lyrics and (need_lyrics or args.force or args.redo_notes):
            write_lrc(lrc_p, result["lrc"])
            log("  word-timed lyrics written from the chart")
        return True

    # 3: generate
    lrc_text = old_lrc
    if need_lyrics:
        text = old_lrc or fetch_lrc(f.stem)
        if not text:
            log("  no lyrics found; skipping lyric timing")
        else:
            log("  aligning lyrics to the vocals...")
            try:
                lrc_text = align_lyrics(stem, text, device_fn())
                write_lrc(lrc_p, lrc_text)
                log("  word-timed lyrics written")
            except Exception as e:
                log(f"  lyric alignment failed ({e})")
                lrc_text = text
                if old_lrc is None:
                    lrc_p.write_text(text, encoding="utf-8")
    if need_notes:
        notes = generate_notes(p, args.hold_ms)
        if lrc_text:
            notes = attach_syllables(notes, lrc_text)
        notes_p.write_text(json.dumps({"version": 2, "source": "generated", "notes": notes}), encoding="utf-8")
        log(f"  {len(notes)} notes generated" + ("" if args.usdb_user else
            " (tip: set USDB_USER/USDB_PASS to use hand-made charts when they exist)"))
    return True


def main() -> int:
    ap = argparse.ArgumentParser(description="Prepare songs for Vocal Quest")
    ap.add_argument("--music-dir", type=Path, default=Path(__file__).resolve().parent.parent / "music")
    ap.add_argument("--models-dir", type=Path, default=Path(os.environ.get("TORCH_HOME", "/models")))
    ap.add_argument("--model", default=VOCAL_MODEL, help="vocal separation model")
    ap.add_argument("--lead-model", default=LEAD_MODEL, help="lead/backing vocal separation model")
    ap.add_argument("--device", default="", help="cpu or cuda for lyric alignment (default: automatic)")
    ap.add_argument("--song", default="", help="exact song name without extension")
    ap.add_argument("--only", default="", help="songs whose name contains this text")
    ap.add_argument("--force", action="store_true", help="redo everything, even if files exist")
    ap.add_argument("--redo-notes", action="store_true", help="rebuild notes.json (reuses stems and pitch)")
    ap.add_argument("--no-lyrics", action="store_true")
    ap.add_argument("--no-lead", action="store_true", help="skip the lead/backing vocal split")
    ap.add_argument("--no-charts", action="store_true", help="ignore UltraStar charts, always generate")
    ap.add_argument("--no-download", action="store_true", help="don't search USDB")
    ap.add_argument("--hold-ms", type=float, default=110, help="higher = fewer, longer generated notes")
    ap.add_argument("--usdb-user", default=os.environ.get("USDB_USER", ""))
    ap.add_argument("--usdb-pass", default=os.environ.get("USDB_PASS", ""))
    args = ap.parse_args()

    missing = [m for m in ("audio_separator", "swift_f0", "librosa") if importlib.util.find_spec(m) is None]
    if missing:
        log(f"Missing packages: {', '.join(missing)}. Run:  pip install -r tools/requirements.txt  (and install ffmpeg)")
        return 1
    if not args.music_dir.is_dir():
        log(f"Music folder not found: {args.music_dir}")
        return 1

    dev = {}

    def device():
        if "d" not in dev:
            import torch
            dev["d"] = args.device or ("cuda" if torch.cuda.is_available() else "cpu")
        return dev["d"]

    todo = list(songs(args.music_dir, args.only, args.song))
    if not todo:
        log("No matching songs found.")
        return 1
    failed = []
    for n, f in enumerate(todo, 1):
        log(f"\n[{n}/{len(todo)}] {f.name}")
        try:
            ok = process(f, args, device)
        except Exception as e:
            import traceback
            traceback.print_exc()
            log(f"  ERROR: {e}")
            ok = False
        if not ok:
            failed.append(f.name)
    log(f"\nDone. {len(todo) - len(failed)} song(s) prepared, {len(failed)} failed.")
    for name in failed:
        log(f"  - {name}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
