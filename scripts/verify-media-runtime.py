#!/usr/bin/env python3
"""Validate native inputs before marking an FFmpeg build/cache ready."""
import argparse
import hashlib
from pathlib import Path
import re
import sys

HEADERS = (
    'libavcodec/avcodec.h', 'libavformat/avformat.h', 'libavutil/avutil.h',
    'libswresample/swresample.h', 'libswscale/swscale.h',
)


def pinned_source(script):
    text = Path(script).read_text(encoding='utf-8')
    version = re.search(r'^version=([0-9.]+)$', text, re.M)
    checksum = re.search(r'^sha256=([a-f0-9]{64})$', text, re.M)
    if not version or not checksum:
        raise ValueError('Cannot read the pinned FFmpeg version/checksum from the build recipe')
    return version[1], checksum[1]


def validate(prefix, archive, checksum):
    errors = []
    for header in HEADERS:
        path = Path(prefix) / 'include' / header
        if not path.is_file() or path.stat().st_size == 0:
            errors.append(f'Missing or empty FFmpeg header: {path}')
    archive = Path(archive)
    if not archive.is_file():
        errors.append(f'Missing checksum-pinned FFmpeg source archive: {archive}')
    else:
        with archive.open('rb') as stream:
            actual = hashlib.file_digest(stream, 'sha256').hexdigest()
        if actual != checksum:
            errors.append(f'FFmpeg source checksum mismatch: {archive}')
    return errors


def workflow_steps(text):
    """Read uses entries at the actual steps-list indent, excluding run blocks."""
    groups, current, indent = [], None, None
    for line in text.splitlines():
        if not line.strip() or line.lstrip().startswith('#'):
            continue
        spaces = len(line) - len(line.lstrip())
        if current is not None and spaces <= indent - 2:
            groups.append(current)
            current, indent = None, None
        if current is None and re.match(r'^\s*steps:\s*$', line):
            current, indent = [], spaces + 2
        elif current is not None and spaces == indent:
            match = re.match(r'^\s*- uses:\s*(\S+)', line)
            if match:
                current.append(match[1])
    if current is not None:
        groups.append(current)
    return groups


def workflow_issues(root):
    errors = []
    for file in sorted((Path(root) / '.github/workflows').glob('*.yml')):
        for number, steps in enumerate(workflow_steps(file.read_text()), 1):
            media = [i for i, step in enumerate(steps) if step == './.github/actions/media-runtime']
            caches = [i for i, step in enumerate(steps) if step.startswith('Swatinem/rust-cache@')]
            if any(cache > native for native in media for cache in caches):
                errors.append(f'{file.name}, steps group {number}: Rust cache restoration must precede native media preparation; partial-match cleanup removes native files')
    return errors


def main():
    root = Path(__file__).resolve().parents[1]
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--prefix', type=Path, required=True)
    parser.add_argument('--source-archive', type=Path)
    args = parser.parse_args()
    try:
        version, checksum = pinned_source(root / 'scripts/build-media-runtime.sh')
        archive = args.source_archive or root / f'target/native/ffmpeg-source-{version}.tar.xz'
        errors = validate(args.prefix, archive, checksum)
    except (OSError, ValueError) as error:
        errors = [str(error)]
    for error in errors:
        print(f'error: {error}', file=sys.stderr)
    if errors:
        return 1
    print(f'FFmpeg {version} headers and source archive verified: {args.prefix}')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
