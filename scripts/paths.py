"""Reject redirected workspace paths before any production writes."""
from pathlib import Path


def require_isolated(root: Path):
    if root != root.resolve() or not all((root / name).is_file() for name in
                                         ("config.json", "timeline.json", "assets/jai_shree_kedar_board.png")):
        raise ValueError(f"Expected the extracted Kedarnath reproduction bundle: {root}")
    for path in root.rglob("*"):
        if path.is_symlink() or (path.is_file() and path.stat().st_nlink != 1):
            raise ValueError(f"Remove redirected or shared file from v6: {path}")
