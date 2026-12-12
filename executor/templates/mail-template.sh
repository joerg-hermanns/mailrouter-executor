#!/bin/bash
# =====================================================================================================
#  MailRouter Executor - template for your own mail scripts (Linux, bash 4+)
# =====================================================================================================
#  Copy this file (e.g. to scripts/invoice-import.sh), add a command for it in config.yaml and write your
#  logic between the markers ">>> YOUR LOGIC" and "<<< END OF YOUR LOGIC" at the end of the file.
#  Everything above it collects the values and offers these variables and functions:
#
#  Variables
#    EML JSON JOB_DIR JOB_ID CLIENT COMMAND SUBJECT SENDER SENDER_NAME RULE MAILBOX RECEIVED MESSAGE_ID
#    LINK MESSAGE      the values the executor passes (empty if not available)
#    PARAMS            extra script arguments (associative array), see mail_param
#
#  Functions (examples next to each function below)
#    mail_subject                  subject
#    mail_sender [--address]       sender (From)
#    mail_recipients [--type to|cc|bcc|all] [--address]     one per line
#    mail_reply_to [--address]
#    mail_date                     date of the mail (ISO 8601)
#    mail_body [--html]            text (or HTML) of the mail
#    mail_header NAME              value(s) of a header
#    mail_headers [GLOB]           "Name: Value" lines
#    mail_attachments [FILTER]     name<TAB>type<TAB>size<TAB>inline - one line per attachment
#    mail_save_attachments DIR [FILTER] [--if-exists rename|overwrite|skip] [--filename NAME]
#                                  saves and prints the paths of the saved files
#    mail_test PATTERN... [--in FIELDS] [--wildcard|--fixed] [--case-sensitive] [--all]
#                                  exit code 0 if found - for "if"
#    mail_find PATTERN... [--in FIELDS] [--first] [--group NAME]   prints what was found
#    mail_param NAME [DEFAULT]     parameter of the MailRouter rule or of the script call
#    safe_filename TEXT            TEXT as a valid file name
#    log_info / log_warn / log_error TEXT   lines for the job output (stdout.txt / MailRouter)
#
#    FILTER: --name GLOB (repeatable) --type GLOB --exclude-inline --embedded --min-size BYTES
#    FIELDS: subject,body,html,from,to,cc,recipients,headers,attachment-names or all (default subject,body)
#    PATTERN: regular expression (case-insensitive, Python syntax, (?<name>...) allowed);
#             --wildcard: * and ? on the whole value; --fixed: plain text
#
#  config.yaml of the executor:
#    commands:
#      invoice-import:
#        bash: scripts/invoice-import.sh
#        args: ["--target", "/srv/invoices"]      # optional: extra parameters for mail_param
#        timeout: 120
#
#  In MailRouter, the rule's "params" arrive as MRX_PARAM_<NAME>, e.g. params: {target: "/srv/invoices"}
#  -> mail_param target
#
#  Test it by hand with any saved mail (.eml):
#    bash invoice-import.sh --eml /tmp/test.eml --target /tmp/out
#
#  Exit code 0 = success. "exit 1" or a failing command (set -e) is reported to MailRouter as a failure.
#  The mail is read by mailtool.py of the executor (Python standard library only); each function call reads
#  the mail again - fast for normal mails, for very large ones store results in variables.
# =====================================================================================================
set -Eeuo pipefail

# ---- values from the executor (MRX_* variables) -----------------------------------------------------
EML="${MRX_EML:-}"
JSON="${MRX_JSON:-}"
JOB_DIR="${MRX_JOB_DIR:-$PWD}"
JOB_ID="${MRX_JOB_ID:-}"
CLIENT="${MRX_CLIENT:-}"            # name of the MailRouter instance
COMMAND="${MRX_COMMAND:-}"          # name of the command in config.yaml
SUBJECT="${MRX_SUBJECT:-}"
SENDER="${MRX_SENDER:-}"            # sender address
SENDER_NAME="${MRX_SENDER_NAME:-}"
RULE="${MRX_RULE:-}"                # name of the MailRouter rule
MAILBOX="${MRX_MAILBOX:-}"
RECEIVED="${MRX_RECEIVED:-}"        # time received (ISO 8601)
MESSAGE_ID="${MRX_MESSAGE_ID:-}"
LINK="${MRX_LINK:-}"                # link to the mail in Outlook on the web
MESSAGE="${MRX_MESSAGE:-}"          # "message" text of the rule

# ---- script arguments: --eml FILE, --json FILE, --NAME VALUE, --NAME=VALUE, --FLAG -------------------
declare -A PARAMS=()
while (($#)); do
    case "$1" in
        --eml) EML="${2:-}"; shift 2 || shift ;;
        --json) JSON="${2:-}"; shift 2 || shift ;;
        --*=*) _k="${1%%=*}"; PARAMS["${_k#--}"]="${1#*=}"; shift ;;
        --*)
            if (($# > 1)) && [[ "$2" != --* ]]; then PARAMS["${1#--}"]="$2"; shift 2
            else PARAMS["${1#--}"]=true; shift; fi ;;
        *)
            if [[ -z "$EML" && "$1" == *.eml ]]; then EML="$1"; fi
            shift ;;
    esac
done
if [[ -z "$JOB_ID" && -n "$JSON" && -f "$JSON" ]]; then JOB_DIR="$(dirname "$JSON")"; fi

# ---- the mail tool (comes with the executor) ---------------------------------------------------------
MRX_HOME="${MRX_HOME:-/opt/mailrouter-executor}"
PYTHON="${MRX_PYTHON:-$MRX_HOME/.venv/bin/python}"
[[ -x "$PYTHON" ]] || PYTHON="$(command -v python3 || true)"
MAILTOOL="${MRX_MAILTOOL:-$MRX_HOME/executor/mailtool.py}"
if [[ -z "$PYTHON" || ! -f "$MAILTOOL" ]]; then
    echo "mail tool not found (python: '$PYTHON', mailtool: '$MAILTOOL') - set MRX_HOME to the program folder" >&2
    exit 2
fi

_mailtool() { "$PYTHON" "$MAILTOOL" --eml "$EML" --json "$JSON" "$@"; }

# =====================================================================================================
#  Functions for your logic
# =====================================================================================================

# Writes a line with time and level to the job output (stdout.txt; ERROR to stderr.txt).
#   log_info "saved ${#files[@]} file(s)"
#   log_warn "no attachment found"
log_info()  { printf '%s [INFO] %s\n' "$(date '+%Y-%m-%d %H:%M:%S')" "$*"; }
log_warn()  { printf '%s [WARN] %s\n' "$(date '+%Y-%m-%d %H:%M:%S')" "$*"; }
log_error() { printf '%s [ERROR] %s\n' "$(date '+%Y-%m-%d %H:%M:%S')" "$*" >&2; }

# The subject (decoded, umlauts included).
#   subject="$(mail_subject)"
#   clean="$(mail_subject | sed -E 's/^((RE|AW|FW|FWD|WG):[[:space:]]*)+//I')"     # without RE:/AW:/FW:
mail_subject() { _mailtool subject; }

# Sender: "Name <address>" or with --address only the address.
#   mail_sender                                  # Joerg Mustermann <jm@example.com>
#   if [[ "$(mail_sender --address)" == *@supplier.example ]]; then log_info "from our supplier"; fi
#   domain="$(mail_sender --address)"; domain="${domain##*@}"
mail_sender() { _mailtool from "$@"; }

# Recipients, one per line: --type to|cc|bcc|all (default all), --address for addresses only.
# Bcc is only known if the .eml contains it (normally not for received mails).
#   mapfile -t to < <(mail_recipients --type to --address)
#   if mail_recipients --address | grep -qix 'invoices@example.com'; then ...; fi
mail_recipients() { _mailtool recipients "$@"; }

#   reply="$(mail_reply_to --address)"
mail_reply_to() { _mailtool reply-to "$@"; }

#   mail_date                                    # 2026-12-08T14:30:00+01:00
mail_date() { _mailtool date; }

# Text of the mail (only HTML in the mail: its text), with --html the HTML part ('' if there is none).
#   text="$(mail_body)"
#   mail_body --html > "$JOB_DIR/body.html"
#   mail_body | head -n 5
mail_body() { _mailtool body "$@"; }

# Value(s) of a header (exit code 1 if missing); mail_headers lists "Name: Value" (all or a pattern).
#   mail_header Message-ID
#   mail_header Received | wc -l                 # number of mail servers on the way
#   mail_headers 'X-*'
mail_header() { _mailtool header "$1"; }
mail_headers() { _mailtool headers "$@"; }

# Attachments: name<TAB>content type<TAB>size<TAB>inline (yes/no), one line each.
#   --name '*.pdf' (repeatable) --type 'image/*' --exclude-inline (no images of the body)
#   --embedded (also attachments of attached mails) --min-size 20000 --json (details as JSON)
#   mail_attachments
#   count=$(mail_attachments --exclude-inline | wc -l)
#   while IFS=$'\t' read -r name type size inline; do log_info "$name ($size bytes)"; done < <(mail_attachments)
mail_attachments() { _mailtool attachments "$@"; }

# Saves attachments into a folder (created if missing), prints the saved files. Same filters as above;
# --if-exists rename (default, "name (2).pdf") | overwrite | skip; --filename NAME for a name of your own.
# File names are cleaned (no path parts, no invalid characters).
#   mail_save_attachments /srv/inbox                                         # all attachments
#   mapfile -t files < <(mail_save_attachments /srv/invoices --name '*.pdf' --exclude-inline --if-exists skip)
#   folder="/srv/archive/$(date +%Y-%m)/$(safe_filename "$(mail_sender --address)")"
#   mail_save_attachments "$folder" --exclude-inline
mail_save_attachments() { _mailtool save "$@"; }

# Exit code 0 if a pattern is found - for "if". Several patterns: one is enough, with --all every one.
#   if mail_test 'invoice|rechnung' --in subject; then ...; fi
#   if mail_test '*urgent*' --wildcard --in subject,body; then ...; fi
#   if mail_test 'order' 'confirmed' --all; then ...; fi                  # both words somewhere
#   if mail_test 'X-Spam-Flag: YES' --fixed --in headers; then exit 0; fi   # ignore spam
#   if mail_test '\.(exe|js|vbs|scr)$' --in attachment-names; then log_error "dangerous attachment"; exit 1; fi
mail_test() { _mailtool test "$@"; }

# Prints every hit (or with --group NAME that group of the regex); exit code 1 if nothing was found.
#   nr="$(mail_find 'Order\D{0,3}(?<nr>\d{4,})' --group nr --first)" || nr=""
#   mail_find '[\w.+-]+@[\w-]+(\.[\w-]+)+' --in body | sort -u         # all addresses in the text
#   amount="$(mail_find 'Total:\s*(?<sum>[\d.,]+)\s*EUR' --group sum --first || true)"
mail_find() { _mailtool find "$@"; }

# Parameter of the MailRouter rule ("params", as MRX_PARAM_<NAME>) or of the script call (--NAME VALUE).
#   target="$(mail_param target /srv/inbox)"
#   if [[ "$(mail_param dryrun no)" == yes ]]; then log_info "test mode"; exit 0; fi
mail_param() {
    local name="$1" default="${2:-}" var
    if [[ -n "${PARAMS[$name]+x}" && -n "${PARAMS[$name]}" ]]; then printf '%s\n' "${PARAMS[$name]}"; return; fi
    var="MRX_PARAM_$(printf '%s' "$name" | tr '[:lower:]' '[:upper:]' | tr -c 'A-Z0-9_' '_')"
    if [[ -n "${!var:-}" ]]; then printf '%s\n' "${!var}"; else printf '%s\n' "$default"; fi
}

# Any text as a valid file / folder name.
#   safe_filename 'RE: Order 4711 / urgent?'     # RE_ Order 4711 _ urgent_
#   cp "$EML" "/srv/mails/$(safe_filename "$(mail_subject)").eml"
safe_filename() { _mailtool safe-name "$1"; }

if [[ -z "$EML" || ! -f "$EML" ]]; then
    log_warn "no .eml received (rule with send_eml: false?) - attachments and headers are not available"
fi
trap 'log_error "failed in line $LINENO: $BASH_COMMAND"' ERR


# >>> YOUR LOGIC ======================================================================================
#  Write your code here. Uncomment and adapt one of the examples, or write your own.
#  "exit 1" or a failing command = failure in MailRouter.
# =====================================================================================================
log_info "Mail '$(mail_subject)' from $(mail_sender), $(mail_attachments | wc -l) attachment(s), rule '$RULE'"

# --- Example 1: save the PDF attachments of invoices into the folder of the parameter "target"
# if mail_test 'invoice|rechnung' --in subject,attachment-names; then
#     mapfile -t files < <(mail_save_attachments "$(mail_param target /srv/invoices)" --name '*.pdf' --exclude-inline)
#     log_info "saved: ${files[*]}"
# fi

# --- Example 2: archive the complete mail per sender and month
# if [[ -f "$EML" ]]; then
#     folder="/srv/mail-archive/$(safe_filename "$(mail_sender --address)")/$(date +%Y-%m)"
#     mkdir -p "$folder"
#     cp "$EML" "$folder/$(date +%Y%m%d-%H%M%S) $(safe_filename "$(mail_subject)").eml"
# fi

# --- Example 3: only mails from one domain, extract a ticket number and call another program
# if [[ "$(mail_sender --address)" != *@customer.example ]]; then log_info "other sender - nothing to do"; exit 0; fi
# ticket="$(mail_find 'Ticket\s*#?(?<nr>\d+)' --group nr --first)" || { log_error "no ticket number in the mail"; exit 1; }
# /opt/ticket/bin/update --ticket "$ticket" --text "$(mail_body)"

# --- Example 4: write a CSV line per mail
# printf '%s;%s;"%s";%s\n' "$(mail_date)" "$(mail_sender --address)" "$(mail_subject | tr '"' "'")" \
#     "$(mail_attachments --exclude-inline | cut -f1 | paste -sd ',')" >> /srv/reports/mails.csv

exit 0
# <<< END OF YOUR LOGIC ===============================================================================
