from app.core import ai_models
from pydantic import BaseModel
from typing import List, Optional, Union, Any


class ChatMessage(BaseModel):
    role: str = "user"
    content: Union[str, List[dict], Any]  # Support both text and vision (image_url) content


class ChatModel(BaseModel):
    model: str = ai_models.SMALL
    messages: List[ChatMessage]
    temperature: float = 0.5
    max_tokens: Optional[int] = None
    reasoning_effort: Optional[str] = None


class EmbeddingModel(BaseModel):
    input: str  # AIService.create_embedding picks the embedding model itself


class ImageModel(BaseModel):
    model: str = "image-dalle"
    prompt: str
    n: int = 1
    size: str = "1024x1024"


class AudioModel(BaseModel):
    url: str


class PlainText(BaseModel):
    text: str


class SentimentResponse(BaseModel):
    score: float
    magnitude: float
    sentiment: str  # "positive", "neutral", or "negative"


class NextStepAction(BaseModel):
    """Single actionable next step for a lead"""
    step_id: str
    action: str
    reasoning: str
    priority: str  # "high", "medium", "low"
    confidence: float  # 0.0 to 1.0
    platform: Optional[str] = None
    completed: bool = False


class AINextStepsResponse(BaseModel):
    """AI-generated next steps for a lead based on user's goal"""
    steps: List[NextStepAction]
    summary: str
    based_on_goal: str
