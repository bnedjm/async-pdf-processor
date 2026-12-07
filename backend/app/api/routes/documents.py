"""Document endpoints (docs/03-api-spec.md)."""

from __future__ import annotations

import hashlib
from pathlib import PurePosixPath
from typing import Annotated, Any
from urllib.parse import quote

from fastapi import APIRouter, Header, Query, Request, Response
from fastapi.responses import JSONResponse
from starlette.datastructures import UploadFile

from app.api.deps import PrincipalDep, ServicesDep
from app.domain.enums import DocumentStatus, ParserType
from app.domain.errors import DocumentNotFound, NotReady, ValidationFailed
from app.domain.ids import is_uuid
from app.domain.models import DocumentOut, DocumentRecord, PageOut, PagesOut, UploadResponse
from app.services.idempotency import validate_key
from app.services.ingest import IncomingFile, response_headers

router = APIRouter(prefix="/api/v1", tags=["documents"])

MAX_PAGE_LIMIT = 100
_PARSERS = [p.value for p in ParserType]

UPLOAD_BODY_SCHEMA: dict[str, Any] = {
    "requestBody": {
        "required": True,
        "content": {
            "multipart/form-data": {
                "schema": {
                    "type": "object",
                    "required": ["files", "parser"],
                    "properties": {
                        "files": {
                            "type": "array",
                            "items": {"type": "string", "format": "binary"},
                            "description": "1..MAX_FILES_PER_REQUEST PDF files",
                        },
                        "parser": {"type": "string", "enum": _PARSERS},
                    },
                }
            }
        },
    }
}


async def load_owned(services: Any, principal_id: str, doc_id: str) -> DocumentRecord:
    """404 for unknown ids AND for other principals' documents (no id probing)."""
    if not is_uuid(doc_id):
        raise DocumentNotFound()
    doc: DocumentRecord | None = await services.repo.get_document(doc_id)
    if doc is None or doc.owner != principal_id:
        raise DocumentNotFound()
    return doc


def document_etag(doc: DocumentRecord) -> str:
    digest = hashlib.sha256(
        f"{doc.id}|{doc.status}|{doc.updated_at.isoformat()}|{doc.fence}".encode()
    ).hexdigest()[:32]
    return f'W/"{digest}"'


def etag_matches(header: str | None, etag: str) -> bool:
    if not header:
        return False
    candidates = {c.strip() for c in header.split(",")}
    return "*" in candidates or etag in candidates or etag.removeprefix("W/") in candidates


@router.post(
    "/documents",
    status_code=202,
    response_model=UploadResponse,
    openapi_extra=UPLOAD_BODY_SCHEMA,
    summary="Upload 1..N PDFs (creates a batch)",
)
async def upload(
    request: Request,
    services: ServicesDep,
    principal: PrincipalDep,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> JSONResponse:
    # Authentication (dependency) and the rate limit run BEFORE the body is read.
    rate = await services.ingest.take_rate(principal.id)
    if idempotency_key is not None:
        validate_key(idempotency_key)

    settings = services.settings
    # Hard bound well above the business limit, so "too many files" gets a precise 422.
    form = await request.form(
        max_files=settings.max_files_per_request * 2, max_fields=5, max_part_size=1024
    )
    try:
        raw_parser = form.get("parser")
        if not isinstance(raw_parser, str) or raw_parser not in _PARSERS:
            raise ValidationFailed(
                "parser must be one of: " + ", ".join(_PARSERS),
                errors=[{"loc": ["body", "parser"], "msg": f"expected one of {_PARSERS}"}],
            )
        entries = form.getlist("files")
        if any(not isinstance(e, UploadFile) for e in entries):
            raise ValidationFailed(
                "files must be file uploads.",
                errors=[{"loc": ["body", "files"], "msg": "expected file parts"}],
            )
        files = [
            IncomingFile(filename=e.filename, stream=e.file, size=e.size)
            for e in entries
            if isinstance(e, UploadFile)
        ]
        result = await services.ingest.ingest(
            owner=principal.id,
            parser=ParserType(raw_parser),
            files=files,
            idempotency_key=idempotency_key,
            rate=rate,
        )
    finally:
        await form.close()

    return JSONResponse(
        result.response.model_dump(mode="json"),
        status_code=202,
        headers=response_headers(result),
    )


@router.get("/documents/{document_id}", response_model=DocumentOut)
async def get_document(
    document_id: str,
    services: ServicesDep,
    principal: PrincipalDep,
    if_none_match: Annotated[str | None, Header(alias="If-None-Match")] = None,
) -> Response:
    doc = await load_owned(services, principal.id, document_id)
    etag = document_etag(doc)
    if etag_matches(if_none_match, etag):
        return Response(status_code=304, headers={"ETag": etag})
    return JSONResponse(
        DocumentOut.from_record(doc).model_dump(mode="json"), headers={"ETag": etag}
    )


@router.get("/documents/{document_id}/pages", response_model=PagesOut)
async def get_pages(
    document_id: str,
    services: ServicesDep,
    principal: PrincipalDep,
    offset: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=MAX_PAGE_LIMIT)] = 20,
) -> JSONResponse:
    doc = await load_owned(services, principal.id, document_id)
    pages: list[tuple[int, str]] = []
    if doc.page_count:
        pages = await services.repo.get_pages(doc.id, offset, limit, doc.page_count)
    body = PagesOut(
        document_id=doc.id,
        status=doc.status,
        content_format=doc.content_format,
        page_count=doc.page_count,
        offset=offset,
        limit=limit,
        pages=[PageOut(page_number=n, content=c) for n, c in pages],
    )
    return JSONResponse(body.model_dump(mode="json"), headers={"X-Document-Status": doc.status})


@router.get(
    "/documents/{document_id}/content",
    response_class=Response,
    responses={200: {"content": {"text/markdown": {}, "text/plain": {}}}},
)
async def get_content(document_id: str, services: ServicesDep, principal: PrincipalDep) -> Response:
    doc = await load_owned(services, principal.id, document_id)
    if not doc.page_count or doc.status in {DocumentStatus.QUEUED, DocumentStatus.PARSING}:
        raise NotReady("The document has not been parsed yet.")
    pages = await services.repo.get_pages(doc.id, 0, doc.page_count, doc.page_count)
    body = "".join(
        (f"\n\n---\n<!-- page {n} -->\n\n" if n > 1 else "") + content for n, content in pages
    )
    markdown = doc.content_format == "markdown"
    stem = PurePosixPath(doc.filename).stem or "document"
    download = f"{stem}.{'md' if markdown else 'txt'}"
    ascii_name = download.encode("ascii", "ignore").decode().replace('"', "") or "document"
    return Response(
        body,
        media_type="text/markdown; charset=utf-8" if markdown else "text/plain; charset=utf-8",
        headers={
            "Content-Disposition": (
                f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(download)}"
            )
        },
    )


@router.delete("/documents/{document_id}", status_code=204, response_class=Response)
async def delete_document(
    document_id: str, services: ServicesDep, principal: PrincipalDep
) -> Response:
    try:
        doc = await load_owned(services, principal.id, document_id)
    except DocumentNotFound:
        return Response(status_code=204)  # idempotent: already gone (or never yours)
    await services.deletion.delete_document(doc)
    batch = await services.repo.get_batch(doc.batch_id)
    if batch is not None:
        await services.repo.erase_batch_if_empty(batch[0])
    return Response(status_code=204)
