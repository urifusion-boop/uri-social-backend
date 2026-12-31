"""One way to ask an OpenAI chat model for JSON, whichever generation it is.

GPT-5-family models take max_completion_tokens (which also covers their hidden reasoning) and
reject a custom temperature; gpt-4o-family models take max_tokens and temperature. Callers say
what they want and this picks the right parameters.
"""
import json
from typing import Optional

_REASONING_PREFIXES = ("gpt-5", "gpt-6", "o1", "o3", "o4")


def is_reasoning_model(model: str) -> bool:
    return model.startswith(_REASONING_PREFIXES)


def request_args(model: str, max_output: int, temperature: float = 0.2,
                 reasoning_effort: Optional[str] = "low") -> dict:
    if is_reasoning_model(model):
        args = {"max_completion_tokens": max(max_output, 600) + 1600}   # room for reasoning
        if reasoning_effort:
            args["reasoning_effort"] = reasoning_effort
        return args
    return {"max_tokens": max_output, "temperature": temperature}


async def chat_json(model: str, system: str, user: str, *, max_output: int = 600, temperature: float = 0.2,
                    reasoning_effort: Optional[str] = "low", timeout: float = 45, api_key: Optional[str] = None,
                    usage_sink: Optional[list] = None, retries: int = 2) -> dict:
    import openai
    from app.core.config import settings

    client = openai.AsyncOpenAI(api_key=api_key or settings.openai_key_for("onebox"), max_retries=retries)
    kwargs = request_args(model, max_output, temperature, reasoning_effort)
    try:
        resp = await client.chat.completions.create(
            model=model, response_format={"type": "json_object"},
            messages=[{"role": "system", "content": system}, {"role": "user", "content": user}],
            timeout=timeout, **kwargs)
    except openai.BadRequestError as e:
        # A model that doesn't take reasoning_effort: ask again without it.
        if "reasoning_effort" in kwargs and "reasoning" in str(e).lower():
            kwargs.pop("reasoning_effort")
            resp = await client.chat.completions.create(
                model=model, response_format={"type": "json_object"},
                messages=[{"role": "system", "content": system}, {"role": "user", "content": user}],
                timeout=timeout, **kwargs)
        else:
            raise
    if usage_sink is not None and getattr(resp, "usage", None):
        usage_sink.append((model, resp.usage.prompt_tokens or 0, resp.usage.completion_tokens or 0))
    return json.loads(resp.choices[0].message.content or "{}")
