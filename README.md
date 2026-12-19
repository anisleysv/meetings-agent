# meetings-agent

Local Windows tooling for OBS meeting recordings (`.mkv`, three audio tracks): split the tracks, transcribe them with faster-whisper, then translate and summarize with Claude Code.

## Data flow - How it works

```
text.mkv     -> split_audio.ps1    -> _0a0.m4a (mix, not transcribed), _0a1.m4a, _0a2.m4a
_0a1 + _0a2  -> transcribe.py      -> .transcript.json + .transcript.md
transcript   -> translate.py       -> request.json -> Claude -> response.json
response.json  -> translate.py --apply    -> .transcript.es.json / .md
transcript     -> summarize.py            -> request.json -> Claude -> content.json
content.json   -> summarize.py --content  -> .summary.md / .csv / .docx / .pdf
```
Scripts handle deterministic work (FFmpeg, Whisper, hashes, quote checks), while Claude only writes translation/summary JSON; ignore `.venv/`, `__pycache__/`, and `*.egg-info/` when copying or committing.

## Requirements

- Windows 10/11, Windows PowerShell 5.1 or PowerShell 7
- Python 3.11 or newer, 64-bit. Native dependencies (`ctranslate2`, `av`, `onnxruntime`) lag behind new Python releases; if `pip install` fails to find wheels, use 3.11 or 3.12.
- FFmpeg (`ffmpeg` and `ffprobe` on `PATH`)
- Optional: NVIDIA GPU with a recent driver
- Optional: Claude Code, for translation and summaries

## OBS setup

In *Settings > Output* (Advanced mode) > *Recording*, use `.mkv`, enable audio tracks 1, 2 and 3 and keep the AAC encoder. In *Advanced Audio Properties*:

| OBS track | ffmpeg | Content |
|---|---|---|
| 1 | `0:a:0` | mix (all sources) |
| 2 | `0:a:1` | remote audio only (desktop/app capture) |
| 3 | `0:a:2` | your microphone only |

The mapping is positional. If you disable a track in OBS, later tracks shift down and the scripts cannot know what each one contains.

## Install on a new PC

1. Clone or copy this folder. Do not copy `.venv`; it is not relocatable.
2. Create the virtual environment and install:

```powershell
py -0                      # list installed Pythons
py -3.12 -m venv .venv     # pick any listed version >= 3.11
.\.venv\Scripts\python.exe -m pip install -e .
```

3. Install FFmpeg: `winget install Gyan.FFmpeg`, then open a new terminal.

The first transcription downloads the model from Hugging Face (about 0.5 GB for `small`, 3 GB for `large-v3`). After that it works offline.

If script execution is blocked: `powershell -ExecutionPolicy Bypass -File .\scripts\split_audio.ps1 -MkvPath "<file.mkv>"`.

## First run on a new PC

- [ ] Create `.venv` with Python 3.11 or 3.12 rather than 3.14.
- [ ] Validate the whole pipeline on CPU before installing `.[cuda]`.
- [ ] Split a short test `.mkv` first and listen to each track: `0:a:0` (mix), `0:a:1` (remote), `0:a:2` (me).
- [ ] Pass `--language` to `transcribe.py` when one track has only short turns, where auto-detection is unreliable.
- [ ] Before translating or summarizing, read the first ~15 lines of `<base>.transcript.md` for swapped tracks, echo or a timing offset.

## Optional: GPU (CUDA)

```powershell
.\.venv\Scripts\python.exe -m pip install -e ".[cuda]"
```

This installs `nvidia-cublas-cu12` and `nvidia-cudnn-cu12` (cuDNN 9), well over 1 GB. `transcribe.py` adds their DLL folders to the search path itself. A system-wide CUDA 12 + cuDNN 9 install on `PATH` also works.

- `--device auto` (default) falls back to CPU with a warning if CUDA is unusable.
- `--device cuda` fails with the reason instead.
- The DLL pre-check expects `cublas64_12.dll` and `cudnn_ops64_9.dll`. If a future `ctranslate2` changes its requirements, update `CUDA_DLLS` in `scripts/transcribe.py`.

## Running the scripts by hand

```powershell
$rec = "<recordings folder>\2026-01-15 10-00-00"

.\scripts\split_audio.ps1 -MkvPath "$rec.mkv"
.\.venv\Scripts\python.exe scripts\transcribe.py --remote "${rec}_0a1.m4a" --self "${rec}_0a2.m4a"
```

`split_audio.ps1` switches: `-InstallFfmpeg` (winget), `-UpdateProfile` (adds a `Split-MeetingAudio` function to `$PROFILE`; 5.1 and 7 use different profiles), `-Force` (overwrite `.m4a`).

`transcribe.py` options: `--device`, `--model` (or `MEETINGS_AGENT_MODEL`), `--compute-type`, `--language`, `--offset-remote`, `--offset-self`, `--out`, `--provider`. Default model: `large-v3` on CUDA, `small` on CPU. The `openai` provider is a stub and always fails.

### Translation and summaries without an agent

`translate.py` and `summarize.py` **do not call any model**. Without an agent they only:

- prepare a request file (transcript segments, rules, expected schema);
- validate a response you wrote (ids, source hash, quotes);
- render `.json`/`.md` translations, or `md`/`csv`/`docx`/`pdf` summaries.

You can write the response JSON by hand, but in practice this step is meant for Claude Code.

```powershell
$py = ".\.venv\Scripts\python.exe"
& $py scripts\translate.py "$rec.transcript.json" --target-lang es
& $py scripts\translate.py "$rec.transcript.json" --target-lang es --apply "$rec.transcript.es.response.json"
& $py scripts\summarize.py "$rec.transcript.json"
& $py scripts\summarize.py "$rec.transcript.json" --content "$rec.summary.content.json" --format docx
```

`.md` is always written; `--format` adds a second file. `.docx` uses `python-docx` and needs no Office. `.pdf` uses `fpdf2` with Segoe UI, Arial, Calibri or Verdana (`--font` to override). If you edit a `.docx` by hand, export it to PDF from Word.

## Using it with Claude Code

Open the folder in VS Code (Claude Code extension) or run `claude` in a terminal at the repo root. Accept the workspace trust prompt, otherwise the project's `allow` rules are ignored. Then ask: 
- First test on a new PC: `"Set up the environment if missing, split and transcribe <path to .mkv> with --language es, and verify the audio."`
- Regular meeting: `"Split, transcribe and summarize <path to .mkv>."`

### Access to recordings outside the repo

Do not put machine paths in the committed settings. Create `.claude/settings.local.json` on each PC (never commit or share it):

```json
{
  "permissions": {
    "additionalDirectories": ["<DRIVE>:/<path to your recordings>"]
  }
}
```

Replace the placeholder. Alternatives: run `/add-dir <folder>` in a session, or approve the prompt when Claude first reads a file there. Claude only needs this for transcripts and request/response files; it never reads the `.mkv` audio itself.

### What `.claude/settings.json` protects, and what it does not

It does:

- pre-approve the four project scripts in their exact `.\...` form;
- ask before `-InstallFfmpeg`, `-UpdateProfile`, `-Force`/`--force`, `winget` and `pip install`;
- stop Claude's file tools from editing `.mkv` files and raw transcripts, and from reading `.venv`, `__pycache__` and `.env`.

It does **not**:

- sandbox anything. `deny` rules apply to Claude's file tools and some recognized shell commands, not to what a script or other program does with the filesystem;
- guarantee command matching. Rules match command text, so a differently written command falls back to the default prompt, and an `allow` wildcard accepts any arguments, including any input path;
- keep transcripts private from the model provider. Whatever Claude reads to translate or summarize is sent to Anthropic. Splitting and transcription stay local.

## Limitations

- Without headphones your microphone picks up remote audio, so the same sentence appears under both `Remote` and `Me`. There is no echo deduplication.
- Overlapping speech is ordered by start time; segments are not split at the overlap.
- `Remote` is everyone on the far end; there is no speaker diarization.
- Track offsets come from `ffprobe` `start_time` when it is plausible (0 to 60 s), else 0.0. Stream copy to `.m4a` may not preserve a source delay: check the warning printed by `split_audio.ps1` and correct with `--offset-remote` / `--offset-self`. Clock drift is not corrected.
- Whisper can invent text on silence or noise. VAD is enabled, but review quotes that matter.
- The quote check proves that a quote exists in the cited segments, not that the description of it is correct.
- Long meetings cost a lot of subscription usage to translate, because every segment is rewritten.
