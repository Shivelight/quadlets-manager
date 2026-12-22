#!/usr/bin/env bash
set -euo pipefail

MANAGER_DIR="$(cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")" && pwd)"
REPO_DIR="$(dirname "$MANAGER_DIR")"
VERSION_FILE="$MANAGER_DIR/VERSION"
CHANGELOG_FILE="$MANAGER_DIR/CHANGELOG.md"

MANAGER_REPO_SLUG="Shivelight/quadlets-manager"
MANAGER_BRANCH="master"

usage() {
    cat <<'EOF'
Usage: ./manager/release.sh <patch|minor|major|X.Y.Z> [--dry-run]

Options:
  --dry-run    Run checks, verify CHANGELOG.md notes, and preview tarball + SHA256SUMS
               without bumping VERSION, committing, pushing, or calling gh.
  --help       Show this help
EOF
}

extract_changelog_notes() {
    local section="$1" file="$2"
    [[ -f "$file" ]] || return 1
    awk -v sec="$section" '
        BEGIN { found = 0 }
        /^##[[:space:]]+/ {
            if (found) exit 0
            line = $0
            sub(/^##[[:space:]]+/, "", line)
            if (sec == "Unreleased") {
                if (tolower(line) ~ /^(\[)?unreleased(\]|[[:space:]]|$)/) {
                    found = 1
                    next
                }
            } else if (line ~ ("^(\\[)?v?" sec "(\\]|[[:space:]]|$)")) {
                found = 1
                next
            }
        }
        found { print }
        END { if (!found) exit 1 }
    ' "$file" | sed -e '/./,$!d' -e ':a' -e '/^\n*$/{$d;N;ba' -e '}'
}

promote_unreleased_changelog() {
    local ver="$1" rel_date="$2" src="$3" dst="$4"
    awk -v ver="$ver" -v rel_date="$rel_date" '
        BEGIN { done = 0 }
        !done && /^##[[:space:]]+/ {
            line = $0
            sub(/^##[[:space:]]+/, "", line)
            if (tolower(line) ~ /^(\[)?unreleased(\]|[[:space:]]|$)/) {
                print "## [Unreleased]"
                print ""
                print "## [" ver "] - " rel_date
                done = 1
                next
            }
        }
        { print }
    ' "$src" > "$dst"
}

BUMP=""
DRY_RUN=0
while [[ $# -gt 0 ]]; do
    case "$1" in
        --dry-run)    DRY_RUN=1; shift ;;
        --help|-h)    usage; exit 0 ;;
        -*) echo "ERROR: unknown option: $1" >&2; usage >&2; exit 2 ;;
        *)
            if [[ -n "$BUMP" ]]; then
                echo "ERROR: unexpected argument: $1" >&2
                usage >&2
                exit 2
            fi
            BUMP="$1"
            shift
            ;;
    esac
done

if [[ -z "$BUMP" ]]; then
    usage >&2
    exit 2
fi

CURRENT_VERSION="0.0.0"
if [[ -f "$VERSION_FILE" ]]; then
    CURRENT_VERSION="$(tr -d '[:space:]' < "$VERSION_FILE")"
fi

if [[ ! "$CURRENT_VERSION" =~ ^([0-9]+)\.([0-9]+)\.([0-9]+)$ ]]; then
    echo "ERROR: invalid current VERSION: '$CURRENT_VERSION'" >&2
    exit 1
fi
CUR_MAJOR="${BASH_REMATCH[1]}"
CUR_MINOR="${BASH_REMATCH[2]}"
CUR_PATCH="${BASH_REMATCH[3]}"

case "$BUMP" in
    patch) NEW_VERSION="${CUR_MAJOR}.${CUR_MINOR}.$((CUR_PATCH + 1))" ;;
    minor) NEW_VERSION="${CUR_MAJOR}.$((CUR_MINOR + 1)).0" ;;
    major) NEW_VERSION="$((CUR_MAJOR + 1)).0.0" ;;
    *)
        NEW_VERSION="${BUMP#v}"
        if [[ ! "$NEW_VERSION" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
            echo "ERROR: version must be patch, minor, major, or SemVer X.Y.Z (got: $BUMP)" >&2
            exit 1
        fi
        ;;
esac

TAG="v${NEW_VERSION}"
TARBALL="quadlets-manager-${TAG}.tar.gz"
echo "==> Preparing release ${TAG} (current: v${CURRENT_VERSION})"

if [[ "$DRY_RUN" != "1" ]]; then
    if ! command -v gh >/dev/null 2>&1; then
        echo "ERROR: GitHub CLI (gh) is required to publish releases." >&2
        echo "       Install gh (https://cli.github.com/) and run 'gh auth login', or use --dry-run." >&2
        exit 1
    fi
    if [[ -n "$(git -C "$REPO_DIR" status --porcelain -- manager/)" ]]; then
        echo "ERROR: manager/ has uncommitted changes. Commit or stash them before releasing." >&2
        exit 1
    fi
fi

echo "==> Running validation checks..."
bash -n "$MANAGER_DIR/init.sh" "$MANAGER_DIR/release.sh"
python3 -m unittest discover -s "$MANAGER_DIR/tests" -p 'test_*.py'

PY_FILES=(
    "$MANAGER_DIR/bin/quadlets"
    "$MANAGER_DIR"/bin/_*.py
    "$MANAGER_DIR"/tests/test_*.py
)
if command -v ruff >/dev/null 2>&1; then
    ruff check "${PY_FILES[@]}"
    ruff format --check "${PY_FILES[@]}"
fi
if command -v pyrefly >/dev/null 2>&1; then
    pyrefly check "${PY_FILES[@]}"
fi

TMP_ROOT="$(mktemp -d)"
trap 'rm -rf "$TMP_ROOT"' EXIT
STAGE_DIR="$TMP_ROOT/stage"
DIST_DIR="$TMP_ROOT/dist"
NOTES_FILE="$TMP_ROOT/release-notes.md"
mkdir -p "$STAGE_DIR" "$DIST_DIR"

RELEASE_DATE="$(date +%Y-%m-%d)"
PROMOTE_UNRELEASED=0
if extract_changelog_notes "$NEW_VERSION" "$CHANGELOG_FILE" > "$NOTES_FILE" && [[ -s "$NOTES_FILE" ]]; then
    :
elif extract_changelog_notes "Unreleased" "$CHANGELOG_FILE" > "$NOTES_FILE" && [[ -s "$NOTES_FILE" ]]; then
    PROMOTE_UNRELEASED=1
else
    echo "ERROR: no release notes found for ${NEW_VERSION} or [Unreleased] in manager/CHANGELOG.md." >&2
    echo "       Add entries under '## [Unreleased]' in manager/CHANGELOG.md before releasing." >&2
    exit 1
fi

# Copy clean runtime files for the release tarball.
tar -C "$MANAGER_DIR" \
    --exclude='./.*' \
    --exclude='*/.*' \
    --exclude='__pycache__' \
    --exclude='*.pyc' \
    --exclude='init.sh' \
    --exclude='release.sh' \
    --exclude='tests' \
    --exclude='pyproject.toml' \
    -cf - . | tar -C "$STAGE_DIR" -xf -
printf "%s\n" "$NEW_VERSION" > "$STAGE_DIR/VERSION"
if [[ "$PROMOTE_UNRELEASED" == "1" ]]; then
    promote_unreleased_changelog "$NEW_VERSION" "$RELEASE_DATE" "$CHANGELOG_FILE" "$STAGE_DIR/CHANGELOG.md"
fi

tar -C "$STAGE_DIR" -czf "$DIST_DIR/$TARBALL" .
( cd "$DIST_DIR" && sha256sum "$TARBALL" > SHA256SUMS )

if [[ "$DRY_RUN" == "1" ]]; then
    echo ""
    echo "==> Dry run succeeded! Release artifact preview:"
    if [[ "$PROMOTE_UNRELEASED" == "1" ]]; then
        echo "--- Release notes ($TAG, promoted from [Unreleased]) ---"
    else
        echo "--- Release notes ($TAG) ---"
    fi
    cat "$NOTES_FILE"
    echo "--- Tarball contents ($TARBALL) ---"
    tar -tzf "$DIST_DIR/$TARBALL" | sort
    echo "--- SHA256SUMS ---"
    cat "$DIST_DIR/SHA256SUMS"
    exit 0
fi

echo "==> Syncing manager/ snapshot to ${MANAGER_REPO_SLUG} (${MANAGER_BRANCH})..."
CLONE_DIR="$TMP_ROOT/manager-repo"
if gh repo clone "$MANAGER_REPO_SLUG" "$CLONE_DIR" -- --branch "$MANAGER_BRANCH" --single-branch 2>/dev/null; then
    find "$CLONE_DIR" -mindepth 1 -maxdepth 1 -not -name '.git' -exec rm -rf {} +
else
    gh repo clone "$MANAGER_REPO_SLUG" "$CLONE_DIR"
    git -C "$CLONE_DIR" checkout -B "$MANAGER_BRANCH"
fi

# Sync full manager/ source with bumped release metadata.
tar -C "$MANAGER_DIR" \
    --exclude='./.*' \
    --exclude='*/.*' \
    --exclude='__pycache__' \
    --exclude='*.pyc' \
    -cf - . | tar -C "$CLONE_DIR" -xf -
printf "%s\n" "$NEW_VERSION" > "$CLONE_DIR/VERSION"
sed -i "s/^MANAGER_VERSION=.*/MANAGER_VERSION=\"${NEW_VERSION}\"/" "$CLONE_DIR/init.sh"
if [[ "$PROMOTE_UNRELEASED" == "1" ]]; then
    promote_unreleased_changelog "$NEW_VERSION" "$RELEASE_DATE" "$CHANGELOG_FILE" "$CLONE_DIR/CHANGELOG.md"
fi

git -C "$CLONE_DIR" add -A
if ! git -C "$CLONE_DIR" diff --cached --quiet; then
    git -C "$CLONE_DIR" commit -m "Release ${TAG}"
fi
git -C "$CLONE_DIR" tag -a "$TAG" -m "Release ${TAG}"
git -C "$CLONE_DIR" push origin "$MANAGER_BRANCH" "$TAG"

echo "==> Publishing GitHub Release ${TAG} on ${MANAGER_REPO_SLUG}..."
gh release create "$TAG" \
    "$DIST_DIR/$TARBALL" \
    "$DIST_DIR/SHA256SUMS" \
    --repo "$MANAGER_REPO_SLUG" \
    --title "$TAG" \
    --notes-file "$NOTES_FILE"

echo "==> Bumping manager/VERSION, manager/init.sh, and manager/CHANGELOG.md to ${NEW_VERSION} and committing..."
printf "%s\n" "$NEW_VERSION" > "$VERSION_FILE"
sed -i "s/^MANAGER_VERSION=.*/MANAGER_VERSION=\"${NEW_VERSION}\"/" "$MANAGER_DIR/init.sh"
if [[ "$PROMOTE_UNRELEASED" == "1" ]]; then
    promote_unreleased_changelog "$NEW_VERSION" "$RELEASE_DATE" "$CHANGELOG_FILE" "$TMP_ROOT/CHANGELOG.md"
    mv "$TMP_ROOT/CHANGELOG.md" "$CHANGELOG_FILE"
fi
git -C "$REPO_DIR" add manager/VERSION manager/init.sh manager/CHANGELOG.md
if ! git -C "$REPO_DIR" diff --cached --quiet; then
    git -C "$REPO_DIR" commit -m "Release quadlets-manager ${TAG}"
fi

echo "==> Released ${TAG} successfully!"
