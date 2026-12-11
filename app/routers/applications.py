from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.database import get_db
from app.models.application import Application
from app.models.participant import Participant
from app.models.payment import Payment
from app.observability import STATUS_CHANGES, log_event
from app.schemas.application import (
    ApplicationCreate,
    ApplicationResponse,
    ApplicationUpdate,
)
from app.services.rules import BusinessRuleError, ensure_application_status_allowed

router = APIRouter()

DbSession = Annotated[Session, Depends(get_db)]


@router.post(
    "/",
    response_model=ApplicationResponse,
    status_code=status.HTTP_201_CREATED,
)
def create_application(
    application_data: ApplicationCreate,
    db: DbSession,
):
    participant = (
        db.query(Participant)
        .filter(Participant.id == application_data.participant_id)
        .first()
    )

    if not participant:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Participant not found",
        )

    application = Application(
        participant_id=application_data.participant_id,
        status="pending",
    )

    db.add(application)
    db.commit()
    db.refresh(application)

    STATUS_CHANGES.labels(application.status).inc()
    log_event(
        "application_created",
        message="Заявка подана",
        application_id=application.id,
        participant_id=application.participant_id,
        new_status=application.status,
    )
    return application


@router.get(
    "/",
    response_model=list[ApplicationResponse],
)
def get_applications(
    db: DbSession,
):
    return db.query(Application).all()


@router.get(
    "/{application_id}",
    response_model=ApplicationResponse,
)
def get_application(
    application_id: int,
    db: DbSession,
):
    application = db.query(Application).filter(Application.id == application_id).first()

    if not application:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Application not found",
        )

    return application


@router.put(
    "/{application_id}",
    response_model=ApplicationResponse,
)
def update_application(
    application_id: int,
    application_data: ApplicationUpdate,
    db: DbSession,
):
    application = db.query(Application).filter(Application.id == application_id).first()

    if not application:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Application not found",
        )

    payment_statuses = db.scalars(
        select(Payment.status).where(
            Payment.participant_id == application.participant_id
        )
    ).all()

    try:
        ensure_application_status_allowed(application_data.status, payment_statuses)
    except BusinessRuleError as error:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=error.detail,
        ) from None

    old_status = application.status
    application.status = application_data.status
    application.rejection_reason = application_data.rejection_reason

    db.commit()
    db.refresh(application)

    if old_status != application.status:
        STATUS_CHANGES.labels(application.status).inc()
        log_event(
            "application_status_changed",
            message="Статус заявки изменён",
            application_id=application.id,
            participant_id=application.participant_id,
            old_status=old_status,
            new_status=application.status,
        )

    return application


@router.delete(
    "/{application_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
def delete_application(
    application_id: int,
    db: DbSession,
):
    application = db.query(Application).filter(Application.id == application_id).first()

    if not application:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Application not found",
        )

    db.delete(application)
    db.commit()
