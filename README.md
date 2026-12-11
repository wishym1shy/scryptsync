# scryptsync

**ScryptSync** (formerly ScryptSink): give it a clip and the writer's script, get back a timed subtitle file (`.srt`) whose text is
**the script exactly as written** and whose timing comes from the **actual audio**.

No copy-pasting a transcript line by line. No auto-transcript to patch up. No dependence on any one editor:
the output is a plain SRT that Premiere Pro, DaVinci Resolve, Final Cut, CapCut and others can import.

**[Download the latest release](https://github.com/wishym1shy/scryptsync/releases/latest)** (Windows and macOS), then see
[Install and run](#install-and-run).

> Status: beta, in everyday use by video editors on short-form footage (vertical talking-head clips at 24, 30 and
> 29.97 fps, in English and other languages). Every change is also tested against simulated speech-recognition
> mistakes before release. Long-form, noisy and heavily accented footage has had less testing. Please
> [open an issue](https://github.com/wishym1shy/scryptsync/issues) with anything odd.

## Contents

### Quick answers

| Question | Go to |
|---|---|
| How do I install it, or update to a new version? | [Install and run](#install-and-run) |
| Setup mentions **Smart App Control**, or a "Bad Image ... 0xc0e90002" box | [Windows 11: Smart App Control](#windows-11-smart-app-control-blocks-the-speech-engine) |
| I got an error code like **SS-401** | [Error codes](#error-codes) |
| Syncing is slow, or my graphics card isn't used | [Slow syncing](#slow-syncing--graphics-card-not-used) |
| The first subtitle goes missing in **Premiere Pro** | [Next to Sync](#next-to-sync) |
| Footnote numbers (`¹` `²`) show up in my subtitles | [Next to Sync](#next-to-sync), and [Limitations](#limitations) for pasted text |
| Where is my `.srt`? Where does a sync save its files? | [Using the app](#using-the-app) |
| What do **OK / CHECK / BAD** mean? | [What the flags mean](#what-the-flags-mean) |
| Subtitles are too long or too short | [Subtitle style](#subtitle-style), then [Re-cut after syncing](#re-cut-after-syncing) |
| A subtitle changes a frame before or after a video cut | [Subtitle changes on video cuts](#subtitle-changes-on-video-cuts) |
| I want to choose the line breaks myself (or with an AI tool) | [Your own line breaks](#your-own-line-breaks-by-hand-or-with-an-ai-tool) |
| Where are the speech models stored? Can I move them? | [Start it](#3-start-it) (*Where things are installed*) |
| Where's the log? How do I report a problem? | [Troubleshooting](#troubleshooting) |
| A number like "2025" is marked CHECK | [Limitations](#limitations) |

### All sections

| Section | What's in it |
|---|---|
| [Why](#why) · [How it works](#how-it-works) | What ScryptSync does and how it times the script |
| [Install and run](#install-and-run) | [Install Python](#1-install-python-once) · [Download](#2-download-scryptsync) · [Start it](#3-start-it) · [Manual install](#manual-install-optional) |
| [Using the app](#using-the-app) | Adding clips and scripts, syncing, saving the `.srt` |
| [Next to Sync](#next-to-sync) | The **Editing in Premiere Pro** and **Remove footnote markers** switches |
| [What the flags mean](#what-the-flags-mean) | OK / CHECK / BAD |
| [Subtitle style](#subtitle-style) | Presets, listening quality, language, frame rate, More options |
| [Re-cut after syncing](#re-cut-after-syncing) | Change max characters or words without listening again |
| [Subtitle changes on video cuts](#subtitle-changes-on-video-cuts) | How subtitles line up with cuts |
| [Lines that start when the voice does](#lines-that-start-when-the-voice-does) | Lines don't come up before anyone speaks |
| [Your own line breaks](#your-own-line-breaks-by-hand-or-with-an-ai-tool) | Set the breaks by hand or with an AI tool |
| [Word timings for other tools](#word-timings-for-other-tools) | Per-word `.json` and `.srt` |
| [Command line](#command-line) | Running without the app, and its options |
| [Troubleshooting](#troubleshooting) | The log, [error codes](#error-codes), [slow syncing](#slow-syncing--graphics-card-not-used), [Smart App Control](#windows-11-smart-app-control-blocks-the-speech-engine) |
| [Limitations](#limitations) | What it can't do yet |
| [Development](#development) | Tests, [contributing](#contributing), [releases](#releases-maintainer) |

## Why

When a writer supplies the script and an editor receives pre-cut footage, subtitles end up being synced by hand,
or by generating an auto-transcript and pasting the script into it. Both are slow, and the auto-transcript's
spelling still has to be fixed.

ScryptSync treats it as an alignment problem instead: the speech model only supplies *when* each word was said.
The *words* always come from the script.

## How it works

1. **Listen** - a speech model ([faster-whisper](https://github.com/SYSTRAN/faster-whisper)) transcribes the clip
   with a timestamp per word. Its spelling doesn't matter.
2. **Match** - script words are aligned to spoken words using exact-match anchors, then a sequence alignment
   (Needleman-Wunsch) in the gaps. It tolerates mis-hearings, skipped words and ad-libs, and speaks out numbers
   (`$25,000` matches "twenty five thousand dollars").
3. **Time** - each script word takes the timestamp of the spoken word it matched. Words never heard are
   interpolated and flagged.
4. **Cue** - the script's own line breaks become subtitle cues. Lines that are too long are cut where a speaker
   would breathe: after a sentence (two sentences never share a cue if it can be avoided), then after a comma or
   other clause punctuation, then at real pauses in the audio. Words that belong together ("the car",
   "in the morning", "will be", "25 percent", names) are kept together, one-word cues are avoided, and every
   subtitle stays on screen long enough to read (at least 0.3 s, even in fast speech).
5. **Flag** - every cue is graded **OK / CHECK / BAD**, and a review sheet lists what to look at.

Nothing is dropped silently:

- Script text that was **never heard** is left out of the SRT but listed in the review sheet.
- Speech that is **not in the script** (ad-libs, extra takes) is listed, not subtitled.
- If under 40% of the script is found in the audio you get a warning (wrong script? wrong language? loud music?).
- The one thing left out on purpose: **footnote markers** (the small raised `¹` `²` `ᵃ` writers add for sources)
  aren't said, so they don't appear in the subtitles. Untick **Remove footnote markers** to keep them.

## Install and run

### 1. Install Python (once)

**Python 3.14** from [python.org](https://www.python.org/downloads/) (any version from 3.9 to 3.14 works). On
Windows, tick **"Add python.exe to PATH"** on the first installer screen.

Don't pick a newer Python than 3.14 yet: part of the speech engine isn't available for it, so setup can't
finish. The big download button on python.org may offer a newer one; scroll down to **Looking for a specific
release?** and choose the newest 3.14. Already have a newer Python? Keep it and install 3.14 next to it; the
launcher picks the one that works.

### 2. Download ScryptSync

1. Go to the **[latest release](https://github.com/wishym1shy/scryptsync/releases/latest)** and, under
   **Assets**, download **`ScryptSync-<version>.zip`** (not "Source code").
2. Extract the ZIP. On Windows: right-click it, **Extract All**. Don't run the launcher from inside the
   zip preview, it won't work.
3. Move the extracted folder somewhere permanent (for example `Documents\ScryptSync`). The first launch
   creates a `.venv` folder inside it, so don't put it somewhere temporary or read-only.

You should end up with a folder like this (the launchers must stay beside the `.py` files, so don't move
`run_windows.bat` out on its own):

```
ScryptSync-<version>/
  run_windows.bat
  run_mac.command
  scriptsync_core.py
  scriptsync_gui.py
  requirements.txt
  README.md
  LICENSE
```

**Updating to a new version:** download the new release's ZIP and extract it as a new folder. Its first
launch runs setup again (a few minutes). Your settings, transcript cache and downloaded speech models are
kept outside the folder, so nothing is lost; once the new version works, delete the old folder.
Coming from a version named ScryptSink? Its settings and saved transcripts move to the new `ScryptSync`
data folder automatically the first time the new version starts.

Want the latest unreleased changes instead? Use the green **Code** button > **Download ZIP**, or
`git clone https://github.com/wishym1shy/scryptsync`. These may include work that hasn't been tested as
much as a release.

### 3. Start it

| System | Start |
|---|---|
| Windows | open the folder and double-click `run_windows.bat` |
| macOS | open the folder and double-click `run_mac.command` (first time: right-click, Open) |

The first launch creates a virtual environment and installs `requirements.txt` (a few minutes, needs internet).
After that it opens in seconds. The first sync downloads the speech model once (about 460 MB for the
default "Balanced" size).

Windows may show a SmartScreen warning for the `.bat` file because it was downloaded from the internet.
Choose **More info**, then **Run anyway** if you trust the source (you can read the file first; it is short).

**Where things are installed.** The app itself (and its `.venv`) lives in the folder you extracted. Speech models
go to the shared Hugging Face cache by default (`%USERPROFILE%\.cache\huggingface\hub` on Windows,
`~/.cache/huggingface/hub` on macOS). To keep them somewhere else, for example a bigger drive, set
**More options > Speech model folder** before your first sync (or `--model-dir` / the `SCRIPTSYNC_MODEL_DIR`
environment variable on the command line). Changing it later downloads the model again into the new folder.

### Manual install (optional)

From inside the project folder:

```
python -m venv .venv
.venv/bin/pip install -r requirements.txt     # Windows: .venv\Scripts\pip
.venv/bin/python scriptsync_gui.py            # Windows: .venv\Scripts\python scriptsync_gui.py
```

## Using the app

1. **Add clips** or **Add a folder**. A script next to its clip with the same name
   (`clip.mp4` + `clip.docx` / `.txt` / `.md` / `.srt`) is paired automatically. Otherwise **double-click the
   clip** (or **Edit or replace…** in the panel on the right) to paste its script, or use
   **Import .txt / .srt instead…** in that window to pick a file.
2. Check the two switches next to **Sync** (see [Next to Sync](#next-to-sync)): tick **Editing in Premiere Pro**
   if that's your editor, and leave **Remove footnote markers** on unless you want them in the subtitles.
3. Press **Sync** (all clips) or **Sync this clip** in the panel. The panel shows the selected clip's script,
   frame rate, its last subtitle file and the result.
4. A sync writes **nothing into your project folder**. Its subtitle file and review sheet are kept in
   ScryptSync's own folder, named after the clip and the settings used, plus the date and time of the sync:
   - `clipname_synced_40ch_0w_30fps_2026-11-06_14-32-05.srt` in `ScryptSync\cache\subtitles` (the working copy)
   - `clipname_synced_40ch_0w_30fps_2026-11-06_14-32-05.review.txt` in `ScryptSync\reviews`

   (`%LOCALAPPDATA%\ScryptSync` on Windows, `~/.cache/ScryptSync` on macOS / Linux.) `40ch` = max characters
   per subtitle, `0w` = max words (0 = no limit), `30fps` = the frame rate the times were snapped to
   (`nosnap` = off). Every sync makes new files, so earlier versions are never overwritten. Working copies and
   review sheets older than 30 days are cleared out automatically. **More > Open review sheet** opens the
   review sheet.
5. The Review panel colours each subtitle: green OK, amber CHECK, red BAD, with a note on what to look at.
6. When the subtitles look right, press **Save as .srt** (above the subtitle list) and pick where to put the
   file. It starts in the **Save .srt to** folder, or beside the clip if that's blank. This is the only time a
   `.srt` lands in your project.
   Synced a batch? **Save all as .srt** (next to **Stop**) saves every synced clip's `.srt` at once, beside each
   clip, or all in the **Save .srt to** folder if one is set. No dialog per clip.

The **status bar** at the bottom always says what the app is doing: Standing by (yellow), Clips loaded / Ready
(orange), Running with a timer, then Finished in m:ss (green), or Stopped / Error (red; click **Details…** for what
went wrong). **Ctrl+Enter** starts a sync.

**Night mode:** the sun/moon button at the top right switches between light and night. Until you use it, the app
follows your system's light/dark setting.

An existing `.srt` also works as the script: only its text is used and the timing is redone from the footage,
which helps when footage was re-cut after the SRT was made.

### Next to Sync

Two switches sit beside **Sync**, one under the other, so they're easy to spot. Hover over either one for a
short explanation. Both are remembered.

- **Editing in Premiere Pro** (off by default) - Premiere drops a subtitle that starts at exactly
  `00:00:00,000`, so the clip's first line would go missing. With this on, a first subtitle at zero starts at
  `00:00:00,067` (a split second later) instead; nothing else changes. Leave it off for DaVinci Resolve, Final Cut,
  CapCut and other editors.
- **Remove footnote markers** (on by default) - the small raised numbers and letters writers add for footnotes or
  sources are left out of the subtitles: `It costs $4.99¹` becomes `It costs $4.99`, `Studies show²ᵃ it works`
  becomes `Studies show it works`. Ordinals and units are kept (`1ˢᵗ`, `2ⁿᵈ`, `50 m²`, `3 ft³`). In a Word or
  Google Docs (`.docx`) script, a number *formatted* as superscript counts too. Only raised characters count:
  footnotes written as `[1]` are handled by **More options > Ignore [bracketed notes]**.

### What the flags mean

| Flag | Meaning |
|---|---|
| OK | Words were heard where the script puts them. |
| CHECK | Some words not heard or heard differently (the note says which). Timing is usually fine; confirm text and sync. |
| BAD | Most of the line wasn't found; its timing is a guess. Check by ear. |

### Subtitle style

Pick a preset:

| Preset | Max characters | Max words | On screen |
|---|---|---|---|
| **Short-form** (Reels, Shorts, TikTok) | 18 | 4 | 0.8–5 s |
| **Standard** (default) | 40 | any | 0.8–5 s |
| **Long-form** (interviews, YouTube) | 42 | any | 0.8–7 s |
| **Custom** | your own | your own | your own |

**Custom** shows every value, grouped as Listening, Subtitle shape and Output. Picking a preset again only changes
Subtitle shape.

- **Listening** - quality base / small (default) / medium / large-v3-turbo (use a bigger one for noisy audio), and
  language: auto-detect, English, Tagalog/Filipino, Spanish.
- **Frame rate** (per clip, in the clip panel) - subtitle times are snapped to whole frames of each clip's own
  frame rate, read from the video. Pick a rate to override it, or **Don't snap**. Audio-only clips use the default
  under More options (30). Subtitles in continuous speech always touch, so they never blink, and each one stays
  up at least 0.3 s, so a very short word never flashes by.
- **More options…** (a separate window) - ignore `[bracketed notes]`, strip `Name:` speaker labels, keep or re-flow
  the writer's line breaks, name hints for the listener, include never-heard lines, word timings, transcript
  re-use, the speech model folder, and Troubleshooting.

Styling (font, size, position, colours) is done in your editor; the SRT carries text and timing only.

### Re-cut after syncing

Above the subtitle list, drag **Max characters** (or change **Max words**): the subtitles re-cut instantly from the
word timings found during the sync, with no listening again. Changed subtitles are marked ✎. **Save as .srt**
keeps the new cut (with a fresh review sheet whose name says the new limits) and saves it where you pick;
**Undo** goes back to the last cut.

### Subtitle changes on video cuts

A subtitle that changes one or two frames before or after a cut looks like a glitch. ScryptSync finds the cuts
in the clip (including jump cuts in a static talking-head shot, where only the speaker moves a little) and moves
a subtitle change that is a few frames off a cut **exactly onto the cut**. It never adds a change because of a
cut: a jump cut in the middle of a sentence (an "um" taken out) doesn't split the sentence.

A change is left where it is if moving it would cut off speech: when someone is still talking across the cut, or
the next line already started before it. The review sheet lists those under **Subtitle changes near a video
cut**, so you know exactly where to look. Turn it off under **More options > Snap subtitle changes to video cuts**.
Looking for cuts runs while the speech model listens, so it adds little or no time.

### Lines that start when the voice does

After a pause, the speech model tends to start the next word too early, back in the silence, so a line would
come up before anyone speaks (and the first line right at 0:00). ScryptSync listens for where the voice really
rises and starts the line there, a touch early rather than late. Under loud or busy music it can't hear the
voice clearly, so it leaves those starts as they were (they may still come up a little early). Turn it off under
**More options > Start lines when the voice starts**.

### Your own line breaks (by hand or with an AI tool)

Prefer to decide the breaks yourself? After a sync, select the clip and choose **More > Apply my own line breaks…**. The window
opens with the current subtitles, one per line: move the line breaks, press **Use this script**, and the clip is
re-timed straight away from its saved transcript (no new listening pass). Leave the window empty to go back to
automatic cuts.

To have an AI tool do it, choose **More > Copy AI prompt**, paste it into the AI tool you already use, copy its answer and
paste that into **Apply my own line breaks…**.

**ScryptSync never calls an AI service itself and has no place for an API key.** Everything it does runs on your
machine; the AI step, if you want one, happens in your own tool, and ScryptSync only reads the text you paste back.
AI tools sometimes "tidy up" wording, so ScryptSync checks that every word and punctuation mark is exactly as in
the script and refuses the line breaks otherwise, listing each word that was changed, added or dropped.

### Word timings for other tools

Tick **More options > Also save every word's timing** and **Save as .srt** also saves, beside the `.srt`:

- `<same name as the .srt>.words.json` - every script word with `word`, `start`, `end` (seconds), `confidence`, `heard`,
  `heard_as` and `line`;
- `<same name as the .srt>.words.srt` - one word per subtitle.

## Command line

```
python scriptsync_core.py clip.mp4 script.docx -o out_folder --model small --max-chars 40
```

The command line has no "Save as" step, so it writes the `.srt` (and `--words` files) next to the clip, or into
the `-o` folder if you give one. The review sheet always goes to ScryptSync's `reviews` folder, so nothing but
the `.srt` lands in your project. It prints the path of every file it wrote.

More options: `--fps 25` (frame rate to snap to; default `auto` = the clip's own, `0` = don't snap), `--max-words 4`, `--words` (also write the word-timing files), `--print-prompt` (print the AI-tool
prompt for this script and exit), `--line-breaks recut.txt` (use your own line breaks; checked against the script),
`--premiere-fix` (first subtitle at `00:00:00,067` instead of zero, for Premiere Pro), `--keep-footnotes` (keep
footnote markers in the subtitles), `--no-cut-snap` (don't move subtitle changes onto video cuts) and `--no-start-fix` (keep line starts where the
speech model heard them).

Everything runs locally; clips and scripts never leave your machine. Transcripts are cached in
`%LOCALAPPDATA%\ScryptSync\cache` (Windows) or `~/.cache/ScryptSync/cache` so re-syncing an edited script is instant.
An NVIDIA GPU is used automatically when available, otherwise the CPU (a 60 s clip takes very roughly 15-40 s
on the default model).

## Troubleshooting

ScryptSync keeps a log of what it does (app version, settings used, how long each step took, which device the
speech model ran on, and the full details of any error). It stays on your computer:

- Windows: `%LOCALAPPDATA%\ScryptSync\logs\scryptsync.log`
- macOS / Linux: `~/.cache/ScryptSync/logs/scryptsync.log`

It is capped at about 5 MB (older entries are dropped). In the app: **More options > Troubleshooting**:
**Open log folder**, or **Copy diagnostic info** to put the version, system details and the end of the log on the
clipboard for a bug report. Folder paths are replaced by placeholders such as `<clip folder>` and `<home>`, and the
log never contains your script or subtitle text; clip file names are included, so read it before posting it publicly.
On the command line, add `-v` to also print the log to the terminal.

### Error codes

Every error and warning ends with a code like **[SS-401]**. If you report a problem, include the code and
**More options > Troubleshooting > Copy diagnostic info** (it says which graphics card and device were used and
how fast listening was).

| Code | What happened | What to do |
|---|---|---|
| SS-101 | The Word file couldn't be opened | Save it again as `.docx` (not `.doc`), or paste the script instead. |
| SS-102 | Your own line breaks are empty | Paste the re-cut script, or leave the box empty to go back to automatic cuts. |
| SS-103 | Your own line breaks don't match the script's words | The message lists each changed word; put them back exactly as the script has them. |
| SS-104 | The script file can't be found | It was moved or renamed: pick it again. |
| SS-105 | No script was given for the clip | Double-click the clip and paste or import its script. |
| SS-106 | The script is empty after cleaning | Everything is in `[brackets]` or is a `Name:` label: check those options in More options. |
| SS-201 | The clip can't be found | It was moved or renamed: add it again. |
| SS-202 | The clip's audio couldn't be read | The file is damaged, still copying or exporting, or has no audio track. |
| SS-203 | No speech was detected | Wrong clip, music only, or the voice is very quiet. |
| SS-301 | The speech engine isn't installed | Double-click the launcher again; it repairs the setup. |
| SS-302 | Windows blocked the speech engine | See *Windows 11: Smart App Control* below. |
| SS-303 | numpy isn't installed | Double-click the launcher again. |
| SS-304 | ffmpeg wasn't found | Double-click the launcher again. |
| SS-305 | The speech model folder can't be used | Choose another folder in More options, or clear it to use the default. |
| SS-306 | The speech model couldn't be downloaded | The first sync with each model downloads it once: check the internet connection; a work network or firewall may block it. |
| SS-401 | Your NVIDIA graphics card couldn't be used, so listening ran on the CPU (slower) | See *Slow syncing / graphics card not used* below. |
| SS-402 | Listening took longer than the clip itself | Choose a faster model (More options > Listening), and see *Slow syncing* below. |
| SS-403 | Couldn't look for cuts in the video | The video may be damaged; subtitles are still made, just not snapped to cuts. |
| SS-404 | Less than 40% of the script was found in the audio | Check it's the right script and language, and that music isn't drowning out the voice. |
| SS-501 | The subtitle files couldn't be saved | The folder is read-only or full: pick another place in **Save as .srt** (or another `-o` folder), or free up space on the drive that holds ScryptSync's own folder. |
| SS-900 | Unexpected error (a bug) | Please report it with the diagnostic info. |

### Slow syncing / graphics card not used

ScryptSync uses an NVIDIA graphics card automatically when it can, and the CPU otherwise. The CPU works but can be
many times slower. If an NVIDIA card is found but can't be used, ScryptSync says why (**SS-401**) and uses the
CPU for the rest of that session instead of trying the card again for every clip. Common reasons:

- **NVIDIA's CUDA libraries are missing** (for example `cublas64_12.dll` or cuDNN). The speech engine needs
  NVIDIA's cuBLAS for CUDA 12 and cuDNN 9, which the graphics driver alone doesn't include.
- **A very new card** (for example the RTX 50 series) may not be supported by the speech engine yet.
- **Out of memory** with the bigger models: choose a smaller model.

The review sheet says where listening ran and how fast (`Listened: on the CPU, 120 s of audio in 95 s`). Slower
than the clip itself shows **SS-402**.

### Windows 11: "Smart App Control" blocks the speech engine

On a new (or freshly reset) Windows 11 PC, **Smart App Control** is often turned on. It blocks part of the
speech engine (`ctranslate2.dll`) because that file is not digitally signed. You may see a **"python.exe - Bad
Image ... Error status 0xc0e90002"** box, or setup ends with "Windows refused to load part of the speech engine".
The launcher checks for this before setup and tells you.

To use ScryptSync, turn it off: **Windows Security > App & browser control > Smart App Control settings > Off**,
then double-click `run_windows.bat` again. Before you do:

- Once it is off, Windows can only turn it back on by **reinstalling Windows**. Microsoft Defender antivirus keeps
  protecting the PC either way.
- On a work computer, ask your IT team first; it may be managed for you.

ScryptSync can't sign that file itself; it belongs to the speech engine project
([CTranslate2](https://github.com/OpenNMT/CTranslate2)).

## Limitations

- Numbers said differently from how they're written ("2025" vs "twenty twenty five") show up as CHECK.
- Overlapping speakers are flagged rather than separated; there is no per-speaker colouring.
- Cue cutting is rule-based: it can't tell an adjective from a noun, so it may still split something like
  "last | year" when a line has to be cut and there is no better place. Fix those by re-cutting, or with **More > Apply my own line breaks…**.
- A footnote number in **pasted text or a `.txt` file** loses its raised formatting, so `works¹` arrives as
  `works1` and can't be told apart from real text; it stays in the subtitles. Use the `.docx` itself, or
  delete those numbers from the script.
- Under loud music, a line after a pause may still come up a little early (see
  [Lines that start when the voice does](#lines-that-start-when-the-voice-does)).
- Not yet tested across many accents, noisy footage or long-form content.

## Development

```
python tests/test_core.py     # unit tests; no model or audio needed
python tests/stress.py        # simulated speech-model errors vs ground-truth timing
python tests/cuts.py          # cue-cut quality on sample scripts, Short-form and wider (sentence joins, split
                              # phrases, lone words, uneven lines)
```

To measure the app on real clips against editors' finished subtitles (start error per line, shared line breaks,
changes on cuts), put each clip with its script and `<name>.editor.srt` in a folder and run
`python tests/real_clips.py <folder>` on your own computer. It prints numbers only; never commit the clips.

The engine (`scriptsync_core.py`) uses only the standard library for matching and cue building, so it can be
tested without a speech model. On simulated 8% mis-hearings and 4% dropped words the median word-timing error
is about 30 ms. See [`CLAUDE.md`](CLAUDE.md) for contributor and AI-agent rules.

### Contributing

All changes go through pull requests, and **every PR is reviewed and merged by the repository owner by hand**.
Please don't expect (or script) automated merging.

Every pull request is checked automatically (**Actions > CI**): the unit tests, the timing-accuracy and cut-quality
checks on Windows, macOS and Linux with Python 3.9 and 3.14, a Python 3.9 compatibility check, a check that the
requirements install on every supported Python (3.9 to 3.14), and a GUI smoke test.

### Releases (maintainer)

Releases are **manual**, so one version can bundle any number of merged fixes and features:

1. Bump `APP_VERSION` in `scriptsync_core.py` in a pull request, and merge it.
2. **Actions > Release > Run workflow**, enter the same version (e.g. `0.2.0`).
3. It checks the version, runs the tests again, and creates a **draft** release `v0.2.0` with a ready-to-download
   `ScryptSync-0.2.0.zip` and notes listing every pull request merged since the last release, grouped by label
   (`enhancement` = New features, `bug` = Fixes, `documentation`).
4. Read the draft on the Releases page, edit the notes if you like, and press **Publish**.

## License

[MIT](LICENSE) &copy; 2026 wishym1shy
