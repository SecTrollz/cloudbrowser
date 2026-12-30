#!/usr/bin/env bash
# ByteSwamp Cloud Browser: run it from the server.
set -e
cd "$(dirname "$0")"

BOLD="\033[1m"; GREEN="\033[0;32m"; CYAN="\033[0;36m"
YELLOW="\033[0;33m"; RED="\033[0;31m"; RESET="\033[0m"

PROFILES=(work personal research social banking dev)

usage() {
cat << EOF
${BOLD}Cloud Browser${RESET}

Usage: ./toast.sh <command> [profile]

Commands:
  up              Start everything
  down            Stop everything, and end customers' browsers
  pull            Download the browsers
  update          Get the latest security fixes. Do this every week
  start <name>    Start a specific profile
  stop <name>     Stop a specific profile
  restart <name>  Restart a specific profile
  status          Show status of all containers
  logs <name>     Tail logs for a profile
  nuke <name>     Destroy a profile's volume (wipes all data!)
  open <name>     Open a profile in your browser
  set-password    Choose a new owner password
  reset-passkeys <email>   Remove an account's passkeys, if they're lost
  backup          Save accounts, time and payments to ./backups
  help            Show this message

Profiles: ${PROFILES[*]}

Examples:
  ./toast.sh start work
  ./toast.sh nuke research   # wipe it and start fresh
  ./toast.sh open banking
EOF
}

status() {
  echo -e "\n${BOLD}Saved profiles${RESET}\n"
  printf "  %-15s %-12s %s\n" "PROFILE" "STATUS" "BROWSER"
  printf "  %-15s %-12s %s\n" "-------" "------" "-------"

  docker ps -a --filter "label=toast.role=browser" \
    --format "{{.Names}}\t{{.Status}}\t{{.Label \"toast.browser\"}}" | \
  while IFS=$'\t' read -r name status browser; do
    profile=$(echo "$name" | sed 's/toast_//')
    if [[ "$status" == *"Up"* ]]; then
      color=$GREEN
    else
      color=$RED
    fi
    printf "  %-15s ${color}%-12s${RESET} %s\n" "$profile" "${status:0:10}" "$browser"
  done
  echo ""
}

open_profile() {
  local url="http://localhost:8081/p/$1/?path=p/$1/websockify&autoconnect=true&resize=remote"
  echo "Log in first at http://localhost:8081, then open:"
  echo "  $url"
  if command -v xdg-open &>/dev/null; then xdg-open "$url"
  elif command -v open &>/dev/null; then open "$url"
  fi
}

set_password() {
  local line
  docker image inspect toast-dashboard &>/dev/null || docker build -q -t toast-dashboard . >/dev/null
  # Prompts go to the terminal; only the finished line lands in $line.
  line=$(docker run --rm -it toast-dashboard python auth.py | tee /dev/tty | tr -d '\r' | grep '^TOAST_PASSWORD_HASH=scrypt:') \
    || { echo -e "${RED}Password not changed.${RESET}"; exit 1; }
  grep -v '^TOAST_PASSWORD_HASH=' .env > .env.new
  echo "$line" >> .env.new
  chmod 600 .env.new && mv .env.new .env
  echo -e "${GREEN}Password saved. Run ./toast.sh up to apply it.${RESET}"
}

pull() {
  local tag browser
  tag=$(grep -s '^TOAST_SESSION_TAG=' .env | cut -d= -f2) || true
  # chrome, firefox, chromium and tor-browser are also used by your saved profiles.
  for browser in ${TOAST_PULL:-chrome firefox brave edge chromium vivaldi tor-browser}; do
    docker pull -q "kasmweb/$browser:${tag:-1.18.0-rolling-weekly}"
  done
}

update() {
  # Kasm rebuilds these browsers with the latest security fixes every week.
  pull
  docker build -q --pull -t toast-dashboard . >/dev/null
  docker build -q --pull -t toast-firewall firewall >/dev/null
  docker compose up -d
  echo "Updated. Saved profiles that had an update were restarted."
}

down() {
  # Ends customers' browsers first and gives back their unused time.
  docker exec toast_dashboard python app.py end-all || echo "The dashboard isn't running, so customers' browsers were left alone."
  docker compose down
}

backup() {
  local file
  file="backups/cloudbrowser-$(date -u +%Y%m%dT%H%M%SZ).db"
  mkdir -p backups && chmod 700 backups
  (umask 077 && docker exec toast_dashboard python accounts.py backup > "$file")
  echo "Saved $file. It holds customers' details, so keep it private."
}

nuke_profile() {
  local name="$1"
  echo -e "${RED}${BOLD}This will permanently destroy all data for '$name'${RESET}"
  read -p "   Type the profile name to confirm: " confirm
  if [ "$confirm" != "$name" ]; then
    echo "Aborted."; exit 0
  fi
  # A volume can't be removed while a container, even a stopped one, uses it.
  docker compose rm -sf "browser_${name}"
  local volumes
  volumes=$(docker volume ls -q --filter "label=com.docker.compose.volume=profile_${name}")
  if [ -n "$volumes" ] && ! docker volume rm $volumes; then
    echo -e "${RED}Could not remove the data for '$name'. It has NOT been wiped.${RESET}"; exit 1
  fi
  echo -e "${GREEN}'$name' was wiped. It starts fresh next time.${RESET}"
}

case "${1:-help}" in
  up)       docker compose up -d ;;
  down)     down ;;
  pull)     pull ;;
  update)   update ;;
  backup)   backup ;;
  reset-passkeys) docker exec toast_dashboard python accounts.py reset-passkeys "${2:?'Email required'}" ;;
  start)    docker compose start "browser_${2:?'Profile name required'}" ;;
  stop)     docker compose stop "browser_${2:?'Profile name required'}" ;;
  restart)  docker compose restart "browser_${2:?'Profile name required'}" ;;
  status)   status ;;
  logs)     docker logs -f "toast_${2:?'Profile name required'}" ;;
  open)     open_profile "${2:?'Profile name required'}" ;;
  nuke)     nuke_profile "${2:?'Profile name required'}" ;;
  set-password) set_password ;;
  help|*)   usage ;;
esac
