#!/usr/bin/env bash
# Packages the code for Lambda (Python 3.13, arm64). boto3 already ships with the runtime.
set -euo pipefail
cd "$(dirname "$0")"
rm -rf build && mkdir build
uv pip install --quiet --target build --python-platform aarch64-manylinux2014 --python-version 3.13 --only-binary :all: anthropic icalendar recurring-ical-events segno
cp -r orbit build/
find build -name __pycache__ -prune -exec rm -rf {} +
