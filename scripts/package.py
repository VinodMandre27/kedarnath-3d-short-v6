"""Validate and collect the completed Hindi release under v6/share_package."""
import argparse
import hashlib
import json
import math
from pathlib import Path
import shutil
import subprocess
import tempfile

from paths import Layout, add_aspect_argument, require_isolated

ROOT = Path(__file__).resolve().parents[1]
GENERATED_STEMS = {
    "score.wav": "ambient_score_v5.wav",
    "effects.wav": "sfx_bus_v5.wav",
    "thunder.wav": "thunder_bus_v5.wav",
    "master.wav": "master.wav",
}


def timestamp(seconds):
    hours, rest = divmod(round(seconds * 1000), 3_600_000)
    minutes, rest = divmod(rest, 60_000)
    seconds, milliseconds = divmod(rest, 1000)
    return f"{hours:02}:{minutes:02}:{seconds:02},{milliseconds:03}"


def write_subtitles(path, phrases):
    rows = []
    previous = 0
    for number, (start, end, tokens, _) in enumerate(phrases, 1):
        if start < previous or round(end * 1000) <= round(start * 1000):
            raise ValueError(f"Invalid subtitle timing at cue {number}")
        rows.append(f"{number}\n{timestamp(start)} --> {timestamp(end)}\n{' '.join(tokens)}\n")
        previous = end
    temporary = path.with_suffix(".part.srt")
    temporary.write_text("\n".join(rows), encoding="utf-8")
    temporary.replace(path)


def probe_video(path, profile, duration):
    result = subprocess.run(
        ["ffprobe", "-v", "error", "-count_frames", "-show_streams", "-show_format", "-of", "json", str(path)],
        capture_output=True, text=True, check=True,
    )
    data = json.loads(result.stdout)
    video = next(stream for stream in data["streams"] if stream["codec_type"] == "video")
    audio = next(stream for stream in data["streams"] if stream["codec_type"] == "audio")
    fps = profile["fps"]
    frames = math.ceil(duration * fps)
    picture_duration = frames / fps
    start_offset = float(audio["start_time"]) - float(video["start_time"])
    end_offset = start_offset + float(audio["duration"]) - float(video["duration"])
    if (
        (video["width"], video["height"]) != (profile["width"], profile["height"])
        or video["avg_frame_rate"] != f"{fps}/1"
        or int(video["nb_read_frames"]) != frames
        or abs(float(data["format"]["duration"]) - picture_duration) > .04
        or abs(float(video["duration"]) - picture_duration) > .04
        or abs(start_offset) > .02
        or abs(end_offset) > .025
        or video["codec_name"] != "h264"
        or audio["codec_name"] != "aac"
        or audio["channels"] != 2
        or audio["sample_rate"] != "48000"
    ):
        raise ValueError(f"Unexpected delivery media: {path}")
    subprocess.run(["ffmpeg", "-v", "error", "-xerror", "-nostdin", "-i", str(path),
                    "-map", "0:v:0", "-map", "0:a:0", "-f", "null", "-"], check=True)
    return {"width": video["width"], "height": video["height"], "fps": fps, "frames": frames,
            "duration_seconds": picture_duration, "audio_start_offset_seconds": round(start_offset, 6),
            "audio_end_offset_seconds": round(end_offset, 6), "full_decode": True}


def collect_if_ready(required=False, aspect="9:16"):
    require_isolated(ROOT)
    layout = Layout(ROOT, aspect)
    name = "Kedarnath-16x9" if layout.landscape else "Kedarnath"
    final_name = f"{name}.mp4"
    audio_dir = f"audio{layout.suffix}"
    sources = {
        final_name: layout.movie("final"),
        f"{name}-preview.mp4": layout.movie("preview"),
        f"{name}-hi.srt": layout.subtitles,
        f"video-metadata{layout.suffix}.json": ROOT / "video-metadata.json",
        f"{audio_dir}/narration.wav": ROOT / "audio/voice_master.wav",
        **{f"{audio_dir}/{name}": layout.build / "final" / filename
           for name, filename in GENERATED_STEMS.items()},
    }
    missing = [str(path.relative_to(ROOT)) for path in sources.values() if not path.is_file()]
    if missing:
        message = "Share package awaits " + ", ".join(missing)
        if required:
            raise ValueError(message)
        print(message)
        return
    config = json.loads((ROOT / "config.json").read_text())
    timeline = json.loads((ROOT / "timeline.json").read_text())
    duration = max(timeline["total_duration"], timeline["segments"][-1]["words"][-1]["end"] + 1.2)
    media = {mode: probe_video(layout.movie(mode), profile, duration)
             for mode, profile in layout.render_profiles(config).items()}
    share = layout.share
    if layout.landscape:
        layout.tmp.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=layout.tmp, prefix="share-") as temporary:
        staging = Path(temporary)
        for name, source in sources.items():
            target = staging / name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, target)
        stills = staging / f"stills{layout.suffix}"
        stills.mkdir()
        for segment in timeline["segments"]:
            number = segment["id"]
            time = (segment["scene_start"] + segment["scene_end"]) / 2
            subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-ss", f"{time:.3f}",
                            "-i", str(sources[final_name]), "-frames:v", "1", "-q:v", "2",
                            str(stills / f"segment-{number:02d}.jpg")], check=True)
        checksums = {}
        for path in sorted(staging.rglob("*")):
            if path.is_file():
                with path.open("rb") as stream:
                    checksums[str(path.relative_to(staging))] = hashlib.file_digest(stream, "sha256").hexdigest()
        for name in checksums:
            target = share / name
            target.parent.mkdir(parents=True, exist_ok=True)
            (staging / name).replace(target)
        receipt = staging / "manifest.json"
        receipt.write_text(json.dumps({"media": media, "sha256": checksums}, indent=2) + "\n")
        receipt.replace(layout.manifest)
    print(f"Verified share package: {share}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    add_aspect_argument(parser)
    args = parser.parse_args()
    collect_if_ready(required=True, aspect=args.aspect)
