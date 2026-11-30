#!/bin/bash
# Scarica gli aggiornamenti da GitHub, li prova e riavvia il bot. In caso di problemi torna alla versione precedente.
APP=/home/memetrader/app
cd "$APP" || exit 0
OLD=$(sudo -u memetrader git rev-parse HEAD)
sudo -u memetrader git fetch -q origin
NEW=$(sudo -u memetrader git rev-parse origin/main)
if [ "$OLD" != "$NEW" ]; then
  sudo -u memetrader git reset -q --hard "$NEW"
  if sudo -u memetrader python3 -c "import memetrader.__main__" 2>/dev/null; then
    echo "aggiornato $OLD -> $NEW"
    install -m 755 "$APP/deploy/update.sh" /usr/local/bin/memetrader-update
    systemctl restart memetrader.service
  else
    echo "nuova versione non valida, ripristino $OLD"
    sudo -u memetrader git reset -q --hard "$OLD"
  fi
fi
# controllo di vita: se la dashboard non risponde da 2 tentativi, riavvia
for i in 1 2; do
  curl -s -o /dev/null -m 10 http://127.0.0.1:8787/login && exit 0
  sleep 20
done
echo "dashboard non risponde: riavvio"
systemctl restart memetrader.service
