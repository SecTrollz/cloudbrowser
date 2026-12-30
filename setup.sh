#!/usr/bin/env bash
# ByteSwamp Cloud Browser: first-time setup. Safe to run again.
set -e
cd "$(dirname "$0")"

for tool in docker openssl curl; do
  command -v "$tool" >/dev/null || { echo "Install $tool first."; exit 1; }
done
docker compose version >/dev/null 2>&1 || { echo "Install Docker Compose v2 first."; exit 1; }

# ---- Settings ----
# Random values for everything you never have to type.
if [ ! -f .env ]; then
  cp .env.example .env
  while grep -q '=GENERATE$' .env; do
    sed -i "0,/=GENERATE\$/s//=$(openssl rand -hex 24)/" .env
  done
  echo "Made .env with random secrets."
fi
chmod 600 .env

if ! grep -q '^TOAST_OWNER_EMAIL=.*@' .env; then
  read -rp "Your email, for your own login: " email
  [[ "$email" =~ ^[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+$ ]] || { echo "That isn't an email address."; exit 1; }
  sed -i '/^TOAST_OWNER_EMAIL=/d' .env
  echo "TOAST_OWNER_EMAIL=$email" >> .env
fi
if ! grep -q '^TOAST_LAUNCHER_TOKEN=.' .env; then  # from an older version
  echo "TOAST_LAUNCHER_TOKEN=$(openssl rand -hex 24)" >> .env
fi

# ---- Build ----
echo "Building..."
docker build -q --pull -t toast-dashboard . >/dev/null
docker build -q --pull -t toast-firewall firewall >/dev/null
grep -q '^TOAST_PASSWORD_HASH=scrypt:' .env || ./toast.sh set-password

# ---- Browsers ----
echo "Downloading browsers. This can take a while..."
./toast.sh pull

# ---- Start ----
docker compose up -d
for _ in {1..40}; do
  if curl -sf http://localhost:8081/healthz >/dev/null; then
    echo
    echo "Cloud Browser is running: http://localhost:8081"
    echo "Log in with your email and the password you chose."
    echo "Run ./toast.sh help for the other commands."
    exit 0
  fi
  sleep 1
done
echo "It didn't answer. Look at: docker logs toast_dashboard, and docker logs toast_gateway"
exit 1
