"""Build public/static assets for Vercel CDN while leaving /sw.js routed through Flask."""

import argparse
import shutil
from pathlib import Path


def build_static(source_dir=None, output_root=None):
    """Copy public static assets into output_root/static, excluding sw.js."""
    repo_root = Path(__file__).resolve().parent.parent
    src = Path(source_dir) if source_dir else repo_root / 'static'
    out_root = Path(output_root) if output_root else repo_root / 'public'
    static_out = out_root / 'static'

    if out_root.exists():
        shutil.rmtree(out_root)
    static_out.mkdir(parents=True, exist_ok=True)

    copied = 0
    for item in sorted(src.rglob('*')):
        rel = item.relative_to(src)
        if rel.parts == ('sw.js',):
            continue
        target = static_out / rel
        if item.is_dir():
            target.mkdir(parents=True, exist_ok=True)
        elif item.is_file():
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(item, target)
            copied += 1

    return {'source': str(src), 'output': str(static_out), 'files_copied': copied}


def main():
    parser = argparse.ArgumentParser(description='Copy CampusPrint static assets to public/static for Vercel CDN.')
    parser.add_argument('--source', help='Override source static directory')
    parser.add_argument('--output', help='Override output root directory (default: ./public)')
    args = parser.parse_args()
    result = build_static(source_dir=args.source, output_root=args.output)
    print(f"Built {result['files_copied']} static asset(s) into {result['output']}")


if __name__ == '__main__':
    main()
