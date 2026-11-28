"""UltraStar charts: parsing, USDB download, and fitting a chart to your own audio file.

An UltraStar .txt is a hand-made note chart (pitch + syllable for every sung note). Thousands exist on
USDB (https://usdb.animux.de, free account needed). A chart made by a person is far more reliable than
anything detected automatically, so prepare.py always tries one first.
"""
import html
import http.cookiejar
import re
import time
import unicodedata
import urllib.parse
import urllib.request
from difflib import SequenceMatcher

NOTE_RE = re.compile(r"^([:*FRG])\s*(-?\d+)\s+(\d+)\s+(-?\d+)(?: (.*))?$")
BREAK_RE = re.compile(r"^-\s*(-?\d+)(?:\s+(-?\d+))?")
UA = "vocal-quest-prepare/2.0"


# ---------------------------------------------------------------- reading
def read_text(path):
    raw = path.read_bytes()
    for enc in ("utf-8-sig", "cp1252"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            pass
    return raw.decode("latin-1")


def looks_like_ultrastar(text):
    return bool(re.search(r"^#(TITLE|BPM):", text, re.M | re.I)) and bool(
        re.search(r"^[:*FRG]\s*-?\d+\s+\d+\s+-?\d+", text, re.M))


def parse(text):
    """Returns (headers, notes). Each note: {s, e, m, t, k, ln}. s/e in seconds as written in the chart,
    m = MIDI pitch (UltraStar pitch 0 = C4 = MIDI 60), t = syllable, k = kind (N, G golden, F freestyle, R rap),
    ln = line number. Duets: only the first singer is used."""
    hdr, raw_notes = {}, []
    rel, base, line, first_p, skip = False, 0, 0, None, False
    for l in text.splitlines():
        l = l.rstrip("\r\n")
        if not l.strip():
            continue
        if l.startswith("#"):
            k, _, v = l[1:].partition(":")
            hdr[k.strip().upper()] = v.strip()
            rel = hdr.get("RELATIVE", "").lower() in ("yes", "true", "1")
            continue
        c = l[0]
        if c == "E":
            break
        if c == "P":
            p = l[1:].strip()
            if first_p is None:
                first_p = p
            skip = p not in (first_p, "3")
            continue
        if skip:
            continue
        m = NOTE_RE.match(l)
        if m:
            kind, b, ln_, p, t = m.groups()
            b = int(b) + (base if rel else 0)
            raw_notes.append((b, max(1, int(ln_)), int(p), t or "", {":": "N", "*": "G"}.get(kind, kind if kind != "G" else "R"), line))
            continue
        if c == "-":
            mb = BREAK_RE.match(l)
            line += 1
            if rel and mb:
                base += int(mb.group(2) if mb.group(2) is not None else mb.group(1))
    if "BPM" not in hdr:
        raise ValueError("chart has no #BPM")
    bpm = float(hdr["BPM"].replace(",", "."))
    gap = float(hdr.get("GAP", "0").replace(",", ".") or 0) / 1000
    beat = 60.0 / (bpm * 4)
    notes = [{"s": gap + b * beat, "e": gap + (b + n) * beat, "m": p + 60, "t": t, "k": k, "ln": ln}
             for b, n, p, t, k, ln in raw_notes]
    notes.sort(key=lambda x: x["s"])
    return hdr, notes


def stamp(t):
    t = max(0.0, t)
    return f"{int(t // 60):02d}:{t % 60:05.2f}"


def chart_to_lrc(notes):
    """Word-timed LRC built from the chart's syllables (exactly in sync with its notes)."""
    out, lines = [], {}
    for n in notes:
        lines.setdefault(n["ln"], []).append(n)
    for ln in sorted(lines):
        ns = lines[ln]
        words = []
        for n in ns:
            t = n["t"]
            if t.strip() in ("~", ""):
                continue
            new = not words or t.startswith(" ")
            txt = t.strip().replace("~", "")
            if new:
                words.append([n["s"], txt])
            else:
                words[-1][1] += txt
        if not words:
            continue
        end = max(n["e"] for n in ns)
        out.append(f"[{stamp(words[0][0])}]" + "".join(f"<{stamp(s)}>{w} " for s, w in words) + f"<{stamp(end)}>")
    return "\n".join(out) + "\n"


# ---------------------------------------------------------------- matching names
def norm(s):
    s = unicodedata.normalize("NFKD", s.lower())
    s = re.sub(r"\(.*?\)|\[.*?\]|feat\..*|ft\..*", " ", s)
    return re.sub(r"[^a-z0-9]+", " ", s).strip()


def split_name(stem):
    m = re.split(r"\s[-–]\s", stem, maxsplit=1)
    return (m[0].strip(), m[1].strip()) if len(m) > 1 else ("", stem.strip())


def name_score(hdr, artist, title):
    a = SequenceMatcher(None, norm(hdr.get("ARTIST", "")), norm(artist)).ratio() if artist else 1.0
    t = SequenceMatcher(None, norm(hdr.get("TITLE", "")), norm(title)).ratio()
    return min(a, t)


# ---------------------------------------------------------------- USDB
class USDB:
    BASE = "https://usdb.animux.de/index.php"

    def __init__(self, user, password):
        self.user, self.password, self.logged_in = user, password, False
        self.op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))

    def _req(self, query, data=None):
        url = self.BASE + "?" + urllib.parse.urlencode(query)
        body = urllib.parse.urlencode(data).encode() if data is not None else None
        req = urllib.request.Request(url, data=body, headers={"User-Agent": UA})
        with self.op.open(req, timeout=30) as r:
            raw, cs = r.read(), r.headers.get_content_charset()
        time.sleep(1.0)  # be polite: USDB is a small community server
        for enc in filter(None, (cs, "utf-8", "cp1252")):
            try:
                return raw.decode(enc)
            except (UnicodeDecodeError, LookupError):
                pass
        return raw.decode("latin-1")

    def login(self):
        if not self.logged_in:
            self._req({"link": "login"}, {"user": self.user, "pass": self.password, "login": "Login"})
            self.logged_in = True

    def search(self, artist, title, limit=10):
        self.login()
        ids = []
        for form in ({"interpret": artist, "title": title}, {"title": title}):
            page = self._req({"link": "list"}, {**form, "limit": limit, "order": "rating", "ud": "desc", "start": 0})
            for i in re.findall(r"show_detail\((\d+)\)|[?&](?:amp;)?id=(\d+)", page):
                i = i[0] or i[1]
                if i not in ids:
                    ids.append(i)
            if ids:
                break
        return ids[:limit]

    def get_txt(self, song_id):
        self.login()
        page = self._req({"link": "gettxt", "id": song_id}, {"wd": "1"})
        m = re.search(r"<textarea[^>]*>(.*?)</textarea>", page, re.S | re.I)
        return html.unescape(m.group(1)).replace("\r\n", "\n") if m else None

    def find(self, artist, title, max_try=4):
        """Returns [(score, id, text)] best first, only charts whose own artist/title match."""
        found = []
        for sid in self.search(artist, title)[:max_try]:
            txt = self.get_txt(sid)
            if not txt or not looks_like_ultrastar(txt):
                continue
            try:
                hdr, _ = parse(txt)
            except ValueError:
                continue
            sc = name_score(hdr, artist, title)
            if sc >= 0.75:
                found.append((sc, sid, txt))
        return sorted(found, key=lambda x: -x[0])


# ---------------------------------------------------------------- fitting a chart to the audio
def _fold(d):
    import numpy as np
    return np.mod(d + 6, 12) - 6


def align(notes, f, hop, t0, max_shift=15.0):
    """Finds the time offset (and, if needed, key change) that lines a chart up with the sung pitch.
    f: detected MIDI pitch per frame (nan = silence). Returns dict or None when the chart does not fit this audio."""
    import numpy as np

    n = len(f)
    c = np.full(n, np.nan)
    for x in notes:
        if x["k"] in "FR":
            continue
        a, b = int(round((x["s"] - t0) / hop)), int(round((x["e"] - t0) / hop))
        if b > 0 and a < n:
            c[max(a, 0):min(b, n)] = x["m"]
    valid = ~np.isnan(c)
    if valid.sum() < 50:
        return None
    K = int(max_shift / hop)
    F = np.concatenate([np.full(K, np.nan), f, np.full(K, np.nan)])
    cv, idx = c[valid], np.nonzero(valid)[0]

    def score(k, tau):
        fs = F[K + k + idx]
        ok = ~np.isnan(fs)
        return float((np.abs(_fold(fs[ok] - cv[ok] - tau)) <= 1).sum()) / len(cv)

    def search(tau):
        coarse = {k: score(k, tau) for k in range(-K, K + 1, 3)}
        kb = max(coarse, key=coarse.get)
        fine = {k: score(k, tau) for k in range(max(-K, kb - 3), min(K, kb + 3) + 1)}
        kb = max(fine, key=fine.get)
        return kb, fine[kb], float(np.median(list(coarse.values())))

    best = None
    for tau in (0, -1, 1, -2, 2):
        kb, sc, med = search(tau)
        if best is None or sc > best[1] + (0.05 if tau else 0):
            best = (kb, sc, med, tau)
        if tau == 0 and sc >= 0.5:
            break
    kb, sc, med, tau = best
    if sc < (0.4 if tau == 0 else 0.5) or sc < 3.0 * max(med, 0.05):
        return {"ok": False, "score": sc, "background": med}
    fs = F[K + kb + idx]
    ok = ~np.isnan(fs) & (np.abs(_fold(fs - cv - tau)) <= 1)
    octave = int(12 * round(float(np.median(fs[ok] - cv[ok] - tau)) / 12)) if ok.any() else 0
    return {"ok": True, "offset": kb * hop, "transpose": tau, "octave": octave, "score": sc, "background": med}
