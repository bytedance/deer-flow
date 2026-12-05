"""Authorize a saved model diagnosis."""


class ModelDiagnostics:
    async def debug_model(self, principal, model, request):
        policy_revision, connection, _ = await self._without_library(principal)
        await self._check_revision(principal, policy_revision, connection)
        return await self._provider_operations(connection, manage=True).debug_model(
            model,
            confirm_cost=request.confirm_cost,
            input=request.input,
            documents=request.documents,
            options=request.options.model_dump(exclude_none=True) if request.options else None,
        )
