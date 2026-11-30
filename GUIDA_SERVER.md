# MemeTrader sul server gratuito Oracle, con dashboard sul telefono

Risultato finale: il bot gira 24 ore su 24 su un server gratuito e tu apri la dashboard dal telefono,
ovunque sei, con una password. Il bot si riavvia da solo se va in errore e si aggiorna da solo da GitHub.

Tempo totale: circa 25 minuti, meglio farlo dal PC. Costo: 0 €.

Tre account da creare: **GitHub** (ce l'hai già), **Tailscale** (per collegare telefono e server in modo
privato) e **Oracle Cloud** (il server).

---

## Parte A — GitHub (2 minuti, va bene anche dal telefono)

1. Vai su **github.com/new** con il tuo account (jiren38).
2. *Repository name*: `memetrader`
3. Seleziona **Public**. Il codice non contiene password né chiavi: quelle restano solo sul server.
4. **Non** spuntare "Add a README", ".gitignore" o "license". Il repository deve essere vuoto.
5. Premi **Create repository** e scrivi a Claude "fatto": carica lui il codice.

---

## Parte B — Tailscale (5 minuti)

Tailscale crea una rete privata tra il tuo telefono e il server. La dashboard **non** è visibile su
internet: la vedono solo i tuoi dispositivi.

1. Vai su **tailscale.com**, premi **Get started** e accedi con Google o GitHub (gratis, nessuna carta).
2. Sul telefono installa l'app **Tailscale** (Play Store o App Store), accedi con **lo stesso account**
   e attiva l'interruttore.
3. Dal PC, apri **login.tailscale.com/admin/settings/keys** → **Generate auth key…**
   - lascia *Reusable* e *Ephemeral* **spenti**
   - premi **Generate key** e **copia** la chiave (inizia con `tskey-auth-`). Serve una sola volta,
     alla Parte C.

---

## Parte C — Oracle Cloud (15 minuti)

### C1. Iscrizione
1. Vai su **oracle.com/cloud/free** → **Start for free**.
2. Come *Home Region* scegli **Italy Northwest (Milan)** oppure **Germany Central (Frankfurt)**.
   Non si può cambiare in seguito.
3. Inserisci la carta: serve **solo a verificare la tua identità**. Può comparire un blocco temporaneo
   che sparisce in pochi giorni. Non funzionano le carte prepagate o virtuali.
4. **Non premere mai "Upgrade" o "Pay As You Go"**: finché resti sul piano gratuito non ti addebitano nulla.

### C2. Prepara lo script di avvio
1. Apri il file **`deploy/cloud-init.sh`** (nella cartella MemeTrader, o su GitHub) con il Blocco note.
2. Sostituisci `INCOLLA_QUI_LA_CHIAVE_TAILSCALE` con la chiave `tskey-auth-…` della Parte B.
3. Sostituisci `SCEGLI_UNA_PASSWORD_SOLO_LETTERE_E_NUMERI` con la password per la dashboard:
   **almeno 12 caratteri, solo lettere e numeri**. Le virgolette `"` restano.
4. Tieni il file aperto: ti serve tra poco.

### C3. Crea il server
1. Nella console Oracle: menu ☰ → **Compute** → **Instances** → **Create instance**.
2. *Name*: `memetrader`.
3. **Image and shape**:
   - *Image* → **Change image** → **Ubuntu** → **Canonical Ubuntu 24.04** → *Select image*.
   - *Shape* → **Change shape** → **Specialty and previous generation** → **VM.Standard.E2.1.Micro**
     (deve avere l'etichetta **Always Free-eligible**) → *Select shape*.
4. **Networking**: lascia tutto com'è (rete nuova, IP pubblico assegnato).
5. **Add SSH keys**: scegli *Generate a key pair for me* e premi **Save private key** (conservala, non
   condividerla). In pratica non ti servirà.
6. Apri **Show advanced options** → scheda **Management** → **Paste cloud-init script** → incolla
   **tutto** il contenuto di `cloud-init.sh` già modificato.
7. Controlla che compaia la scritta **Always Free-eligible**, poi premi **Create**.
8. Aspetta **10–15 minuti**: il server si installa da solo.

> Se Oracle dice che quella forma non è disponibile ("out of capacity"), riprova più tardi o
> scegli un altro *Availability domain* nella stessa pagina.

---

## Parte D — Apri la dashboard dal telefono

1. Sul telefono, apri l'app Tailscale e verifica che sia **attiva**: nella lista deve comparire
   un dispositivo chiamato **memetrader**.
2. Apri il browser e vai su **http://memetrader:8787**
3. Inserisci la password scelta. Fatto!
4. Consiglio: dal menu del browser scegli **"Aggiungi a schermata Home"**, così la apri come un'app.

**Se non funziona:**
- *memetrader non compare in Tailscale* → aspetta ancora 5 minuti. Se dopo 30 minuti non c'è,
  probabilmente la chiave Tailscale nello script era sbagliata o scaduta.
- *Compare ma la pagina non si apre* → prova con l'indirizzo IP mostrato nell'app Tailscale accanto a
  memetrader, per esempio `http://100.x.y.z:8787`.
- In entrambi i casi manda a Claude uno screenshot.

---

## Cosa succede da qui in poi
- Il bot gira sempre, anche con PC e telefono spenti.
- Se va in errore si riavvia dopo 10 secondi. Ogni 30 minuti un controllo verifica che la dashboard
  risponda.
- Ogni 30 minuti il server controlla GitHub. Se Claude ha pubblicato un miglioramento, lo scarica,
  verifica che si avvii e riavvia il bot. Se qualcosa non va, torna alla versione precedente.
- **Sempre e solo paper trading**: sul server non ci sono wallet, chiavi o soldi.
