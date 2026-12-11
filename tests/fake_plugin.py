"""Test-only recogniser: replays ground truth (truth.json beside the clip) as if a good model heard it.
FAKE_NOISY=1 mishears some words; FAKE_EARLY=1 pulls the first word after each pause back into the pause."""
import json, os
def transcribe(path, language, hint, progress, cancel):
    import time
    truth = json.load(open(os.path.join(os.path.dirname(path), "truth.json")))
    words = []
    for i in range(10):
        progress(0.1 + i * 0.07, "Listening to the clip"); time.sleep(0.05)
    prev_end = 0.0
    for seg in truth:
        ws = seg["text"].split(); step = (seg["end"] - seg["start"]) / len(ws)
        if os.environ.get("FAKE_EARLY"):     # like the real model: the first word after a pause starts in the pause
            words.append((ws[0], prev_end + 0.4 * (seg["start"] - prev_end) if words else 0.0,
                          seg["start"] + step - 0.03, 0.9))
            ws = ws[1:]; seg = dict(seg, start=seg["start"] + step)
        for k, w in enumerate(ws):
            if w == "Sorento": w = "Sorrento"
            if os.environ.get("FAKE_NOISY") and (len(words) % 4 == 3): w = "banana"
            if os.environ.get("FAKE_NOISY") and w == "brand": continue
            words.append((w, seg["start"] + k * step, seg["start"] + (k + 1) * step - 0.03, 0.9))
        prev_end = words[-1][2]
    return words, truth[-1]["end"] + 0.7, "en"
