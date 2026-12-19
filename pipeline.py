"""Orchestrazione Fasi 1-2: dedup -> filtri -> distanza -> matching -> CRM.

Ordine pensato per costo crescente: i controlli gratuiti vengono prima, cosi'
le chiamate a routing e LLM (limitate) si fanno solo sugli annunci promettenti.
"""
from __future__ import annotations

import logging
from enum import Enum
from typing import Optional

from pydantic import BaseModel, Field

from database.crm import CRM
from models.application import ApplicationStatus
from models.job import JobPosting
from models.profile import UserProfile
from modules.distance_checker import DistanceChecker, DistanceResult, DistanceStatus
from modules.filters import (
    Adjustment, apply_adjustments, check_hard_filters, score_adjustments,
)
from modules.llm_engine import LLMEngine, LLMError, LLMRateLimitError, MatchResult

log = logging.getLogger(__name__)


class Outcome(str, Enum):
    DUPLICATE = "duplicate"
    REJECTED_FILTER = "rejected_filter"
    REJECTED_DISTANCE = "rejected_distance"
    REJECTED_LOW_SCORE = "rejected_low_score"
    MATCHED = "matched"
    NOT_SCORED = "not_scored"   # LLM non disponibile: nulla viene salvato
    ERROR = "error"             # errore LLM: nulla viene salvato, si puo' riprovare


class EvaluationResult(BaseModel):
    outcome: Outcome
    job_id: str
    title: str
    company: str
    reasons: list[str] = Field(default_factory=list)
    distance: Optional[DistanceResult] = None
    match: Optional[MatchResult] = None
    adjustments: list[Adjustment] = Field(default_factory=list)
    final_score: Optional[int] = None


class Pipeline:
    def __init__(
        self,
        profile: UserProfile,
        crm: CRM,
        distance_checker: DistanceChecker,
        llm_engine: Optional[LLMEngine],
        min_score: int = 60,
    ):
        self.profile, self.crm = profile, crm
        self.distance_checker, self.llm = distance_checker, llm_engine
        self.min_score = min_score

    async def evaluate(
        self,
        job: JobPosting,
        *,
        persist: bool = True,
        reevaluate_discovered: bool = False,
    ) -> EvaluationResult:
        res = EvaluationResult(
            outcome=Outcome.ERROR, job_id=job.job_id, title=job.title, company=job.company
        )

        # 1. Deduplicazione
        dup = self.crm.find_duplicate(job, allow_discovered=reevaluate_discovered)
        if dup:
            res.outcome = Outcome.DUPLICATE
            res.reasons.append(f"Gia' in archivio (stato: {dup['status']})")
            return res
        existing = self.crm.get(job.job_id) if reevaluate_discovered else None
        update_discovered = bool(
            existing and existing["status"] == ApplicationStatus.DISCOVERED.value
        )

        # 2. Filtri a regole
        flt = check_hard_filters(job, self.profile)
        if not flt.passed:
            return self._reject(job, res, Outcome.REJECTED_FILTER,
                                ApplicationStatus.REJECTED_FILTER, flt.reason, persist,
                                update_discovered=update_discovered)

        # 3. Distanza
        dist = await self.distance_checker.check(job)
        res.distance = dist
        drive = dist.adjusted_minutes
        if dist.status == DistanceStatus.TOO_FAR:
            return self._reject(job, res, Outcome.REJECTED_DISTANCE,
                                ApplicationStatus.REJECTED_DISTANCE, dist.detail, persist, drive,
                                update_discovered=update_discovered)
        if dist.status == DistanceStatus.UNKNOWN:
            if self.profile.driving.unknown_location_policy == "reject":
                return self._reject(job, res, Outcome.REJECTED_DISTANCE,
                                    ApplicationStatus.REJECTED_DISTANCE,
                                    f"Distanza non verificabile: {dist.detail}", persist,
                                    update_discovered=update_discovered)
            res.reasons.append(f"ATTENZIONE distanza non verificata: {dist.detail}")

        # 4. Matching LLM
        if self.llm is None:
            res.outcome = Outcome.NOT_SCORED
            res.reasons.append("LLM non configurato (--no-llm): nessun score, nulla salvato")
            return res
        try:
            match = await self.llm.score_match(job, self.profile)
        except LLMRateLimitError:
            raise  # la CLI interrompe il batch: insistere brucerebbe quota
        except LLMError as exc:
            res.outcome = Outcome.ERROR
            res.reasons.append(f"Errore LLM, riprova piu' tardi: {exc}")
            return res
        res.match = match

        if match.is_accounting_or_admin_role:
            return self._reject(job, res, Outcome.REJECTED_FILTER,
                                ApplicationStatus.REJECTED_FILTER,
                                "L'LLM ha riconosciuto un ruolo contabile/amministrativo",
                                persist, drive, match.score,
                                update_discovered=update_discovered)

        res.adjustments = score_adjustments(job, self.profile)
        res.final_score = apply_adjustments(match.score, res.adjustments)

        if res.final_score < self.min_score:
            return self._reject(job, res, Outcome.REJECTED_LOW_SCORE,
                                ApplicationStatus.REJECTED_LOW_SCORE,
                                f"Score {res.final_score} < soglia {self.min_score}",
                                persist, drive, res.final_score,
                                update_discovered=update_discovered)

        res.outcome = Outcome.MATCHED
        note = f"[{match.llm_provider}] {match.reasoning}" if match.llm_provider else match.reasoning
        res.reasons.append(note)
        if persist:
            self._save(
                job, ApplicationStatus.MATCHED, update_discovered=update_discovered,
                drive_minutes=drive, match_score=res.final_score, notes=note,
            )
        return res

    def _reject(
        self, job: JobPosting, res: EvaluationResult, outcome: Outcome,
        status: ApplicationStatus, reason: Optional[str], persist: bool,
        drive: Optional[float] = None, score: Optional[float] = None,
        *, update_discovered: bool = False,
    ) -> EvaluationResult:
        res.outcome = outcome
        if reason:
            res.reasons.append(reason)
        if persist:
            self._save(
                job, status, update_discovered=update_discovered,
                drive_minutes=drive, match_score=score, notes=reason,
            )
        return res

    def _save(
        self,
        job: JobPosting,
        status: ApplicationStatus,
        *,
        update_discovered: bool,
        drive_minutes: Optional[float] = None,
        match_score: Optional[float] = None,
        notes: Optional[str] = None,
    ) -> None:
        if update_discovered:
            self.crm.update_status(
                job.job_id, status, note=notes,
                drive_minutes=drive_minutes, match_score=match_score,
            )
        else:
            self.crm.add_job(
                job, status, drive_minutes=drive_minutes,
                match_score=match_score, notes=notes,
            )
