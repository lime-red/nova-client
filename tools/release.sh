#!/usr/bin/env bash
# Publish a tagged version's release notes to GitHub and gitea.
#
#   tools/release.sh <tag> [--dry-run] [--wait-for-github SECONDS]
#
# CI runs it for every release tag (.gitea/workflows/release.yml); by hand it
# is for a tag CI missed, or a dry run.
#
# The notes are that version's section of CHANGELOG.md (the "## [x.y.z]"
# heading down to the next "## ") as the tag has it, so the changelog stays
# the one place they are written. They are read from the tag, not the working
# tree, so it does not matter what this checkout is on.
#
# Releases are not git refs, so gitea's push mirror cannot carry them; this does
# both sides with the same text. The GitHub release is made only once the tag
# is there (the mirror pushes it), so GitHub never creates a tag of its own;
# --wait-for-github waits that long for it. A side that already has the
# release is left alone, so a re-run is safe.
#
# Needs: GITEA_TOKEN that may create releases on the gitea repo; GH_TOKEN, a
# GitHub token with Contents: write on the GitHub repo. curl and python3.
set -euo pipefail

GITHUB_OWNER=${GITHUB_OWNER:-lime-red}
GITHUB_API=${GITHUB_API:-https://api.github.com}
GITEA_URL=${GITEA_URL:-https://gitea-hl.taild204f.ts.net}
GITEA_OWNER=${GITEA_OWNER:-lime}

usage() { echo "usage: $0 <tag> [--dry-run] [--wait-for-github SECONDS]" >&2; exit 2; }
[[ $# -ge 1 ]] || usage
tag=$1; shift
dry_run=false
wait_github=0
while [[ $# -gt 0 ]]; do
    case $1 in
        --dry-run) dry_run=true; shift ;;
        --wait-for-github) [[ ${2:-} =~ ^[0-9]+$ ]] || usage; wait_github=$2; shift 2 ;;
        *) usage ;;
    esac
done

root=$(cd "$(dirname "$0")/.." && pwd)
repo=$(basename "$(git -C "$root" remote get-url origin)" .git)
version=${tag#v}

timeout 120 git -C "$root" fetch --quiet --tags origin || echo "(fetch failed: using the tags already here)" >&2
if ! changelog=$(git -C "$root" show "refs/tags/$tag:CHANGELOG.md" 2>/dev/null); then
    echo "No tag $tag here (or it has no CHANGELOG.md)." >&2
    exit 1
fi

# The section's lines, without the blank lines around them.
notes=$(awk -v v="$version" '
    index($0, "## [" v "]") == 1 { on = 1; next }
    on && /^## /                 { exit }
    on && (n || NF)              { line[++n] = $0; if (NF) last = n }
    END                          { for (i = 1; i <= last; i++) print line[i] }
' <<< "$changelog")

if [[ -z $notes ]]; then
    echo "$tag's CHANGELOG.md has no '## [$version]' section. The tag cannot" >&2
    echo "move, so publish the notes by hand or tag a new version." >&2
    exit 1
fi

title="$repo $version"
echo "== $title ($tag)"
echo "$notes" | sed 's/^/   | /'

if $dry_run; then
    echo "(dry run: nothing published)"
    exit 0
fi

: "${GITEA_TOKEN:?set GITEA_TOKEN to a gitea token that may create releases on $GITEA_OWNER/$repo}"
: "${GH_TOKEN:?set GH_TOKEN to a GitHub token with Contents: write on $GITHUB_OWNER/$repo}"

body=$(python3 -c 'import json, sys; print(json.dumps({"tag_name": sys.argv[1], "name": sys.argv[2], "body": sys.stdin.read()}))' \
    "$tag" "$title" <<< "$notes")

# HTTP status of a GET.
status_of() { curl -s -o /dev/null -w '%{http_code}' "$@"; }

# gitea first: it does not wait on the mirror.
api="$GITEA_URL/api/v1/repos/$GITEA_OWNER/$repo/releases"
if [[ $(status_of -H "Authorization: token $GITEA_TOKEN" "$api/tags/$tag") == 200 ]]; then
    echo "gitea: $tag already released, left alone"
else
    curl -sf -X POST -H "Authorization: token $GITEA_TOKEN" -H 'Content-Type: application/json' \
        --data "$body" "$api" >/dev/null
    echo "gitea: released $tag"
fi

# GitHub
gh_headers=(-H "Authorization: Bearer $GH_TOKEN" -H "Accept: application/vnd.github+json"
            -H "X-GitHub-Api-Version: 2022-11-28")
gh_repo="$GITHUB_API/repos/$GITHUB_OWNER/$repo"
if [[ $(status_of "${gh_headers[@]}" "$gh_repo/releases/tags/$tag") == 200 ]]; then
    echo "GitHub: $tag already released, left alone"
else
    # Without the tag, GitHub would make one from the default branch.
    deadline=$((SECONDS + wait_github))
    until [[ $(status_of "${gh_headers[@]}" "$gh_repo/git/ref/tags/$tag") == 200 ]]; do
        if (( SECONDS >= deadline )); then
            echo "GitHub: no tag $tag on $GITHUB_OWNER/$repo yet (the push mirror carries it); not released" >&2
            exit 1
        fi
        echo "GitHub: waiting for the mirror to push $tag"
        sleep 30
    done
    curl -sf -X POST "${gh_headers[@]}" --data "$body" "$gh_repo/releases" >/dev/null
    echo "GitHub: released $tag"
fi
