#!/bin/bash
# npm-proxy-host.sh - create/update the Nginx Proxy Manager host for this server
# (host from SGW_PUBLIC_URL -> http://SGW_IP:8000), using values from deploy/.env.
# Prompts for the NPM admin password; nothing is stored.
#
#   ./npm-proxy-host.sh                 create/update and enable (keeps the host's current cert)
#   ./npm-proxy-host.sh disable         kill switch: NPM stops serving the name
#   ./npm-proxy-host.sh enable
#   CERT_ID=12 ./npm-proxy-host.sh      set the certificate explicitly
#
# Certificate: request a Let's Encrypt cert for the host in the NPM UI and attach it to this host.
# No NPM access list: OAuth in the app is the gate, and claude.ai calls come from Anthropic's
# servers while sign-in comes from your own browser/phone.
set -euo pipefail
ENV_FILE="${ENV_FILE:-$(dirname "$0")/.env}"
[[ -f "$ENV_FILE" ]] || { echo "missing $ENV_FILE (copy env.example)"; exit 1; }
set -a; . "$ENV_FILE"; set +a
NPM="${NPM_URL:?set NPM_URL in .env}"
HOST="${SGW_PUBLIC_URL:?set SGW_PUBLIC_URL in .env}"; HOST="${HOST#*://}"; HOST="${HOST%%/*}"
UPSTREAM="${SGW_IP:?set SGW_IP in .env}"
EMAIL="${NPM_EMAIL:?set NPM_EMAIL in .env}"
ACTION="${1:-apply}"
read -r -s -p "NPM admin password for $EMAIL: " PW; echo
TOK=$(PW="$PW" EMAIL="$EMAIL" python3 -c '
import json,os,urllib.request
r=urllib.request.Request("'"$NPM"'/api/tokens",data=json.dumps({"identity":os.environ["EMAIL"],"secret":os.environ["PW"]}).encode(),headers={"Content-Type":"application/json"})
print(json.load(urllib.request.urlopen(r))["token"])')
unset PW
api() { curl -sS -f -H "Authorization: Bearer $TOK" -H 'Content-Type: application/json' "$@"; }
CUR=$(api "$NPM/api/nginx/proxy-hosts" | python3 -c "
import json,sys; h=[x for x in json.load(sys.stdin) if '$HOST' in x['domain_names']]; print(f\"{h[0]['id']} {h[0]['certificate_id']}\" if h else '')")
ID=${CUR%% *}; OLDCERT=${CUR#* }

case "$ACTION" in
  disable|enable)
    [[ -n "$ID" ]] || { echo "no proxy host for $HOST"; exit 1; }
    api -X POST "$NPM/api/nginx/proxy-hosts/$ID/$ACTION" >/dev/null && echo "proxy host $ID ($HOST): ${ACTION}d"
    exit 0 ;;
esac

CERT="${CERT_ID:-${OLDCERT:-0}}"
[[ -z "$ID" ]] && CERT="${CERT_ID:-0}"
ADV=$(cat <<'ADVEOF'
# MCP: small JSON-RPC request bodies; responses may be larger (images)
client_max_body_size 64k;
proxy_read_timeout 90s;
proxy_send_timeout 30s;
proxy_buffering off;
proxy_set_header CF-Connecting-IP $http_cf_connecting_ip;
add_header X-Robots-Tag "noindex, nofollow" always;
location = /robots.txt { return 200 "User-agent: *\nDisallow: /\n"; }
ADVEOF
)
SSL=$([[ "$CERT" != 0 ]] && echo True || echo False)
BODY=$(ADV="$ADV" python3 -c '
import json,os
print(json.dumps({"domain_names":["'"$HOST"'"],"forward_scheme":"http","forward_host":"'"$UPSTREAM"'",
 "forward_port":8000,"access_list_id":0,"certificate_id":'"$CERT"',"ssl_forced":'"$SSL"',"http2_support":True,
 "block_exploits":True,"allow_websocket_upgrade":False,"caching_enabled":False,"hsts_enabled":False,
 "hsts_subdomains":False,"advanced_config":os.environ["ADV"],"locations":[],"enabled":True,
 "meta":{"letsencrypt_agree":False,"dns_challenge":False}}))')
if [[ -n "$ID" ]]; then
  api -X PUT "$NPM/api/nginx/proxy-hosts/$ID" -d "$BODY" >/dev/null && echo "updated proxy host $ID ($HOST), cert $CERT"
else
  NEW=$(api -X POST "$NPM/api/nginx/proxy-hosts" -d "$BODY" | python3 -c 'import json,sys; print(json.load(sys.stdin)["id"])')
  echo "created proxy host $NEW ($HOST), cert $CERT"
fi
[[ "$CERT" == 0 ]] && echo "No certificate attached yet: in NPM, edit the host > SSL > request a new Let's Encrypt cert, Force SSL on."
exit 0
