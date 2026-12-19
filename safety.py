"""Classificazione fail-safe dei pulsanti e controllo dell'avanzamento dei form."""
from __future__ import annotations

from enum import Enum
from typing import Any
import re


class Esito(str, Enum):
    AVANTI = "avanti"
    RIEPILOGO = "riepilogo"
    INVIO = "invio"
    SCONOSCIUTO = "sconosciuto"
    CAPTCHA = "captcha"
    BLOCCO = "blocco"
    REVIEW = "review"


_BLACKLIST = (
    "submit", "send", "apply", "application", "invio", "invia", "inviare", "conferma",
    "confirm", "complete application", "final", "finish", "sign and submit", "place application",
    "termina", "concludi", "spedisc", "candidati", "candidate", "submit application",
)
_SUMMARY = ("riepilogo", "review", "verify", "verifica", "recap", "controlla", "summary")
_FORWARD = (
    "avanti", "next", "continua", "continue", "prosegui", "procedi", "go on",
    "salva e continua", "save and continue", "prossimo",
)


def _attrs_dict(attrs: Any) -> dict:
    if attrs is None:
        return {}
    if isinstance(attrs, dict):
        return attrs
    return {"context": str(attrs)}


def classifica_pulsante(text: str, attrs: Any = None) -> Esito:
    """Classifica un pulsante. Le blacklist hanno sempre priorita' sulle whitelist."""
    raw = " ".join([str(text or ""), str(attrs or "")]).lower()
    compact = re.sub(r"[^a-z0-9]+", " ", raw).strip()
    words = compact

    ad = _attrs_dict(attrs)
    if ad:
        for key in ("type", "name", "id", "value", "aria-label", "role"):
            value = ad.get(key)
            if value:
                words += " " + re.sub(r"[^a-z0-9]+", " ", str(value).lower())

    # BLACKLIST first
    if any(term in words for term in ("captcha", "recaptcha", "hcaptcha", "challenge")):
        return Esito.CAPTCHA
    if any(term in words for term in _BLACKLIST):
        return Esito.INVIO
    if any(term in words for term in _SUMMARY):
        return Esito.RIEPILOGO

    attrs_text = " ".join(str(v).lower() for v in ad.values())
    if "disabled" in attrs_text or "aria-disabled=true" in attrs_text:
        return Esito.BLOCCO
    if any(term in words for term in _FORWARD):
        return Esito.AVANTI
    return Esito.SCONOSCIUTO


def rileva_pagina_riepilogo(page: Any) -> bool:
    """Rileva in modo conservativo una pagina riepilogo/finale."""
    try:
        data = page.evaluate("""() => ({
          text: (document.body.innerText || '').toLowerCase(),
          html: (document.body.innerHTML || '').toLowerCase()
        })""")
    except Exception:
        try:
            data = {"text": str(page.text_content("body") or "").lower(), "html": ""}
        except Exception:
            return False
    text = str(data.get("text", ""))
    html = str(data.get("html", ""))
    if any(t in text for t in ("riepilogo", "review application", "application summary", "review and submit")):
        return True
    if any(t in html for t in ("captcha", "recaptcha", "hcaptcha")):
        return True
    return False


class ControlloAvanzamento:
    def __init__(self, conferma_manuale: bool = True, max_passi: int = 15):
        self.conferma_manuale = conferma_manuale
        self.max_passi = max_passi
        self.passi = 0

    def puo_avanzare(self, esito: Esito) -> bool:
        if esito is not Esito.AVANTI:
            return False
        if self.passi >= self.max_passi:
            return False
        if self.conferma_manuale:
            return False
        return True

    conferma = puo_avanzare
    controlla = puo_avanzare

    def registra_passo(self) -> None:
        if self.passi >= self.max_passi:
            raise RuntimeError("Limite massimo passi raggiunto")
        self.passi += 1

    def incrementa(self) -> None:
        self.registra_passo()

    @property
    def avanzamento_ok(self) -> bool:
        return self.passi < self.max_passi
