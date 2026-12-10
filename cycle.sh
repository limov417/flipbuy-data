#!/usr/bin/env bash
# One pass of the collector in the cloud: take what was kept so far, look for a
# new auction snapshot, keep the result. Most passes find nothing new.
set -u
repo="https://x-access-token:${GH_TOKEN}@github.com/${GITHUB_REPOSITORY}.git"

rm -rf data
git clone --quiet --depth=1 --branch data "$repo" data || mkdir -p data

FLIPBUY_HOME=data FLIPBUY_ADDON_DIR=data FLIPBUY_ARCHIVE=0 python3 collector.py || echo "the collector failed this time"

cd data
rm -f running.lock
if [ -d .git ] && [ -z "$(git status --porcelain)" ]; then
  echo "$(date -u +%H:%M) nothing new"
  exit 0
fi

# One commit, replaced every time, so the repository never grows.
rm -rf .git
git init --quiet --initial-branch=data
git config user.name "flipbuy-collector"
git config user.email "flipbuy-collector@users.noreply.github.com"
git add --all
git commit --quiet --message "data $(date -u +%Y-%m-%dT%H:%MZ)"
git push --quiet --force "$repo" data
cd ..

# Every snapshot as it was, kept for 14 days as a file of the "snapshots"
# release, so a computer that was off can still pick them all up later.
[ -f data/state.json.gz ] || exit 0
stamp=$(python3 -c "import gzip, json, time; s = json.load(gzip.open('data/state.json.gz')); print(time.strftime('%Y-%m-%dT%H%MZ', time.gmtime(s['comm']['at'])))")
gh release view snapshots >/dev/null 2>&1 || gh release create snapshots --target main \
  --title "Raw auction snapshots" --notes "One file per hourly snapshot, kept for 14 days."
cp data/state.json.gz "$stamp.json.gz"
gh release upload snapshots "$stamp.json.gz" --clobber
rm -f "$stamp.json.gz"
limit=$(date -u -d '14 days ago' +%Y-%m-%dT%H%MZ)
gh release view snapshots --json assets --jq '.assets[].name' | while read -r name; do
  if [ "${name%.json.gz}" \< "$limit" ]; then gh release delete-asset snapshots "$name" --yes; fi
done
echo "$(date -u +%H:%M) kept snapshot $stamp"
