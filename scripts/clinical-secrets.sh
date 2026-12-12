#!/bin/sh
# scripts/clinical-secrets.sh
# ───────────────────────────
# Creates, and checks, the secret files that docker-compose.clinical.yml mounts.
#
#   scripts/clinical-secrets.sh                 create whatever is missing
#   scripts/clinical-secrets.sh --check         verify; change nothing
#   scripts/clinical-secrets.sh --dir /path     use another directory (default: ./secrets)
#   scripts/clinical-secrets.sh --db-host H --db-name N
#                                               host/database written into the two DSNs
#                                               (defaults: clinical-db, clinical)
#   scripts/clinical-secrets.sh --no-platform   a deployment WITHOUT the platform plane (Compose profile `platform` never
#                                               started; decision D12, a hospital on premises): do not create or require
#                                               clinical_platform_password / clinical_platform_dsn. The role then stays NOLOGIN.
#
# GUARANTEES, each of which is tested (clinical/tests/test_w171_secrets_script.py):
#   * IT NEVER OVERWRITES. A file that already exists is left exactly as it is,
#     including its mode; the script says "kept". Rotating a secret is a
#     deliberate act: delete that one file and run the script again. Files are
#     created with `set -C` (noclobber), so even a race cannot replace one.
#   * IT NEVER PRINTS A SECRET. Output names files and statuses, never contents.
#   * IT CREATES NOTHING WORLD-READABLE. umask 077 for the directory (0700) and
#     the files (0600), and the script confirms the mode afterwards.
#   * IT REFUSES TO WRITE WHERE GIT WOULD TRACK THE RESULT. If the directory is
#     inside a git work tree and is not ignored, or already holds tracked files,
#     it stops before creating anything. Outside a work tree (or with no git
#     installed) it says so and carries on; --check reports the same.
#   * IT NEEDS NOTHING BUT POSIX tools: sh, head, od, base64, tr, stat, chmod.
#
# THE FILES (names are what the Compose file and the container entrypoint use):
#   postgres_password             bundled database's superuser password
#   clinical_app_password         clinical_app login role (set by the init job)
#   clinical_retention_password   clinical_retention login role (set by the init job)
#   clinical_web_password         clinical_web login role (request handling; set by the init job)
#   clinical_worker_password      clinical_worker login role (background workers)
#   clinical_auth_password        clinical_auth login role (credential checks and session minting only)
#   clinical_platform_password    clinical_platform login role (hospital onboarding, migration 0024: the platform operators' service ONLY; set by the init job)
#   clinical_first_admin_password the first administrator; delete after provisioning
#   (NOT made here) clinical_totp_key_share_a / clinical_totp_key_share_b -- D-09, two distinct custodians. The Fernet key that
#                                 encrypts stored MFA secrets exists ONLY as these two shares; this script never sees the key. The two
#                                 custodians create them with `python -m clinical.key_custody split --generate --share-a ... --share-b ...`
#                                 (docs/CLINICAL_DEPLOYMENT.md, "Multi-factor authentication key: two custodians"); the script only
#                                 CHECKS that both are present, well-formed, 0600 and not the same file.
#   clinical_dsn                  postgresql://clinical_app:<pw>@HOST:5432/NAME   (operator provisioning only; INSERT-only role)
#   clinical_web_dsn              postgresql://clinical_web:<pw>@HOST:5432/NAME   (the API)
#   clinical_auth_dsn             postgresql://clinical_auth:<pw>@HOST:5432/NAME  (the API's two login routes)
#   clinical_worker_dsn           postgresql://clinical_worker:<pw>@HOST:5432/NAME (the two workers; docker-compose.processing.yml)
#   clinical_platform_dsn         postgresql://clinical_platform:<pw>@HOST:5432/NAME (the platform operators' service and its two-person bootstrap job; Compose profile `platform`)
#   clinical_bootstrap_dsn        postgresql://postgres:<pw>@HOST:5432/NAME   (init job only)
#
# USING AN EXTERNALLY MANAGED POSTGRESQL: replace clinical_dsn and
# clinical_bootstrap_dsn with the real connection strings before the first
# `up`, and leave postgres_password unused. Percent-encode any reserved
# character in a password you choose yourself; generated values are hex and need
# no escaping.
#
# ON FILE OWNERSHIP. Docker Compose ignores uid/gid/mode on file secrets (it
# bind-mounts the host file as it is), so the container user must be able to
# read a 0600 file by being its owner. Set CLINICAL_UID/CLINICAL_GID in
# .env.clinical to the owner's ids (`id -u`, `id -g`); --check prints them.
set -eu

DIR="${CLINICAL_SECRETS_DIR:-secrets}"
DB_HOST="clinical-db"
DB_NAME="clinical"
MODE="create"
PLATFORM="yes"

say() { printf '%s\n' "$*"; }
die() { printf 'clinical-secrets: %s\n' "$*" >&2; exit "${2:-1}"; }

usage() {
    cat <<'USAGE'
usage: clinical-secrets.sh [--check] [--dir DIR] [--db-host HOST] [--db-name NAME] [--no-platform]

  (no flags)  create whatever secret files are missing; never overwrite or print
  --check     verify the files and change nothing
  --dir DIR   secrets directory (default: ./secrets, or $CLINICAL_SECRETS_DIR)
  --db-host   host written into the two connection strings (default: clinical-db)
  --db-name   database written into the two connection strings (default: clinical)
  --no-platform  skip the two files of the platform plane (clinical_platform_password, clinical_platform_dsn)
USAGE
}

while [ $# -gt 0 ]; do
    case "$1" in
        --check) MODE="check" ;;
        --dir) [ $# -ge 2 ] || die "--dir needs a value" 2; DIR="$2"; shift ;;
        --db-host) [ $# -ge 2 ] || die "--db-host needs a value" 2; DB_HOST="$2"; shift ;;
        --db-name) [ $# -ge 2 ] || die "--db-name needs a value" 2; DB_NAME="$2"; shift ;;
        --no-platform) PLATFORM="no" ;;
        -h | --help) usage; exit 0 ;;
        *) usage >&2; die "unknown argument: $1" 2 ;;
    esac
    shift
done

# The host and database name are written into connection strings, so they are
# restricted to characters that cannot change the shape of one.
case "$DB_HOST$DB_NAME" in
    *[!A-Za-z0-9._-]*) die "--db-host/--db-name may contain only letters, digits, '.', '_' and '-'" 2 ;;
esac
[ -n "$DB_HOST" ] && [ -n "$DB_NAME" ] || die "--db-host/--db-name must not be empty" 2

PASSWORD_FILES="postgres_password clinical_app_password clinical_retention_password clinical_web_password clinical_worker_password clinical_auth_password clinical_first_admin_password"
if [ "$PLATFORM" = yes ]; then
    PASSWORD_FILES="$PASSWORD_FILES clinical_platform_password"
fi
ALL_FILES="$PASSWORD_FILES clinical_dsn clinical_web_dsn clinical_auth_dsn clinical_worker_dsn clinical_bootstrap_dsn"
if [ "$PLATFORM" = yes ]; then
    ALL_FILES="$ALL_FILES clinical_platform_dsn"
fi

mode_of() { stat -c '%a' "$1" 2>/dev/null || stat -f '%Lp' "$1" 2>/dev/null || echo unknown; }
owner_of() { stat -c '%u' "$1" 2>/dev/null || stat -f '%u' "$1" 2>/dev/null || echo unknown; }

rand_hex() { head -c "$1" /dev/urandom | od -An -v -tx1 | tr -d ' \n'; }
# (D-09: no Fernet key is made here any more; the TOTP key exists only as two custodian-held shares, see the header.)

# ── git: never create secrets where they could be committed ────────────────────
# prints one of: ignored | not-ignored | tracked | outside | no-git
git_state() {
    command -v git >/dev/null 2>&1 || { echo no-git; return; }
    tracked=$(git ls-files -- "$DIR" 2>/dev/null || true)
    if [ -n "$tracked" ]; then echo tracked; return; fi
    set +e
    git check-ignore -q -- "$DIR/clinical_dsn" 2>/dev/null
    rc=$?
    set -e
    case "$rc" in
        0) echo ignored ;;
        1) echo not-ignored ;;
        *) echo outside ;;
    esac
}

# Does this filesystem honour POSIX modes at all? (NTFS under Git Bash does not.)
modes_enforced() {
    probe="$DIR/.mode-probe.$$"
    ( umask 077; : > "$probe" ) 2>/dev/null || return 1
    chmod 640 "$probe" 2>/dev/null || true
    got=$(mode_of "$probe")
    rm -f "$probe"
    [ "$got" = "640" ]
}

# Verify without ever reading a secret out loud. Prints a line per finding.
# Returns the number of FAILs through $FAILS.
FAILS=0
ok()   { say "  ok          $*"; }
fail() { say "  FAIL        $*"; FAILS=$((FAILS + 1)); }
unver() { say "  UNVERIFIED  $*"; }

verify() {
    FAILS=0
    say "directory: $DIR"
    [ -d "$DIR" ] || { fail "directory does not exist"; return; }

    if modes_enforced; then
        enforced=yes
        dm=$(mode_of "$DIR")
        if [ "$dm" = "700" ]; then ok "directory mode 700"; else fail "directory mode is $dm, expected 700"; fi
    else
        enforced=no
        unver "this filesystem does not report POSIX modes, so file permissions cannot be checked here"
    fi

    case "$(git_state)" in
        ignored) ok "ignored by git" ;;
        tracked) fail "git TRACKS files in this directory" ;;
        not-ignored) fail "inside a git work tree and NOT ignored by git" ;;
        outside) say "  note        directory is outside this git work tree" ;;
        no-git) unver "git is not installed; cannot confirm the directory is ignored" ;;
    esac

    owners=""
    for name in $ALL_FILES; do
        f="$DIR/$name"
        if [ ! -f "$f" ]; then fail "$name is missing"; continue; fi
        if [ ! -s "$f" ]; then fail "$name is empty"; continue; fi
        if [ -L "$f" ]; then fail "$name is a symlink"; continue; fi
        lines=$(wc -l < "$f" | tr -d ' ')
        if [ "$lines" -gt 1 ]; then fail "$name has more than one line"; continue; fi
        if [ "$enforced" = yes ]; then
            fm=$(mode_of "$f")
            case "$fm" in
                600 | 400) ok "$name mode $fm" ;;
                *) fail "$name mode is $fm, expected 600 (or 400)" ;;
            esac
        fi
        owners="$owners $(owner_of "$f")"
    done

    if [ "$PLATFORM" = no ]; then
        say "  note        --no-platform: clinical_platform_password and clinical_platform_dsn are neither required nor checked (the platform plane is not used)"
    fi

    # D-09: the TOTP key shares (made by the two custodians, never by this script). Neither present is a NOTE (the key custody is not set
    # up yet, and the stack will not start without it); exactly one is a FAIL; both must be well-formed, different files, 0600/0400.
    share_a="$DIR/clinical_totp_key_share_a"
    share_b="$DIR/clinical_totp_key_share_b"
    if [ ! -e "$share_a" ] && [ ! -e "$share_b" ]; then
        say "  note        the two TOTP key shares are not present: the two custodians create them (python -m clinical.key_custody split); the API will not start without both"
    elif [ ! -s "$share_a" ] || [ ! -s "$share_b" ]; then
        fail "exactly one of clinical_totp_key_share_a and clinical_totp_key_share_b is present (or one is empty); both shares are required"
    else
        for pair in "clinical_totp_key_share_a:A" "clinical_totp_key_share_b:B"; do
            share_name="${pair%%:*}"
            letter="${pair##*:}"
            share_file="$DIR/$share_name"
            if [ "$(head -n 1 "$share_file")" = "GEPER-KEY-SHARE v1" ] && grep -qx "share=$letter" "$share_file"; then
                ok "$share_name is a well-formed share $letter"
            else
                fail "$share_name is not a key share $letter (header or share letter wrong)"
            fi
            if [ "$enforced" = yes ]; then
                fm=$(mode_of "$share_file")
                case "$fm" in
                    600 | 400) ok "$share_name mode $fm" ;;
                    *) fail "$share_name mode is $fm, expected 600 (or 400)" ;;
                esac
            fi
        done
        if [ "$(grep -x 'set=.*' "$share_a")" = "$(grep -x 'set=.*' "$share_b")" ]; then
            ok "the two shares are from the same split (their set ids agree)"
        else
            fail "the two key shares are from different splits (their set ids differ)"
        fi
    fi

    # Content shape and cross-file consistency: still no secret is printed.
    for pair in "clinical_dsn:clinical_app_password" "clinical_web_dsn:clinical_web_password" "clinical_auth_dsn:clinical_auth_password" "clinical_worker_dsn:clinical_worker_password" "clinical_platform_dsn:clinical_platform_password" "clinical_bootstrap_dsn:postgres_password"; do
        dsn_file="$DIR/${pair%%:*}"
        pw_file="$DIR/${pair##*:}"
        [ -s "$dsn_file" ] && [ -s "$pw_file" ] || continue
        if ! grep -Eq '^postgresql://[^:@/ ]+:[^@ ]+@[A-Za-z0-9._-]+(:[0-9]+)?/[A-Za-z0-9._-]+(\?[A-Za-z0-9_=&.%:/-]+)?$' "$dsn_file"; then
            fail "${pair%%:*} is not of the form postgresql://user:password@host[:port]/database[?sslmode=verify-full&...]"
        elif grep -qF -f "$pw_file" "$dsn_file"; then  # -f: the password never appears on a command line
            ok "${pair%%:*} agrees with ${pair##*:}"
        else
            say "  note        ${pair%%:*} does not contain ${pair##*:} (expected when using an external database)"
        fi
    done

    first=""
    for o in $owners; do first="$o"; break; done
    if [ "$first" = "0" ]; then
        # OPS-N10: files created with sudo are owned by root, and "set CLINICAL_UID=0" would run the service as root. Never
        # suggest it: the fix is to give the files to the unprivileged service user.
        say "  note        files are owned by root (uid 0): do NOT set CLINICAL_UID=0 (that would run the service as root); chown them to the service user instead (default uid 10001) or re-run this script as that user"
    elif [ -n "$first" ] && [ "$first" != unknown ]; then
        say "  note        files are owned by uid $first: set CLINICAL_UID=$first (and CLINICAL_GID) in .env.clinical so the container user can read them"
    fi
}

# ── check mode ─────────────────────────────────────────────────────────────────
if [ "$MODE" = check ]; then
    verify
    if [ "$FAILS" -gt 0 ]; then say "result: $FAILS problem(s)"; exit 1; fi
    say "result: no problems found"
    exit 0
fi

# ── create mode ────────────────────────────────────────────────────────────────
for tool in head od tr base64 chmod; do
    command -v "$tool" >/dev/null 2>&1 || die "required tool not found: $tool"
done
[ -r /dev/urandom ] || die "/dev/urandom is not readable; cannot generate secrets"

case "$(git_state)" in
    tracked) die "git tracks files under $DIR; refusing to write secrets there" ;;
    not-ignored) die "$DIR is inside a git work tree and is not ignored by git; refusing to write secrets there (add it to .gitignore)" ;;
    ignored) say "git: $DIR is ignored" ;;
    outside) say "note: $DIR is outside this git work tree" ;;
    no-git) say "note: git is not installed; cannot confirm $DIR is ignored" ;;
esac

if [ -e "$DIR" ] && [ ! -d "$DIR" ]; then die "$DIR exists and is not a directory"; fi
if [ ! -d "$DIR" ]; then
    ( umask 077; mkdir -p "$DIR" )
    chmod 700 "$DIR"
    say "created  directory $DIR (mode 700)"
fi

create() { # name, content
    path="$DIR/$1"
    if [ -e "$path" ] || [ -L "$path" ]; then
        say "kept     $1 (already exists; not modified)"
        return 0
    fi
    ( umask 077; set -C; printf '%s\n' "$2" > "$path" ) 2>/dev/null || die "could not create $1 (it may have appeared just now); nothing was overwritten"
    chmod 600 "$path"
    say "created  $1"
}

for name in $PASSWORD_FILES; do
    create "$name" "$(rand_hex 24)"
done

# The DSNs are derived from the password FILES (new or pre-existing), so they
# stay consistent with whatever is on disk. Reading a password here never prints it.
app_pw=$(cat "$DIR/clinical_app_password")
pg_pw=$(cat "$DIR/postgres_password")
web_pw=$(cat "$DIR/clinical_web_password")
worker_pw=$(cat "$DIR/clinical_worker_password")
auth_pw=$(cat "$DIR/clinical_auth_password")
if [ "$PLATFORM" = yes ]; then platform_pw=$(cat "$DIR/clinical_platform_password"); else platform_pw=""; fi
create clinical_dsn "postgresql://clinical_app:${app_pw}@${DB_HOST}:5432/${DB_NAME}"
create clinical_web_dsn "postgresql://clinical_web:${web_pw}@${DB_HOST}:5432/${DB_NAME}"
create clinical_auth_dsn "postgresql://clinical_auth:${auth_pw}@${DB_HOST}:5432/${DB_NAME}"
create clinical_worker_dsn "postgresql://clinical_worker:${worker_pw}@${DB_HOST}:5432/${DB_NAME}"
if [ "$PLATFORM" = yes ]; then create clinical_platform_dsn "postgresql://clinical_platform:${platform_pw}@${DB_HOST}:5432/${DB_NAME}"; fi
create clinical_bootstrap_dsn "postgresql://postgres:${pg_pw}@${DB_HOST}:5432/${DB_NAME}"
unset app_pw pg_pw web_pw worker_pw auth_pw platform_pw

say ""
say "verifying:"
verify
if [ "$FAILS" -gt 0 ]; then say "result: $FAILS problem(s); see above"; exit 1; fi
say "result: ok"
say "Back these files up somewhere other than this machine (see docs/CLINICAL_DEPLOYMENT.md)."
say "Next, D-09: the TWO CUSTODIANS create the TOTP key shares (this script never sees that key):"
say "  python -m clinical.key_custody split --generate --share-a $DIR/clinical_totp_key_share_a --share-b $DIR/clinical_totp_key_share_b"
say "then each custodian keeps one share in a separate store. Losing BOTH copies of either share locks every enrolled user out of their second factor."
