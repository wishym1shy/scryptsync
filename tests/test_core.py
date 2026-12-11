import os, sys, re, json, time
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from scriptsync_core import *
from scriptsync_core import _forget_setup

def speak(segments, wps=2.8, pause=0.5, t=0.4):
    """segments: list of strings -> AsrWord list with plausible timing + ground truth (start,end) per segment"""
    words, truth = [], []
    for seg in segments:
        s0 = t
        for w in seg.split():
            d = 0.12 + 0.06 * len(w)
            words.append(AsrWord(w, t, t + d)); t += d + 0.03
        truth.append((s0, t)); t += pause
    return words, truth, t

def test_basic():
    script = ("Hey guys, welcome to Riverside Auto today.\n"
              "We have the brand new 2025 Sorento with a three row interior.\n"
              "It starts at $25,000 and honestly it's a steal.\n"
              "Come visit us today!")
    spoken = ["hey guys welcome to Riverside Auto today",
              "um so yeah check this out",                     # ad-lib, not in script
              "we have the brand new twenty twenty five Sorrento with a three row interior",
              "it starts at 25,000 and honestly it's a steal"]  # last line never spoken
    asr, truth, end = speak(spoken)
    s = Settings(max_chars=80, max_cue_seconds=10)
    lines = parse_script(script, s)
    res = sync_words(lines, asr, end, s)
    for c in res.cues: print(c.index, short_tc(c.start), short_tc(c.end), c.level, f"{c.conf:.2f}", c.text, c.notes)
    print("skipped:", res.skipped); print("off:", res.off_script); print("match%", res.match_pct)
    # line 1 timing close to truth
    assert abs(res.cues[0].start - truth[0][0]) < 0.1, res.cues[0].start
    # ad-lib detected
    assert any("check this out" in t for _,_,t in res.off_script)
    # last line (never spoken) skipped
    assert any("Come visit" in t for t,_ in res.skipped)
    # line 2 and 3 timing near truth, in order
    assert abs(res.cues[1].start - truth[2][0]) < 0.1
    assert abs(res.cues[2].start - truth[3][0]) < 0.1
    # fuzzy Sorento flagged but OK-ish; text is the SCRIPT's, not ASR's
    assert "Sorento" in res.cues[1].text and "Sorrento" not in res.cues[1].text
    # monotonic, no overlap
    for a,b in zip(res.cues, res.cues[1:]): assert a.end <= b.start, (a,b)
    assert res.cues[0].start >= 0.067 - 1e-9

def test_stretched_word_does_not_crush_unheard_lines():
    # The model can't make out a quiet second speaker: it stretches the word before them over their
    # whole turn (one word 4 s long) and squeezes the next word into zero length at the far end.
    # The line before must not stay up through the turn, and the never-heard lines must get the turn's
    # time, not be crushed into what is left after the stretched word.
    script = ("Tell me which one\n"
              "The blue kettle sits on the green shelf by the window\n"
              "Seven lanterns hang above the quiet garden path tonight\n"
              "Our neighbour paints wooden birds every single morning\n"
              "The river runs past the old mill toward the sea")
    a, _, _ = speak(["tell me"], t=1.0)
    t = a[-1].end + 0.03
    a += [AsrWord("which", t, t + 4.0), AsrWord("one", t + 4.0, t + 4.0)]       # 4 s "which", 0 s "one"
    caller_end = t + 8.0                                                           # second speaker till here
    b, _, end = speak(["the river runs past the old mill toward the sea"], t=caller_end)
    s = Settings(max_chars=18, max_words=4, include_unheard=True)
    res = sync_words(parse_script(script, s), a + b, end, s)
    first = [c for c in res.cues if c.line_no == 0]
    assert first[-1].end < t + 1.0, first[-1]                                    # not held for 4 s
    unheard = [c for c in res.cues if c.line_no in (1, 2, 3)]
    assert unheard[0].start < t + 1.0, unheard[0]                                # starts with the caller
    span = unheard[-1].end - unheard[0].start
    assert span > 6.0, span                                                      # spread over the turn
    assert min(c.end - c.start for c in unheard) >= 0.2, unheard                 # no few-frame flashes
    # a word that is just said slowly (under 3x its usual length) is left alone
    slow = [AsrWord("oh", 1.0, 1.6), AsrWord("wonderful", 1.6, 3.2)]
    from scriptsync_core import _untangle_stretched
    assert [(w.start, w.end) for w in _untangle_stretched(slow)] == [(1.0, 1.6), (1.6, 3.2)]
    # a word stretched back over a pause before it keeps its end (the start is the stretched side)
    late = _untangle_stretched([AsrWord("hi", 0.5, 0.7), AsrWord("there", 3.0, 7.0), AsrWord("folks", 7.0, 7.4)])
    assert late[1].end == 7.0 and late[1].start > 6.0, late[1]

def test_no_subtitle_gets_zero_time_on_screen():
    # The speech model gave a one-word subtitle's word no length, at the same moment as the next subtitle's
    # first word. Both subtitles then started on the same frame and the first one ended where it began
    # (0 s on screen), which an editor may drop or refuse.
    script = "Tell me\nwhich\none you would pick today"
    a, _, _ = speak(["tell me"], t=1.0)
    t = a[-1].end + 0.03
    a += [AsrWord("which", t, t), AsrWord("one", t, t + 0.2)]          # "which" has no length
    b, _, end = speak(["you would pick today"], t=t + 0.23)
    for fps in (30.0, 30000 / 1001, 0.0):
        s = Settings(max_chars=40, fps=fps, snap_to_cuts=False)
        res = sync_words(parse_script(script, s), a + b, end, s)
        frame = 1 / fps if fps else 0.05
        for q in res.cues:
            assert q.end - q.start >= frame - 1e-6, (fps, q)               # on screen for a frame or more
        for p, q in zip(res.cues, res.cues[1:]):
            assert p.end <= q.start + 1e-9, (fps, p, q)                     # and still no overlap

def test_srt_format():
    c = [Cue(1, 0.067, 1.5, "Hi", 1, "ok", [], 0), Cue(2, 3661.0012, 3662.25, "There", 1, "ok", [], 1)]
    t = make_srt(c)
    assert "00:00:00,067 --> 00:00:01,500" in t and "01:01:01,001 --> 01:01:02,250" in t, t

def test_numbers():
    assert tokens_for("$25,000") == ["twenty","five","thousand","dollars"]
    assert tokens_for("25K") == ["twenty","five","thousand"]
    assert tokens_for("50%") == ["fifty","percent"]
    assert tokens_for("3.5") == ["three","point","five"]
    assert tokens_for("it's") == ["its"]
    assert tokens_for("look-alike") == ["lookalike"]
    assert tokens_for("car—honestly") == ["car","honestly"]
    assert tokens_for("...") == []

def test_script_parsing():
    s = Settings()
    lines = parse_script("Hello [laughs] there\n\n[MUSIC UP]\nSecond — line", s)
    assert lines == ["Hello there", "Second — line"], lines
    srt = "1\n00:00:01,000 --> 00:00:02,000\nHello\nthere\n\n2\n00:00:03,000 --> 00:00:04,000\nBye\n"
    assert parse_script(srt, s) == ["Hello there", "Bye"]

def test_long_line_split():
    s = Settings(max_chars=30)
    script = "This is a really long sentence, which should be split into several balanced cues."
    asr, truth, end = speak([script])
    res = sync_words(parse_script(script, s), asr, end, s)
    for c in res.cues: print(c.text)
    assert len(res.cues) >= 3 and all(len(c.text) <= 30 for c in res.cues)

def test_wrong_script_warns():
    asr, truth, end = speak(["completely different words about something else entirely here today"])
    res = sync_words(parse_script("Welcome to the showroom folks we have great deals on trucks", Settings()), asr, end, Settings(include_unheard=True))
    assert res.warnings, "should warn when script doesn't match"

def test_big_alignment_speed():
    import time
    words = ("the quick brown fox jumps over the lazy dog while a red car drives past " * 60).split()
    script = " ".join(words)
    spoken = list(words); 
    for i in range(10, len(spoken), 37): spoken[i] = "banana"
    del spoken[200:210]
    asr, _, end = speak([" ".join(spoken)])
    t=time.time(); res = sync_words(parse_script(script, Settings(keep_script_lines=True)), asr, end, Settings()); dt=time.time()-t
    print("big align", len(words), "words", f"{dt:.2f}s"); assert dt < 10



def test_continuous_speech_cues_touch():
    """Issue #6: cues in one continuous run of speech must touch; a 1-frame gap reads as a blink."""
    script = "This is a really long sentence, which should be split into several balanced cues so we can see the gaps."
    asr, truth, end = speak([script])
    for fps in (30.0, 25.0, 24000 / 1001, 0.0):
        s = Settings(fps=fps)
        res = sync_words(parse_script(script, s), asr, end, s)
        assert len(res.cues) >= 3
        for a, b in zip(res.cues, res.cues[1:]):
            assert srt_time(a.end) == srt_time(b.start), (fps, a, b)
        assert "-->" in res.srt_text


def test_real_pause_keeps_gap_and_no_slivers():
    """A pause longer than bridge_gap stays a visible gap; no gap anywhere is shorter than min_gap."""
    asr, truth, end = speak(["Hello there friends", "Second line after a pause", "Third", "Fourth one"],
                            pause=1.2)
    s = Settings()
    res = sync_words(parse_script("Hello there friends\nSecond line after a pause\nThird\nFourth one", s),
                     asr, end, s)
    gaps = [b.start - a.end for a, b in zip(res.cues, res.cues[1:])]
    assert gaps[0] > 0.5, gaps
    assert all(g == 0 or g >= s.min_gap - 1e-9 for g in gaps), gaps
    # min-duration stretch of a short cue right before the next one must not leave a sliver either
    asr = [AsrWord("Hi", 1.0, 1.2), AsrWord("there", 1.95, 2.3)]
    s = Settings(bridge_gap=0.4, min_cue_seconds=0.8)
    res = sync_words(["Hi", "there"], asr, 3.0, s)
    g = res.cues[1].start - res.cues[0].end
    assert g == 0 or g >= s.min_gap - 1e-9, g


def test_frame_snapping():
    asr, truth, end = speak(["one two three four five six seven", "eight nine ten"], pause=0.9)
    for fps in (24.0, 25.0, 30.0):
        s = Settings(fps=fps, premiere_zero_fix=False)
        res = sync_words(["one two three four five six seven", "eight nine ten"], asr, end, s)
        for c in res.cues:
            for t in (c.start, c.end):
                assert abs(t * fps - round(t * fps)) < 1e-6, (fps, t)
            assert c.end > c.start


def _cues(script, **kw):
    s = Settings(**kw)
    asr, _, end = speak([script])
    return [c.text for c in sync_words(parse_script(script, s), asr, end, s).cues]


def test_breath_cuts():
    """Issue #7: cut where a speaker would breathe, not just by character count."""
    cues = _cues("This turquoise ring is set in white gold bands. This turquoise one is the classic version, "
                 "and it has been our best seller for over ten years.")
    print(cues)
    assert not any(re.search(r"[.!?]\s", c) for c in cues), "two sentences joined in one cue"
    assert "in white gold bands." in cues or any(c.endswith("bands.") for c in cues)
    glue = {"a", "an", "the", "of", "to", "in", "with", "will", "and", "my", "your"}
    for script in ("We have the brand new Sorento with a three-row interior and it is honestly the best one we have.",
                   "Book your appointment online in less than two minutes. We are open seven days a week, and "
                   "walk-ins are always welcome at both of our locations.",
                   "Our team will walk you through every step of the process. From the first phone call to the "
                   "day we hand you the keys, you will always know what comes next."):
        cues = _cues(script)
        print(cues)
        assert all(len(c) <= 40 for c in cues)
        assert not any(re.search(r"[.!?]\s", c) for c in cues)
        assert not any(c.split()[-1].lower() in glue for c in cues[:-1]), cues
        assert not any(len(c.split()) == 1 for c in cues), cues


def test_pause_is_a_breath():
    """With no punctuation to go on, the cut lands on the speaker's pause."""
    asr, _, end = speak(["so this is the part where", "everyone gets really excited about it"], pause=0.8)
    s = Settings(max_chars=40)
    res = sync_words(["so this is the part where everyone gets really excited about it"], asr, end, s)
    assert [c.text for c in res.cues] == ["so this is the part where", "everyone gets really excited about it"], \
        [c.text for c in res.cues]


def test_max_words():
    cues = _cues("Welcome back to the channel. Today I will show you three simple ways to keep plants alive.",
                 max_words=4)
    print(cues)
    assert all(len(c.split()) <= 4 for c in cues)


def test_words_export():
    script = "Hello there friends.\nThis line is never said."
    asr, _, end = speak(["hello there friends"])
    s = Settings()
    res = sync_words(parse_script(script, s), asr, end, s)
    data = json.loads(make_words_json(res.words))
    assert [d["word"] for d in data] == "Hello there friends. This line is never said.".split()
    assert data[2]["word"] == "friends." and data[2]["heard"] and data[2]["line"] == 1
    assert not data[3]["heard"] and data[3]["line"] == 2
    assert all(d["start"] <= d["end"] for d in data)
    srt = make_words_srt(res.words, s)
    assert srt.count("-->") == 3 and "friends." in srt and "never" not in srt   # unheard words left out


def test_line_breaks_check():
    s = Settings()
    script = "Hello there friends, welcome to the show.\nToday we cook pasta."
    lines = check_line_breaks(script, "Hello there friends,\nwelcome to the show.\nToday we cook pasta.", s)
    assert lines == ["Hello there friends,", "welcome to the show.", "Today we cook pasta."]
    try:
        check_line_breaks(script, "Hello there friends,\nwelcome to our show!\nToday we cook pasta.", s)
        assert False, "changed words must be rejected"
    except SyncError as e:
        msg = str(e); print(msg)
        assert '"the show." to "our show!"' in msg and "your line 2" in msg
    try:
        check_line_breaks(script, "Hello friends,\nwelcome to the show.\nToday we cook pasta. Enjoy!", s)
        assert False
    except SyncError as e:
        assert 'dropped "there"' in str(e) and 'added "Enjoy!"' in str(e), e


def test_line_breaks_run_job_reuses_transcript():
    """Re-cut import: one cue per user line, timings from the saved transcript (no new listening pass)."""
    import tempfile
    d = tempfile.mkdtemp()
    clip = os.path.join(d, "clip.mp4"); open(clip, "wb").write(b"not really a video")
    calls = os.path.join(d, "calls.txt")
    plugin = os.path.join(d, "plugin.py")
    open(plugin, "w").write(
        "import os\n"
        "def transcribe(path, language, hint, progress, cancel):\n"
        f"    open({calls!r}, 'a').write('x')\n"
        "    words, t = [], 0.5\n"
        "    for w in 'hello there friends welcome to the show today we cook pasta'.split():\n"
        "        words.append((w, t, t + 0.3, 0.9)); t += 0.35\n"
        "    return words, t + 0.5, 'en'\n")
    old_env = {k: os.environ.get(k) for k in ("SCRIPTSYNC_ASR_PLUGIN", "LOCALAPPDATA")}
    os.environ["SCRIPTSYNC_ASR_PLUGIN"] = plugin
    os.environ["LOCALAPPDATA"] = d
    try:
        script = "Hello there friends, welcome to the show. Today we cook pasta."
        s = Settings(export_words=True)
        res1 = run_job(Job(clip, script_text=script), s)
        breaks = "Hello there friends,\nwelcome to the show.\nToday we cook pasta."
        res2 = run_job(Job(clip, script_text=script, line_breaks=breaks), s)
        assert [c.text for c in res2.cues] == breaks.split("\n"), [c.text for c in res2.cues]
        assert open(calls).read() == "x", "the second run must reuse the saved transcript"
        assert os.path.exists(res2.words_json_path) and os.path.exists(res2.words_srt_path)
        assert res1.srt_path != res2.srt_path and os.path.exists(res1.srt_path), "earlier sync overwritten"
        assert os.path.basename(res2.srt_path).startswith("clip_synced_40ch_0w_30fps_")
        assert res2.report_path == os.path.join(review_dir(), os.path.basename(res2.srt_path)[:-4] + ".review.txt")
        assert "your line breaks" in res2.report_text
        try:
            run_job(Job(clip, script_text=script, line_breaks="Hello friends,\nwelcome."), s); assert False
        except SyncError as e:
            assert "don't match" in str(e)
    finally:
        for k, v in old_env.items():
            if v is None: os.environ.pop(k, None)
            else: os.environ[k] = v


def test_outputs_stay_out_of_the_clip_folder():
    """A sync writes nothing beside the clip: the review sheet goes to the app's reviews folder, the .srt (and
    word timings) to its working folder. Only save_srt_as (the app's "Save as .srt") puts a file in the
    project; an explicit output folder (the command line's -o) still gets the .srt."""
    import tempfile
    clips, appdata, mine = tempfile.mkdtemp(), tempfile.mkdtemp(), tempfile.mkdtemp()
    clip = os.path.join(clips, "clip.mp4"); open(clip, "wb").write(b"not really a video")
    plugin = os.path.join(appdata, "plugin.py")
    open(plugin, "w").write(
        "def transcribe(path, language, hint, progress, cancel):\n"
        "    words, t = [], 0.5\n"
        "    for w in 'one two three four five six'.split():\n"
        "        words.append((w, t, t + 0.3, 0.9)); t += 0.35\n"
        "    return words, t + 0.5, 'en'\n")
    old_env = {k: os.environ.get(k) for k in ("SCRIPTSYNC_ASR_PLUGIN", "LOCALAPPDATA")}
    os.environ["SCRIPTSYNC_ASR_PLUGIN"] = plugin
    os.environ["LOCALAPPDATA"] = appdata
    try:
        s = Settings(export_words=True)
        res = run_job(Job(clip, script_text="one two three\nfour five six"), s)
        assert os.listdir(clips) == ["clip.mp4"], os.listdir(clips)
        assert os.path.dirname(res.srt_path) == working_dir() and os.path.exists(res.srt_path)
        assert os.path.dirname(res.words_json_path) == working_dir()
        assert os.path.dirname(res.report_path) == review_dir() and os.path.exists(res.report_path)
        assert working_dir().startswith(app_data_dir()) and review_dir().startswith(app_data_dir())
        assert previous_outputs(clip) == [res.srt_path], "the working copy counts as an earlier sync"
        # Save as .srt: the subtitles and their word timings, under the name the user picked
        written = save_srt_as(res, os.path.join(clips, "final"))
        assert written == [os.path.join(clips, n) for n in ("final.srt", "final.words.json", "final.words.srt")]
        assert open(written[0], encoding="utf-8", newline="").read() == res.srt_text
        assert sorted(os.listdir(clips)) == ["clip.mp4", "final.srt", "final.words.json", "final.words.srt"]
        # an explicit output folder gets the .srt; the review sheet still goes to the reviews folder
        res2 = run_job(Job(clip, script_text="one two three\nfour five six", out_dir=mine), s)
        assert os.path.dirname(res2.srt_path) == mine and os.path.dirname(res2.report_path) == review_dir()
        assert not any(f.endswith(".review.txt") for f in os.listdir(mine))
        # the working folder and review sheets are a cache: old ones are dropped, saved copies never
        old = time.time() - (OUTPUT_KEEP_DAYS + 1) * 86400
        for p in (res.srt_path, res.report_path, written[0]):
            os.utime(p, (old, old))
        prune_old_outputs()
        assert not os.path.exists(res.srt_path) and not os.path.exists(res.report_path)
        assert os.path.exists(written[0]) and os.path.exists(res2.report_path)
    finally:
        for k, v in old_env.items():
            if v is None: os.environ.pop(k, None)
            else: os.environ[k] = v


def test_llm_prompt_has_rules_and_script():
    p = llm_prompt(["Hello there.", "Second line"], Settings(max_chars=32, max_words=4))
    assert "32 characters" in p and "4 words" in p and p.rstrip().endswith("Hello there.\nSecond line")
    assert "Do NOT change" in p


def test_clip_frame_rate():
    """Each clip's subtitles snap to that clip's own frame rate; audio-only clips use the default."""
    import subprocess, tempfile
    ff = find_ffmpeg()
    if not ff:
        print("skipped (no ffmpeg)"); return
    d = tempfile.mkdtemp()
    clips = {}
    for name, rate in (("a.mp4", "25"), ("b.mp4", "30000/1001"), ("c.mp4", "24000/1001")):
        clips[name] = os.path.join(d, name)
        subprocess.run([ff, "-v", "error", "-f", "lavfi", "-i", f"color=c=black:s=32x32:d=1:r={rate}",
                        "-c:v", "mpeg4", clips[name]], check=True)
    wav = os.path.join(d, "voice.wav")
    subprocess.run([ff, "-v", "error", "-f", "lavfi", "-i", "sine=duration=1", wav], check=True)
    assert detect_fps(clips["a.mp4"]) == 25.0
    assert detect_fps(clips["b.mp4"]) == 30000 / 1001
    assert detect_fps(clips["c.mp4"]) == 24000 / 1001
    assert detect_fps(wav) is None and detect_fps(os.path.join(d, "missing.mp4")) is None
    info = probe_clip(clips["a.mp4"])
    assert (info["width"], info["height"]) == (32, 32) and abs(info["duration"] - 1.0) < 0.1, info
    winfo = probe_clip(wav)
    assert winfo["fps"] is None and winfo["width"] is None and abs(winfo["duration"] - 1.0) < 0.1, winfo
    s = Settings(fps=30.0)
    assert clip_fps(Job(clips["a.mp4"]), s) == (25.0, "read from the clip")
    assert clip_fps(Job(wav), s) == (30.0, "clip has no video; default used")
    assert clip_fps(Job(clips["a.mp4"], fps=50.0), s) == (50.0, "set for this clip")
    assert clip_fps(Job(clips["a.mp4"], fps=0.0), s)[0] == 0.0
    assert clip_fps(Job(clips["a.mp4"]), Settings(fps=24.0, match_clip_fps=False))[0] == 24.0
    assert fps_name(30000 / 1001) == "29.97 fps" and fps_name(0) == "not snapped"


def test_run_job_snaps_to_the_clips_frame_rate():
    import subprocess, tempfile
    ff = find_ffmpeg()
    if not ff:
        print("skipped (no ffmpeg)"); return
    d = tempfile.mkdtemp()
    clip = os.path.join(d, "clip.mp4")
    subprocess.run([ff, "-v", "error", "-f", "lavfi", "-i", "color=c=black:s=32x32:d=4:r=25",
                    "-c:v", "mpeg4", clip], check=True)
    plugin = os.path.join(d, "plugin.py")
    open(plugin, "w").write(
        "def transcribe(path, language, hint, progress, cancel):\n"
        "    words, t = [], 0.513\n"
        "    for w in 'one two three four five six seven eight'.split():\n"
        "        words.append((w, t, t + 0.31, 0.9)); t += 0.377\n"
        "    return words, t + 0.5, 'en'\n")
    old_env = {k: os.environ.get(k) for k in ("SCRIPTSYNC_ASR_PLUGIN", "LOCALAPPDATA")}
    os.environ["SCRIPTSYNC_ASR_PLUGIN"] = plugin
    os.environ["LOCALAPPDATA"] = d
    try:
        res = run_job(Job(clip, script_text="one two three four\nfive six seven eight"),
                      Settings(premiere_zero_fix=False))
        assert res.fps == 25.0 and "read from the clip" in res.report_text and "25 fps" in res.report_text
        for c in res.cues:
            for t in (c.start, c.end):
                assert abs(t * 25 - round(t * 25)) < 1e-6, t
    finally:
        for k, v in old_env.items():
            if v is None: os.environ.pop(k, None)
            else: os.environ[k] = v


def test_output_names():
    """Every sync gets a new name: clip + synced + max chars + max words + fps + date/time."""
    import tempfile
    when = time.mktime((2026, 11, 6, 14, 32, 5, 0, 0, -1))
    s = Settings(max_chars=32, max_words=4, fps=30000 / 1001)
    assert output_stem("/x/My Clip.mp4", s, when) == "My Clip_synced_32ch_4w_29.97fps_2026-11-06_14-32-05"
    assert output_stem("a.mov", Settings(fps=0), when).startswith("a_synced_40ch_0w_nosnap_")
    assert fps_label(25.0) == "25fps" and fps_label(24000 / 1001) == "23.976fps" and fps_label(23.5) == "23.5fps"
    d = tempfile.mkdtemp()
    open(os.path.join(d, "c_synced_x.srt"), "w").close()
    assert unique_stem(d, "c_synced_x") == "c_synced_x_2"
    assert unique_stem(d, "c_synced_y") == "c_synced_y"


def test_outputs_are_not_taken_for_scripts():
    import tempfile
    d = tempfile.mkdtemp()
    for f in ("clip.mp4", "clip_synced_40ch_0w_30fps_2026-11-06_14-32-05.srt",
              "clip_synced_40ch_0w_30fps_2026-11-06_14-32-05.review.txt", "clip.review.txt",
              "clip.synced.srt", "clip_synced_40ch_0w_30fps_2026-11-06_14-32-05.words.srt"):
        open(os.path.join(d, f), "w").close()
    assert find_script_for(os.path.join(d, "clip.mp4")) is None
    open(os.path.join(d, "clip.srt"), "w").close()          # a real (old) subtitle used as the script
    assert find_script_for(os.path.join(d, "clip.mp4")).endswith("clip.srt")


def test_logging_keeps_paths_private_and_records_steps():
    """The log must be safe to paste into a public issue: no folder names, no script text."""
    import tempfile, logging
    d = tempfile.mkdtemp()
    client = os.path.join(d, "Acme Client Videos")          # a folder name that must never reach the log
    os.makedirs(client)
    clip = os.path.join(client, "promo.mp4"); open(clip, "wb").write(b"not really a video")
    plugin = os.path.join(d, "plugin.py")
    open(plugin, "w").write(
        "def transcribe(path, language, hint, progress, cancel):\n"
        "    words, t = [], 0.5\n"
        "    for w in 'secret launch words here'.split():\n"
        "        words.append((w, t, t + 0.3, 0.9)); t += 0.35\n"
        "    return words, t + 0.5, 'en'\n")
    old_env = {k: os.environ.get(k) for k in ("SCRIPTSYNC_ASR_PLUGIN", "LOCALAPPDATA")}
    os.environ["SCRIPTSYNC_ASR_PLUGIN"] = plugin
    os.environ["LOCALAPPDATA"] = d
    try:
        path = setup_logging()
        assert path == log_path() and path.startswith(d)
        res = run_job(Job(clip, script_text="Secret launch words here."), Settings())
        try:                                              # a crash inside run_job is logged with its traceback
            run_job(Job(clip, script_text="x", out_dir=os.path.join(client, "out")), Settings(max_chars="oops"))
        except Exception:
            pass
        try:
            run_job(Job(os.path.join(client, "missing.mp4"), script_text="x"), Settings())
        except SyncError:
            pass
        logging.getLogger("scriptsync").handlers[0].flush()
        text = open(path, encoding="utf-8").read()
        print(text)
        assert "sync start: promo.mp4" in text and "step: listening took" in text and "sync done in" in text
        assert "Traceback" in text and "sync crashed" in text and "sync failed" in text
        assert "Acme Client" not in text, "a private folder name leaked into the log"
        assert "<clip folder>" in text
        assert "Secret launch" not in text and "secret launch" not in text, "script/transcript text leaked"
        home = os.path.expanduser("~")
        assert len(home) <= 3 or home not in text
        diag = diagnostics()
        assert "faster-whisper:" in diag and "Acme Client" not in diag
    finally:
        setup_logging(directory=tempfile.mkdtemp())       # detach from the temp folder
        for k, v in old_env.items():
            if v is None: os.environ.pop(k, None)
            else: os.environ[k] = v


def test_log_rotates():
    import tempfile, logging
    d = tempfile.mkdtemp()
    setup_logging(directory=d)
    lg = logging.getLogger("scriptsync")
    for i in range(30000):
        lg.info("filler line %d %s", i, "x" * 40)
    for h in lg.handlers: h.flush()
    files = sorted(os.listdir(d))
    assert files[:2] == ["scryptsync.log", "scryptsync.log.1"] and len(files) <= 1 + LOG_BACKUPS, files
    assert all(os.path.getsize(os.path.join(d, f)) <= LOG_MAX_BYTES + 200 for f in files)
    setup_logging(directory=tempfile.mkdtemp())


def test_data_folder_moves_to_new_name():
    """Renamed from Script Sync: the old ScriptSync folder (settings, transcripts, logs) moves over once."""
    import tempfile
    base = tempfile.mkdtemp()
    old = os.path.join(base, "ScriptSync"); os.makedirs(os.path.join(old, "cache"))
    open(os.path.join(old, "settings.json"), "w").write("{}")
    new = data_folder(base)
    assert new == os.path.join(base, "ScryptSync")
    assert os.path.exists(os.path.join(new, "settings.json")) and os.path.isdir(os.path.join(new, "cache"))
    assert not os.path.exists(old)
    os.makedirs(old)                                   # an old folder appearing later is left alone
    assert data_folder(base) == new and os.path.isdir(old)
    fresh = tempfile.mkdtemp()                          # nothing old: just the new name
    assert data_folder(fresh) == os.path.join(fresh, "ScryptSync")


def test_data_folder_moves_from_every_earlier_name():
    """ScryptSink -> ScryptSync, and the even older ScriptSync -> ScryptSync; the newest earlier name wins."""
    import tempfile
    for olds in (["ScryptSink"], ["ScriptSync"], ["ScriptSync", "ScryptSink"]):
        base = tempfile.mkdtemp()
        for name in olds:
            os.makedirs(os.path.join(base, name))
            open(os.path.join(base, name, "settings.json"), "w").write(name)
        new = data_folder(base)
        assert new == os.path.join(base, "ScryptSync"), (olds, new)
        assert open(os.path.join(new, "settings.json")).read() == olds[-1], olds    # the newest one moved
        assert not os.path.exists(os.path.join(base, olds[-1]))


def test_recut_from_saved_word_timings():
    """Issue #13: changing the limits re-cuts from the word timings, identical to a fresh sync with them."""
    import tempfile
    script = ("If you have been waiting for the right moment to upgrade your kitchen, this is it. "
              "Every cabinet in the showroom is on sale until the end of the month.")
    asr, _, end = speak([script])
    s40 = Settings()
    base = sync_words(parse_script(script, s40), asr, end, s40)
    base.settings = s40
    d = tempfile.mkdtemp()
    base.meta = {"video": os.path.join(d, "clip.mp4"), "label": "clip.mp4", "script_label": "x", "n_lines": 1,
                 "n_words": 10, "lang": "en", "out_dir": d, "own_line_breaks": False}
    t = time.time()
    short = recut(base, 18, 4)
    assert time.time() - t < 0.5
    fresh = sync_words(parse_script(script, Settings(max_chars=18, max_words=4)), asr, end,
                       Settings(max_chars=18, max_words=4))
    assert [(c.text, c.start, c.end) for c in short.cues] == [(c.text, c.start, c.end) for c in fresh.cues]
    assert all(len(c.text) <= 18 or len(c.text.split()) == 1 for c in short.cues)
    assert len(base.cues) < len(short.cues) and base.settings.max_chars == 40, "the original is untouched"
    old_env = os.environ.get("LOCALAPPDATA")
    os.environ["LOCALAPPDATA"] = d                      # the review sheet goes to the app's folder: a temporary one
    try:
        write_result(short)
    finally:
        if old_env is None: os.environ.pop("LOCALAPPDATA", None)
        else: os.environ["LOCALAPPDATA"] = old_env
    assert os.path.basename(short.srt_path).startswith("clip_synced_18ch_4w_") and os.path.exists(short.srt_path)
    assert os.path.exists(short.report_path) and short.srt_text == open(short.srt_path, encoding="utf-8", newline="").read()


def test_decode_audio_without_pyav():
    """Regression: faster-whisper's own loader calls av.open(metadata_errors=...), which crashes on older
    PyAV. decode_audio must work (via ffmpeg) even if PyAV can't be imported at all."""
    import shutil, subprocess, tempfile
    ff = find_ffmpeg()
    if not ff:
        print("skipped (no ffmpeg)"); return
    d = tempfile.mkdtemp()
    wav = os.path.join(d, "tone.wav")
    subprocess.run([ff, "-v", "error", "-f", "lavfi", "-i", "sine=frequency=440:duration=2", "-ar", "44100", wav], check=True)
    saved = sys.modules.get("av")
    sys.modules["av"] = None            # any `import av` now raises ImportError
    try:
        audio = decode_audio(wav)
    finally:
        if saved is None: sys.modules.pop("av", None)
        else: sys.modules["av"] = saved
    assert audio.dtype.name == "float32" and abs(len(audio) - 32000) < 400, len(audio)
    try:
        decode_audio(os.path.join(d, "missing.mp4")); assert False
    except SyncError as e:
        assert "Couldn't read the audio" in str(e), e


def test_missing_package_resets_launcher_setup():
    """#12: if a package is missing, the launcher's setup marker goes so the next launch repairs it."""
    import tempfile
    d = tempfile.mkdtemp()
    mark = os.path.join(d, SETUP_MARKER)
    open(mark, "w").close()
    old = sys.prefix, sys.base_prefix
    try:
        sys.prefix, sys.base_prefix = d, d          # not in a venv: leave everything alone
        _forget_setup()
        assert os.path.exists(mark)
        sys.base_prefix = old[1]                    # in the launcher's venv: marker removed
        _forget_setup()
        assert not os.path.exists(mark)
        _forget_setup()                             # already gone: no error
    finally:
        sys.prefix, sys.base_prefix = old


def test_launchers_accept_the_supported_pythons():
    """Both launchers try exactly PYTHON_MIN..PYTHON_MAX, newest first, and check that same range."""
    import re
    root = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
    want = [f"3.{m}" for m in range(PYTHON_MAX[1], PYTHON_MIN[1] - 1, -1)]
    rng = f"({PYTHON_MIN[0]},{PYTHON_MIN[1]}) <= sys.version_info[:2] <= ({PYTHON_MAX[0]},{PYTHON_MAX[1]})"
    bat = open(os.path.join(root, "run_windows.bat"), encoding="utf-8").read()
    mac = open(os.path.join(root, "run_mac.command"), encoding="utf-8").read()
    assert re.search(r"for %%V in \(([\d. ]+)\) do", bat).group(1).split() == want, "run_windows.bat"
    assert re.search(r"for p in ((?:python3\.\d+ )+)python3; do", mac).group(1).split() == \
        ["python" + v for v in want], "run_mac.command"
    for name, text in (("run_windows.bat", bat), ("run_mac.command", mac)):
        assert rng in text, f"{name} doesn't check {rng}"
        assert f"Python 3.{PYTHON_MIN[1]} to 3.{PYTHON_MAX[1]}" in text, f"{name} message names another range"
    assert "\r\n" in open(os.path.join(root, "run_windows.bat"), "rb").read().decode(), "bat must stay CRLF"


def test_no_word_alone_on_its_line():
    """'This is our best | effort.' reads worse than 'This is our | best effort.' (Short-form: 18 chars, 4 words).
    A one-word sentence ('Yes.') may still stand alone."""
    from types import SimpleNamespace
    from scriptsync_core import _split_words

    def cut(text):
        t, ws = 0.0, []
        for w in text.split():
            d = 0.12 + 0.05 * len(w)
            ws.append(SimpleNamespace(text=w, start=t, end=t + d))
            t += d + 0.06
        return [" ".join(w.text for w in chunk) for chunk in _split_words(ws, Settings(max_chars=18, max_words=4))]

    assert cut("This is our best effort.") == ["This is our", "best effort."], cut("This is our best effort.")
    got = cut("Yes. This is our best effort.")
    assert got[0] == "Yes." and all(len(c.split()) > 1 for c in got[1:]), got


def test_windows_blocked_speech_engine_is_explained_not_reinstalled():
    """Smart App Control blocks ctranslate2.dll: say so, and keep the launcher's setup marker (a reinstall
    can't help). A really missing package still resets the marker so the launcher repairs it."""
    import builtins, tempfile
    import scriptsync_core as core
    real_import = builtins.__import__
    d = tempfile.mkdtemp()
    mark = os.path.join(d, core.SETUP_MARKER)
    old = sys.prefix, sys.base_prefix
    for err, keeps_marker, says in (
            (ImportError("DLL load failed while importing _ext: An Application Control policy has blocked "
                         "this file."), True, "Smart App Control"),
            (ModuleNotFoundError("No module named 'faster_whisper'"), False, "isn't installed")):
        open(mark, "w").close()

        def fake_import(name, *a, **k):
            if name == "faster_whisper":
                raise err
            return real_import(name, *a, **k)
        builtins.__import__ = fake_import
        sys.prefix, sys.base_prefix = d, d + "-base"          # as if running from the launcher's .venv
        try:
            core._load_whisper("tiny-test", "cpu", lambda *a: None)
            raise AssertionError("expected a SyncError")
        except core.SyncError as e:
            assert says in str(e), str(e)
        finally:
            builtins.__import__ = real_import
            sys.prefix, sys.base_prefix = old
        assert os.path.exists(mark) == keeps_marker, (err, keeps_marker)


def _make_cut_clip(folder):
    """A synthetic 'precut' clip at 29.97 fps (made with ffmpeg; no real footage): a static talking-head
    shot (still background, a head that sways, a mouth that moves) with two jump cuts where the head
    only shifts a little, then a hard cut to a different shot. -> (path, true cut times)"""
    import subprocess
    ff = find_ffmpeg()
    parts, truth, t = [], [], 0.0
    shots = [(1.5, 520, 200, "smptehdbars"), (1.2, 548, 210, "smptehdbars"), (1.5, 510, 194, "smptehdbars"),
             (1.2, 0, 0, "testsrc2")]
    for k, (d, x, y, src) in enumerate(shots):
        out = os.path.join(folder, f"shot{k}.mp4")
        if src == "testsrc2":
            fc = "[0]format=yuv420p"
            inputs = ["-f", "lavfi", "-i", f"testsrc2=s=640x360:r=30000/1001:d={d}"]
        else:
            inputs = ["-f", "lavfi", "-i", f"{src}=s=640x360:r=30000/1001:d={d},boxblur=6",
                      "-f", "lavfi", "-i", f"color=c=0xC89070:s=110x140:r=30000/1001:d={d}",
                      "-f", "lavfi", "-i", f"color=c=0x602020:s=40x12:r=30000/1001:d={d}"]
            x, y = x // 2, y // 2
            fc = (f"[0][1]overlay=x='{x}+6*sin(t*1.3)':y='{y}+3*sin(t*0.9)'[a];"
                  f"[a][2]overlay=x='{x}+35+6*sin(t*1.3)':y='{y}+95+4*sin(t*17)',noise=alls=6:allf=t,format=yuv420p")
        subprocess.run([ff, "-v", "error", "-y", *inputs, "-filter_complex", fc, "-c:v", "libx264",
                        "-preset", "ultrafast", "-crf", "20", out], check=True)
        parts.append(out)
        if k:
            truth.append(t)
        t += round(d * 30000 / 1001) * 1001 / 30000          # whole frames
    lst = os.path.join(folder, "parts.txt")
    open(lst, "w").write("".join(f"file '{p}'\n" for p in parts))
    clip = os.path.join(folder, "cuts.mp4")
    subprocess.run([ff, "-v", "error", "-y", "-f", "concat", "-safe", "0", "-i", lst, "-c:v", "libx264",
                    "-preset", "ultrafast", "-crf", "20", clip], check=True)
    return clip, truth


def test_detect_cuts_finds_jump_cuts_in_a_static_shot():
    """#30: jump cuts where only the speaker moves a little, and a hard cut, each on its exact frame."""
    import tempfile
    if not find_ffmpeg():
        print("    (skipped: no ffmpeg)"); return
    d = tempfile.mkdtemp()
    clip, truth = _make_cut_clip(d)
    found = detect_cuts(clip, use_cache=False)
    frame = 1001 / 30000
    assert len(found) == len(truth), (found, truth)
    for f, t in zip(found, truth):
        assert abs(f - t) < frame / 2, (found, truth)
    scores = frame_change_scores(clip)
    assert max(v for tt, v in scores if all(abs(tt - c) > 0.05 for c in truth)) < CUT_MIN_SCORE * CUT_SPIKE, \
        "ordinary movement scores close to a cut: the test clip no longer tests the hard case"


def _cue(start, end, text="x y z"):
    return Cue(0, start, end, text, 1.0, "ok", [], 0, len(text.split()))


def test_subtitle_changes_snap_onto_nearby_cuts():
    """#30: a change 1-2 frames off a cut moves onto it, from either side; one whose speech runs across
    the cut stays and gets a note; far-away cuts and cuts inside a subtitle change nothing."""
    from scriptsync_core import _finalize_times, _NEAR_CUT
    fps = 30000 / 1001
    f = 1 / fps
    s = Settings(fps=fps, premiere_zero_fix=False, tail_hold=0.0, bridge_gap=0.4, min_cue_seconds=0.5)
    snap = lambda t: round(t * fps) / fps

    def run(spans, cuts):
        cues = [_cue(a, b) for a, b in spans]
        stats = _finalize_times(cues, s, 30.0, cuts)
        return cues, stats

    # 1. change 2 frames AFTER a cut (subtitle lags): moves earlier onto it
    cut = snap(3.0)
    cues, st = run([(1.0, cut + 2 * f - 0.05), (cut + 2 * f, 5.0)], [cut])
    assert abs(cues[1].start - cut) < 1e-6 and abs(cues[0].end - cut) < 1e-6 and st["snapped"] == 1, cues
    # 2. change 2 frames BEFORE a cut (subtitle early): moves later onto it
    cues, st = run([(1.0, cut - 2 * f - 0.05), (cut - 2 * f + 0.03, 5.0)], [cut])
    assert abs(cues[1].start - cut) < 1e-6 and abs(cues[0].end - cut) < 1e-6, cues
    # 3. the next line is already being said well before the cut: stays, with a note
    cues, st = run([(1.0, cut - 8 * f - 0.05), (cut - 7 * f, 5.0)], [cut])
    assert abs(cues[1].start - cut) > f and any(n.startswith(_NEAR_CUT) for n in cues[1].notes), cues
    # 4. a cut far from any change (inside a subtitle: a jump cut mid-sentence) changes nothing
    cues, st = run([(1.0, 2.5), (2.5, 5.0)], [snap(4.0)])
    assert abs(cues[1].start - 2.5) < f and st["snapped"] == 0 and not cues[1].notes, cues
    # 5. last frame on screen 3 frames after a cut, then a gap: ends on the cut
    cues, st = run([(1.0, cut - 0.2), (cut + 1.5, 6.0)], [cut])
    assert abs(cues[0].end - cut) < 1e-6, cues
    # 6. a subtitle appearing 2 frames after a cut, after a gap: appears on the cut
    cues, st = run([(1.0, cut - 1.0), (cut + 2 * f, 5.0)], [cut])
    assert abs(cues[1].start - cut) < 1e-6, cues
    # 7. off: nothing moves
    cues = [_cue(1.0, cut + 2 * f - 0.05), _cue(cut + 2 * f, 5.0)]
    _finalize_times(cues, Settings(fps=fps, premiere_zero_fix=False, snap_to_cuts=False), 30.0, [cut])
    assert abs(cues[1].start - cut) > f / 2, cues


def test_recut_keeps_snapping_to_cuts():
    """The live re-cut in Review builds new subtitles from the saved word timings: they snap too."""
    lines = ["Welcome back to the channel.", "Today we cook pasta together."]
    asr, _, end = speak(lines, pause=0.6)
    script = "\n".join(lines)
    s = Settings(fps=30.0)
    second = next(w for w in asr if w.text.lower().startswith("today"))
    cut = round((second.start - 2 / 30) * 30) / 30           # a cut 2 frames before the second line
    res = sync_words(parse_script(script, s), asr, end, s, cuts=[cut])
    res.settings = s
    assert any(abs(c.start - cut) < 1e-6 for c in res.cues), [(c.start, c.text) for c in res.cues]
    again = recut(res, 18, 4)
    assert again.cuts == [cut] and again.cut_stats.get("snapped", 0) >= 1, again.cut_stats


def test_snapping_never_blinks_or_makes_flashes():
    """Found by fuzzing: an end moved later onto one cut and the next start earlier onto another left a
    1-frame gap (a blink); moving a start earlier shortened the previous subtitle below the minimum."""
    from scriptsync_core import _finalize_times
    s = Settings(fps=25, premiere_zero_fix=False, min_gap=0.1, min_cue_seconds=0.8)
    cues = [_cue(3.8, 6.72), _cue(7.24, 10.0)]
    _finalize_times(cues, s, 12.0, [7.12, 7.16])
    gap = cues[1].start - cues[0].end
    assert gap < 1e-6 or gap >= s.min_gap - 1e-6, [(c.start, c.end) for c in cues]
    s = Settings(fps=0, premiere_zero_fix=False, min_cue_seconds=0.8, tail_hold=0.12)
    cues = [_cue(0.5225, 0.986), _cue(1.486, 2.9)]           # the first shows for exactly 0.8 s
    _finalize_times(cues, s, 10.0, [1.2859])
    assert cues[0].end - cues[0].start >= 0.8 - 1e-6, [(c.start, c.end) for c in cues]


def test_a_flash_is_not_a_cut():
    """A camera flash changes the picture and changes it back: two similar spikes a few frames apart."""
    quiet = [0.03, 0.05, 0.02, 0.04] * 10
    fr = 1001 / 30000
    def times(vals):
        return [(i * fr, v) for i, v in enumerate(vals)]
    flash = quiet[:20] + [42.0, 0.05, 42.2] + quiet[:17]
    assert find_cuts(times(flash)) == [], find_cuts(times(flash))
    cut = quiet[:20] + [24.0, 0.7] + quiet[:18]
    assert len(find_cuts(times(cut))) == 1
    two_cuts = quiet[:20] + [24.0] + quiet[:10] + [30.0] + quiet[:9]     # 11 frames apart: both are cuts
    assert len(find_cuts(times(two_cuts))) == 2


def test_audio_that_starts_late_keeps_clip_time():
    """Camera/phone files often start the audio track after the video: decoded sample 0 must still be the
    clip's time 0, or every subtitle comes in early by that offset."""
    import subprocess, tempfile
    if not find_ffmpeg():
        print("    (skipped: no ffmpeg)"); return
    try:
        import numpy as np
    except ImportError:
        print("    (skipped: no numpy)"); return
    ff, d = find_ffmpeg(), tempfile.mkdtemp()
    beep = os.path.join(d, "beep.m4a")              # silence, a beep at 1.0 s, silence
    subprocess.run([ff, "-v", "error", "-y", "-f", "lavfi", "-i", "anullsrc=r=48000:cl=mono:d=1", "-f", "lavfi",
                    "-i", "sine=f=1000:r=48000:d=0.3", "-f", "lavfi", "-i", "anullsrc=r=48000:cl=mono:d=1.2",
                    "-filter_complex", "[0][1][2]concat=n=3:v=0:a=1", "-c:a", "aac", beep], check=True)
    clip = os.path.join(d, "late.mp4")              # the audio track starts 0.5 s into the clip
    subprocess.run([ff, "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=s=320x240:r=30:d=3", "-itsoffset", "0.5",
                    "-i", beep, "-map", "0:v", "-map", "1:a", "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "copy",
                    clip], check=True)
    a = decode_audio(clip)
    at = int(np.argmax(np.abs(a) > 0.1)) / 16000
    assert abs(at - 1.5) < 0.03, f"beep decoded at {at:.3f} s, it is at 1.500 s in the clip"


def test_variable_frame_rate_uses_the_base_rate():
    from scriptsync_core import _video_fps
    line = "  Stream #0:0[0x1](und): Video: hevc (Main 10), yuv420p10le, 1080x1920, 1310 kb/s, {} fps, {} tbr, 30k tbn"
    assert abs(_video_fps(line.format("28.72", "29.97")) - 30000 / 1001) < 1e-9     # VFR phone clip
    assert abs(_video_fps(line.format("29.97", "29.97")) - 30000 / 1001) < 1e-9     # normal
    assert _video_fps(line.format("25", "50")) == 25.0                                 # avg standard: keep it
    assert _video_fps(line.format("12.5", "12.5")) == 12.5                             # unusual but steady
    assert _video_fps("  Stream #0:0: Audio: aac, 48000 Hz") is None


def test_whole_frame_rates_are_not_mistaken_for_ntsc_rates():
    # 30 and 29.97 are 0.03 apart: a 30 fps clip was labelled 29.97 (and 24, 60 likewise), so subtitle
    # changes were snapped to a frame grid that slides one frame every ~33 s against the clip's own frames.
    from scriptsync_core import _normalize_fps, _video_fps
    cases = {30: 30.0, 24: 24.0, 60: 60.0, 25: 25.0, 50: 50.0,
             29.97: 30000 / 1001, 23.98: 24000 / 1001, 59.94: 60000 / 1001,
             29.98: 30000 / 1001, 30.02: 30.0, 29.9984: 30.0, 24.01: 24.0, 12.5: 12.5}
    for given, want in cases.items():
        assert abs(_normalize_fps(given) - want) < 1e-9, (given, _normalize_fps(given), want)
    line = "  Stream #0:0[0x1](und): Video: h264 (High), yuvj420p, 1080x1920, 14928 kb/s, {} fps, {} tbr, 90k tbn"
    assert _video_fps(line.format("30", "30")) == 30.0                                 # a phone clip at 30
    assert _video_fps(line.format("60", "60")) == 60.0


def test_every_user_error_has_a_documented_code():
    """Bug reports should say exactly what happened: every SyncError the engine raises has an SS- code that
    is in ERROR_CODES (and so in the README's troubleshooting table), and the code is shown with it."""
    import ast, re
    import scriptsync_core as core
    root = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
    tree = ast.parse(open(os.path.join(root, "scriptsync_core.py"), encoding="utf-8").read())
    calls = [n for n in ast.walk(tree) if isinstance(n, ast.Call) and getattr(n.func, "id", "") == "SyncError"]
    assert len(calls) >= 15, len(calls)
    for c in calls:
        assert len(c.args) == 2 and isinstance(c.args[1], ast.Constant), f"SyncError without a code, line {c.lineno}"
        assert c.args[1].value in core.ERROR_CODES, (c.lineno, c.args[1].value)
    src = open(os.path.join(root, "scriptsync_core.py"), encoding="utf-8").read()
    for code in set(re.findall(r"\[(SS-\d{3})\]", src)):          # codes on warnings
        assert code in core.ERROR_CODES, code
    readme = open(os.path.join(root, "README.md"), encoding="utf-8").read()
    for code in core.ERROR_CODES:
        assert code in readme, f"{code} is not explained in the README"
    assert str(core.SyncError("Can't find the clip", "SS-201")) == "Can't find the clip [SS-201]"


def test_unusable_gpu_is_tried_once_per_session_and_reported():
    """An NVIDIA card CTranslate2 can see but not use (e.g. cuBLAS missing): before, every clip loaded the
    model onto the GPU, failed and fell back to the CPU, silently. Now: one try per session, and each result
    says why it ran on the CPU."""
    import types
    import scriptsync_core as core
    loads = {"cuda": 0, "cpu": 0}

    class Model:
        def __init__(self, name, device="cpu", compute_type="", download_root=None):
            self.device = device
            loads[device] += 1

        def transcribe(self, audio, **kw):
            def segs():
                if self.device == "cuda":
                    raise RuntimeError("Library cublas64_12.dll is not found or cannot be loaded")
                w = types.SimpleNamespace(word="hello", start=0.5, end=0.9, probability=0.9)
                yield types.SimpleNamespace(words=[w], end=0.9)
            return segs(), types.SimpleNamespace(language="en")

    fake_fw = types.ModuleType("faster_whisper"); fake_fw.WhisperModel = Model
    fake_ct2 = types.ModuleType("ctranslate2"); fake_ct2.get_cuda_device_count = lambda: 1
    saved = {k: sys.modules.get(k) for k in ("faster_whisper", "ctranslate2")}
    real_decode, real_cache = core.decode_audio, dict(core._model_cache)
    sys.modules.update(faster_whisper=fake_fw, ctranslate2=fake_ct2)
    core.decode_audio = lambda path: [0.0] * 16000 * 3
    core._gpu_problem = None
    core._model_cache.clear()
    try:
        for _ in range(3):                                      # three clips in one session
            info = {}
            words, dur, lang = core._whisper_transcribe("clip.mp4", Settings(), "", lambda *a: None, None, info)
            assert [w.text for w in words] == ["hello"] and info["device"] == "cpu"
            assert "cublas64_12.dll" in info["gpu_problem"], info
        assert loads == {"cuda": 1, "cpu": 1}, loads
        assert "cublas64_12.dll" in core.system_info()["gpu this session"]
    finally:
        core.decode_audio = real_decode
        core._gpu_problem = None
        core._model_cache.clear(); core._model_cache.update(real_cache)
        for k, v in saved.items():
            if v is None:
                sys.modules.pop(k, None)
            else:
                sys.modules[k] = v


def test_gpu_and_download_problems_are_explained():
    import scriptsync_core as core
    assert "cublas64_12.dll" in core._gpu_reason(RuntimeError("Library cublas64_12.dll is not found"))
    assert "cuDNN" in core._gpu_reason(RuntimeError("Could not load library cudnn_ops64_9.dll"))
    assert "newer" in core._gpu_reason(RuntimeError("CUDA failed with error no kernel image is available"))
    assert "memory" in core._gpu_reason(RuntimeError("CUDA failed with error out of memory"))
    Hub = type("LocalEntryNotFoundError", (Exception,), {"__module__": "huggingface_hub.errors"})
    assert core._is_download_error(Hub("Cannot find an appropriate cached snapshot"))
    assert core._is_download_error(ConnectionError("no route"))
    assert not core._is_download_error(RuntimeError("CUDA failed"))


def test_quiet_voice_is_raised_before_listening():
    """A phone call (a quiet voice) next to a loud presenter wasn't heard at all by the speech model. The audio
    it gets now has quiet stretches raised towards the rest, without moving anything in time."""
    import subprocess, tempfile
    if not find_ffmpeg():
        print("    (skipped: no ffmpeg)"); return
    try:
        import numpy as np
    except ImportError:
        print("    (skipped: no numpy)"); return
    ff, d = find_ffmpeg(), tempfile.mkdtemp()
    clip = os.path.join(d, "loud_then_quiet.wav")       # 3 s of a tone near full volume, then 3 s of it 24 dB quieter
    subprocess.run([ff, "-v", "error", "-y", "-f", "lavfi", "-i", "sine=f=440:r=16000:d=3", "-f", "lavfi",
                    "-i", "sine=f=440:r=16000:d=3", "-filter_complex",
                    "[0]volume=6[a];[1]volume=6,volume=-24dB[b];[a][b]concat=n=2:v=0:a=1", clip], check=True)
    a = decode_audio(clip)
    assert abs(len(a) / 16000 - 6.0) < 0.05, len(a) / 16000                 # nothing added or moved in time
    rms = lambda x: float(np.sqrt(np.mean(np.square(x))))
    loud, quiet = rms(a[16000:16000 * 2]), rms(a[16000 * 4:16000 * 5])
    assert quiet > loud / 3, f"quiet part still {20 * np.log10(loud / quiet):.0f} dB below the loud part"


def test_footnote_markers_in_the_script_dont_crash():
    """A superscript footnote marker ("¹$4.99") counts as a digit for Python but int() can't read it:
    the sync crashed. It is not spoken, so it is skipped."""
    assert tokens_for("¹$4.99") == tokens_for("$4.99")
    assert tokens_for("price²") == tokens_for("price")
    asr, _, end = speak(["it costs four dollars ninety nine"])
    for strip, shown in ((False, "¹$4.99"), (True, "It costs $4.99")):     # kept as written, or removed
        s = Settings(strip_footnotes=strip)
        res = sync_words(parse_script("It costs ¹$4.99", s), asr, end, s)
        assert res.cues and shown in res.cues[0].text, [c.text for c in res.cues]


def test_a_fast_short_word_never_flashes_by():
    """Reported: subtitles blinked (vanished and came back within a frame) in fast speech. "There" took
    60 ms to say and was split off alone ("There | will be 195,000"); the next cue touched it, so it was
    on screen for one frame. Each cue now stays up at least min_show_seconds."""
    from scriptsync_core import _finalize_times
    for fps in (24.0, 30.0):
        s = Settings(fps=fps, max_chars=18, max_words=4)
        asr = [AsrWord("There", 1.00, 1.06), AsrWord("will", 1.06, 1.20), AsrWord("be", 1.20, 1.30),
               AsrWord("195,000", 1.30, 2.10), AsrWord("people", 2.12, 2.50)]
        res = sync_words(parse_script("There will be 195,000 people.", s), asr, 3.0, s)
        assert all(c.end - c.start >= s.min_show_seconds - 1e-6 for c in res.cues),             [(c.text, c.start, c.end) for c in res.cues]
        assert res.cues[0].text != "There", [c.text for c in res.cues]
        # timing alone: a 1-frame cue touching the next one is held, the next starts later
        cues = [_cue(1.0, 1.0 + 1 / fps), _cue(1.0 + 1 / fps, 3.0)]
        _finalize_times(cues, s, 5.0, None)
        assert cues[0].end - cues[0].start >= s.min_show_seconds - 1e-6, (cues[0].start, cues[0].end)
        assert abs(cues[0].end - cues[1].start) < 1e-6 and cues[1].end - cues[1].start >= s.min_show_seconds


def test_premiere_fix_is_off_unless_asked_for():
    """Most users don't edit in Premiere: the first cue may start at 0 unless the Premiere fix is on
    (GUI checkbox next to Sync, --premiere-fix on the command line)."""
    assert Settings().premiere_zero_fix is False
    from scriptsync_core import _finalize_times
    for on, start in ((False, 0.0), (True, 0.067)):
        cues = [_cue(0.0, 1.5)]
        _finalize_times(cues, Settings(fps=30.0, premiere_zero_fix=on), 5.0, None)
        assert abs(cues[0].start - start) < 1e-6, (on, cues[0].start)


def test_footnote_markers_are_removed_from_the_subtitles():
    """Writers mark footnotes/sources with superscript numbers or letters; they're not said and shouldn't
    show. On by default; ordinals and squared/cubed units are kept; off keeps the script as written."""
    s = Settings()
    assert s.strip_footnotes is True
    assert parse_script("It costs $4.99\u00b9 today", s) == ["It costs $4.99 today"]
    assert parse_script("Studies show\u00b2\u1d43 it works \u00b3", s) == ["Studies show it works"]
    assert parse_script("\u00b9$4.99", s) == ["$4.99"]
    assert parse_script("The 1\u02e2\u1d57 and 2\u207f\u1d48 of 50 m\u00b2, 3ft\u00b3", s) == \
        ["The 1\u02e2\u1d57 and 2\u207f\u1d48 of 50 m\u00b2, 3ft\u00b3"]
    assert parse_script("La 1\u00aa vez, Brand\u2122", s) == ["La 1\u00aa vez, Brand\u2122"]   # not markers
    assert parse_script("It costs $4.99\u00b9", Settings(strip_footnotes=False)) == ["It costs $4.99\u00b9"]
    asr, _, end = speak(["it costs four dollars ninety nine today"])
    res = sync_words(parse_script("It costs $4.99\u00b9 today", s), asr, end, s)
    assert [c.text for c in res.cues] == ["It costs $4.99 today"], [c.text for c in res.cues]


def test_word_superscript_formatting_counts_as_a_footnote_marker():
    """In Word/Google Docs a footnote marker is usually a normal "1" formatted as superscript. Read as
    plain text it would join the word ("works1"); it is read as "works\u00b9" and then removed."""
    import tempfile, zipfile
    w = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'
    xml = (f'<w:document {w}><w:body><w:p><w:r><w:t xml:space="preserve">It works</w:t></w:r>'
           '<w:r><w:rPr><w:vertAlign w:val="superscript"/></w:rPr><w:t>12</w:t></w:r>'
           '<w:r><w:t xml:space="preserve"> every time.</w:t></w:r></w:p></w:body></w:document>')
    path = os.path.join(tempfile.mkdtemp(), "script.docx")
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("word/document.xml", xml)
    text = read_script_file(path)
    assert text == "It works\u00b9\u00b2 every time.", repr(text)
    assert parse_script(text, Settings()) == ["It works every time."]
    assert parse_script(text, Settings(strip_footnotes=False)) == ["It works\u00b9\u00b2 every time."]


def test_word_start_pulled_into_a_pause_moves_to_where_the_voice_starts():
    """#44: the speech model stretches the first word after a pause back into the pause (the first line of a
    clip starts at 0.0). The start moves to where the voice rises; nothing else moves."""
    from scriptsync_core import ONSET_LEAD
    env = [0.01] * 60 + [1.0] * 30 + [0.01] * 40 + [0.8] * 40      # pause, voice, pause, voice (10 ms steps)
    words = [AsrWord("hey", 0.0, 0.9), AsrWord("there", 0.95, 1.7)]  # both pulled back into their pause
    assert fix_early_starts(words, [env]) == 2
    assert abs(words[0].start - (0.60 - ONSET_LEAD)) < 0.011, words[0]
    assert abs(words[1].start - (1.30 - ONSET_LEAD)) < 0.011, words[1]
    assert words[0].end == 0.9 and words[1].end == 1.7                # ends are left alone
    # continuous speech, a short stop ("t") at the word's start, and a voice that doesn't stand out from
    # loud music: left as heard
    talk = [1.0] * 50 + [0.01] * 6 + [1.0] * 40
    w = [AsrWord("a", 0.0, 0.3), AsrWord("top", 0.5, 0.9)]
    assert fix_early_starts(w, [talk]) == 0 and w[1].start == 0.5
    music = [0.6] * 60 + [1.0] * 30
    w = [AsrWord("hey", 0.0, 0.9)]
    assert fix_early_starts(w, [music]) == 0 and w[0].start == 0.0
    # a moved start always leaves the word some time
    w = [AsrWord("hi", 0.0, 0.62)]
    fix_early_starts(w, [env])
    assert w[0].start <= 0.62 - 0.08 + 1e-9


def test_early_start_fix_on_real_audio_with_a_bass_beat():
    """The voice band finds the voice under a bass pulse that overall loudness can't see past."""
    try:
        import numpy as np
    except ImportError:
        print("numpy not installed: skipped"); return
    sr = 16000
    t = np.arange(int(sr * 2.0)) / sr
    beat = 0.3 * np.sin(2 * np.pi * 55 * t) * np.sin(np.pi * t / 0.5) ** 2    # a bass pulse every half second
    voice = sum(np.sin(2 * np.pi * f * t) / k for k, f in enumerate((180, 360, 720, 1440), 1))
    voice = 0.25 * voice * ((t >= 1.0) & (t < 1.6))
    audio = (beat + voice).astype(np.float32)
    envs = loudness_envelopes(audio, sr)
    w = [AsrWord("hello", 0.4, 1.55)]                                   # pulled 0.6 s into the pause
    assert fix_early_starts(w, envs) == 1
    assert 0.9 <= w[0].start <= 1.03, w[0]


if __name__ == "__main__":
    for n, f in list(globals().items()):
        if n.startswith("test_"):
            print("---", n); f()
    print("ALL OK")
