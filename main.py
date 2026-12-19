"""CLI del job agent.

Comandi:
  python main.py doctor                      verifica configurazione
  python main.py evaluate examples/x.json    valuta uno o piu' annunci (file JSON)
  python main.py discover                    importa annunci da Greenhouse e Lever
  python main.py evaluate-discovered         valuta annunci trovati e salvati nel CRM
  python main.py list [--status matched]     elenca gli annunci nel CRM
  python main.py stats                       conteggio per stato
"""
from __future__ import annotations

import argparse
import asyncio
import ctypes
import json
import logging
import os
import platform
import shutil
import socket
import subprocess
import sys
import tempfile
from pathlib import Path

from pydantic import ValidationError

from config.settings import get_settings
from database.crm import CRM
from models.application import STATUS_LABELS_IT, ApplicationStatus
from models.job import JobPosting
from models.profile import UserProfile
from modules.distance_checker import build_distance_checker
from modules.greenhouse import GreenhouseError, scarica_annunci_greenhouse
from modules.lever import LeverError, scarica_annunci_lever
from modules.llm_engine import LLMEngine, LLMRateLimitError, _build_single, build_llm_client
from modules.cv_generator import PDFLatexError, generate_documents, detect_pdflatex
from pipeline import EvaluationResult, Outcome, Pipeline
from browser import (
    ChromeBrowserError,
    connetti,
    scheda_attiva,
)

ICONS = {
    Outcome.MATCHED: "[OK]", Outcome.DUPLICATE: "[==]", Outcome.NOT_SCORED: "[--]",
    Outcome.ERROR: "[!!]",
}


def load_jobs(path: Path) -> list[JobPosting]:
    data = json.loads(path.read_text(encoding="utf-8"))
    items = data if isinstance(data, list) else [data]
    return [JobPosting.model_validate(item) for item in items]


def print_result(r: EvaluationResult) -> None:
    print(f"\n{ICONS.get(r.outcome, '[XX]')} {r.title} @ {r.company}  ->  {r.outcome.value}")
    if r.distance:
        d = r.distance
        print(f"    Distanza : {d.status.value} - {d.detail}")
    if r.match:
        m = r.match
        via = f" via {m.llm_provider}" if m.llm_provider else ""
        print(f"    Score LLM: {m.score} ({m.role_category}, {m.seniority_fit}){via}")
        if m.matched_skills:
            print(f"    Match    : {', '.join(m.matched_skills)}")
        if m.missing_skills:
            print(f"    Mancano  : {', '.join(m.missing_skills)}")
    for a in r.adjustments:
        print(f"    {a.delta:+d}  {a.reason}")
    if r.final_score is not None:
        print(f"    SCORE FINALE: {r.final_score}/100")
    for reason in r.reasons:
        print(f"    - {reason}")


async def cmd_evaluate(args: argparse.Namespace) -> int:
    settings = get_settings()
    profile = UserProfile.load(settings.profile_path)
    crm = CRM(settings.db_path)
    llm = None if args.no_llm else LLMEngine(build_llm_client(settings))
    pipe = Pipeline(profile, crm, build_distance_checker(profile, settings), llm,
                    min_score=args.min_score or settings.min_match_score)
    for job in load_jobs(Path(args.file)):
        try:
            print_result(await pipe.evaluate(job, persist=not args.dry_run))
        except LLMRateLimitError as exc:
            print(f"\n[STOP] {exc}\nBatch interrotto: gli annunci gia' valutati sono salvati, "
                  f"rilancia piu' tardi per gli altri.")
            return 2
    return 0


async def cmd_discover(_: argparse.Namespace) -> int:
    settings = get_settings()
    if not settings.greenhouse_tokens and not settings.lever_slugs:
        print("Errore: configura GREENHOUSE_BOARD_TOKENS e/o LEVER_COMPANY_SLUGS nel file .env.")
        return 2

    jobs: list[JobPosting] = []
    errors = 0
    if settings.greenhouse_tokens:
        try:
            jobs.extend(await scarica_annunci_greenhouse(settings.greenhouse_tokens))
        except GreenhouseError as exc:
            print(f"Errore discovery Greenhouse: {exc}")
            errors += 1
    if settings.lever_slugs:
        try:
            jobs.extend(await scarica_annunci_lever(settings.lever_slugs))
        except LeverError as exc:
            print(f"Errore discovery Lever: {exc}")
            errors += 1

    crm = CRM(settings.db_path)
    saved = sum(crm.add_job(job, ApplicationStatus.DISCOVERED) for job in jobs)
    print(
        f"Discovery completata: {len(jobs)} annunci ricevuti, {saved} nuovi, "
        f"{len(jobs) - saved} duplicati."
    )
    return 2 if errors else 0


async def cmd_evaluate_discovered(args: argparse.Namespace) -> int:
    settings = get_settings()
    profile = UserProfile.load(settings.profile_path)
    crm = CRM(settings.db_path)
    llm = None if args.no_llm else LLMEngine(build_llm_client(settings))
    pipe = Pipeline(profile, crm, build_distance_checker(profile, settings), llm,
                    min_score=args.min_score or settings.min_match_score)
    rows = crm.list_by_status(ApplicationStatus.DISCOVERED, args.limit)
    if not rows:
        print("Nessun annuncio trovato in stato DISCOVERED.")
        return 0

    exit_code = 0
    for row in rows:
        try:
            job = JobPosting.model_validate_json(row["job_json"])
        except ValidationError as exc:
            print(f"Errore: annuncio {row['job_id']} non valido nel CRM ({exc}).")
            exit_code = 2
            continue
        try:
            result = await pipe.evaluate(
                job, persist=not args.dry_run, reevaluate_discovered=True
            )
            print_result(result)
        except LLMRateLimitError as exc:
            print(f"\n[STOP] Limite LLM raggiunto: {exc}\n"
                  "Batch interrotto: gli annunci non valutati restano in DISCOVERED.")
            return 2
    return exit_code


def cmd_list(args: argparse.Namespace) -> int:
    crm = CRM(get_settings().db_path)
    status = ApplicationStatus(args.status) if args.status else None
    for row in crm.list_by_status(status, args.limit):
        label = STATUS_LABELS_IT[ApplicationStatus(row["status"])]
        score = f"{row['match_score']:.0f}" if row["match_score"] is not None else "-"
        mins = f"{row['drive_minutes']:.0f}min" if row["drive_minutes"] is not None else "-"
        print(f"{label:<24} score {score:>3}  {mins:>6}  {row['title']} @ {row['company']}")
    return 0


def cmd_stats(_: argparse.Namespace) -> int:
    stats = CRM(get_settings().db_path).stats()
    if not stats:
        print("CRM vuoto.")
    for status, n in sorted(stats.items()):
        print(f"{STATUS_LABELS_IT[ApplicationStatus(status)]:<24} {n}")
    return 0


def rileva_python() -> tuple[bool, str]:
    versione = sys.version.split()[0]
    adeguato = sys.version_info >= (3, 11)
    if adeguato:
        return True, f"OK  Python {versione}"
    return False, f"ERRORE Python {versione}: servono Python 3.11+"


def rileva_virtualenv() -> tuple[bool, str]:
    attivo = getattr(sys, "base_prefix", sys.prefix) != sys.prefix
    if attivo:
        return True, f"OK  Virtualenv: {sys.prefix}"
    return False, "ATTENZIONE Virtualenv non rilevato"


def rileva_ram_gb() -> tuple[bool, str]:
    if platform.system() != "Windows":
        return True, "INFO RAM: rilevazione Windows non applicabile"
    try:
        class MEMORYSTATUSEX(ctypes.Structure):
            _fields_ = [
                ("dwLength", ctypes.c_ulong),
                ("dwMemoryLoad", ctypes.c_ulong),
                ("ullTotalPhys", ctypes.c_ulonglong),
                ("ullAvailPhys", ctypes.c_ulonglong),
                ("ullTotalPageFile", ctypes.c_ulonglong),
                ("ullAvailPageFile", ctypes.c_ulonglong),
                ("ullTotalVirtual", ctypes.c_ulonglong),
                ("ullAvailVirtual", ctypes.c_ulonglong),
                ("sullAvailExtendedVirtual", ctypes.c_ulonglong),
            ]

        stato = MEMORYSTATUSEX()
        stato.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
        if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stato)):
            raise OSError("GlobalMemoryStatusEx ha restituito 0")
        totale = stato.ullTotalPhys / (1024 ** 3)
        disponibile = stato.ullAvailPhys / (1024 ** 3)
        return True, f"OK  RAM: {disponibile:.1f} GB disponibili / {totale:.1f} GB totali"
    except Exception as exc:
        return False, f"ATTENZIONE RAM non rilevata: {type(exc).__name__}"


def rileva_ollama() -> tuple[bool, str]:
    eseguibile = shutil.which("ollama")
    if not eseguibile:
        return False, "ATTENZIONE Ollama non trovato nel PATH"
    try:
        risultato = subprocess.run(
            [eseguibile, "--version"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        output = (risultato.stdout or risultato.stderr).strip()
        if risultato.returncode == 0:
            return True, f"OK  Ollama: {output or eseguibile}"
        return False, f"ATTENZIONE Ollama presente ma --version ha esito {risultato.returncode}"
    except (OSError, subprocess.SubprocessError):
        return False, "ATTENZIONE Ollama presente ma la versione non può essere letta"


def rileva_chrome() -> tuple[bool, str]:
    candidati = []
    percorso = shutil.which("chrome") or shutil.which("chrome.exe")
    if percorso:
        candidati.append(Path(percorso))
    if platform.system() == "Windows":
        local_app = os.environ.get("LOCALAPPDATA", "")
        program_files = os.environ.get("PROGRAMFILES", "")
        program_files_x86 = os.environ.get("PROGRAMFILES(X86)", "")
        for base in (local_app, program_files, program_files_x86):
            if base:
                candidati.append(Path(base) / "Google" / "Chrome" / "Application" / "chrome.exe")

    visto = set()
    for eseguibile in candidati:
        try:
            chiave = str(eseguibile.resolve())
        except OSError:
            chiave = str(eseguibile)
        if chiave in visto:
            continue
        visto.add(chiave)
        if not eseguibile.is_file():
            continue
        try:
            risultato = subprocess.run(
                [str(eseguibile), "--version"],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            output = (risultato.stdout or risultato.stderr).strip()
            dettaglio = output or eseguibile.name
            return True, f"OK  Chrome: {dettaglio}"
        except (OSError, subprocess.SubprocessError):
            return True, f"OK  Chrome: {eseguibile} (versione non disponibile)"
    return False, "ATTENZIONE Chrome non trovato"


def rileva_pdflatex() -> tuple[bool, str]:
    """Rileva pdflatex o MiKTeX; nessuna chiamata di rete."""
    eseguibile = detect_pdflatex()
    if not eseguibile:
        return False, "ATTENZIONE pdflatex/MiKTeX non trovato nel PATH"
    try:
        risultato = subprocess.run(
            [eseguibile, "--version"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        output = (risultato.stdout or risultato.stderr).strip()
        if risultato.returncode == 0:
            prima_riga = output.splitlines()[0] if output else eseguibile
            return True, f"OK  MiKTeX/pdflatex: {prima_riga}"
        return True, f"OK  pdflatex presente: {eseguibile} (versione non disponibile)"
    except (OSError, subprocess.SubprocessError):
        return True, f"OK  pdflatex presente: {eseguibile} (versione non disponibile)"


def verifica_porta_chrome(porta: int) -> tuple[bool, str]:
    try:
        with socket.create_connection(("127.0.0.1", porta), timeout=0.25):
            return True, f"OK  Porta Chrome {porta}: in ascolto"
    except OSError:
        return False, f"ATTENZIONE Porta Chrome {porta}: nessun servizio in ascolto"


def verifica_cartella_scrivibile(percorso: Path) -> tuple[bool, str]:
    try:
        percorso.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=percorso.parent, prefix=".doctor-", delete=True):
            pass
        return True, f"OK  Percorso scrivibile: {percorso.parent}"
    except OSError as exc:
        return False, f"ERRORE Percorso non scrivibile: {percorso.parent} ({exc})"


def lista_non_verificato(root: Path | None = None) -> list[tuple[Path, int, str]]:
    """Elenca tutte le righe sorgente marcate # NON VERIFICATO, senza I/O di rete."""
    base = (root or Path(__file__).resolve().parent)
    esiti: list[tuple[Path, int, str]] = []
    esclusi = {".git", ".venv", "venv", "__pycache__", ".pytest_cache", "output", "node_modules"}
    for percorso in base.rglob("*"):
        if not percorso.is_file() or any(part in esclusi for part in percorso.parts):
            continue
        if percorso.suffix.lower() not in {".py", ".js", ".ts", ".md", ".json", ".yml", ".yaml", ".html"}:
            continue
        try:
            with percorso.open("r", encoding="utf-8", errors="ignore") as handle:
                for numero, riga in enumerate(handle, start=1):
                    if "# NON VERIFICATO" in riga:
                        esiti.append((percorso.relative_to(base), numero, riga.strip()))
        except OSError:
            continue
    return esiti


def rileva_prerequisiti_form() -> list[tuple[bool, str]]:
    """Controlli offline per Playwright/CDP e form filling."""
    esiti: list[tuple[bool, str]] = []
    try:
        import playwright.sync_api  # noqa: F401
        esiti.append((True, "Playwright Python installato"))
    except Exception:
        esiti.append((False, "Playwright Python non importabile"))
    try:
        from modules.campi import estrai_campi  # noqa: F401
        esiti.append((True, "Estrattore campi disponibile"))
    except Exception:
        esiti.append((False, "Estrattore campi non disponibile"))
    chrome_ok, chrome_msg = rileva_chrome()
    esiti.append((chrome_ok, "Chrome: " + chrome_msg.replace("OK  ", "").replace("ATTENZIONE ", "")))
    return esiti


def cmd_generate_documents(args: argparse.Namespace) -> int:
    settings = get_settings()
    try:
        profile = UserProfile.load(settings.profile_path)
        jobs = load_jobs(Path(args.file))
    except (FileNotFoundError, ValidationError, json.JSONDecodeError, OSError) as exc:
        print(f"Errore generazione documenti: {exc}")
        return 2

    output_dir = settings.profile_path.resolve().parent.parent / "output"
    exit_code = 0
    for job in jobs:
        try:
            metadata = generate_documents(
                profile,
                job,
                output_dir,
                create_pdf=not args.no_pdf,
                dry_run=args.dry_run,
            )
        except PDFLatexError as exc:
            print(f"Errore PDF per {job.title} @ {job.company}: {exc}")
            exit_code = 2
            continue
        if args.dry_run:
            print(f"[DRY-RUN] CV e cover letter per {job.title} @ {job.company}: nessun file scritto")
            continue
        print(f"Documenti generati: {job.title} @ {job.company}")
        if metadata["cv_pdf_path"]:
            print(f"  PDF: {metadata['cv_pdf_path']}")
        print(f"  Cover letter: {metadata['cover_letter_md_path']}")
        print(f"  LaTeX: {metadata['cv_tex_path']}")
        print(f"  Metadata: {output_dir / 'ultimo_cv.json'}")
    return exit_code


def cmd_test_chrome(_: argparse.Namespace) -> int:
    """Verifica solo la connessione CDP a Chrome già avviato dall'utente."""
    settings = get_settings()
    pw = browser_handle = None
    try:
        pw, browser_handle = connetti(settings)
        page = scheda_attiva(browser_handle)
        print(f"[OK] Chrome CDP collegato: {settings.chrome_debug_url}")
        print(f"Scheda attiva: {page.title() or '(senza titolo)'} — {page.url}")
        return 0
    except ChromeBrowserError as exc:
        print(f"[ERRORE] {exc}")
        return 1
    except Exception as exc:
        print(f"[ERRORE] Connessione Chrome fallita: {exc}")
        return 1
    finally:
        if browser_handle is not None:
            try:
                browser_handle.close()
            except Exception:
                pass
        if pw is not None:
            try:
                pw.stop()
            except Exception:
                pass


def cmd_doctor(args: argparse.Namespace) -> int:
    s, ok = get_settings(), True

    print("Ambiente     :")
    print(f"  Sistema  : {platform.system()} {platform.release()} ({platform.machine()})")

    python_ok, messaggio_python = rileva_python()
    print(f"  {messaggio_python}")
    if not python_ok:
        ok = False

    virtualenv_ok, messaggio_virtualenv = rileva_virtualenv()
    print(f"  {messaggio_virtualenv}")

    _, messaggio_ram = rileva_ram_gb()
    print(f"  {messaggio_ram}")

    print(f"Profilo      : {s.profile_path}")
    try:
        p = UserProfile.load(s.profile_path)
        print(f"  OK  {p.personal.full_name}, casa: {p.home.label}, max {p.driving.max_minutes} min")
    except Exception as exc:  # noqa: BLE001 - e' un comando diagnostico
        print(f"  ERRORE: {exc}")
        ok = False

    ua = s.geocoder_user_agent
    if "LA_TUA_EMAIL" in ua or "example.com" in ua or "tua-email" in ua or "@" not in ua:
        print("Geocoding    : ATTENZIONE GEOCODER_USER_AGENT senza contatto reale: Nominatim")
        print("               puo' rispondere 403. Metti la tua email nel .env")
        ok = False
    else:
        print("Geocoding    : OK")

    print(f"Routing      : {s.effective_routing_provider}"
          + ("" if s.effective_routing_provider == "osrm" or s.ors_api_key else "  (manca ORS_API_KEY!)"))

    chain = s.provider_chain
    print(f"LLM          : {' -> '.join(chain)}")
    usable = 0
    for name in chain:
        try:
            _build_single(name, s)
            print(f"  OK  {name}")
            usable += 1
        except ValueError as exc:
            print(f"  --  {name}: {exc}")
    if usable == 0:
        print("  ERRORE: nessun provider utilizzabile (usa --no-llm per provare senza)")
        ok = False

    _, messaggio_ollama = rileva_ollama()
    print(f"Ollama       : {messaggio_ollama}")

    _, messaggio_chrome = rileva_chrome()
    print(f"Chrome       : {messaggio_chrome}")

    _, messaggio_pdflatex = rileva_pdflatex()
    print(f"MiKTeX/PDFLaTeX: {messaggio_pdflatex}")

    try:
        porta = int(s.chrome_debug_url.rsplit(":", 1)[-1].rstrip("/"))
    except (TypeError, ValueError):
        porta = 9222
        print("  ATTENZIONE URL Chrome non valido, controllo la porta predefinita 9222")
    _, messaggio_porta = verifica_porta_chrome(porta)
    print(f"  {messaggio_porta}")

    print("Prerequisiti form:")
    prerequisiti = rileva_prerequisiti_form()
    for prereq_ok, messaggio in prerequisiti:
        print(f"  {'OK' if prereq_ok else 'ATTENZIONE'}  {messaggio}")

    marker = lista_non_verificato()
    print(f"NON VERIFICATO : {len(marker)} sorgente/i con marcatura")
    if getattr(args, "non_verificato", False) or getattr(args, "check_non_verificato", False):
        if marker:
            for percorso, numero, riga in marker:
                print(f"  {percorso}:{numero}: {riga}")
        else:
            print("  Nessuna riga marcata # NON VERIFICATO")

    if getattr(args, "test_chrome", False):
        print("Chrome CDP   :")
        pw = browser_handle = None
        try:
            pw, browser_handle = connetti(s)
            page = scheda_attiva(browser_handle)
            print(f"  OK  Collegato a {s.chrome_debug_url}: {page.title() or '(senza titolo)'} — {page.url}")
        except ChromeBrowserError as exc:
            print(f"  ERRORE: {exc}")
            ok = False
        except Exception as exc:
            print(f"  ERRORE: Connessione Chrome fallita: {exc}")
            ok = False
        finally:
            if browser_handle is not None:
                try:
                    browser_handle.close()
                except Exception:
                    pass
            if pw is not None:
                try:
                    pw.stop()
                except Exception:
                    pass

    print(f"Database     : {s.db_path}")
    db_ok, messaggio_db = verifica_cartella_scrivibile(s.db_path)
    print(f"  {messaggio_db}")
    if not db_ok:
        ok = False

    return 0 if ok else 1


def cmd_fill_form(args: argparse.Namespace) -> int:
    """Compila solo la scheda utente già selezionata; non naviga mai."""
    try:
        from form_filler import FormFiller
        from models.profile import UserProfile
        from modules.risposte import RisolutoreRisposte
    except Exception as exc:
        print(f"Errore dipendenze Playwright: {exc}")
        return 1
    settings = get_settings()
    try:
        profile = UserProfile.load(settings.profile_path)
    except Exception as exc:
        print(f"Errore profilo: {exc}")
        return 1

    pw = browser_handle = None
    try:
        pw, browser_handle = connetti(settings)
        page = scheda_attiva(browser_handle)
        resolver = RisolutoreRisposte(profile)
        result = FormFiller(
            page,
            profile=profile,
            risolutore=resolver,
            dry_run=getattr(args, "dry_run", False),
            file_cv=getattr(args, "file_cv", "AUTO"),
            azienda=getattr(args, "azienda", "portale"),
            automatico=getattr(args, "automatico", False),
        ).esegui_ciclo()
    except ChromeBrowserError as exc:
        print(f"Errore Chrome/CDP: {exc}")
        return 1
    except Exception as exc:
        print(f"Errore compilazione form: {exc}")
        return 1
    finally:
        if browser_handle is not None:
            try:
                browser_handle.close()
            except Exception:
                pass
        if pw is not None:
            try:
                pw.stop()
            except Exception:
                pass

    print(f"Report: {result.get('report')}")
    print("Ciclo terminato; nessun invio finale è stato eseguito.")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Job agent")
    sub = parser.add_subparsers(dest="command", required=True)

    ev = sub.add_parser("evaluate", help="valuta annunci da file JSON")
    ev.add_argument("file")
    ev.add_argument("--no-llm", action="store_true", help="salta il matching (nulla viene salvato)")
    ev.add_argument("--dry-run", action="store_true", help="non scrive nel CRM")
    ev.add_argument("--min-score", type=int, default=None)

    sub.add_parser("discover", help="importa annunci da Greenhouse e Lever (usa la rete)")

    evd = sub.add_parser(
        "evaluate-discovered", help="valuta gli annunci DISCOVERED presenti nel CRM"
    )
    evd.add_argument("--limit", type=int, default=50)
    evd.add_argument("--no-llm", action="store_true", help="salta il matching (non aggiorna lo stato)")
    evd.add_argument("--dry-run", action="store_true", help="non aggiorna il CRM")
    evd.add_argument("--min-score", type=int, default=None)

    ls = sub.add_parser("list", help="elenca annunci nel CRM")
    ls.add_argument("--status", choices=[s.value for s in ApplicationStatus])
    ls.add_argument("--limit", type=int, default=30)

    sub.add_parser("stats", help="conteggio per stato")

    gd = sub.add_parser("generate-documents", help="genera CV PDF e cover letter Markdown")
    gd.add_argument("file", help="JSON JobPosting singolo o lista")
    gd.add_argument("--dry-run", action="store_true", help="mostra cosa verrebbe generato senza scrivere")
    gd.add_argument("--no-pdf", action="store_true", help="genera solo .tex e .md")

    doctor = sub.add_parser("doctor", help="verifica la configurazione")
    doctor.add_argument("--test-chrome", action="store_true", help="prova anche la connessione CDP a Chrome")
    doctor.add_argument("--non-verificato", "--check-non-verificato", dest="non_verificato", action="store_true",
                        help="elenca tutte le righe sorgente marcate # NON VERIFICATO")

    sub.add_parser("test-chrome", help="collega Playwright a Chrome già avviato")

    fill = sub.add_parser("fill-form", help="compila la scheda attiva in modo sicuro (mai l'invio finale)")
    fill.add_argument("--dry-run", action="store_true", help="non compilare, non caricare CV, non avanzare")
    fill.add_argument("--automatico", action="store_true", help="permette solo l'avanzamento su passi classificati AVANTI")
    fill.add_argument("--azienda", default="portale")
    fill.add_argument("--file-cv", default="AUTO", help="AUTO usa output/ultimo_cv.json; altrimenti nessun upload")

    args = parser.parse_args()
    logging.basicConfig(level=get_settings().log_level, format="%(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)  # niente riga per ogni richiesta

    if args.command == "fill-form":
        return cmd_fill_form(args)
    if args.command in {"evaluate", "discover", "evaluate-discovered"}:
        if args.command == "evaluate":
            return asyncio.run(cmd_evaluate(args))
        if args.command == "discover":
            return asyncio.run(cmd_discover(args))
        return asyncio.run(cmd_evaluate_discovered(args))
    if args.command == "generate-documents":
        return cmd_generate_documents(args)
    return {
        "list": cmd_list,
        "stats": cmd_stats,
        "doctor": cmd_doctor,
        "test-chrome": cmd_test_chrome,
    }[args.command](args)


if __name__ == "__main__":
    sys.exit(main())
