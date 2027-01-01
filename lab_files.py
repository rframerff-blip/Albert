"""Native equivalents of arch_medmv and photomove, without a shell or wildcards."""
import argparse
from pathlib import Path
import shutil


def transfer(source, destination, *, photos_only=False):
    """Archive lab files, or copy just JPEG photos. Never replace an original."""
    source, destination = Path(source), Path(destination)
    files = [p for p in source.iterdir()
             if not p.name.startswith(".") and p.is_file() and not p.is_symlink()
             and (not photos_only or p.suffix.lower() in (".jpg", ".jpeg"))]
    destination.mkdir(parents=True, exist_ok=True)
    for path in files:
        target = destination / path.name
        if target.exists() or target.is_symlink():
            raise FileExistsError(f"{target.name} already exists in {destination}.")
    action = shutil.copy2 if photos_only else shutil.move
    for path in files:
        action(str(path), str(destination / path.name))
    return len(files)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("archive", "photos"))
    parser.add_argument("--source", default="Lab_Reports_Out")
    args = parser.parse_args()
    photos = args.action == "photos"
    target = "Medical_Reports_Photos" if photos else "Medical_Archive"
    print(f"{transfer(args.source, target, photos_only=photos)} file(s) transferred to {target}")
