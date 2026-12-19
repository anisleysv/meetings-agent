"""Transcribe meeting audio to canonical JSON and readable Markdown.

Also holds the transcript load/save helpers shared by translate.py and summarize.py.
"""

from __future__ import annotations

import argparse
import ctypes
import importlib.util
import json
import math
import os
import re
import subprocess
import sys
from pathlib import Path

MAX_AUTO_OFFSET = 60.0  # seconds; larger ffprobe values are treated as unreliable
CUDA_DLLS = ("cublas64_12.dll", "cudnn_ops64_9.dll")
DEFAULT_MODELS = {"cuda": "large-v3", "cpu": "small"}

_LINE = re.compile(
    r"^\[(\d+):(\d\d):(\d\d)\.(\d{3}) - (\d+):(\d\d):(\d\d)\.(\d{3})\] "
    r"\*\*(.+?):\*\* ?(.*)$"
)


class ToolError(Exception):
    """A failure with a message meant for the user."""


# --- Shared transcript helpers -------------------------------------------


def format_time(seconds: float, millis: bool = True) -> str:
    total = max(0, round(seconds * 1000))
    hours, rest = divmod(total, 3_600_000)
    minutes, rest = divmod(rest, 60_000)
    secs, ms = divmod(rest, 1000)
    base = f"{hours:02d}:{minutes:02d}:{secs:02d}"
    return f"{base}.{ms:03d}" if millis else base


def render_markdown(transcript: dict) -> str:
    lines = ["# Transcript", "", f"- Language: {transcript.get('language') or 'unknown'}", ""]
    for seg in transcript["segments"]:
        text = " ".join(str(seg["text"]).split())
        lines.append(
            f"[{format_time(seg['start'])} - {format_time(seg['end'])}] "
            f"**{seg['speaker']}:** {text}"
        )
    return "\n".join(lines) + "\n"


def _parse_markdown(content: str) -> dict:
    language = None
    segments = []
    for line in content.splitlines():
        if line.startswith("- Language: "):
            value = line.removeprefix("- Language: ").strip()
            language = None if value == "unknown" else value
            continue
        match = _LINE.match(line)
        if not match:
            continue
        g = match.groups()
        start = int(g[0]) * 3600 + int(g[1]) * 60 + int(g[2]) + int(g[3]) / 1000
        end = int(g[4]) * 3600 + int(g[5]) * 60 + int(g[6]) + int(g[7]) / 1000
        segments.append({"start": start, "end": end, "speaker": g[8], "text": g[9]})
    return {"language": language, "segments": segments}


def load_transcript(path: Path) -> dict:
    if not path.is_file():
        raise ToolError(f"Transcript not found: {path}")
    content = path.read_text(encoding="utf-8-sig")
    if path.suffix.lower() == ".md":
        data = _parse_markdown(content)
    else:
        try:
            data = json.loads(content)
        except json.JSONDecodeError as exc:
            raise ToolError(f"Invalid JSON in {path}: {exc}") from exc
    segments = data.get("segments") if isinstance(data, dict) else None
    if not segments:
        raise ToolError(f"No transcript segments in: {path}")
    for index, seg in enumerate(segments):
        if not isinstance(seg, dict) or not {"start", "end", "speaker", "text"} <= seg.keys():
            raise ToolError(f"Segment {index} in {path} lacks start/end/speaker/text")
    return data


def write_new(path: Path, content: str, force: bool = False, encoding: str = "utf-8") -> None:
    """Write a text file, refusing to replace different content unless forced."""
    if path.exists() and not force:
        if path.read_text(encoding=encoding) == content:
            return
        raise ToolError(f"Refusing to overwrite: {path} (use --force or another name)")
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + ".tmp")
    temp.write_text(content, encoding=encoding, newline="\n")
    os.replace(temp, path)


# --- Providers ------------------------------------------------------------


def _add_nvidia_dll_dirs() -> None:
    """Expose DLLs shipped by the nvidia-* pip packages to the Windows loader."""
    spec = importlib.util.find_spec("nvidia")
    if os.name != "nt" or spec is None or not spec.submodule_search_locations:
        return
    for root in spec.submodule_search_locations:
        for bin_dir in Path(root).glob("*/bin"):
            os.add_dll_directory(str(bin_dir))
            os.environ["PATH"] = f"{bin_dir}{os.pathsep}{os.environ['PATH']}"


def _missing_cuda_dlls() -> list[str]:
    # A missing cuDNN DLL can abort the process natively, so check before loading.
    if os.name != "nt":
        return []
    missing = []
    for name in CUDA_DLLS:
        try:
            ctypes.WinDLL(name)
        except OSError:
            missing.append(name)
    return missing


def _cuda_problem() -> str | None:
    import ctranslate2

    _add_nvidia_dll_dirs()
    try:
        if ctranslate2.get_cuda_device_count() < 1:
            return "no CUDA-capable NVIDIA GPU detected"
    except RuntimeError as exc:
        return str(exc)
    missing = _missing_cuda_dlls()
    if missing:
        return (
            f"missing {', '.join(missing)} (CUDA 12 / cuDNN 9). "
            'Install them with: .venv\\Scripts\\python.exe -m pip install -e ".[cuda]"'
        )
    return None


class FasterWhisperProvider:
    def __init__(self, model: str | None, device: str, compute_type: str | None):
        try:
            from faster_whisper import WhisperModel
        except ImportError as exc:
            raise ToolError(
                f"faster-whisper is not installed in {sys.executable}: {exc}. "
                "Run: .venv\\Scripts\\python.exe -m pip install -e ."
            ) from exc
        self._model_class = WhisperModel
        self._requested_model = model
        self._compute_type = compute_type
        self._auto = device == "auto"
        if device != "cpu":
            problem = _cuda_problem()
            if problem and device == "cuda":
                raise ToolError(f"CUDA unavailable: {problem}")
            if problem:
                print(f"warning: using CPU, CUDA unavailable: {problem}", file=sys.stderr)
            device = "cpu" if problem else "cuda"
        self._load(device)

    def _load(self, device: str) -> None:
        name = self._requested_model or DEFAULT_MODELS[device]
        compute = self._compute_type or ("float16" if device == "cuda" else "int8")
        print(f"Loading model '{name}' on {device} ({compute})...", file=sys.stderr)
        self.device = device
        self.model_name = name
        try:
            self._model = self._model_class(name, device=device, compute_type=compute)
        except (RuntimeError, ValueError, OSError) as exc:
            self._fail_or_fallback(exc)

    def _fail_or_fallback(self, exc: Exception) -> None:
        if self.device != "cuda" or not self._auto:
            hint = " Check CUDA 12 / cuDNN 9, or use --device cpu." if self.device == "cuda" else ""
            raise ToolError(f"faster-whisper failed on {self.device}: {exc}.{hint}") from exc
        print(f"warning: CUDA failed ({exc}); falling back to CPU", file=sys.stderr)
        self._compute_type = None
        self._load("cpu")

    def transcribe(self, audio: Path, language: str | None) -> tuple[list[dict], str]:
        try:
            segments, info = self._model.transcribe(
                str(audio),
                language=language,
                vad_filter=True,
                condition_on_previous_text=False,
            )
            # The generator runs the inference; GPU errors can surface only here.
            result = [
                {"start": float(s.start), "end": float(s.end), "text": s.text.strip()}
                for s in segments
                if s.text.strip()
            ]
        except RuntimeError as exc:
            self._fail_or_fallback(exc)
            return self.transcribe(audio, language)
        return result, info.language


class OpenAIProvider:
    def __init__(self, *_args, **_kwargs):
        raise ToolError(
            "The 'openai' provider is a stub: it is not implemented. "
            "Use --provider faster-whisper."
        )


PROVIDERS = {"faster-whisper": FasterWhisperProvider, "openai": OpenAIProvider}


# --- Merge ----------------------------------------------------------------


def probe_start_time(audio: Path) -> float | None:
    """Return the audio stream start_time, or None if ffprobe gives nothing reliable."""
    command = [
        "ffprobe", "-v", "error", "-select_streams", "a:0",
        "-show_entries", "stream=start_time", "-of", "json", str(audio),
    ]  # fmt: skip
    try:
        output = subprocess.run(command, capture_output=True, check=True, timeout=30).stdout
        value = float(json.loads(output)["streams"][0]["start_time"])
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, IndexError, TypeError):
        return None
    if not math.isfinite(value) or not 0.0 <= value <= MAX_AUTO_OFFSET:
        return None
    return value


def resolve_offset(audio: Path, manual: float | None, flag: str) -> float:
    if manual is not None:
        return manual
    value = probe_start_time(audio)
    if value is None:
        print(
            f"warning: no reliable start_time for {audio.name}; using 0.0 (override with {flag})",
            file=sys.stderr,
        )
        return 0.0
    return value


def default_output_base(audio: Path) -> Path:
    stem = re.sub(r"_0a[0-2]$", "", audio.stem) if "_0a" in audio.stem else audio.stem
    return audio.with_name(stem)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Transcribe meeting audio.")
    parser.add_argument("--remote", type=Path, help="remote track (*_0a1.m4a)")
    parser.add_argument("--self", dest="own", type=Path, help="own track (*_0a2.m4a)")
    parser.add_argument("--audio", type=Path, help="single file mode")
    parser.add_argument("--speaker", default="Speaker", help="label for --audio mode")
    parser.add_argument("--provider", choices=sorted(PROVIDERS), default="faster-whisper")
    parser.add_argument(
        "--model",
        default=os.environ.get("MEETINGS_AGENT_MODEL"),
        help="model name or local path (default: MEETINGS_AGENT_MODEL, "
        "else large-v3 on CUDA and small on CPU)",
    )
    parser.add_argument("--device", choices=("auto", "cuda", "cpu"), default="auto")
    parser.add_argument("--compute-type", help="default: float16 on CUDA, int8 on CPU")
    parser.add_argument("--language", help="force language code, e.g. en or es")
    parser.add_argument("--offset-remote", type=float, help="seconds added to remote timestamps")
    parser.add_argument("--offset-self", type=float, help="seconds added to own timestamps")
    parser.add_argument(
        "--out", type=Path, help="output base path; writes <out>.transcript.json and .md"
    )
    return parser


def run(argv: list[str] | None = None) -> None:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.audio and (args.remote or args.own):
        parser.error("--audio cannot be combined with --remote/--self")
    if not args.audio and not (args.remote and args.own):
        parser.error("pass both --remote and --self, or --audio")

    if args.audio:
        tracks = [(args.audio, args.speaker, 0.0, None)]
    else:
        tracks = [
            (args.remote, "Remote", args.offset_remote, "--offset-remote"),
            (args.own, "Me", args.offset_self, "--offset-self"),
        ]
    for audio, *_ in tracks:
        if not audio.is_file():
            raise ToolError(f"Audio file not found: {audio}")

    base = args.out or default_output_base(tracks[0][0])
    json_path = base.with_name(base.name + ".transcript.json")
    md_path = base.with_name(base.name + ".transcript.md")
    # Fail before spending time on inference. Raw transcripts are never replaced.
    for path in (json_path, md_path):
        if path.exists():
            raise ToolError(f"Raw transcript already exists: {path}. Pass a different --out.")

    provider = PROVIDERS[args.provider](args.model, args.device, args.compute_type)

    segments: list[dict] = []
    languages: dict[str, str] = {}
    offsets: dict[str, float] = {}
    sizes: dict[str, int] = {}
    for audio, speaker, manual, flag in tracks:
        offset = resolve_offset(audio, manual, flag) if flag else 0.0
        print(f"Transcribing {audio.name} as {speaker} (offset {offset:+.3f}s)...", file=sys.stderr)
        found, language = provider.transcribe(audio, args.language)
        languages[speaker] = language
        offsets[speaker] = offset
        sizes[speaker] = sum(len(s["text"]) for s in found)
        for seg in found:
            segments.append(
                {
                    "start": round(max(0.0, seg["start"] + offset), 3),
                    "end": round(max(0.0, seg["end"] + offset), 3),
                    "speaker": speaker,
                    "text": seg["text"],
                }
            )
    if not segments:
        raise ToolError("No speech detected; nothing written.")
    segments.sort(key=lambda s: (s["start"], s["speaker"] != "Remote"))

    transcript = {
        # Language of the track with the most text.
        "language": languages[max(sizes, key=sizes.get)],
        "meta": {
            "provider": args.provider,
            "model": provider.model_name,
            "device": provider.device,
            "languages": languages,
            "offsets": offsets,
            "sources": [audio.name for audio, *_ in tracks],
        },
        "segments": segments,
    }
    write_new(json_path, json.dumps(transcript, ensure_ascii=False, indent=2) + "\n")
    write_new(md_path, render_markdown(transcript))
    print(json_path)
    print(md_path)


def main_wrapper(func) -> None:
    """Shared CLI error handling."""
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    try:
        func()
    except ToolError as exc:
        print(f"error: {exc}", file=sys.stderr)
        sys.exit(1)
    except OSError as exc:
        print(f"error: {exc}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main_wrapper(run)
