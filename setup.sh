#!/usr/bin/env bash
# ╔══════════════════════════════════════════╗
# ║   Toast Browser — Setup Script           ║
# ╚══════════════════════════════════════════╝
set -e

BOLD="\033[1m"
GREEN="\033[0;32m"
CYAN="\033[0;36m"
YELLOW="\033[0;33m"
RED="\033[0;31m"
RESET="\033[0m"

echo -e "${BOLD}${CYAN}"
cat << 'EOF'
  ██████  ██   ██  ██████  ███████ ████████ 
 ██       ██   ██ ██    ██ ██         ██    
 ██   ███ ███████ ██    ██ ███████    ██    
 ██    ██ ██   ██ ██    ██      ██    ██    
  ██████  ██   ██  ██████  ███████    ██    
                                            
 BROWSER — Self-Hosted Profile Manager
EOF
echo -e "${RESET}"

# ── Check deps ───────────────────────────────────────────
check_dep() {
  if ! command -v "$1" &>/dev/null; then
    echo -e "${RED}✗ $1 not found. Please install it first.${RESET}"
    exit 1
  fi
  echo -e "${GREEN}✓ $1 found${RESET}"
}

echo -e "\n${BOLD}Checking dependencies...${RESET}"
check_dep docker
if ! docker compose version &>/dev/null; then
  echo -e "${RED}✗ Docker Compose v2 not found. Please install it first.${RESET}"
  exit 1
fi
echo -e "${GREEN}✓ docker compose found${RESET}"

# ── .env setup ───────────────────────────────────────────
if [ ! -f ".env" ]; then
  echo -e "\n${BOLD}Creating .env from template...${RESET}"
  cp .env.example .env

  chmod 600 .env

  # Random values for everything. You never need to type the VNC ones: the
  # gateway signs you in to each profile once you've logged in.
  while grep -q '=GENERATE$' .env; do
    sed -i "0,/=GENERATE$/s//=$(openssl rand -hex 24)/" .env
  done
  echo -e "${GREEN}✓ .env created with random secrets${RESET}"
fi

# ── Build, then choose the login password ────────────────
echo -e "\n${BOLD}Building dashboard...${RESET}"
docker build -q -t toast-dashboard . >/dev/null

if ! grep -q '^TOAST_PASSWORD_HASH=scrypt:' .env; then
  echo -e "\n${BOLD}Choose the password for the login page${RESET}"
  ./toast.sh set-password
fi

# ── Pull images ──────────────────────────────────────────
echo -e "\n${BOLD}Pulling browser images (this may take a few minutes)...${RESET}"
echo -e "${CYAN}Pulling Chrome...${RESET}"
docker pull kasmweb/chrome:1.16.0

echo -e "${CYAN}Pulling Firefox...${RESET}"
docker pull kasmweb/firefox:1.16.0

echo -e "${CYAN}Pulling Chromium...${RESET}"
docker pull kasmweb/chromium:1.16.0

echo -e "${CYAN}Pulling Tor Browser...${RESET}"
docker pull kasmweb/tor-browser:1.16.0

# ── Create profiles dir ──────────────────────────────────
mkdir -p profiles

# ── Start ────────────────────────────────────────
echo -e "\n${BOLD}Starting Toast Browser stack...${RESET}"
docker compose up -d

# ── Wait for dashboard ───────────────────────────────────
echo -e "\n${BOLD}Waiting for dashboard to be ready...${RESET}"
for i in {1..20}; do
  if curl -sf http://localhost:8081 &>/dev/null; then
    break
  fi
  echo -n "."
  sleep 1
done

echo -e "\n\n${GREEN}${BOLD}✓ Toast Browser is running!${RESET}\n"
echo -e "  Dashboard:  ${BOLD}http://localhost:8081${RESET}"
echo ""
echo -e "  Log in with the password you just chose, then open any profile from there."
echo ""
echo -e "${CYAN}  Run './toast.sh help' for management commands${RESET}\n"
