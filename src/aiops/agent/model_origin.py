"""提取 OpenAI 兼容网关响应里的真实模型。"""

from langchain_openai import ChatOpenAI
from openai import BaseModel

from aiops.agent.delegation import CURRENT_CONTEXT, CURRENT_DELEGATION, CURRENT_EXECUTION


class GatewayChatOpenAI(ChatOpenAI):
    def _create_chat_result(self, response, generation_info=None):
        execution = CURRENT_EXECUTION.get()
        result = super()._create_chat_result(response, generation_info)
        if execution is None:
            return result
        body = (
            response.model_dump(include={"model"}, exclude_unset=True)
            if isinstance(response, BaseModel)
            else response
        )
        model = body.get("model") if isinstance(body, dict) else None
        execution.record_model(model)
        if CURRENT_DELEGATION.get() is not None and result.llm_output is not None:
            # 用已证实的 model 替换 Chat Completions 可能回填的请求别名。
            result.llm_output["model_name"] = model if isinstance(model, str) else None
        return result

    async def _agenerate(self, *args, **kwargs):
        result = await super()._agenerate(*args, **kwargs)
        execution = CURRENT_EXECUTION.get()
        if execution is None:
            return result
        if result.llm_output is not None:
            model = result.llm_output.get("model_name")
        elif result.generations:
            # Responses API 的 model 直接来自网关响应。
            model = result.generations[0].message.response_metadata.get("model")
            execution.record_model(model)
        else:
            return result
        ctx, delegation_id = CURRENT_CONTEXT.get(), CURRENT_DELEGATION.get()
        if (
            ctx is not None
            and delegation_id is not None
            and isinstance(model, str)
            and model.strip()
        ):
            # 由运行作用域统一校验它负责的租约。
            async with ctx.ledger() as (ledger, _):
                await ledger.record_delegation_model(delegation_id, model)
        return result
