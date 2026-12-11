"""Measure ScryptSync on REAL clips against the editors' finished subtitles (#44, #45). Runs on your own computer.

    python tests/real_clips.py <folder> [--plain]

The folder holds, for each clip:
    <name>.mp4 (or any clip type)    the video, as the editors receive it
    <name>.docx / .txt / .md          the writer's script
    <name>.editor.srt                 the editor's finished subtitles (the answer key), optional
    <name>.note.txt                   one line on what the clip is ("music bed", "jump cuts", "phone"), optional

It syncs every clip with the real speech model twice, with the early-start fix off and on (the second run reuses
the saved transcript, so it is quick), and prints NUMBERS ONLY: no file names, words or times from the clips, so
the output can go into a pull request. Clips are called "clip 1", "clip 2" ... in name order, with their note.
Nothing is written beside the clips; the .srt files go to a temporary folder. --plain: no fix-off comparison.

What it reports, against the editor's .srt (where a line of ours and a line of the editor's start on the same
script word, the "shared line starts"):
    start error    our line start minus the editor's, in ms (negative = ours comes up early)
    line breaks    the share of the editor's line starts that are line starts of ours too
    on cuts        the share of line changes exactly on a video cut (within half a frame), ours and the editor's
"""
import os, re, sys, statistics, tempfile, difflib
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import scriptsync_core as C

_TIME = re.compile(r"(\d+):(\d\d):(\d\d)[,.](\d{1,3})")


def read_srt(path):
    """-> [(start, text)] per cue."""
    text = open(path, encoding="utf-8-sig", errors="replace").read().replace("\r\n", "\n")
    cues = []
    for block in re.split(r"\n\s*\n", text):
        rows = [r for r in block.strip().split("\n") if r.strip()]
        k = next((i for i, r in enumerate(rows) if "-->" in r), None)
        if k is None:
            continue
        m = _TIME.search(rows[k])
        if m:
            h, mi, s, ms = m.groups()
            cues.append((int(h) * 3600 + int(mi) * 60 + int(s) + int(ms.ljust(3, "0")) / 1000,
                         " ".join(rows[k + 1:])))
    return cues


def _norm(word):
    return re.sub(r"[^\w]", "", word.lower())


def _words(cues):
    """[(start, text)] cues -> (flat normalised words, set of word indexes that start a cue, {index: cue start})"""
    flat, starts = [], {}
    for start, text in cues:
        ws = [w for w in (_norm(x) for x in text.split()) if w]
        if ws:
            starts[len(flat)] = start
            flat += ws
    return flat, starts


def compare(ours, editor, cuts, fps):
    """ours / editor: [(start, text)]. -> dict of numbers."""
    a, a_st = _words(ours)
    b, b_st = _words(editor)
    sm = difflib.SequenceMatcher(None, a, b, autojunk=False)
    b_to_a = {}
    for blk in sm.get_matching_blocks():
        for k in range(blk.size):
            b_to_a[blk.b + k] = blk.a + k
    errs, shared = [], 0
    for bi, bt in b_st.items():
        ai = b_to_a.get(bi)
        if ai is not None and ai in a_st:
            shared += 1
            errs.append(a_st[ai] - bt)
    half = 0.5 / (fps or 30.0)

    def on_cuts(starts):
        ch = [t for t in starts if t > half]          # the first line coming up isn't a change
        if not ch or not cuts:
            return None
        return sum(any(abs(t - c) <= half for c in cuts) for t in ch) / len(ch)

    return {"errs": errs, "breaks": shared / max(len(b_st), 1), "words_matched": len(b_to_a) / max(len(b), 1),
            "cuts_ours": on_cuts([s for s, _ in ours]), "cuts_editor": on_cuts([s for s, _ in editor])}


def summary(errs):
    if not errs:
        return "no shared line starts"
    ms = sorted(e * 1000 for e in errs)
    return (f"median {statistics.median(ms):+.0f} ms, median |error| {statistics.median(abs(x) for x in ms):.0f} ms, "
            f"within 100 ms {sum(abs(x) <= 100 for x in ms) / len(ms):.0%}, early by >300 ms "
            f"{sum(x < -300 for x in ms) / len(ms):.0%}, worst {ms[0]:+.0f} / {ms[-1]:+.0f} ms ({len(ms)} lines)")


def pct(x):
    return "n/a" if x is None else f"{x:.0%}"


def find_clips(folder):
    out = []
    for f in sorted(os.listdir(folder)):
        stem, ext = os.path.splitext(f)
        if ext.lower() not in C.VIDEO_EXTS or stem.endswith(".editor"):
            continue
        script = next((os.path.join(folder, stem + e) for e in C.SCRIPT_EXTS if e != ".srt"
                       and os.path.exists(os.path.join(folder, stem + e))), None)
        if not script:
            print(f"(a clip has no script beside it, skipped: clip {len(out) + 1} would have been next)")
            continue
        ed = os.path.join(folder, stem + ".editor.srt")
        note = os.path.join(folder, stem + ".note.txt")
        out.append((os.path.join(folder, f), script, ed if os.path.exists(ed) else None,
                    open(note, encoding="utf-8").read().strip().splitlines()[0] if os.path.exists(note) else ""))
    return out


def main():
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    if not args:
        print(__doc__); sys.exit(2)
    plain = "--plain" in sys.argv
    C.setup_logging(console=False)
    clips = find_clips(args[0])
    out_dir = tempfile.mkdtemp(prefix="scryptsync-real-")
    every = {False: [], True: []}
    for n, (video, script, editor, note) in enumerate(clips, 1):
        print(f"\nclip {n}" + (f" ({note})" if note else ""))
        for fix in ([True] if plain else [False, True]):
            s = C.Settings(fix_early_starts=fix)
            res = C.run_job(C.Job(video=video, script_path=script, out_dir=out_dir), s)
            label = "fix on " if fix else "fix off"
            if not editor:
                print(f"  {label}: {len(res.cues)} lines, {res.match_pct:.0f}% heard (no editor .srt to compare)")
                continue
            r = compare([(c.start, c.text) for c in res.cues], read_srt(editor), res.cuts, res.fps)
            every[fix] += r["errs"]
            print(f"  {label}: start error {summary(r['errs'])}")
            print(f"           line breaks shared {r['breaks']:.0%}, script words found in the editor's text "
                  f"{r['words_matched']:.0%}, changes on cuts: ours {pct(r['cuts_ours'])}, "
                  f"editor's {pct(r['cuts_editor'])} ({len(res.cuts)} cuts found)")
    print("\nall clips")
    for fix in ([True] if plain else [False, True]):
        print(f"  {'fix on ' if fix else 'fix off'}: start error {summary(every[fix])}")


if __name__ == "__main__":
    main()
