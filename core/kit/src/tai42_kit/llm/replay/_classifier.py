"""A classifier that answers from recordings."""

from langchain_core.runnables import Runnable, RunnableConfig, RunnableLambda
from pydantic import BaseModel

from tai42_kit.llm.replay._calls import active_replay
from tai42_kit.llm.replay._key import classifier_projection


def replayed_classifier[Request: BaseModel, Response: BaseModel](
    pipeline: Runnable[Request, Response], *, model: str, response_type: type[Response]
) -> Runnable[Request, Response]:
    """``pipeline`` answered from recordings; ``pipeline`` itself unless a replay mode is on."""
    replay = active_replay()
    if replay is None:
        return pipeline

    def invoke(request: Request, config: RunnableConfig) -> Response:
        call = replay.open(classifier_projection(model, request.model_dump(mode="json")))
        response = call.recorded
        if response is None:
            response = call.record(pipeline.invoke(request, config).model_dump(mode="json"))
        return response_type.model_validate(response)

    async def ainvoke(request: Request, config: RunnableConfig) -> Response:
        call = replay.open(classifier_projection(model, request.model_dump(mode="json")))
        response = call.recorded
        if response is None:
            response = call.record((await pipeline.ainvoke(request, config)).model_dump(mode="json"))
        return response_type.model_validate(response)

    return RunnableLambda(invoke, afunc=ainvoke, name="classifier_replay")
