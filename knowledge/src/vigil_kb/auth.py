from contextvars import ContextVar
from hashlib import sha256
from hmac import compare_digest

from starlette.datastructures import Headers
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from vigil_kb.config import TokenBinding
from vigil_kb.models import AccessContext, KnowledgeError

access_context: ContextVar[AccessContext] = ContextVar("kb_access_context")


class BearerAuth:
    def __init__(self, app: ASGIApp, tokens: tuple[TokenBinding, ...]):
        self.app = app
        self.bindings = {
            sha256(binding.token.get_secret_value().encode()).digest(): AccessContext(
                tenant_id=binding.tenant_id,
                acl_roles=binding.acl_roles,
                allowed_environments=binding.allowed_environments,
            )
            for binding in tokens
        }
        if not tokens or len(self.bindings) != len(tokens):
            raise KnowledgeError("KB_TOKENS 必须配置至少一个有效且唯一的令牌")

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        authorization = Headers(scope=scope).getlist("authorization")
        if not authorization:
            response = JSONResponse(
                {"error": "bearer_required"},
                status_code=401,
                headers={"WWW-Authenticate": "Bearer"},
            )
            await response(scope, receive, send)
            return
        scheme, separator, token = authorization[0].partition(" ")
        matched = None
        if len(authorization) == 1 and scheme.lower() == "bearer" and separator and token:
            digest = sha256(token.encode()).digest()
            for expected, context in self.bindings.items():
                if compare_digest(digest, expected):
                    matched = context
        if matched is None:
            await JSONResponse({"error": "invalid_bearer"}, status_code=403)(scope, receive, send)
            return
        context_token = access_context.set(matched)
        try:
            await self.app(scope, receive, send)
        finally:
            access_context.reset(context_token)
