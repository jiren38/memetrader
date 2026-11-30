#!/bin/bash
# =====================================================================
#  MemeTrader - script di avvio per il server (Oracle Cloud)
#  Modifica SOLO le due righe qui sotto, poi incolla tutto il file
#  nel campo "cloud-init script" durante la creazione del server.
# =====================================================================
TS_AUTHKEY="INCOLLA_QUI_LA_CHIAVE_TAILSCALE"
DASH_PASSWORD="SCEGLI_UNA_PASSWORD_SOLO_LETTERE_E_NUMERI"
# ---------------------------------------------------------------------
REPO_URL="https://github.com/jiren38/memetrader.git"
export TS_AUTHKEY DASH_PASSWORD REPO_URL
curl -fsSL https://raw.githubusercontent.com/jiren38/memetrader/main/deploy/install.sh -o /root/memetrader-install.sh
bash /root/memetrader-install.sh > /var/log/memetrader-install.log 2>&1
