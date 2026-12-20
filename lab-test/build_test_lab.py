#!/usr/bin/env python3
"""Build the five-design test lab from the fixtures in lab-test/fixtures.

Usage:  python3 lab-test/build_test_lab.py <output.html>

It runs the repo's own `claude_bridge.py new` and `claude_bridge.py add` (plain Python, no Claude and no
network needed). The lab it writes gets a fresh private key of its own; that key is only for this scratch
file. Never commit the output file. It refuses to overwrite an existing file.
"""
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
BRIDGE = ROOT / "claude_bridge.py"

# fixture file, design name, width, height, page name
DESIGNS = [
    ("d1.html", "1 Settings card", 422, 700, "1 Settings card"),
    ("d2.html", "2 Pricing plans", 1100, 900, "2 Pricing plans"),
    ("d3.html", "3 Dashboard", 1440, 900, "3 Dashboard"),
    ("d4.html", "4 Mobile app", 390, 844, "4 Mobile app"),
    ("d5.html", "5 Article and form", 1200, 2400, "5 Article and form"),
]


def run(args):
    print("+", " ".join(str(a) for a in args), flush=True)
    done = subprocess.run([sys.executable, "-u", str(BRIDGE)] + [str(a) for a in args],
                          capture_output=True, text=True, timeout=120, cwd=str(ROOT))
    print(done.stdout.strip(), flush=True)
    if done.returncode != 0:
        print(done.stderr.strip(), file=sys.stderr)
        sys.exit("failed: " + " ".join(str(a) for a in args))


def main():
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    out = Path(sys.argv[1]).resolve()
    if out.exists():
        sys.exit("refusing to overwrite " + str(out))
    out.parent.mkdir(parents=True, exist_ok=True)
    run(["new", out, "--no-open"])
    for frag, name, w, h, page in DESIGNS:
        run(["add", out, HERE / "fixtures" / frag, "--name", name, "--w", w, "--h", h, "--page", page])
    print("built", out, flush=True)


if __name__ == "__main__":
    main()
