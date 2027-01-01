#!/usr/bin/env bash
# Run from the repository root after uv build.
set -eu

# Test outside the checkout so imports use the installed package.
dist="$PWD/dist"
workdir=$(mktemp -d)
trap 'rm -rf "$workdir"' EXIT
cp -r tests examples utils pyproject.toml .python-version "$workdir/"
cd "$workdir"

for package in "$dist"/*.whl "$dist"/*.tar.gz; do
    echo "Testing $package"
    uv run --isolated --no-project --with "$package" python -m unittest discover
done
