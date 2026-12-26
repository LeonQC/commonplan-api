FROM python:3.12-slim AS base
WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
COPY requirements-common.txt .

# Each runtime starts from the same bare Python base. No full app copy in a runtime.
FROM base AS bff
COPY requirements-bff.txt .
RUN pip install --no-cache-dir -r requirements-bff.txt
COPY app/__init__.py app/config.py app/database.py app/bff.py app/auth_routes.py app/browser_session.py app/browser_schemas.py ./app/
COPY app/services/__init__.py app/services/auth_service_client.py app/services/browser_auth_session_service.py ./app/services/
COPY app/repositories/__init__.py app/repositories/browser_auth_session_repository.py ./app/repositories/
COPY app/infrastructure/__init__.py app/infrastructure/service_proxy.py ./app/infrastructure/
CMD ["uvicorn", "app.bff:app", "--host", "0.0.0.0", "--port", "8000", "--no-access-log"]

# Shared database declarations and access checks, not the other services' entrypoints.
FROM base AS domain
COPY app/__init__.py app/config.py app/database.py app/models.py ./app/
COPY app/repositories/__init__.py app/repositories/errors.py ./app/repositories/
COPY app/infrastructure/__init__.py ./app/infrastructure/

FROM domain AS identity
COPY app/auth.py ./app/
COPY app/services/__init__.py app/services/access_token_verifier.py app/services/user_service.py app/services/workspace_service.py ./app/services/
COPY app/repositories/user_repository.py app/repositories/workspace_repository.py ./app/repositories/

FROM identity AS rag
COPY requirements-rag.txt .
RUN pip install --no-cache-dir -r requirements-rag.txt
COPY app/ai_rag.py app/retrieval_routes.py app/retrieval_schemas.py app/embedding_profiles.py app/embeddings.py ./app/
COPY app/retrieval/ ./app/retrieval/
COPY app/services/retrieval_service.py ./app/services/
COPY app/repositories/retrieval_repository.py ./app/repositories/
COPY app/infrastructure/retrieval_session.py ./app/infrastructure/
CMD ["uvicorn", "app.ai_rag:app", "--host", "0.0.0.0", "--port", "8002", "--no-access-log"]

FROM identity AS api
COPY requirements-api.txt .
RUN pip install --no-cache-dir -r requirements-api.txt
COPY app/knowledge_types.py ./app/
COPY app/repositories/knowledge_index_job_repository.py ./app/repositories/
COPY app/main.py app/schemas.py app/events.py app/presenters.py app/retrieval_proxy.py ./app/
COPY app/attachment_routes.py app/collaboration_routes.py app/github_routes.py app/issue_routes.py app/project_routes.py app/storage_routes.py app/summary_routes.py app/view_notification_routes.py app/workspace_routes.py ./app/
COPY app/services/attachment_service.py app/services/collaboration_service.py app/services/github_service.py app/services/issue_service.py app/services/project_service.py app/services/resource_policy.py app/services/session_service.py app/services/summary_service.py app/services/view_notification_service.py ./app/services/
COPY app/repositories/application_session_repository.py app/repositories/attachment_repository.py app/repositories/collaboration_repository.py app/repositories/github_repository.py app/repositories/issue_repository.py app/repositories/outbox_repository.py app/repositories/project_repository.py app/repositories/view_notification_repository.py ./app/repositories/
COPY app/infrastructure/object_storage.py app/infrastructure/redis.py app/infrastructure/service_proxy.py ./app/infrastructure/
COPY app/operators/ ./app/operators/
COPY app/stores/ ./app/stores/
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--no-access-log"]

# The API image also runs the one-off Alembic job. Only share the vault table mapping.
COPY app/browser_session.py ./app/
COPY alembic.ini .
COPY alembic ./alembic

FROM domain AS ingestion
COPY requirements-ingestion.txt .
RUN pip install --no-cache-dir -r requirements-ingestion.txt
COPY app/knowledge_types.py ./app/
COPY app/embedding_profiles.py app/embeddings.py ./app/
COPY app/ingestion/ ./app/ingestion/
COPY app/infrastructure/event_bus.py app/infrastructure/object_storage.py ./app/infrastructure/
COPY app/repositories/ingestion_repository.py app/repositories/knowledge_index_job_repository.py app/repositories/knowledge_repository.py ./app/repositories/
CMD ["python", "-m", "app.ingestion.worker"]

# Only the test environment needs the entire app.
FROM base AS test
COPY requirements*.txt ./
RUN pip install --no-cache-dir -r requirements-dev.txt
COPY alembic.ini .
COPY alembic ./alembic
COPY app ./app
CMD ["pytest", "-q"]
