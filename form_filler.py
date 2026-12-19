"""Fase 5: compilazione sicura e fail-safe dei form di candidatura."""
# NON VERIFICATO: i selettori di ATS reali (LinkedIn/Indeed/Glassdoor/portali aziendali) non sono verificati.
from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any, Iterable
import json
import re

from modules.campi import estrai_campi
from models.form import Campo
from safety import Esito, ControlloAvanzamento, classifica_pulsante, rileva_pagina_riepilogo


_CONSENT = ("privacy", "termini", "terms", "consent", "consenso", "acconsent", "gdpr", "policy")
_SENSITIVE = ("salary", "ral", "stipendio", "retribuzione", "visa", "visto", "permesso", "work permit",
              "demograf", "genere", "gender", "etnia", "ethnic", "race", "disabil", "birth", "nascita",
              "password", "documento", "ssn", "social security")


def _normalizza(s: Any) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(s or "").lower()).strip()


def _sensibile(campo: Campo) -> bool:
    testo = _normalizza(" ".join([campo.etichetta, campo.id_interno]))
    return any(t in testo for t in _SENSITIVE)


def _consenso(campo: Campo) -> bool:
    testo = _normalizza(" ".join([campo.etichetta, campo.id_interno]))
    return any(t in testo for t in _CONSENT)


def _button_context(locator: Any) -> tuple[str, dict]:
    text = ""
    attrs: dict = {}
    try:
        text = str(locator.text_content(timeout=500) or "")
    except Exception:
        text = str(getattr(locator, "text", "") or "")
    try:
        attrs = locator.evaluate("""el => ({
          type: el.type || '', name: el.name || '', id: el.id || '', value: el.value || '',
          'aria-label': el.getAttribute('aria-label') || '', role: el.getAttribute('role') || '',
          'aria-disabled': el.getAttribute('aria-disabled') || '',
          disabled: el.disabled ? 'disabled' : ''
        })""") or {}
    except Exception:
        for key in ("type", "name", "id", "value"):
            try:
                attrs[key] = locator.get_attribute(key)
            except Exception:
                pass
    return text, attrs


def _clic_avanzamento(page: Any, locator: Any = None, *args: Any, **kwargs: Any) -> bool:
    """Riclassifica subito prima del click e permette esclusivamente Esito.AVANTI."""
    if locator is None:
        raise RuntimeError("Nessun candidato di avanzamento fornito")
    text, attrs = _button_context(locator)
    esito = classifica_pulsante(text, attrs)
    if esito is not Esito.AVANTI:
        raise RuntimeError(f"Clic bloccato: pulsante classificato {esito.value}")
    try:
        locator.click()
    except Exception as exc:
        raise RuntimeError("Impossibile cliccare il solo avanzamento") from exc
    return True


class FormFiller:
    def __init__(self, page: Any, profile: Any = None, risolutore: Any = None,
                 dry_run: bool = False, file_cv: str = "AUTO", azienda: str = "",
                 automatico: bool = False, max_passi: int = 15, report_dir: str | Path = "output",
                 job_posting: Any = None, **kwargs: Any):
        self.page = page
        self.profile = profile
        self.risolutore = risolutore
        self.dry_run = bool(dry_run)
        self.file_cv = str(file_cv or "AUTO")
        self.azienda = azienda or str(kwargs.get("company") or "portale")
        self.automatico = bool(automatico)
        self.controllo = ControlloAvanzamento(conferma_manuale=not automatico, max_passi=max_passi)
        self.report_dir = Path(report_dir)
        self.job_posting = job_posting
        self.righe: list[dict[str, Any]] = []

    def _risolvi(self, campo: Campo) -> Any:
        if self.risolutore is None:
            from types import SimpleNamespace
            return SimpleNamespace(valore="", fonte="nessuna", confidenza=0.0,
                                   sensibile=False, motivo="Risolutore non disponibile",
                                   modello_usato=None)
        if hasattr(self.risolutore, "risolvi_campo_sync"):
            return self.risolutore.risolvi_campo_sync(campo)
        if hasattr(self.risolutore, "risolvi"):
            result = self.risolutore.risolvi(campo)
            if hasattr(result, "__await__"):
                import asyncio
                return asyncio.run(result)
            return result
        if hasattr(self.risolutore, "risolvi_campo"):
            import asyncio
            return asyncio.run(self.risolutore.risolvi_campo(campo))
        return self.risolutore(campo)

    def _highlight(self, campo: Campo, stato: str) -> None:
        colors = {"profilo": "#22c55e", "cache": "#f59e0b", "llm": "#f97316",
                  "unknown": "#ef4444", "sensitive": "#ef4444", "existing": "#22c55e"}
        color = colors.get(stato, "#ef4444")
        try:
            campo.locator.evaluate("""(el, args) => {
              el.classList.add('job-agent-highlight');
              el.setAttribute('data-job-agent-status', args.status);
              el.style.border = '3px solid ' + args.color;
              el.style.borderRadius = '4px';
            }""", {"status": stato, "color": color})
        except Exception:
            pass

    def _cerca_cv(self) -> str | None:
        metadata = Path("output") / "ultimo_cv.json"
        if not metadata.is_file():
            return None
        try:
            data = json.loads(metadata.read_text(encoding="utf-8"))
        except Exception:
            return None
        if isinstance(data, dict):
            for key in ("cv_pdf_path", "cv_pdf", "cv_path", "pdf_path"):
                value = data.get(key)
                if value:
                    p = Path(str(value))
                    if p.is_file():
                        return str(p)
            files = data.get("files")
            if isinstance(files, dict):
                for key in ("cv_pdf", "cv_path"):
                    value = files.get(key)
                    if value and Path(str(value)).is_file():
                        return str(value)
        return None

    def _fill_one(self, campo: Campo) -> dict[str, Any]:
        existing = str(campo.valore or "").strip()
        if existing:
            if campo.tipo in ("checkbox", "radio"):
                existing = "true" if existing.lower() in ("true", "1", "on", "yes", "sì") else existing
            return self._record(campo, existing, "existing", 1.0, "Campo già valorizzato", "", "", "existing")

        if _consenso(campo):
            self._highlight(campo, "unknown")
            return self._record(campo, "", "nessuna", 0.0, "Consent/privacy/terms mai modificato", "", "", "review")

        if _sensibile(campo) or (self.risolutore is not None and hasattr(self.risolutore, "is_sensitive")
                                 and self.risolutore.is_sensitive(campo)):
            self._highlight(campo, "sensitive")
            return self._record(campo, "", "nessuna", 0.0, "Campo sensibile", "", "", "review")

        risposta = self._risolvi(campo)
        valore = str(getattr(risposta, "valore", "") or "").strip()
        fonte = str(getattr(risposta, "fonte", "nessuna") or "nessuna")
        confidenza = float(getattr(risposta, "confidenza", 0.0) or 0.0)
        modello = getattr(risposta, "modello_usato", None) or ""
        motivo = str(getattr(risposta, "motivo", "") or "")

        if campo.tipo == "file":
            if not self.dry_run and str(self.file_cv).upper() == "AUTO":
                cv = self._cerca_cv()
                if cv:
                    try:
                        campo.locator.set_input_files(cv)
                        stato = "profilo"
                        valore = "[CV selezionato]"
                        fonte = "cv_auto"
                        confidenza = 1.0
                    except Exception:
                        stato = "unknown"; valore = ""
                    else:
                        self._highlight(campo, stato)
                    return self._record(campo, valore, fonte, confidenza, motivo or "CV AUTO", modello, "", stato)
            self._highlight(campo, "unknown")
            return self._record(campo, "", "nessuna", 0.0, "Upload CV non effettuato", modello, "", "review")

        stato = "unknown"
        if fonte in ("profilo", "existing") and valore:
            stato = "profilo"
        elif fonte in ("cache",) and valore:
            stato = "cache"
        elif fonte in ("llm",) and valore:
            stato = "llm"

        sensibile = bool(getattr(risposta, "sensibile", False))
        if not valore or fonte == "nessuna" or sensibile:
            stato = "sensitive" if sensibile else "unknown"
            self._highlight(campo, stato)
            return self._record(campo, "", fonte, confidenza, motivo or "Risposta incerta", modello, "", "review")

        if not self.dry_run:
            try:
                if campo.tipo in ("select", "radio", "combobox"):
                    if campo.tipo == "radio": campo.locator.check()
                    elif campo.tipo == "select": campo.locator.select_option(label=valore)
                    else: campo.locator.fill(valore)
                elif campo.tipo == "checkbox":
                    if valore.lower() in ("true", "yes", "sì", "si", "1"):
                        campo.locator.check()
                elif campo.tipo not in ("file",):
                    campo.locator.fill(valore)
            except Exception:
                stato = "unknown"
                valore = ""
                self._highlight(campo, stato)
                return self._record(campo, "", fonte, confidenza, "Compilazione fallita", modello, "", "review")

        self._highlight(campo, stato)
        return self._record(campo, valore if not self.dry_run else "", fonte, confidenza,
                             motivo, modello, "", "dry_run" if self.dry_run else "filled")

    def _record(self, campo: Campo, valore: str, fonte: str, confidenza: float, motivo: str,
                modello: str, raw: str, status: str) -> dict[str, Any]:
        row = {"label": campo.etichetta or campo.id_interno, "value": valore, "source": fonte,
               "confidence": confidenza, "raw_model": modello or raw, "status": status, "motivo": motivo}
        self.righe.append(row)
        return row

    def esegui_ciclo(self, max_passi: int | None = None) -> dict[str, Any]:
        if rileva_pagina_riepilogo(self.page):
            return self._report(summary="riepilogo")
        campi = estrai_campi(self.page)
        for campo in campi:
            self._fill_one(campo)

        if rileva_pagina_riepilogo(self.page):
            return self._report(summary="riepilogo")
        if self.dry_run or not self.automatico:
            return self._report(summary="fermo")

        # Un solo candidato avvistato; nessun invio viene mai cercato/cliccato.
        try:
            locators = self.page.locator("button, input[type=submit], input[type=button]")
            count = locators.count()
        except Exception:
            count = 0
        for i in range(count):
            loc = locators.nth(i)
            text, attrs = _button_context(loc)
            esito = classifica_pulsante(text, attrs)
            if esito is Esito.AVANTI and self.controllo.puo_avanzare(esito):
                _clic_avanzamento(self.page, loc)
                self.controllo.registra_passo()
                return self._report(summary="avanzato")
        return self._report(summary="nessun_avanzamento")

    def run(self) -> dict[str, Any]:
        return self.esegui_ciclo()

    def _report(self, summary: str = "") -> dict[str, Any]:
        counts: dict[str, int] = {}
        for row in self.righe:
            counts[row["status"]] = counts.get(row["status"], 0) + 1
        self.report_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y-%m-%d")
        safe_company = re.sub(r"[^A-Za-z0-9_-]+", "_", self.azienda).strip("_") or "portale"
        path = self.report_dir / f"form_{stamp}_{safe_company}.md"
        lines = [f"# Report compilazione form", "", f"**Esito ciclo:** {summary}", "", "## Riepilogo", ""]
        for key, value in counts.items():
            lines.append(f"- {key}: {value}")
        lines += ["", "## Campi da rivedere", ""]
        review = [r for r in self.righe if r["status"] == "review"]
        if not review:
            lines.append("Nessuno.")
        else:
            for r in review:
                lines.append(f"- {r['label']}: {r['motivo']}")
        lines += ["", "## Tabella completa", "",
                  "| Campo | Valore | Fonte | Confidenza | Modello raw | Stato | Motivo |",
                  "|---|---|---:|---:|---|---|---|"]
        for r in self.righe:
            def esc(v: Any) -> str:
                return str(v).replace("|", "\\|").replace("\n", " ")
            lines.append("| %s | %s | %s | %s | %s | %s | %s |" % tuple(esc(r[k]) for k in
                         ("label", "value", "source", "confidence", "raw_model", "status", "motivo")))
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return {"summary": summary, "counts": counts, "review": review, "rows": self.righe, "report": str(path)}


CicloForm = FormFiller


def compila_ciclo(page: Any, *args: Any, **kwargs: Any) -> dict[str, Any]:
    return FormFiller(page, *args, **kwargs).esegui_ciclo()
