"""Keeps the summary of a chat's older turns up to date, after a reply was sent (app/conversation/context.py).
Runs on the `correlate` queue, whose worker already talks to the text model."""

from app.celery_app import celery_app
from app.db import SessionLocal


@celery_app.task(name="app.tasks.conversation.refresh")
def refresh(conversation_id: str) -> None:
    from app.conversation.context import refresh_summary
    from app.tasks.correlate import _text_llm

    session = SessionLocal()
    try:
        refresh_summary(session, conversation_id, _text_llm)
    finally:
        session.close()
