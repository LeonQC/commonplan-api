"""Session composition for a streaming answer's background execution."""
from contextlib import contextmanager

from app.database import SessionLocal
from app.repositories.retrieval_repository import get_retrieval_repository
from app.repositories.user_repository import get_user_repository
from app.repositories.workspace_repository import get_workspace_repository
from app.services.retrieval_service import (
    RetrievalForbidden,
    get_agentic_answer_model,
    get_grounded_answer_provider,
    get_query_embedding_provider,
    get_retrieval_service,
)
from app.services.workspace_service import get_workspace_service


@contextmanager
def open_retrieval_session(user_id: int):
    # FastAPI closes yield dependencies before streaming on the pinned version.
    # The background execution owns its session; queries remain repository-only.
    with SessionLocal() as db:
        user = get_user_repository(db).get_by_id(user_id)
        if not user or user.is_deleted:
            raise RetrievalForbidden
        service = get_retrieval_service(
            get_retrieval_repository(db),
            get_workspace_service(get_workspace_repository(db)),
            get_query_embedding_provider(),
            get_grounded_answer_provider(),
            get_agentic_answer_model(),
        )
        yield user, service
