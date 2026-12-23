from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, status

from app.auth.rbac import CurrentSession, ScopedDbSession, forbid_super_admin
from app.auth.session_store import AuthSessionData
from app.schemas.agent import (
    AgentAskRequest,
    AgentAskResponse,
    TenantApiKeyStatusResponse,
    TenantApiKeyUpdateRequest,
)
from app.services import byok_service
from app.services.agent_service import AnthropicClientFactory, run_rag_agent

router = APIRouter(prefix="/api/agent", tags=["AI Agent & BYOK"])


def require_content_admin(current_session: CurrentSession) -> AuthSessionData:
    """Restrict tenant BYOK key management exclusively to Content Admins."""
    if current_session.role_type != "content_admin":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only Content Admins can manage the organization Claude API key.",
        )
    return current_session


def get_anthropic_client_factory() -> AnthropicClientFactory | None:
    """Return None to use default AsyncAnthropic; override in tests for offline mocking."""
    return None


SuperAdminSession = Annotated[AuthSessionData, Depends(require_content_admin)]
ContentSession = Annotated[AuthSessionData, Depends(forbid_super_admin)]
ClientFactoryDep = Annotated[AnthropicClientFactory | None, Depends(get_anthropic_client_factory)]


@router.get("/config/api-key", response_model=TenantApiKeyStatusResponse)
async def get_api_key_status(
    session: SuperAdminSession,
    db: ScopedDbSession,
) -> TenantApiKeyStatusResponse:
    """Inspect masked BYOK Claude API key status for the Super Admin's organization."""
    return await byok_service.get_tenant_api_key_status(db, session)


@router.put("/config/api-key", response_model=TenantApiKeyStatusResponse)
async def put_api_key(
    payload: TenantApiKeyUpdateRequest,
    session: SuperAdminSession,
    db: ScopedDbSession,
) -> TenantApiKeyStatusResponse:
    """Store or rotate the encrypted BYOK Claude API key for the Super Admin's organization."""
    return await byok_service.set_tenant_api_key(db, session, payload.api_key)


@router.delete("/config/api-key", response_model=TenantApiKeyStatusResponse)
async def delete_api_key(
    session: SuperAdminSession,
    db: ScopedDbSession,
) -> TenantApiKeyStatusResponse:
    """Remove the stored BYOK Claude API key for the Super Admin's organization."""
    return await byok_service.clear_tenant_api_key(db, session)


@router.post("/ask", response_model=AgentAskResponse)
async def post_ask_agent(
    payload: AgentAskRequest,
    session: ContentSession,
    db: ScopedDbSession,
    client_factory: ClientFactoryDep,
) -> AgentAskResponse:
    """Answer a question using hybrid RAG search and the tenant's Claude BYOK key."""
    encrypted_key = await byok_service.get_tenant_encrypted_key(db, session.tenant_id)
    return await run_rag_agent(
        db,
        session,
        payload,
        encrypted_tenant_key=encrypted_key,
        client_factory=client_factory,
    )