import uuid

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from src.agent.agent import chat
from src.agent.session import ConversationSession, session_store
from src.agent.tools import build_tools
from src.auth.models import User
from src.auth.service import get_current_user
from src.database import get_session
from src.wallet.repository import WalletRepository

router = APIRouter()


class ChatRequest(BaseModel):
    message: str
    session_id: uuid.UUID | None = None


class ChatResponse(BaseModel):
    session_id: uuid.UUID
    answer: str


class SessionResponse(BaseModel):
    session_id: uuid.UUID
    messages: list[dict]


def _render(message) -> dict:
    """Flattens a LangChain message into something JSON-serialisable.

    Tool calls and tool results are summarised rather than dumped: the raw
    payloads are an internal detail, and echoing them back would hand the caller
    a second copy of their data in an unversioned shape.
    """
    role = {"human": "user", "ai": "assistant"}.get(message.type, message.type)

    content = message.content
    if not isinstance(content, str):
        content = str(content)

    rendered = {"role": role, "content": content}

    tool_calls = getattr(message, "tool_calls", None)
    if tool_calls:
        rendered["tool_calls"] = [call["name"] for call in tool_calls]

    return rendered


@router.post("/chat", response_model=ChatResponse)
async def agent_chat(
    body: ChatRequest,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
):
    # get_or_create verifies ownership: passing someone else's session_id yields
    # a fresh session rather than access to theirs (A-04).
    conversation = session_store.get_or_create(body.session_id, current_user.id)

    # Tools are rebuilt per request as a closure over the authenticated user, so
    # a session can never outlive the identity it was created for.
    tools = build_tools(WalletRepository(session), current_user.id)

    answer = await chat(body.message, conversation, tools)

    return ChatResponse(session_id=conversation.id, answer=answer)


@router.get("/sessions/{session_id}", response_model=SessionResponse)
async def get_session_history(
    session_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
):
    conversation: ConversationSession | None = session_store.get(session_id)

    # A missing session and someone else's session return the same 404 on
    # purpose: distinguishing them would confirm that a given id exists.
    if conversation is None or conversation.user_id != current_user.id:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Session not found"
        )

    return SessionResponse(
        session_id=conversation.id,
        messages=[_render(message) for message in conversation.messages],
    )
