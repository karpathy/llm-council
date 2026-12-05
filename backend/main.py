"""FastAPI backend for LLM Council."""

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse
from pydantic import BaseModel
from typing import List, Dict, Any
import uuid
import json
import asyncio
from contextlib import aclosing

from . import memory, storage
from .council import generate_conversation_title, stage1_collect_responses, stage2_collect_rankings, stage3_synthesize_final, calculate_aggregate_rankings

app = FastAPI(title="LLM Council API")

# Enable CORS for local development
app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:5173", "http://localhost:3000"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


class CreateConversationRequest(BaseModel):
    """Request to create a new conversation."""
    pass


class SendMessageRequest(BaseModel):
    """Request to send a message in a conversation."""
    content: str


class ConversationMetadata(BaseModel):
    """Conversation metadata for list view."""
    id: str
    created_at: str
    title: str
    message_count: int


class Conversation(BaseModel):
    """Full conversation with all messages."""
    id: str
    created_at: str
    title: str
    messages: List[Dict[str, Any]]


@app.get("/")
async def root():
    """Health check endpoint."""
    return {"status": "ok", "service": "LLM Council API"}


@app.get("/api/conversations", response_model=List[ConversationMetadata])
async def list_conversations():
    """List all conversations (metadata only)."""
    return storage.list_conversations()


@app.post("/api/conversations", response_model=Conversation)
async def create_conversation(request: CreateConversationRequest):
    """Create a new conversation."""
    conversation_id = str(uuid.uuid4())
    conversation = storage.create_conversation(conversation_id)
    return conversation


@app.get("/api/conversations/{conversation_id}", response_model=Conversation)
async def get_conversation(conversation_id: str):
    """Get a specific conversation with all its messages."""
    conversation = storage.get_conversation(conversation_id)
    if conversation is None:
        raise HTTPException(status_code=404, detail="Conversation not found")
    return conversation


_active_chats: set[str] = set()


def _prepare_local(conversation_id, question):
    conversation = storage.get_conversation(conversation_id)
    if conversation is None:
        raise HTTPException(404, "Conversation not found")
    if not question.strip():
        raise HTTPException(400, "A non-empty user message is required.")
    try:
        history = memory.conversation_history(conversation["messages"], question)
    except ValueError as exc:
        raise HTTPException(413, str(exc)) from exc
    return len(conversation["messages"]), history


async def _local_events(conversation_id, question, count, history):
    if conversation_id in _active_chats:
        raise HTTPException(409, "A reply is already in progress in this conversation.")
    _active_chats.add(conversation_id)
    title_task = None
    try:
        try:
            storage.begin_exchange(conversation_id, count, question)
        except storage.ConversationChanged as exc:
            raise HTTPException(409, str(exc)) from exc
        if not count:
            title_task = asyncio.create_task(generate_conversation_title(question))
        yield {"type": "stage1_start"}
        members = await stage1_collect_responses(question, history=history)
        yield {"type": "stage1_complete", "data": members}
        reviews, labels = [], {}
        if members:
            yield {"type": "stage2_start"}
            reviews, labels = await stage2_collect_rankings(question, members, history=history)
        metadata = {"label_to_model": labels, "aggregate_rankings": calculate_aggregate_rankings(reviews, labels)}
        yield {"type": "stage2_complete", "data": reviews, "metadata": metadata}
        if members:
            yield {"type": "stage3_start"}
            chair = await stage3_synthesize_final(
                question, members, reviews, history=history, label_to_model=labels
            )
        else:
            chair = {"model": "error", "response": "All models failed to respond. Please try again."}

        title = None
        if title_task:
            try:
                title = await title_task
            except Exception:
                pass  # A title is optional; keep the completed conversation.
        answer = {"stage1": members, "stage2": reviews, "stage3": chair, "metadata": metadata}
        try:
            storage.finish_exchange(conversation_id, count, answer, title)
        except storage.ConversationChanged as exc:
            raise HTTPException(409, str(exc)) from exc
        yield {"type": "stage3_complete", "data": chair}
        if title:
            yield {"type": "title_complete", "data": {"title": title}}
        yield {"type": "complete"}
    finally:
        _active_chats.discard(conversation_id)
        if title_task is not None:
            title_task.cancel()
            await asyncio.gather(title_task, return_exceptions=True)


@app.post("/api/conversations/{conversation_id}/message")
async def send_message(conversation_id: str, request: SendMessageRequest):
    question = request.content
    count, history = await asyncio.to_thread(_prepare_local, conversation_id, question)
    result = {}
    async with aclosing(_local_events(conversation_id, question, count, history)) as events:
        async for event in events:
            if event["type"] in {"stage1_complete", "stage2_complete", "stage3_complete"}:
                result[event["type"].split("_")[0]] = event["data"]
            if "metadata" in event:
                result["metadata"] = event["metadata"]
    return result


@app.post("/api/conversations/{conversation_id}/message/stream")
async def send_message_stream(conversation_id: str, request: SendMessageRequest):
    question = request.content
    count, history = await asyncio.to_thread(_prepare_local, conversation_id, question)
    if conversation_id in _active_chats:
        raise HTTPException(409, "A reply is already in progress in this conversation.")

    async def stream():
        async with aclosing(_local_events(conversation_id, question, count, history)) as events:
            try:
                async for event in events:
                    yield f"data: {json.dumps(event)}\n\n"
            except Exception as exc:
                message = exc.detail if isinstance(exc, HTTPException) else "Unable to complete the council run."
                yield f"data: {json.dumps({'type': 'error', 'message': message})}\n\n"

    return StreamingResponse(stream(), media_type="text/event-stream", headers={"Cache-Control": "no-cache"})


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8001)
