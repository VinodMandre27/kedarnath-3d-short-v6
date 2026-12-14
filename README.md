# Kedarnath V6 developer reproduction

This source bundle regenerates the Hindi portrait film from the bundled narration, scene definitions, and timed edit. Use a fresh writable checkout or extraction directory. The directory name can vary.

## Reference environment

| Component | Reference version |
| --- | --- |
| OS and GPU | macOS 27.2.1 (26B131), arm64, Apple M5 Pro, Eevee with Metal |
| Blender | 5.3.0, build `02f0899d78e3` |
| External Python | CPython 3.14.9 from conda-forge, in Homebrew Miniforge 26.9.4-0 with conda 26.9.4 |
| Python packages | NumPy 2.5.4 and Pillow 11.3.0 with RAQM |
| Media tools | FFmpeg 9.1 and FFprobe 9.1. FFmpeg must have the `libx264` and `aac` encoders. |

The source workstation is the verified environment. The launcher uses POSIX file locking through `fcntl` and expects a Blender executable on a Unix-like host. Linux users can point it at a compatible headless Blender installation. Linux rendering and GPU output have not been verified for this bundle. Windows is outside the documented setup.

The builder runs in Blender's embedded Python and uses Blender's `bpy`, `bmesh`, `mathutils`, `blf`, `imbuf`, and bundled NumPy. The runner and packager use the external Python standard library. The compositor uses external NumPy and Pillow. No separate `bpy` install, model download, voice service, or original V5 workspace is needed.

## Set up

Run the commands from the directory containing this README. Keep the Python environment outside the bundle. `scripts/paths.py` checks for the bundle config, timeline and sign texture and rejects symlinks or multiply linked files inside the workspace. The scripts resolve their root from their own location. Every generated file goes into that extracted workspace.

With Miniforge available, create the external environment and point the runner at the executables explicitly. Another installation of CPython 3.14.9 can also be used if it has the specified packages and passes the RAQM check.

```sh
conda create --yes --prefix "$HOME/.venvs/kedarnath-v6" python=3.14.9 pip
export V6_PYTHON="$HOME/.venvs/kedarnath-v6/bin/python"
export BLENDER="/Applications/Blender.app/Contents/MacOS/Blender"
# On Linux use: export BLENDER="$(command -v blender)"

"$V6_PYTHON" -m pip install "numpy==2.5.4" "Pillow==11.3.0"
"$V6_PYTHON" -B -c 'import sys, numpy, PIL; from PIL import features; print(sys.version, numpy.__version__, PIL.__version__); assert features.check_feature("raqm"), "Pillow needs RAQM for Hindi shaping"'
"$BLENDER" --version
ffmpeg -version
ffprobe -version
ffmpeg -hide_banner -encoders | grep -E 'libx264|[[:space:]]aac[[:space:]]'

mkdir -p build tmp
cp assets/jai_shree_kedar_board.png build/jai_shree_kedar_board.png
```

Keep FFmpeg and FFprobe on `PATH`. If the Pillow installation lacks RAQM, use a build of Pillow 11.3.0 with RAQM enabled and repeat the check. A source build needs the platform's FreeType, HarfBuzz, FriBidi and libraqm libraries and development headers.

The temple sign texture ships in `assets/`. Copying it to `build/` stages it at the exact path the unchanged Blender builder expects. The builder generates the rest of `build/`, including `kedarnath_scene.blend`, `hud_tracks.json`, and `sfx_events.json`.

## Check the commands and render a preview

Dry runs check the workspace path guard and print the resolved child commands. They exit before opening the render lock or launching Blender, the compositor, or the packager.

```sh
"$V6_PYTHON" -B scripts/run.py render --mode preview --only 4 --dry-run
"$V6_PYTHON" -B scripts/run.py render --mode final --dry-run
"$V6_PYTHON" -B scripts/run.py compile --mode final --no-package --dry-run
"$V6_PYTHON" -B scripts/run.py compile --mode preview --from-final --no-package --dry-run
"$V6_PYTHON" -B scripts/run.py package --dry-run
```

For a single-still smoke test, use the plinth frame below. For a motion smoke test, render only segment 4. Both commands build the complete scene and then render only the selected frames. Skip either smoke test if you only need the full preview.

```sh
"$V6_PYTHON" -B scripts/run.py still --mode preview --only 4 --frame 1468
"$V6_PYTHON" -B scripts/run.py render --mode preview --only 4
```

The still lands in `stills/frame_1468.jpg`. The segment lands in `renders/preview/seg_04.mp4`. IDs run from 1 to 10 and can be comma-separated. Preview compilation requires all ten segment clips. Complete the preview with these commands.

```sh
"$V6_PYTHON" -B scripts/run.py render --mode preview
"$V6_PYTHON" -B scripts/run.py compile --mode preview --no-package
```

Open `deliverables/preview.mp4` to review the cut. The full preview render can reuse the segment from the motion smoke test.

## Render, conform and package the final

```sh
"$V6_PYTHON" -B scripts/run.py render --mode final
"$V6_PYTHON" -B scripts/run.py compile --mode final --no-package
"$V6_PYTHON" -B scripts/run.py compile --mode preview --from-final --no-package
"$V6_PYTHON" -B scripts/run.py package
```

The final is 1080 × 1920 at 30 fps. The derived preview is 540 × 960 at 15 fps and uses the same conformed picture and mastered audio. Run the phases serially. Rerun the same render command after an interruption to reuse existing clips and frame checkpoints. Cache reuse is based on existing files. After changing the scene or render profile, use a clean extraction or move the affected clips in `renders/<mode>/` and their matching folders in `renders/_frames/<mode>/` aside before rendering again.

## Check the deliverables

| Path | Contents |
| --- | --- |
| `deliverables/final.mp4` | H.264 final with Hindi captions rendered into the picture and stereo 48 kHz AAC |
| `deliverables/preview.mp4` | H.264 review copy with the same captions |
| `deliverables/kedarnath-hi.srt` | Separate Hindi subtitle cues |
| `share_package/Kedarnath.mp4` | Packaged final |
| `share_package/Kedarnath-preview.mp4` | Packaged preview |
| `share_package/Kedarnath-hi.srt` | Packaged Hindi SRT |
| `share_package/manifest.json` | Verified frame counts, A/V offsets, decode results and SHA-256 hashes |
| `share_package/audio/`, `share_package/stills/`, `share_package/video-metadata.json` | Five stems, ten key stills, and release title and description |

To inspect both MP4s directly:

```sh
for media in deliverables/final.mp4 deliverables/preview.mp4; do
  ffprobe -v error -count_frames \
    -show_entries 'stream=codec_type,codec_name,width,height,avg_frame_rate,start_time,duration,nb_read_frames,sample_rate,channels:format=duration' \
    -of json "$media"
  ffmpeg -v error -xerror -nostdin -i "$media" -map 0:v:0 -map 0:a:0 -f null -
done
```

Expect 3,581 video frames (about 119.367 s) in the final and 1,791 frames (119.400 s) in the preview. For each file, compare stream `start_time` values and stream end times, calculated as `start_time + duration`. The packager allows an absolute difference of at most 20 ms at the start and 25 ms at the end. It also counts decoded frames and requires full FFmpeg decode before writing the manifest.

## Bundled inputs and reproduction differences

- `config.json` defines the look, render profiles and font. `timeline.json` carries shots and timed Hindi words. The phrase grouping in `scripts/compile.py` supplies the caption wording and the compositor generates the SRT.
- `audio/voice_master.wav` is the only recorded audio the scripts read. The compiler generates score, effects, thunder and the mastered mix. Individual takes named in historical timeline data are unused.
- `assets/jai_shree_kedar_board.png` is the scene's sign texture. `video-metadata.json` supplies the title and description.
- `assets/fonts/NotoSansDevanagari.ttf` supplies Hindi and Latin glyphs under SIL Open Font License 1.1, included in `assets/fonts/OFL.txt`. It comes from Google Fonts commit `2bc5d431b584d89e646214bf6cfa75494e76ceea`. Text metrics differ slightly from the production Kohinoor and Arial fonts, and the approximate-height banner uses a tilde.

## Render a horizontal YouTube version

Every phase accepts `--aspect 9:16` or `--aspect 16:9`. Omitting the flag selects the original portrait pipeline. Use the same aspect for each phase of a release. The default filenames and manifest are identical to the portrait workflow above.

```sh
"$V6_PYTHON" -B scripts/run.py build --aspect 16:9 --dry-run
"$V6_PYTHON" -B scripts/run.py still --mode preview --aspect 16:9 --only 4 --frame 1468
"$V6_PYTHON" -B scripts/run.py render --mode preview --aspect 16:9 --only 4

# Render all segments before compiling an independent preview.
"$V6_PYTHON" -B scripts/run.py render --mode preview --aspect 16:9
"$V6_PYTHON" -B scripts/run.py compile --mode preview --aspect 16:9 --no-package

# Full-resolution workflow, after review.
"$V6_PYTHON" -B scripts/run.py render --mode final --aspect 16:9
"$V6_PYTHON" -B scripts/run.py compile --mode final --aspect 16:9 --no-package
"$V6_PYTHON" -B scripts/run.py compile --mode preview --aspect 16:9 --from-final --no-package
"$V6_PYTHON" -B scripts/run.py package --aspect 16:9
```

Landscape uses 1920 × 1080 at 30 fps and 960 × 540 at 15 fps. Cameras retain the shots' vertical field of view and reveal additional scenery to either side. The compositor sizes Hindi captions and callouts by frame height, places them inside landscape safe areas, and keeps the original cue timing. Landscape geometry and captions are regenerated at their target aspect.

| Landscape phase | Paths |
| --- | --- |
| Blender | `build_16x9/`, `renders_16x9/`, `stills_16x9/` |
| Compile | `deliverables/final_16x9.mp4`, `deliverables/preview_16x9.mp4`, `deliverables/kedarnath-hi_16x9.srt` |
| Package | `share_package/Kedarnath-16x9.mp4`, `Kedarnath-16x9-preview.mp4`, `Kedarnath-16x9-hi.srt`, `manifest_16x9.json`, `audio_16x9/`, `stills_16x9/`, and `video-metadata_16x9.json` |

The landscape smoke-test images land in `stills_16x9/frame_1468.jpg` and `renders_16x9/preview/seg_04.mp4`. Portrait and landscape use separate clips, frames, build files, and package manifests. Run the FFprobe and FFmpeg checks above against the `_16x9.mp4` files when validating landscape output.

## Remaster audio from an existing picture

Final and independent preview compilation use the same score and generate effects and thunder from the saved timeline and scene event file. The compiler validates the score and adds it at a fixed low gain after mastering dialogue and effects. Its gain stays fixed through speech and pauses. The optional `--from-final` preview reuses the verified final master audio and skips synthesis.

Use `--reuse-picture` after audio-only changes. It reads the existing conformed `build/final/graded_graphics_final.mp4` and scene cues, regenerates the mix, and copies the encoded video stream into a fresh MP4. It preserves the existing picture, including its baked titles and captions. For landscape, pass `--aspect 16:9` to each phase so the compiler reads `build_16x9/` and updates only the landscape deliverables. Use `--mode preview` with `--reuse-picture` to remix an independently conformed preview.

```sh
"$V6_PYTHON" -B scripts/run.py compile --mode final --reuse-picture --no-package
"$V6_PYTHON" -B scripts/run.py compile --mode preview --from-final --no-package
"$V6_PYTHON" -B scripts/run.py package
```

Mix controls are in `config.json` under `audio.mix`. The packaged score stem is the standalone score before the fixed gain is applied. The only required recorded input remains `audio/voice_master.wav`.

### Use a local score recording

For the V5 reference sound, supply your own copy of `real_bansuri.mp3` in `audio/`, set `audio.mix.score_file` to `audio/real_bansuri.mp3`, and set `audio.mix.score_gain` to `0.075`. This applies a fixed −22.5 dB gain to the supplied score. The compiler uses one recording as the score and replaces the synth pad. It trims the recording to the cut and fades the end. A configured recording must exist within the workspace and be long enough for the cut. A null `score_file` selects the portable synthesis fallback. The supplied recording itself is kept in production and is excluded from the source bundle.
