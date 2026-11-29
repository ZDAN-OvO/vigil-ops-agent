"""提取 OpenAI 兼容网关响应里的真实模型。"""

from langchain_openai import ChatOpenAI
from openai import BaseModel

from aiops.agent.delegation import CURRENT_EXECUTION


class GatewayChatOpenAI(ChatOpenAI):
    def _create_chat_result(self, response, generation_info=None):
        execution = CURRENT_EXECUTION.get()
        # Chat Completions 转成消息时，缺失的 model 可能回填请求别名。
        body = (
            response.model_dump(exclude_unset=True) if isinstance(response, BaseModel) else response
        )
        model = body.get("model") if isinstance(body, dict) else None
        result = super()._create_chat_result(response, generation_info)
        if execution is not None:
            execution.record_model(model)
        return result

    async def _agenerate(self, *args, **kwargs):
        result = await super()._agenerate(*args, **kwargs)
        execution = CURRENT_EXECUTION.get()
        if execution is not None and result.generations:
            # Responses API 的 model 直接来自网关响应。
            execution.record_model(result.generations[0].message.response_metadata.get("model"))
        return result
