"""GET /api/v1/parsers — availability and the LLM data notice (ADR-0010)."""

from __future__ import annotations

from fastapi import APIRouter

from app.api.deps import PrincipalDep, ServicesDep
from app.config import GeminiBackend, Settings
from app.domain.enums import ContentFormat, ParserType
from app.domain.models import LlmInfo, ParserInfo, ParsersOut, UploadLimits

router = APIRouter(prefix="/api/v1", tags=["parsers"])

NOTICE_UNPAID = (
    "Documents parsed with Gemini and all summaries are sent to Google. On the unpaid "
    "tier, Google may use this content to improve its products and human reviewers may "
    "read it. Do not upload sensitive, confidential or personal documents."
)
NOTICE_PAID = (
    "Documents parsed with Gemini and all summaries are sent to Google under paid-tier "
    "terms (not used to improve Google products)."
)
NOTICE_VERTEX = (
    "Documents parsed with Gemini and all summaries are processed by Google Cloud "
    "Vertex AI under your project's data-governance terms."
)
NOTICE_NONE = "No LLM is configured: nothing is sent to an external model provider."


def data_notice(settings: Settings) -> str:
    if not settings.llm_configured:
        return NOTICE_NONE
    if settings.gemini_backend is GeminiBackend.VERTEX:
        return NOTICE_VERTEX
    return NOTICE_UNPAID if settings.llm_unpaid else NOTICE_PAID


@router.get("/parsers", response_model=ParsersOut)
async def parsers(services: ServicesDep, _principal: PrincipalDep) -> ParsersOut:
    settings = services.settings
    llm = settings.llm_configured
    return ParsersOut(
        parsers=[
            ParserInfo(
                id=ParserType.PYPDF,
                label="PyPDF (text)",
                output=ContentFormat.TEXT,
                available=True,
            ),
            ParserInfo(
                id=ParserType.GEMINI,
                label=f"Gemini {settings.gemini_model} (markdown)",
                output=ContentFormat.MARKDOWN,
                available=settings.gemini_parser_available,
                reason=None
                if settings.gemini_parser_available
                else ("Gemini parse lane disabled" if llm else "no LLM backend configured"),
            ),
        ],
        llm=LlmInfo(
            backend=settings.gemini_backend.value,
            model=settings.gemini_model,
            available=llm,
            circuit=await services.circuit_state() if llm else "closed",
            data_notice=data_notice(settings),
        ),
        limits=UploadLimits(
            max_file_bytes=settings.max_file_size_bytes,
            max_files=settings.max_files_per_request,
            max_request_bytes=settings.max_request_bytes,
            max_pages=settings.max_pages,
        ),
    )
