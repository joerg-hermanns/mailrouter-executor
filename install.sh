#!/bin/bash
# MailRouter Executor – installation / update on Linux (systemd).
#
# Run as root from the program folder (e.g. /opt/mailrouter-executor):
#     sudo ./install.sh                                    # port 443, data in /var/lib/mailrouter-executor
#     sudo ./install.sh --name executor1.example.com       # DNS name(s) for the TLS certificate
#     sudo ./install.sh --port 8443
#     sudo ./install.sh --uninstall                        # remove the service, its firewall port and .venv
#     sudo ./install.sh --uninstall --remove-data          # ... and the data folder (config, secrets, certificate, jobs)
#
# Options:
#   --data-dir DIR    data folder (config.yaml, access.txt, tls/, scripts/, jobs/) – default /var/lib/mailrouter-executor
#   --name HOST       DNS name / IP for the certificate (repeatable; default: this machine's name)
#   --port N          HTTPS port (default 443, kept on updates)
#   --user NAME       service account (default mailrouter-executor, created as system user)
#   --python PATH     Python 3.10+ to use (default: the newest python3.x found)
#   --no-firewall     do not open the port in ufw / firewalld
#   --no-start        install, but do not start the service
#   --uninstall       remove the service (unit, firewall port), the service user mailrouter-executor and .venv
#   --remove-data     with --uninstall: delete the data folder too
#
# Running it again updates: Python packages, the service unit and the script templates. config.yaml,
# access.txt, the certificate and your scripts are kept. Without options an update keeps the data folder, the
# service account and the firewall choice of the installed unit.
set -Eeuo pipefail

PROGRAM_DIR="$(cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")" && pwd)"
# defaults (SERVICE must match SERVICE_NAME in executor/service_linux.py)
SERVICE=mailrouter-executor
DATA_DIR=/var/lib/mailrouter-executor
NAMES=()
PORT=""
SERVICE_USER=mailrouter-executor
PYTHON=""
FIREWALL=1
START=1
UNINSTALL=0
REMOVE_DATA=0
GIVEN=" "              # options given on the command line (the others are taken from an existing installation)
UNIT_FILE=/etc/systemd/system/$SERVICE.service      # = UNIT_FILE in executor/service_linux.py
FIREWALL_MARK=.firewall-port                         # = FIREWALL_MARK there: port opened by 'service install'

die() { echo "ERROR: $*" >&2; exit 1; }
step() { printf '\n==> %s\n' "$*"; }

# ---- options (--help prints the comment block at the top of this file) ----
while (($#)); do
    case "$1" in
        --data-dir) DATA_DIR="${2:?--data-dir needs a folder}"; GIVEN+="data "; shift 2 ;;
        --name) NAMES+=("${2:?--name needs a value}"); shift 2 ;;
        --port) PORT="${2:?--port needs a number}"; shift 2 ;;
        --user) SERVICE_USER="${2:?--user needs a name}"; GIVEN+="user "; shift 2 ;;
        --python) PYTHON="${2:?--python needs a path}"; shift 2 ;;
        --no-firewall) FIREWALL=0; GIVEN+="firewall "; shift ;;
        --no-start) START=0; shift ;;
        --uninstall) UNINSTALL=1; shift ;;
        --remove-data) REMOVE_DATA=1; shift ;;
        -h|--help) sed -n '2,27p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'; exit 0 ;;
        *) die "unknown option: $1 (see --help)" ;;
    esac
done

# ---- preconditions: root (user, unit file, firewall), systemd, started from the program folder ----
[[ $EUID -eq 0 ]] || die "run as root:  sudo $0 $*"
command -v systemctl >/dev/null && [[ -d /run/systemd/system ]] || die "systemd is needed (systemctl not found or not running)"
[[ -f "$PROGRAM_DIR/requirements.txt" && -d "$PROGRAM_DIR/executor" ]] || die "run this script from the program folder"
if [[ -n "$PORT" ]] && ! [[ "$PORT" =~ ^[0-9]+$ && "$PORT" -ge 1 && "$PORT" -le 65535 ]]; then
    die "--port must be 1 … 65535"
fi
((REMOVE_DATA && !UNINSTALL)) && die "--remove-data only together with --uninstall"

# ---- existing installation: take over data folder, account and firewall choice from its unit ----------------
if [[ -f "$UNIT_FILE" ]]; then
    if [[ "$GIVEN" != *" data "* ]]; then
        # ExecStart=<python> -m executor --data <folder> run   (folder quoted by service_linux._q if needed)
        unit_data="$(sed -n 's/^ExecStart=.* --data \(.*\) run$/\1/p' "$UNIT_FILE" | head -n 1)"
        if [[ "$unit_data" == \"*\" ]]; then
            unit_data="${unit_data:1:${#unit_data}-2}"; unit_data="${unit_data//\\\"/\"}"; unit_data="${unit_data//\\\\/\\}"
        fi
        [[ -n "$unit_data" ]] && DATA_DIR="$unit_data"
    fi
    if [[ "$GIVEN" != *" user "* ]]; then
        unit_user="$(sed -n 's/^User=//p' "$UNIT_FILE" | head -n 1)"
        [[ -n "$unit_user" ]] && SERVICE_USER="$unit_user"
    fi
    # the marker exists only if 'service install --firewall' opened a port: installed with --no-firewall
    # (or without an active firewall) -> do not open one on an update either
    if [[ "$GIVEN" != *" firewall "* && ! -f "$DATA_DIR/$FIREWALL_MARK" ]]; then FIREWALL=0; fi
    echo "existing installation: data folder $DATA_DIR, user $SERVICE_USER, firewall $( ((FIREWALL)) && echo on || echo off)"
fi

# ---- uninstall ----------------------------------------------------------------------------------------------------
if ((UNINSTALL)); then
    step "Removing the service"
    removed=0
    if [[ -x "$PROGRAM_DIR/.venv/bin/python" ]]; then
        # disables and stops the unit, deletes it and closes the firewall port it opened
        (cd "$PROGRAM_DIR" && .venv/bin/python -m executor --data "$DATA_DIR" service remove) && removed=1
    fi
    if ((!removed)); then                                   # .venv missing or broken: by hand
        systemctl disable --now "$SERVICE" 2>/dev/null || true
        rm -f "$UNIT_FILE"
        systemctl daemon-reload
        if [[ -f "$DATA_DIR/$FIREWALL_MARK" ]]; then
            echo "WARNING: close port $(cat "$DATA_DIR/$FIREWALL_MARK")/tcp in ufw / firewalld yourself"
        fi
        echo "service '$SERVICE' removed"
    fi
    rm -rf "$PROGRAM_DIR/.venv" && echo "removed $PROGRAM_DIR/.venv"
    # only the account install.sh creates – a user given with --user may be used elsewhere
    if [[ "$SERVICE_USER" == mailrouter-executor ]] && id "$SERVICE_USER" >/dev/null 2>&1; then
        userdel "$SERVICE_USER" && echo "removed user '$SERVICE_USER'"
    fi
    if ((REMOVE_DATA)); then
        # safety: only a folder that looks like a data folder of the executor
        if [[ -d "$DATA_DIR" && ( -f "$DATA_DIR/config.yaml" || -f "$DATA_DIR/access.txt" ) && "$DATA_DIR" != / ]]; then
            rm -rf -- "$DATA_DIR" && echo "removed the data folder $DATA_DIR"
        elif [[ -e "$DATA_DIR" ]]; then
            echo "WARNING: $DATA_DIR does not look like a data folder of the executor – not deleted"
        fi
    elif [[ -d "$DATA_DIR" ]]; then
        echo "kept the data folder $DATA_DIR (config.yaml, client secrets, certificate, jobs) – a new installation"
        echo "uses it again. To delete it too:  sudo $0 --uninstall --remove-data"
    fi
    step "Done"
    echo "The program folder can now be deleted:  sudo rm -rf $PROGRAM_DIR"
    echo "In MailRouter delete or deactivate this executor (App-Settings -> Executors)."
    exit 0
fi

# ---- Python ------------------------------------------------------------------------------------------------
step "Python"
# newest versioned python3.x first: distributions often keep an older default "python3"
version_ok() { "$1" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)' 2>/dev/null; }
if [[ -z "$PYTHON" ]]; then
    for candidate in python3.14 python3.13 python3.12 python3.11 python3.10 python3; do
        if command -v "$candidate" >/dev/null && version_ok "$(command -v "$candidate")"; then
            PYTHON="$(command -v "$candidate")"; break
        fi
    done
fi
if [[ -z "$PYTHON" ]] || ! version_ok "$PYTHON"; then
    die "Python 3.10 or newer not found. Install it, e.g.
    Debian / Ubuntu:          apt install python3 python3-venv
    RHEL / Rocky / Alma 9:    dnf install python3.12
    SUSE:                     zypper install python312"
fi
PY_VERSION="$("$PYTHON" -c 'import sys; print("%d.%d" % sys.version_info[:2])')"
echo "using $PYTHON ($PY_VERSION)"
# Debian / Ubuntu ship venv / ensurepip in a separate package
if ! "$PYTHON" -c 'import venv, ensurepip' 2>/dev/null; then
    die "the Python module 'venv' is missing. Debian / Ubuntu:  apt install python3-venv  (or python${PY_VERSION}-venv)"
fi

# ---- program folder readable for the service account ----------------------------------------------------------
case "$PROGRAM_DIR" in
    /root/*|/home/*) echo "WARNING: $PROGRAM_DIR is in a home folder – the service account may not be able to read it." \
                          "Recommended: /opt/mailrouter-executor" ;;
esac

# ---- service account --------------------------------------------------------------------------------------------
step "Service account"
# unprivileged system user without login shell; its home is the data folder, which it owns (set by 'service install')
if id "$SERVICE_USER" >/dev/null 2>&1; then
    echo "user '$SERVICE_USER' exists"
else
    NOLOGIN="$(command -v nologin || echo /bin/false)"
    useradd --system --home-dir "$DATA_DIR" --no-create-home --shell "$NOLOGIN" "$SERVICE_USER"
    echo "created system user '$SERVICE_USER'"
fi

# update: stop the service before its .venv is changed underneath it
if systemctl is-active --quiet "$SERVICE" 2>/dev/null; then
    step "Stopping the running service"
    systemctl stop "$SERVICE"
fi

# ---- virtual environment ------------------------------------------------------------------------------------------
step "Python packages (.venv)"
cd "$PROGRAM_DIR"
# pip has its own CA list – use the system's instead, so a company proxy with its own CA (trusted by the system)
# works too. PIP_CERT set by the admin wins.
if [[ -z "${PIP_CERT:-}" ]]; then
    for bundle in /etc/ssl/certs/ca-certificates.crt /etc/pki/tls/certs/ca-bundle.crt /etc/ssl/ca-bundle.pem; do
        if [[ -f "$bundle" ]]; then export PIP_CERT="$bundle"; break; fi
    done
fi
# .venv of another Python version (Python upgraded) or broken: create it again
if [[ -x .venv/bin/python ]]; then
    VENV_VERSION="$(.venv/bin/python -c 'import sys; print("%d.%d" % sys.version_info[:2])' 2>/dev/null || true)"
    if [[ "$VENV_VERSION" != "$PY_VERSION" ]]; then
        echo ".venv uses Python ${VENV_VERSION:-?} – recreating it with $PY_VERSION"
        rm -rf .venv
    fi
fi
[[ -x .venv/bin/python ]] || "$PYTHON" -m venv .venv
.venv/bin/python -m pip install --quiet --disable-pip-version-check --upgrade pip
.venv/bin/python -m pip install --quiet --disable-pip-version-check --upgrade -r requirements.txt
# the service account must read (not change) the program
chmod -R u=rwX,go=rX "$PROGRAM_DIR"
chmod 755 "$PROGRAM_DIR/install.sh"

# ---- configuration, certificate, script templates ---------------------------------------------------------------
step "Configuration in $DATA_DIR"
# init keeps config.yaml, access.txt, the certificate and existing scripts; only missing files are created
INIT=(--data "$DATA_DIR" init)
for n in "${NAMES[@]}"; do INIT+=(--name "$n"); done
[[ -n "$PORT" ]] && INIT+=(--port "$PORT")
.venv/bin/python -m executor "${INIT[@]}"

# ---- systemd unit -------------------------------------------------------------------------------------------------
step "Service"
# writes the unit, hands the data folder to the service account (700/600) and opens the firewall port
SVC=(--data "$DATA_DIR" service install --user "$SERVICE_USER")
((FIREWALL)) && SVC+=(--firewall)
.venv/bin/python -m executor "${SVC[@]}"

if ((START)); then
    systemctl restart "$SERVICE"
    # Type=simple counts as started immediately – wait a moment to catch an early crash (bad config, port in use)
    for _ in 1 2 3 4 5 6 7 8 9 10; do
        systemctl is-active --quiet "$SERVICE" && break
        sleep 1
    done
    if systemctl is-active --quiet "$SERVICE"; then
        echo "service '$SERVICE' is running"
    else
        echo "ERROR: the service did not start – last log lines:" >&2
        journalctl -u "$SERVICE" -n 30 --no-pager >&2 || true
        exit 1
    fi
fi

# the effective port (config.yaml may have kept an older one when --port was not given)
PORT_NOW="$(.venv/bin/python -c "import sys; sys.path.insert(0, '.'); from executor import config; print(config.load(sys.argv[1]).port)" "$DATA_DIR")"
step "Done"
cat <<EOF
Program:      $PROGRAM_DIR
Data:         $DATA_DIR   (config.yaml, access.txt, scripts/, jobs/, executor.log)
Service:      $SERVICE (user $SERVICE_USER, port $PORT_NOW)
Fingerprint:  $(.venv/bin/python -m executor --data "$DATA_DIR" fingerprint)

Next steps:
  1. Add the address of your MailRouter server to  $DATA_DIR/access.txt
  2. Authorise the MailRouter instance:
       cd $PROGRAM_DIR && sudo .venv/bin/python -m executor --data $DATA_DIR add-client mailrouter1
     and put the printed block into MailRouter's config (or App-Settings -> Executors).
  3. Add your commands to $DATA_DIR/config.yaml (template: scripts/mail-template.sh), then
       sudo systemctl restart $SERVICE
Logs:  $DATA_DIR/executor.log   or   journalctl -u $SERVICE
EOF
