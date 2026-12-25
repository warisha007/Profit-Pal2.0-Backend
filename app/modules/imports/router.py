import uuid
from collections.abc import Callable
from datetime import datetime
from typing import Annotated, Any

from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    Query,
    Request,
    Response,
    UploadFile,
    status,
)
from pydantic import Field
from pydantic.alias_generators import to_camel
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from app.api.dependencies import (
    CurrentBusiness,
    CurrentUser,
    DbSession,
    ManagedBusiness,
    require_feature,
)
from app.modules.businesses.models import Business
from app.modules.imports import mapping as maps
from app.modules.imports import service
from app.modules.imports.models import (
    BatchStatus,
    ImportBatch,
    ImportRow,
    MappingTemplate,
    RowStatus,
)
from app.modules.imports.parsing import MAX_FILE_BYTES, read_table
from app.shared.lists import add_item, get_item
from app.shared.schemas import ApiSchema, Page, PageParams, RequestSchema
from app.shared.text import PrintableText

router = APIRouter(prefix="/imports", tags=["imports"], dependencies=[require_feature("imports")])


class BatchResponse(ApiSchema):
    id: uuid.UUID
    file_name: str
    status: BatchStatus
    headers: list[str]
    total_rows: int
    processed_rows: int
    error: str | None
    mapping: dict[str, Any] | None
    suggested_mapping: dict[str, Any] | None
    sample_rows: list[list[str]]
    counts: dict[str, int]
    created_at: datetime
    confirmed_at: datetime | None
    reverted_at: datetime | None


class RowResponse(ApiSchema):
    id: uuid.UUID
    line: int
    raw: list[str]
    parsed: dict[str, Any] | None
    status: RowStatus
    error: str | None
    duplicate_of: str | None
    include: bool


class MappingRequest(RequestSchema):
    mapping: maps.Mapping
    save_as: Annotated[PrintableText, Field(min_length=1, max_length=120)] | None = None


class IncludeRequest(RequestSchema):
    include: bool


class TemplateResponse(ApiSchema):
    id: str  # a saved template's id, or a preset's key
    name: str
    mapping: dict[str, Any]
    preset: bool


def camel(mapping: dict[str, Any] | None) -> dict[str, Any] | None:
    """Mappings are stored with Python names; the API speaks camelCase like everywhere else."""
    return None if mapping is None else {to_camel(key): value for key, value in mapping.items()}


def _session_factory(request: Request) -> sessionmaker[Session]:
    factory: sessionmaker[Session] = request.app.state.session_factory
    return factory


SessionFactory = Annotated[sessionmaker[Session], Depends(_session_factory)]


def _response(session: Session, batch: ImportBatch) -> BatchResponse:
    service.mark_if_interrupted(session, batch)
    samples = session.scalars(
        select(ImportRow.raw)
        .where(ImportRow.batch_id == batch.id)
        .order_by(ImportRow.line)
        .limit(5)
    )
    return BatchResponse(
        id=batch.id,
        file_name=batch.file_name,
        status=batch.status,
        headers=batch.headers,
        total_rows=batch.total_rows,
        processed_rows=batch.processed_rows,
        error=batch.error,
        mapping=camel(batch.mapping),
        suggested_mapping=camel(maps.suggest_mapping(batch.headers))
        if batch.mapping is None
        else None,
        sample_rows=list(samples),
        counts=service.counts(session, batch),
        created_at=batch.created_at,
        confirmed_at=batch.confirmed_at,
        reverted_at=batch.reverted_at,
    )


def _run(
    tasks: BackgroundTasks,
    factory: sessionmaker[Session],
    batch: ImportBatch,
    job: Callable[[Session, Any], None],
) -> None:
    """Small files run now; large ones after the response, in the background."""
    if batch.total_rows > service.BACKGROUND_THRESHOLD:
        tasks.add_task(service.run_in_background, factory, batch.id, job)
    else:
        service.run_in_background(factory, batch.id, job)


@router.post(
    "",
    status_code=status.HTTP_201_CREATED,
    response_model=BatchResponse,
    summary="Upload a CSV or .xlsx file",
)
async def upload(
    file: UploadFile, business: ManagedBusiness, user: CurrentUser, session: DbSession
) -> BatchResponse:
    data = await file.read(MAX_FILE_BYTES + 1)
    table = read_table(data)
    batch = service.create_batch(session, business, user, file.filename or "import", table)
    return _response(session, batch)


@router.get("", response_model=list[BatchResponse], summary="Recent imports")
def list_batches(business: CurrentBusiness, session: DbSession) -> list[BatchResponse]:
    batches = session.scalars(
        select(ImportBatch)
        .where(ImportBatch.business_id == business.id)
        .order_by(ImportBatch.created_at.desc())
        .limit(50)
    )
    return [_response(session, batch) for batch in batches]


@router.get(
    "/templates",
    response_model=list[TemplateResponse],
    summary="Built-in and saved column mappings",
)
def list_templates(business: CurrentBusiness, session: DbSession) -> list[TemplateResponse]:
    saved = session.scalars(
        select(MappingTemplate)
        .where(MappingTemplate.business_id == business.id, MappingTemplate.archived_at.is_(None))
        .order_by(MappingTemplate.name_key)
    )
    return [
        TemplateResponse(id=str(t.id), name=t.name, mapping=camel(t.mapping) or {}, preset=False)
        for t in saved
    ] + [
        TemplateResponse(
            id=key, name=preset["label"], mapping=camel(preset["mapping"]) or {}, preset=True
        )
        for key, preset in maps.PRESETS.items()
    ]


@router.get(
    "/{batch_id}", response_model=BatchResponse, summary="An import, with progress and counts"
)
def get_batch(batch_id: uuid.UUID, business: CurrentBusiness, session: DbSession) -> BatchResponse:
    return _response(session, get_item(session, ImportBatch, business.id, batch_id, "import"))


@router.put(
    "/{batch_id}/mapping",
    response_model=BatchResponse,
    summary="Set the column mapping and check every row",
)
def set_mapping(
    batch_id: uuid.UUID,
    body: MappingRequest,
    business: ManagedBusiness,
    session: DbSession,
    factory: SessionFactory,
    tasks: BackgroundTasks,
) -> BatchResponse:
    batch = get_item(session, ImportBatch, business.id, batch_id, "import")
    service.set_mapping(session, business, batch, body.mapping)
    if body.save_as:
        _save_template(session, business, body.save_as, batch.mapping or {})
    _run(tasks, factory, batch, lambda s, progress: service.validate(s, batch_id, progress))
    session.refresh(batch)
    return _response(session, batch)


def _save_template(
    session: Session, business: Business, name: str, mapping: dict[str, Any]
) -> None:
    existing = session.scalar(
        select(MappingTemplate).where(
            MappingTemplate.business_id == business.id,
            MappingTemplate.archived_at.is_(None),
            MappingTemplate.name_key == name.lower(),
        )
    )
    # Default categories belong to this business, not to the layout, so they aren't saved.
    layout = {k: v for k, v in mapping.items() if not k.startswith("default_")}
    if existing:
        existing.mapping = layout
        session.commit()
    else:
        add_item(
            session,
            MappingTemplate(business_id=business.id, name=name, mapping=layout),
            "mapping template",
        )


@router.get(
    "/{batch_id}/rows",
    response_model=Page[RowResponse],
    summary="Rows of an import, for the preview",
)
def list_rows(
    batch_id: uuid.UUID,
    business: CurrentBusiness,
    session: DbSession,
    page: Annotated[PageParams, Depends()],
    row_status: Annotated[list[RowStatus] | None, Query(alias="status")] = None,
) -> Page[RowResponse]:
    batch = get_item(session, ImportBatch, business.id, batch_id, "import")
    query = select(ImportRow).where(ImportRow.batch_id == batch.id)
    if row_status:
        query = query.where(ImportRow.status.in_(row_status))
    total = session.scalar(select(func.count()).select_from(query.subquery())) or 0
    rows = session.scalars(query.order_by(ImportRow.line).limit(page.limit).offset(page.offset))
    return Page[RowResponse](
        items=[RowResponse.model_validate(row) for row in rows],
        total=total,
        limit=page.limit,
        offset=page.offset,
    )


@router.patch(
    "/{batch_id}/rows/{row_id}", response_model=RowResponse, summary="Include or skip one row"
)
def set_include(
    batch_id: uuid.UUID,
    row_id: uuid.UUID,
    body: IncludeRequest,
    business: ManagedBusiness,
    session: DbSession,
) -> RowResponse:
    batch = get_item(session, ImportBatch, business.id, batch_id, "import")
    return RowResponse.model_validate(service.set_include(session, batch, row_id, body.include))


@router.post(
    "/{batch_id}/confirm",
    response_model=BatchResponse,
    summary="Create the transactions (all or nothing)",
)
def confirm(
    batch_id: uuid.UUID,
    business: ManagedBusiness,
    user: CurrentUser,
    session: DbSession,
    factory: SessionFactory,
    tasks: BackgroundTasks,
) -> BatchResponse:
    batch = get_item(session, ImportBatch, business.id, batch_id, "import")
    service.start_confirm(session, batch)
    actor_id = user.id
    _run(
        tasks, factory, batch, lambda s, progress: service.confirm(s, batch_id, actor_id, progress)
    )
    session.refresh(batch)
    return _response(session, batch)


@router.post(
    "/{batch_id}/revert",
    response_model=BatchResponse,
    summary="Undo a confirmed import (archives its transactions)",
)
def revert(
    batch_id: uuid.UUID, business: ManagedBusiness, user: CurrentUser, session: DbSession
) -> BatchResponse:
    batch = get_item(session, ImportBatch, business.id, batch_id, "import")
    service.revert(session, business, user, batch)
    return _response(session, batch)


@router.get(
    "/{batch_id}/errors.csv",
    response_class=Response,
    summary="Rows that won't be imported, with reasons",
)
def error_report(batch_id: uuid.UUID, business: CurrentBusiness, session: DbSession) -> Response:
    batch = get_item(session, ImportBatch, business.id, batch_id, "import")
    content = "﻿" + service.error_report(session, batch)
    return Response(
        content=content,
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="import-errors.csv"'},
    )
