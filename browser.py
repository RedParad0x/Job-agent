"""Connessione locale e sola lettura a Chrome tramite Playwright/CDP."""
from __future__ import annotations

from typing import Callable, Iterable, Optional

from playwright.sync_api import Page, sync_playwright


class ChromeBrowserError(Exception):
    """Errore base per la connessione CDP a Chrome."""


class ChromeNotStartedError(ChromeBrowserError):
    pass


class ChromeConnectionRefusedError(ChromeBrowserError):
    pass


class ChromePortOccupiedError(ChromeBrowserError):
    pass


class ChromeWrongProfileError(ChromeBrowserError):
    pass


class NoPageError(ChromeBrowserError):
    pass


class MultiplePagesError(ChromeBrowserError):
    def __init__(self, choices: list[tuple[int, str, str]]) -> None:
        self.choices = choices
        lines = [f"  {n}. {title or '(senza titolo)'} — {url}" for n, title, url in choices]
        super().__init__("Sono aperte più schede. Scegli esplicitamente una scheda:\n" + "\n".join(lines))


class PageSelectionCancelledError(ChromeBrowserError):
    pass


def connetti(cfg) -> tuple[object, object]:
    """Avvia il client Playwright e collega Chrome all'endpoint CDP configurato."""
    if isinstance(cfg, str):
        endpoint = cfg
    elif isinstance(cfg, dict):
        endpoint = cfg.get("chrome_debug_url", "http://localhost:9222")
    else:
        endpoint = getattr(cfg, "chrome_debug_url", "http://localhost:9222")
    pw = sync_playwright().start()
    try:
        browser = pw.chromium.connect_over_cdp(endpoint)
        return pw, browser
    except Exception as exc:
        pw.stop()
        text = str(exc).lower()
        if any(token in text for token in ("profile", "profilo", "user data dir", "user-data-dir")):
            raise ChromeWrongProfileError(
                "Profilo Chrome incompatibile o già usato da un'altra istanza. "
                "Chiudi Chrome e avvialo con lo stesso profilo remoto previsto da avvia_chrome.bat."
            ) from exc
        if any(token in text for token in ("address already in use", "eaddrinuse", "porta occupata")):
            raise ChromePortOccupiedError(
                f"La porta CDP è occupata da un altro processo ({endpoint}). "
                "Chiudi il processo sulla porta oppure scegli un'altra porta in CHROME_DEBUG_URL."
            ) from exc
        if any(token in text for token in ("connection refused", "econnrefused", "10061", "failed to connect")):
            raise ChromeConnectionRefusedError(
                f"Connessione rifiutata a Chrome su {endpoint}. "
                "Avvia Chrome con avvia_chrome.bat e controlla CHROME_DEBUG_URL."
            ) from exc
        raise ChromeNotStartedError(
            f"Chrome non raggiungibile su {endpoint}. Avvia Chrome con avvia_chrome.bat; "
            "accertati che il debugging remoto sia attivo e sul porto configurato."
        ) from exc


def _pagine_utente(browser: object) -> list[Page]:
    pages: list[Page] = []
    for context in getattr(browser, "contexts", []):
        for page in getattr(context, "pages", []):
            url = page.url if hasattr(page, "url") else ""
            if not url.startswith("devtools:"):
                pages.append(page)
    return pages


def _default_chooser(pages: Iterable[Page]) -> Optional[Page]:
    elenco = list(pages)
    print("Sono aperte più schede; selezionane una esplicitamente:")
    for number, page in enumerate(elenco, start=1):
        try:
            title = page.title()
        except Exception:
            title = ""
        print(f"  {number}. {title or '(senza titolo)'} — {page.url}")
    scelta = input("Numero scheda (vuoto per annullare): ").strip()
    if not scelta:
        return None
    try:
        number = int(scelta)
    except ValueError:
        return None
    if 1 <= number <= len(elenco):
        return elenco[number - 1]
    return None


def scheda_attiva(browser: object, chooser: Optional[Callable[[list[Page]], object]] = None) -> Page:
    """Restituisce l'unica scheda utente, oppure richiede una scelta esplicita."""
    pages = _pagine_utente(browser)
    if not pages:
        raise NoPageError("Nessuna scheda utente aperta in Chrome; apri una pagina normale senza navigare automaticamente.")
    if len(pages) == 1:
        return pages[0]

    choices: list[tuple[int, str, str]] = []
    for number, page in enumerate(pages, start=1):
        try:
            title = page.title()
        except Exception:
            title = ""
        choices.append((number, title, page.url))

    selected = (chooser or _default_chooser)(pages)
    if selected is None:
        raise PageSelectionCancelledError("Selezione della scheda annullata: nessuna pagina è stata modificata.")
    if isinstance(selected, int):
        if 1 <= selected <= len(pages):
            return pages[selected - 1]
        raise PageSelectionCancelledError("Scelta scheda non valida: nessuna pagina è stata modificata.")
    if selected in pages:
        return selected
    raise PageSelectionCancelledError("Scelta scheda non valida: nessuna pagina è stata modificata.")
