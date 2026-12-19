# Job Agent: assistente locale per la ricerca di lavoro IT

Progetto personale in Python che filtra gli annunci di lavoro IT in base a **tempo di guida reale**,
**compatibilità con il mio profilo** (LLM Gemini / OpenRouter / Ollama, anche in catena di riserva) e preferenze, e si ferma sempre per la **conferma umana**
prima di qualsiasi invio. Gira in locale; nessun dato personale lascia il PC tranne il testo
(senza contatti) mandato all'LLM scelto.

> **Stato: Fasi 1-5 raffinate** (modelli, CRM, filtri, distanza, matching, discovery, documenti locali e form assistito su scheda attiva).
> Bot Telegram è in roadmap. La verifica reale degli ATS esterni resta assente.

## Pipeline

```mermaid
flowchart LR
    A[Greenhouse / Lever<br/>API pubbliche] --> B[SQLite<br/>DISCOVERED]
    B --> C{Duplicato?<br/>SQLite}
    C -- sì --> X1[Skip]
    C -- no --> D{Filtri a regole<br/>settore, contratto}
    D -- scartato --> X2[Registra: scartato]
    D -- ok --> E{Tempo di guida<br/>Nominatim + ORS/OSRM}
    E -- oltre limite --> X3[Registra: distanza]
    E -- ok --> F[Matching LLM<br/>Gemini / Ollama]
    F --> G[Aggiustamenti score<br/>PMI+, Big4-, senior-]
    G -- sotto soglia --> X4[Registra: score basso]
    G -- ok --> H[MATCHED]
```

`discover` importa gli annunci e li salva con stato `DISCOVERED`; la valutazione parte solo quando
viene invocato separatamente `evaluate-discovered`. I controlli sono ordinati per costo crescente:
routing e LLM partono solo per gli annunci che hanno superato i filtri gratuiti. Anche gli scarti
vengono salvati, così non si rivalutano.

## Scelte progettuali

- **Tempo di guida, non km.** Geocoding + routing; scarto immediato (senza chiamare il routing) se la
  distanza in linea d'aria rende impossibile restare nel limite. I tempi API sono *senza traffico*:
  per le zone congestionate (es. Milano) un moltiplicatore configurabile nel profilo.
- **Dedup a due livelli.** Per URL canonico (senza tracking) e per impronta azienda+titolo+città, che
  intercetta lo stesso annuncio su portali diversi.
- **Privacy verso l'LLM.** Email, telefono e link non vengono mai inclusi nel prompt.
  Il testo degli annunci è trattato come dato non fidato (difesa base da prompt injection).
- **Provider LLM in catena di riserva.** Interfaccia unica (`LLMClient`) con tre implementazioni e un `FallbackClient`: con `LLM_PROVIDERS=gemini,openrouter` si parte da Gemini e, se raggiunge il limite gratuito, si passa a OpenRouter (con cooldown, poi si riprova il primo). Ogni score registra quale modello l'ha prodotto, perche' modelli diversi non sono confrontabili. I test usano client simulati e un trasporto HTTP finto, quindi girano senza rete.
- **Geocoding robusto.** Nominatim con riserva Photon e cache su disco (anche dei 'non trovato', mai degli errori di rete); gli errori HTTP sono riportati in forma breve con il suggerimento giusto.
- **Fail-safe.** Se geocoding/routing falliscono la distanza risulta "non verificata" e l'annuncio
  non viene scartato in silenzio; se l'LLM fallisce non si salva nulla, così si può riprovare.
- **Filtri configurabili.** Settori esclusi (es. contabilità) come filtro duro sul titolo e come
  penalità sulla descrizione; Big4 penalizzate, PMI/startup premiate: tutto nel profilo, nessun
  valore hardcoded.
- **Human-in-the-loop** per design: l'invio automatico non è mai l'obiettivo.

## Setup

Richiede Python 3.11+.

```bash
python -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -r requirements-dev.txt

cp .env.example .env               # poi compila le chiavi (e metti la tua email in GEOCODER_USER_AGENT)
cp config/user_profile.example.json config/user_profile.json   # poi personalizzalo

python main.py doctor              # verifica la configurazione
```

Chiavi gratuite: [OpenRouter](https://openrouter.ai/keys) (modelli con ID `:free`; default),
[Google AI Studio](https://aistudio.google.com) (`LLM_PROVIDER=gemini`) e
[OpenRouteService](https://openrouteservice.org) (opzionale: senza chiave si usa OSRM pubblico).
In alternativa un modello locale con [Ollama](https://ollama.com) (`LLM_PROVIDER=ollama`).

Ordine consigliato della catena: `LLM_PROVIDERS=gemini,openrouter` (`python main.py doctor` mostra quali provider hanno le credenziali).

**Limiti dei modelli gratuiti OpenRouter** (verifica sulla documentazione ufficiale, cambiano):
20 richieste/minuto e 50/giorno, che salgono a 1.000/giorno dopo un acquisto una tantum di crediti.
Il client rispetta un intervallo minimo tra le chiamate, non ritenta mai un 429 e il batch si
interrompe al primo limite raggiunto, per non bruciare quota. Poiche' l'elenco dei modelli
gratuiti ruota, si possono indicare dei fallback in `OPENROUTER_FALLBACK_MODELS`.

## Uso

```bash
python main.py evaluate examples/sample_jobs.json            # valuta e salva nel CRM
python main.py evaluate examples/sample_jobs.json --dry-run  # valuta senza salvare
python main.py evaluate examples/sample_jobs.json --no-llm   # solo filtri + distanza
python main.py discover                                   # usa la rete per importare annunci
python main.py evaluate-discovered                        # valuta i DISCOVERED nel CRM
python main.py evaluate-discovered --limit 10 --dry-run   # anteprima senza aggiornare il CRM
python main.py list --status matched
python main.py stats
python main.py generate-documents examples/sample_jobs.json
python main.py generate-documents examples/sample_jobs.json --no-pdf
python main.py generate-documents examples/sample_jobs.json --dry-run
python main.py doctor                                        # include controllo MiKTeX/pdflatex
python main.py doctor --test-chrome                          # verifica anche il collegamento CDP
python main.py test-chrome                                   # prova Chrome già avviato
python main.py fill-form --dry-run                         # usa solo la scheda Chrome attiva, mai un URL da aprire
python main.py doctor --non-verificato                      # elenca le marcature # NON VERIFICATO
pytest                                                       # test
```

La risoluzione dei campi usa prima il profilo, poi una memoria approvata in `data/memoria_domande.json`, infine Ollama solo per scelte ambigue o bozze testuali. Campi sensibili come RAL, permessi, dati demografici e disabilità non vengono mai compilati automaticamente.

Un annuncio è un JSON con i campi di `models/job.py` (titolo, azienda, località, descrizione, ...);
vedi `examples/sample_jobs.json`.

### Collegamento Chrome/CDP

Avvia Chrome con il launcher locale `avvia_chrome.bat` (porta predefinita `9222` e profilo separato).
Non viene avviato automaticamente dai test né dal tool. Poi verifica senza navigare o inviare dati:

```bash
python main.py test-chrome
python main.py doctor --test-chrome
```

Se sono aperte più schede, il comando richiede esplicitamente il numero della scheda da usare. La
connessione non naviga, non apre URL passati da CLI, non clicca conferme/invii e non aggiunge credenziali.
Usa `fill-form` solo dopo aver aperto manualmente il form nella scheda scelta; configura l'endpoint
remoto con `CHROME_DEBUG_URL` nel `.env`.

Per ispezionare i campi visibili da codice, usare `modules.campi.estrai_campi(page)` o
`estrai_da_frame(frame)`: l'estrazione è sola lettura e restituisce dataclass `Campo` con un
Locator Playwright riutilizzabile, senza navigare, compilare o cliccare.

Per `discover`, configura nel `.env` almeno una delle seguenti variabili: `GREENHOUSE_BOARD_TOKENS`
e `LEVER_COMPANY_SLUGS` (elenchi separati da virgola). La discovery interroga solo le fonti
configurate e avviene esclusivamente lanciando quel comando. Gli annunci restano `DISCOVERED` finché
non si esegue `evaluate-discovered`; errori o limiti LLM lasciano gli annunci non valutati disponibili
per un nuovo tentativo.

## Struttura

```
config/      settings (.env) e profilo utente (JSON, validato con Pydantic)
models/      JobPosting, ApplicationState, FormFields, UserProfile
modules/     filters, distance_checker, llm_engine, greenhouse, lever, cv_generator, campi
database/    crm.py (SQLite: stato candidature + deduplicazione)
utils/       normalizzazione testo
tests/       pytest (nessuna chiamata di rete: provider simulati)
pipeline.py  orchestrazione   |   main.py  CLI (discover, evaluate-discovered, ...)
```

## Roadmap

- [x] Fase 1: modelli, CRM con dedup, configurazione
- [x] Fase 2: filtri, tempo di guida, matching LLM
- [x] Fase 3: discovery Greenhouse/Lever e valutazione differita dal CRM
  - [x] Connettori Greenhouse API pubblica e Lever API pubblica
- [x] Fase 4, substep documenti locali: CV LaTeX/PDF con MiKTeX e cover letter Markdown; solo fatti espliciti del profilo, nessuna fabbricazione
- [ ] Fase 4, approvazione Telegram
- [ ] Fase 5: apertura pagina con documenti pronti via Chrome remote debugging, form fill Greenhouse/Lever
  - [x] Estrazione sola lettura dei campi dalla Page e dagli iframe (tipi, etichette, opzioni, stato required)

## Limiti e verifica manuale

La verifica reale su ATS esterni non è implementata: questo progetto non contiene una catalogazione
verificata di selettori per LinkedIn, Indeed, Glassdoor o portali aziendali, e non garantisce che
estrazione/compilazione funzionino su un modulo reale.

**Checklist manuale prima dell'uso:**
- [ ] Avvia `avvia_chrome.bat`, apri manualmente il form e conferma che la scheda sia quella corretta.
- [ ] Esegui `python main.py fill-form --dry-run`; controlla il report senza modificare campi o CV.
- [ ] Verifica a mano ogni campo riconosciuto, soprattutto campi già valorizzati, select, iframe e upload.
- [ ] Controlla manualmente gli elementi sensibili e i consensi: nessuno viene compilato automaticamente.
- [ ] Ferma il processo prima dell'invio e completa la candidatura dal browser solo dopo la revisione umana.

**Non verificato:** navigazione reale, selettori LinkedIn/Indeed/Glassdoor, campi custom degli ATS,
comportamento CAPTCHA/2FA, caricamento reale di CV e invio finale. Il tool non implementa submit
automatico e non deve essere considerato pronto per candidature senza supervisione.

Per LinkedIn, Indeed e Glassdoor: rispettare attentamente i Termini di servizio e le policy anti-bot;
l'automazione può essere vietata o limitata. Questo progetto non aggira controlli, CAPTCHA o login.

## Note d'uso responsabile

Strumento personale con approvazione umana su ogni candidatura. L'automazione di LinkedIn, Indeed e
Glassdoor può violare i loro termini di servizio: per questo la discovery parte da fonti con
feed/API pubblici e non prevede invio di massa.

## Licenza

MIT
