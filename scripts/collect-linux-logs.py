"""Collect logs through the container process when daemon-side paths differ."""
import argparse
from pathlib import Path
import shutil
import subprocess
import tarfile


def extract(archive: Path, destination: Path):
    with tarfile.open(archive) as stream:
        members = stream.getmembers()
        for member in members:
            path = (destination / member.name).resolve()
            if not path.is_relative_to(destination.resolve()) or not (member.isdir() or member.isfile()):
                raise ValueError(f"Unsafe log archive member: {member.name}")
        destination.mkdir(parents=True, exist_ok=False)
        for member in members:
            path = destination / member.name
            if member.isdir():
                path.mkdir(parents=True, exist_ok=True)
            else:
                path.parent.mkdir(parents=True, exist_ok=True)
                with stream.extractfile(member) as source, path.open("wb") as output:
                    shutil.copyfileobj(source, output)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("container")
    parser.add_argument("source")
    parser.add_argument("destination", type=Path)
    args = parser.parse_args()
    archive = args.destination.with_suffix(".tar")
    with archive.open("wb") as output:
        subprocess.run(["docker", "exec", args.container, "tar", "-C", args.source,
                        "-cf", "-", "."], stdout=output, check=True)
    extract(archive, args.destination)
    print(f"Collected full Linux logs: {args.destination}; raw archive: {archive}")


if __name__ == "__main__":
    main()
