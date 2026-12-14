"""Run one V6 phase and print the resolved commands in dry-run mode."""
import argparse
import fcntl
import os
from pathlib import Path
import shlex
import subprocess
import sys

from paths import Layout, add_aspect_argument, require_isolated

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_BLENDER = "/Applications/Blender.app/Contents/MacOS/Blender"
DEFAULT_PYTHON = "/opt/homebrew/Caskroom/miniforge/base/bin/python"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("phase", choices=("build", "still", "render", "compile", "package"))
    parser.add_argument("--mode", choices=("preview", "final"), default="preview")
    parser.add_argument("--only", help="Comma-separated segment IDs")
    parser.add_argument("--frame", type=int, action="append", help="Scene frame for the still phase, repeat to sample more")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--no-package", action="store_true", help="Compile for review without collecting the share package")
    parser.add_argument("--from-final", action="store_true", help="Derive preview from the finished final MP4")
    parser.add_argument("--reuse-picture", action="store_true", help="Remix and remux an existing conformed picture")
    add_aspect_argument(parser)
    args = parser.parse_args()
    layout = Layout(ROOT, args.aspect)
    require_isolated(ROOT)
    if args.phase == "still" and args.frame is None:
        parser.error("still requires --frame")
    if args.frame is not None and args.phase != "still":
        parser.error("--frame applies only to still")
    if args.from_final and (args.phase != "compile" or args.mode != "preview"):
        parser.error("--from-final requires compile --mode preview")
    if args.reuse_picture and (args.phase != "compile" or args.from_final):
        parser.error("--reuse-picture applies only to compile without --from-final")
    if args.no_package and args.phase != "compile":
        parser.error("--no-package applies only to compile")
    if args.only and args.phase not in {"still", "render"}:
        parser.error("--only applies to still and render")
    blender = os.environ.get("BLENDER", DEFAULT_BLENDER)
    python = os.environ.get("V6_PYTHON", DEFAULT_PYTHON)
    flags = ["--preview"] if args.mode == "preview" else []
    if args.phase in {"build", "still", "render"}:
        command = [blender, "-b", "-Y", "--factory-startup", "--python-exit-code", "1",
                   "--python", str(ROOT / "scripts/build.py"), "--", *flags]
        if args.phase == "build":
            command.append("--build-only")
        elif args.phase == "still":
            command.append("--stills")
            for frame in args.frame:
                command.extend(["--still-frame", str(frame)])
        else:
            command.extend(["--resume", "--keep-frames"])
        if args.only:
            command.extend(["--only", args.only])
    elif args.phase == "compile":
        command = [python, "-B", str(ROOT / "scripts/compile.py"), *flags, "--overwrite"]
        if args.from_final:
            command.append("--from-final")
        if args.reuse_picture:
            command.append("--reuse-picture")
    else:
        command = [sys.executable, "-B", str(ROOT / "scripts/package.py")]
    if layout.landscape:
        command.extend(["--aspect", args.aspect])
    print(f"Workspace: {ROOT}\n{shlex.join(command)}", flush=True)
    if layout.landscape:
        print(f"16:9 paths: {layout.build}, {layout.renders}, {layout.stills}, "
              f"{layout.movie(args.mode)}, {layout.manifest}", flush=True)
    if args.dry_run:
        return
    if layout.landscape:
        layout.tmp.mkdir(exist_ok=True)
    environment = dict(os.environ, PYTHONDONTWRITEBYTECODE="1", TMPDIR=str(layout.tmp))
    with (ROOT / "studio.lock").open("a") as guard:
        fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if args.phase in {"render", "compile"}:
            layout.manifest.unlink(missing_ok=True)
        subprocess.run(command, cwd=ROOT, env=environment, check=True)
        if args.phase == "compile" and not args.no_package:
            from package import collect_if_ready
            collect_if_ready(aspect=args.aspect)


if __name__ == "__main__":
    main()
