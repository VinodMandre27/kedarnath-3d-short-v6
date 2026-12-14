"""Reject redirected workspace paths before any production writes."""
from pathlib import Path


def require_isolated(root: Path):
    if root != root.resolve() or not all((root / name).is_file() for name in
                                         ("config.json", "timeline.json", "assets/jai_shree_kedar_board.png")):
        raise ValueError(f"Expected the extracted Kedarnath reproduction bundle: {root}")
    for path in root.rglob("*"):
        if path.is_symlink() or (path.is_file() and path.stat().st_nlink != 1):
            raise ValueError(f"Remove redirected or shared file from v6: {path}")


ASPECTS = ("9:16", "16:9")


def add_aspect_argument(parser):
    parser.add_argument("--aspect", choices=ASPECTS, default=ASPECTS[0])


class Layout:
    def __init__(self, root, aspect="9:16"):
        if aspect not in ASPECTS:
            raise ValueError(f"Unsupported aspect: {aspect}")
        self.root = root
        self.landscape = aspect == "16:9"
        self.suffix = "_16x9" if self.landscape else ""
        self.build = root / f"build{self.suffix}"
        self.renders = root / f"renders{self.suffix}"
        self.stills = root / f"stills{self.suffix}"
        self.tmp = root / f"tmp{self.suffix}"
        self.delivery = root / "deliverables"
        self.share = root / "share_package"
        self.manifest = self.share / f"manifest{self.suffix}.json"

    def render_profiles(self, config):
        return config[f"render{self.suffix}"]

    def movie(self, mode):
        return self.delivery / f"{mode}{self.suffix}.mp4"

    @property
    def subtitles(self):
        return self.delivery / f"kedarnath-hi{self.suffix}.srt"

    @property
    def board(self):
        portable = self.root / "assets/jai_shree_kedar_board.png"
        if self.landscape and portable.is_file():
            return portable
        return self.root / "build/jai_shree_kedar_board.png"
