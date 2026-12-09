"""Use the same signed-in Responses provider as the production CLI."""
import asyncio
from contextvars import ContextVar
import hashlib
import json
from uuid import uuid4

from chatgpt_auth import ChatGPTAuth
from connection_run import log
from main import data_directory
from responses import Responses

trace_directory = ContextVar("exam_trace_directory", default=None)


class ExamResponses(Responses):
    async def generate(self, model, effort, instructions, messages, tools):
        if (model, effort) != ("gpt-6-luna", "medium"):
            raise ValueError("The exam uses gpt-6-luna at medium effort")
        directory = trace_directory.get()
        request = uuid4().hex
        if directory is not None:
            packet = json.dumps([model, effort, instructions, messages, tools], ensure_ascii=False).encode()
            log(directory, event="provider_request", request=request, model=model, effort=effort,
                input_sha256=hashlib.sha256(packet).hexdigest())
        try:
            response = await super().generate(model, effort, instructions, messages, tools)
        except (Exception, asyncio.CancelledError) as exc:
            if directory is not None:
                log(directory, event="provider_failure", request=request, error=type(exc).__name__)
            raise
        if directory is not None:
            log(directory, event="provider_response", request=request, response_id=response.get("id"),
                response_model=response.get("model"), usage=response.get("usage"))
        return response


async def create_provider():
    auth = ChatGPTAuth(data_directory() / "chatgpt")
    account = (await asyncio.to_thread(auth.status)).get("active")

    async def refresh():
        return await asyncio.to_thread(auth.token, account)

    return ExamResponses(await refresh(), refresh=refresh)
