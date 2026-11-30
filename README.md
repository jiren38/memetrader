# MemeTrader: analisi e paper trading autonomo di meme coin (Solana / pump.fun)

> **SOLO SIMULAZIONE.** Il progetto non contiene codice capace di firmare o inviare transazioni,
> non legge chiavi private né seed phrase e non ha dipendenze per wallet. Se nella configurazione o
> nelle variabili d'ambiente compaiono campi tipo `private_key`, `seed_phrase` o `mnemonic`, si rifiuta di partire.
> La modalità paper trading non è disattivabile dall'interfaccia.

## Avvio rapido (Windows, macOS, Linux)

Requisiti: **Python 3.10 o superiore** (su Windows: python.org, spunta "Add Python to PATH").
Nessun pacchetto da installare: usa solo la libreria standard.

```
cd memetrader
python -m memetrader run
```
Apri **http://127.0.0.1:8787** nel browser. Su Windows puoi fare doppio clic su `avvia.bat`.

### Verifica concreta (i 7 punti richiesti)
```
python -m memetrader verify --minutes 60
```
Il sistema gira per 60 minuti con dati reali, poi scrive `data/verifica_AAAAMMGG_HHMM.md` con ✅/❌ per:
dati ricevuti, nuovi token individuati (con link Solscan verificabili), analisi automatiche, decisioni,
operazioni simulate, aggiornamento del portafoglio, registrazione nel database.
Un ❌ al punto 5 può essere legittimo se in quel periodo nessun token ha superato tutti i criteri:
in quel caso ripeti con un periodo più lungo.

Altri comandi:
- `python -m memetrader report`: statistiche su operazioni, capacità predittiva degli indicatori, escursioni dopo i segnali
- `python -m memetrader backtest`: walk-forward sugli eventi registrati (vedi sotto)
- `python -m memetrader replay data/events`: rigioca gli eventi registrati
- `python -m pytest tests`: test automatici (serve `pip install pytest`)

### Sul server gratuito, con dashboard sul telefono
Vedi **[GUIDA_SERVER.md](GUIDA_SERVER.md)**: Oracle Cloud Always Free + Tailscale. Il bot gira 24 ore su 24,
si riavvia da solo e si aggiorna da solo da GitHub. La dashboard è protetta da password e visibile solo dai tuoi
dispositivi.

## Architettura (7 livelli)

| Livello | Cosa fa | Dove |
|---|---|---|
| 1 Discovery | Log on-chain del programma pump.fun via `logsSubscribe` (creazioni, **ogni** trade con riserve aggiornate, completamento curva) + stream gratuito "nuovi token" di PumpPortal come fonte ridondante | `sources/streams.py`, `sources/pump_decoder.py` |
| 2 Rapid filter | Scarta subito: lanci con bundle, dump del creatore, token troppo vecchi. Mette "in osservazione" quelli ancora troppo giovani | `analysis/scoring.py` |
| 3 Deep analysis | Verifica on-chain del mint (mint/freeze authority, estensioni Token-2022 pericolose), RugCheck, DexScreener, metadati. Punteggio 0-100 con spiegazione | `sources/rest.py`, `analysis/scoring.py` |
| 4 Decision | Strategie a regole esplicite (`early_momentum`, `volume_acceleration` attive; `breakout` in shadow) + gestore del rischio | `strategies/rules.py`, `trading/paper.py` |
| 5 Paper execution | Simulazione realistica sulle riserve reali della curva | `trading/paper.py`, `engine.py` |
| 6 Position monitoring | Stop loss, breakeven, trailing stop, prese di profitto parziali, uscite di emergenza (creatore che vende, pressione di vendita, vicinanza alla migrazione), uscite temporali | `trading/paper.py` |
| 7 Learning (base) | Ogni token analizzato e ogni segnale vengono registrati con il risultato a +1/5/15/30 min: misura del potere predittivo di ogni indicatore contro una baseline | `learning/` |

Tutti gli eventi grezzi vengono salvati in `data/events/*.jsonl.gz` per backtest e walk-forward futuri.
Database storico: `data/memetrader.db` (SQLite: token, decisioni, esecuzioni, operazioni, osservazioni, equity, changelog).

### Perché i log on-chain e non le API di trading
Ogni `TradeEvent` di pump.fun contiene le riserve virtuali e reali **dopo** il trade: lo stato della curva
è quindi esatto e verificabile, senza polling. Seguendo i trade dalla creazione si ricostruiscono anche i saldi
di ogni wallet (concentrazione, quota del creatore, acquisti nello stesso slot del lancio).
Lo stream dei trade di PumpPortal oggi è a pagamento e richiede un wallet collegato e finanziato:
è stato escluso per rispettare il vincolo "nessun wallet".

## Come il bot impara da solo

1. **Misura tutto.** Ogni token analizzato e ogni segnale (anche delle strategie in prova) vengono registrati con
   il rendimento a 1, 5, 15 e 30 minuti e con il massimo rialzo e ribasso.
2. **Modello appreso dai dati** (`learning/model.py`). Ogni 6 ore una regressione logistica viene addestrata sul
   passato e verificata sul periodo più recente, che il modello non ha mai visto. Viene **accettata solo se** i token
   che indica rendono, fuori campione, più della media e più dei costi. Altrimenti viene scartata e il motivo
   viene registrato. La strategia `data_model` usa il modello attivo.
3. **Promozione e retrocessione automatiche** (`learning/promotion.py`). Una strategia in prova (shadow) passa a
   live solo con almeno 120 segnali misurati, rendimento netto positivo, t ≥ 2 e risultati migliori della
   **baseline casuale**. Una strategia live torna in prova se le sue operazioni perdono in modo significativo o se
   fa peggio della baseline. Ogni modifica finisce nello storico con la motivazione (dashboard → AI Analysis).
4. **Backtest walk-forward** (`python -m memetrader backtest`). Rigioca le ore di mercato registrate con una
   griglia di parametri: sceglie i migliori su un blocco di tempo e li misura sul blocco successivo.
   Il verdetto confronta il guadagno medio per operazione con la baseline casuale.
5. **Anti-truffa che migliora col tempo.** Storico dei creatori (chi ha già fatto rug viene scartato), gruppi
   di wallet che comprano sempre insieme, quota di wallet nuovi tra i primi compratori.

Il bot registra anche una "fotografia" di ogni token con un minimo di attività (non solo di quelli che compra),
e salva nel database smart wallet, coppie di wallet coordinati e storico dei creatori: anche sessioni brevi
(es. 2 ore al giorno) si sommano. Servono comunque alcune decine di ore di raccolta complessive prima del primo
modello accettabile. Un modello scartato non è un errore:
significa che i dati non mostrano (ancora) un vantaggio, ed è esattamente quello che il sistema deve dire.

## Realismo della simulazione
- Prezzo eseguito calcolato con la formula a prodotto costante sulle riserve **al momento dell'esecuzione**,
  dopo una latenza casuale (default 0,4–1,8 s), non sul prezzo visto alla decisione.
- Fee della curva 1,25% (0,95% protocollo + 0,30% creatore), fee di rete (base + priority), affitto dell'account token.
- Impatto dell'ordine; ingresso rifiutato se l'impatto stimato supera il 2,5%.
- Transazioni fallite (5% base, di più in congestione) e fallimento per slippage oltre la tolleranza:
  in entrambi i casi la fee di rete si paga comunque. Le vendite fallite vengono ritentate.
- Una vendita non può incassare più SOL reali di quelli presenti nella curva.
- Valore delle posizioni = quanto incasseresti vendendo **tutto adesso** (non il prezzo teorico).
- Nessun nuovo ingresso se lo stream on-chain tace da più di 20 s o se il prezzo SOL/USD è vecchio.

**Approssimazioni dichiarate**
- Il tuo acquisto virtuale non modifica le riserve reali. Per le vendite questo è prudente: incassi un po' meno di quanto otterresti nella realtà.
- Se un token migra a PumpSwap mentre è in portafoglio, l'uscita è stimata all'ultimo prezzo della curva −5% e marcata "approssimata".
- I trasferimenti diretti tra wallet (non trade) non sono visibili: la concentrazione è ricostruita dai soli trade.
- Dopo una riconnessione possono mancare eventi: le riserve si riallineano al trade successivo, mentre i conteggi possono risultare incompleti (il token viene marcato).

## Gestione del capitale (default, modificabili da Impostazioni)
1.000 $ virtuali convertiti in SOL all'avvio · 2,5% per posizione (max 4%) · max 8 posizioni ·
35% di riserva mai investita · −8% di perdita giornaliera = stop ingressi fino al giorno dopo ·
−30% di drawdown = stop ingressi fino a reset manuale · 5 perdite consecutive = pausa di 30 min e taglie dimezzate.
Il rendimento principale è misurato **in SOL**, così le oscillazioni di SOL/USD non si confondono con la bravura della strategia.

## Stato onesto delle funzionalità

| Funzionalità | Stato |
|---|---|
| Stream on-chain, decodifica eventi pump.fun, riconnessione | ✅ implementato; testato con server WS locale e vettori RFC. **Da verificare dal vivo con `verify`** |
| Discovery ridondante PumpPortal (gratuito) | ✅ implementato, da verificare dal vivo |
| Filtro rapido, punteggio 0-100, veti critici, spiegazioni | ✅ implementato e testato |
| Verifica on-chain del mint, RugCheck, DexScreener, metadati | ✅ implementato; formato delle risposte da confermare dal vivo |
| Paper execution realistica, portafoglio, rischio, uscite dinamiche | ✅ implementato e testato (contabilità verificata al centesimo) |
| Dashboard (7 sezioni + impostazioni) | ✅ collegata al motore, verificata nel browser |
| Registrazione eventi e replay | ✅ base per backtest |
| Registro "smart wallet" | ✅ si popola dopo alcune ore di osservazione |
| Modello appreso dai dati con validazione fuori campione | ✅ implementato e testato (accetta segnali veri, scarta dati casuali); serve 1–2 giorni di dati reali |
| Promozione/retrocessione automatica delle strategie vs baseline casuale | ✅ implementato e testato |
| Backtest walk-forward con griglia di parametri | ✅ implementato e testato |
| Storico creatori, wallet coordinati, wallet nuovi | ✅ implementato e testato; migliora con le ore di osservazione |
| Pool PumpSwap/Raydium dopo la graduation | ❌ non nell'MVP (le strategie escono prima del 92% della curva) |
| Bubblemaps, Birdeye, sentiment X/Telegram | ❌ non nell'MVP (API a pagamento o chiave necessaria) |
| Grafo dei finanziamenti tra wallet (chi ha mandato SOL a chi) | ❌ non implementato (richiede molte chiamate RPC) |

## Fonti dati e limiti
- **RPC Solana** (default: endpoint pubblico gratuito `api.mainnet-beta.solana.com`). Il flusso dei log di pump.fun
  è molto pesante: l'endpoint pubblico può limitarlo o chiudere la connessione. Se nella sezione **Sistema**
  vedi molte riconnessioni o "nessun dato", imposta in `config.json` un RPC dedicato (`solana_ws_url`,
  `solana_http_url`). Attenzione: alcuni provider fanno pagare il traffico WebSocket a volume, quindi i piani
  gratuiti possono esaurirsi in fretta con questo flusso. Controlla i consumi.
- **DexScreener** (prezzo SOL, profilo/boost), **CoinGecko** (prezzo SOL di riserva), **RugCheck** (summary), metadati IPFS: tutte API pubbliche in sola lettura, con limiti di frequenza.

## Una nota importante
Questo strumento serve a **misurare** se esiste un vantaggio statistico, non lo garantisce.
Il trading reale di meme coin aggiunge rischi che nessuna simulazione cattura del tutto (bot più veloci,
MEV/sandwich, latenze peggiori, token che smettono di essere vendibili). Prima di trarre conclusioni servono
centinaia di operazioni e la conferma fuori campione: la sezione AI Analysis lo segnala quando il campione è insufficiente.
