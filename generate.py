#!/usr/bin/env python3
"""Generate locked pages from the command line.

Usage:
  python generate.py "Title" "Content" [--count N] [--base-url https://example.com]
"""
import argparse

from app import create_page, init_db

parser = argparse.ArgumentParser(description="Generate smartphone-only, single-device pages.")
parser.add_argument("title")
parser.add_argument("body")
parser.add_argument("--count", type=int, default=1)
parser.add_argument("--base-url", default="http://localhost:5000")
args = parser.parse_args()

init_db()
for _ in range(args.count):
    print(f"{args.base_url.rstrip('/')}/p/{create_page(args.title, args.body)}")
