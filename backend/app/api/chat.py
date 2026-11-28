"""Chat endpoint for the local educational chart assistant."""

from fastapi import APIRouter

from app.models.schemas import ChatRequest, ChatResponse
from app.services.chat_service import handle_chat

router = APIRouter(tags=["chat"])


@router.post("/api/chat", response_model=ChatResponse)
def chat(request: ChatRequest) -> ChatResponse:
    """Answer a chart question using grounded, rule-based educational analysis."""
    return handle_chat(request)
