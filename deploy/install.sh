#!/bin/bash
# Installazione di MemeTrader su un server Ubuntu (es. Oracle Cloud Always Free).
# Viene eseguito automaticamente dallo script di avvio (cloud-init.sh). SOLO PAPER TRADING.
# Variabili richieste: TS_AUTHKEY, DASH_PASSWORD, REPO_URL
set -uo pipefail
export DEBIAN_FRONTEND=noninteractive
APP=/home/memetrader/app
echo "== MemeTrader: installazione $(date) =="

# 1) memoria di riserva (i server gratuiti hanno 1 GB di RAM)
if [ ! -f /swapfile ]; then
  fallocate -l 2G /swapfile && chmod 600 /swapfile && mkswap /swapfile && swapon /swapfile
  echo '/swapfile none swap sw 0 0' >> /etc/fstab
fi

# 2) pacchetti di base (solo Python standard, nessuna libreria esterna)
apt-get update -y
apt-get install -y git python3 curl

# 3) Tailscale: la dashboard e' raggiungibile solo dai TUOI dispositivi, non da internet
curl -fsSL https://tailscale.com/install.sh | sh
tailscale up --authkey="${TS_AUTHKEY}" --hostname=memetrader --ssh
iptables -I INPUT 1 -i tailscale0 -j ACCEPT || true
command -v netfilter-persistent >/dev/null && netfilter-persistent save || true

# 4) utente dedicato e codice da GitHub
id memetrader >/dev/null 2>&1 || useradd -m -s /bin/bash memetrader
if [ -d "$APP/.git" ]; then
  sudo -u memetrader git -C "$APP" pull --ff-only
else
  sudo -u memetrader git clone "$REPO_URL" "$APP"
fi

# 5) configurazione (la password resta solo su questo server, mai su GitHub)
if [ ! -f "$APP/config.json" ]; then
  DASH_PASSWORD="$DASH_PASSWORD" sudo -E -u memetrader python3 - <<'PY'
import json, os
cfg = {"web_host": "0.0.0.0", "web_port": 8787, "web_password": os.environ["DASH_PASSWORD"],
       "open_browser": False}
json.dump(cfg, open("/home/memetrader/app/config.json", "w"), indent=2)
PY
  chmod 600 "$APP/config.json"
fi

# 6) servizio: parte all'accensione e si riavvia da solo in caso di errore
cat > /etc/systemd/system/memetrader.service <<UNIT
[Unit]
Description=MemeTrader paper trading (solo simulazione)
After=network-online.target tailscaled.service
Wants=network-online.target

[Service]
User=memetrader
WorkingDirectory=$APP
ExecStart=/usr/bin/python3 -m memetrader run --config config.json
Restart=always
RestartSec=10
TimeoutStopSec=30
MemoryMax=900M

[Install]
WantedBy=multi-user.target
UNIT

# 7) aggiornamento automatico da GitHub + controllo che la dashboard risponda (ogni 30 minuti)
install -m 755 "$APP/deploy/update.sh" /usr/local/bin/memetrader-update
cat > /etc/systemd/system/memetrader-update.service <<UNIT
[Unit]
Description=Aggiornamento e controllo MemeTrader
[Service]
Type=oneshot
ExecStart=/usr/local/bin/memetrader-update
UNIT
cat > /etc/systemd/system/memetrader-update.timer <<UNIT
[Unit]
Description=Aggiornamento MemeTrader ogni 30 minuti
[Timer]
OnBootSec=10min
OnUnitActiveSec=30min
[Install]
WantedBy=timers.target
UNIT

systemctl daemon-reload
systemctl enable --now memetrader.service memetrader-update.timer
echo "== Installazione completata: dashboard su http://memetrader:8787 (via Tailscale) =="
