"""The extension's explicit public paths and their host permission dependencies."""

from typing import Literal

from fastapi import Depends, HTTPException, Query, Request

from . import schemas as schema


def register_routes(router, workbench, *, principal, manager, summarize, invoke, body, bounded):
    """Attach tenant-mode routes without changing the legacy contract handlers."""
    library = "/libraries/{resource}"
    document = library + "/documents/{document}"
    tags = library + "/tags"

    @router.get("/libraries")
    async def list_libraries(request: Request, caller=Depends(principal)):
        return await summarize(request, caller, workbench.libraries)

    @router.post("/libraries", status_code=201)
    async def create_library(request: Request, caller=Depends(manager)):
        return await invoke(workbench.create_library(caller, await body(request, schema.LibraryCreate)))

    @router.get(library)
    async def get_library(resource: schema.ScopeId, request: Request, caller=Depends(principal)):
        return await summarize(request, caller, lambda principal: workbench.library_detail(principal, resource))

    @router.put(library)
    async def update_library(resource: schema.ScopeId, request: Request, caller=Depends(manager)):
        return await invoke(workbench.update_library(caller, resource, await body(request, schema.LibraryPatch)))

    @router.delete(library)
    async def delete_library(resource: schema.ScopeId, confirm_name: str = Query(min_length=1, max_length=255), caller=Depends(manager)):
        return await invoke(workbench.delete_library(caller, resource, confirm_name))

    @router.get(library + "/settings")
    async def library_settings(resource: schema.ScopeId, caller=Depends(manager)):
        return await invoke(workbench.library_settings(caller, resource))

    @router.put(library + "/settings")
    async def save_library_settings(resource: schema.ScopeId, request: Request, caller=Depends(manager)):
        return await invoke(workbench.library_settings(caller, resource, await body(request, schema.SettingsPatch)))

    @router.get(document)
    async def detail_document(resource: schema.ScopeId, document: schema.NativeId, caller=Depends(principal)):
        return await invoke(workbench.document(caller, resource, document))

    @router.get(document + "/edit")
    async def edit_document(resource: schema.ScopeId, document: schema.NativeId, caller=Depends(manager)):
        return await invoke(workbench.document(caller, resource, document, edit=True))

    @router.get(document + "/stages")
    async def document_stages(resource: schema.ScopeId, document: schema.NativeId, attempt: int | None = Query(default=None, ge=1, le=1_000_000), caller=Depends(manager)):
        return await invoke(workbench.document_stages(caller, resource, document, attempt))

    @router.put(document)
    async def save_document(resource: schema.ScopeId, document: schema.NativeId, request: Request, caller=Depends(manager)):
        return await invoke(workbench.document_change(caller, resource, document, "document_update", await body(request, schema.DocumentPatch)))

    @router.put(document + "/manual")
    async def save_manual_document(resource: schema.ScopeId, document: schema.NativeId, request: Request, caller=Depends(manager)):
        return await invoke(workbench.document_change(caller, resource, document, "document_update_manual", await body(request, schema.ManualPatch)))

    @router.delete(document, status_code=202)
    async def delete_document(resource: schema.ScopeId, document: schema.NativeId, caller=Depends(manager)):
        return await invoke(workbench.document_change(caller, resource, document, "document_delete"))

    @router.put(document + "/tags")
    async def set_document_tags(resource: schema.ScopeId, document: schema.NativeId, request: Request, caller=Depends(manager)):
        return await invoke(workbench.document_change(caller, resource, document, "document_tags_update", await body(request, schema.DocumentTags)))

    @router.get(tags)
    async def list_tags(resource: schema.ScopeId, caller=Depends(principal)):
        return await invoke(workbench.tags(caller, resource))

    @router.post(tags, status_code=201)
    async def create_tag(resource: schema.ScopeId, request: Request, caller=Depends(manager)):
        return await invoke(workbench.tag_change(caller, resource, "tag_create", body=await body(request, schema.TagCreate)))

    @router.put(tags + "/{tag}")
    async def update_tag(resource: schema.ScopeId, tag: schema.NativeId, request: Request, caller=Depends(manager)):
        return await invoke(workbench.tag_change(caller, resource, "tag_update", tag=tag, body=await body(request, schema.TagPatch)))

    @router.delete(tags + "/{tag}")
    async def delete_tag(resource: schema.ScopeId, tag: schema.NativeId, request: Request, caller=Depends(manager)):
        # The upstream query switches can also delete tagged content, so reject
        # all query/body input here instead of accepting a deprecated flag.
        if request.query_params or await bounded(request, 1024):
            raise HTTPException(422, "Tag deletion accepts no query or body")
        return await invoke(workbench.tag_change(caller, resource, "tag_delete", tag=tag))

    @router.get("/models")
    async def list_models(caller=Depends(manager)):
        return await invoke(workbench.models(caller))

    @router.post("/models", status_code=201)
    async def create_model(request: Request, caller=Depends(manager)):
        return await invoke(workbench.create_model(caller, await body(request, schema.ModelCreate)))

    # The static providers route must be registered before the model ID route.
    @router.get("/models/providers")
    async def providers(model_type: schema.ModelType | None = None, caller=Depends(manager)):
        return await invoke(workbench.model_providers(caller, model_type))

    @router.post("/models/catalog/resolve")
    async def resolve_catalog(request: Request, caller=Depends(manager)):
        return await invoke(workbench.model_probe(caller, "model_catalog_resolve", await body(request, schema.CatalogResolve)))

    @router.post("/models/tests/{test}")
    async def test_model(test: Literal["text", "embedding", "rerank"], request: Request, caller=Depends(manager)):
        return await invoke(workbench.model_probe(caller, f"model_test_{test}", await body(request, schema.ModelTest)))

    @router.post("/models/{model}/test")
    async def test_saved_model(model: schema.NativeId, request: Request, caller=Depends(manager)):
        if request.query_params or await bounded(request, 1024):
            raise HTTPException(422, "Saved model tests accept no query or body")
        return await invoke(workbench.saved_model_probe(caller, model))

    @router.post("/models/{model}/test-key")
    async def test_replacement_model_key(model: schema.NativeId, request: Request, caller=Depends(manager)):
        if request.query_params:
            raise HTTPException(422, "Model test does not accept query parameters")
        draft = await body(request, schema.SavedModelTestKey)
        return await invoke(workbench.saved_model_probe(caller, model, api_key=draft.api_key))

    @router.get("/models/{model}")
    async def get_model(model: schema.NativeId, caller=Depends(manager)):
        return await invoke(workbench.model(caller, model))

    @router.put("/models/{model}")
    async def update_model(model: schema.NativeId, request: Request, caller=Depends(manager)):
        return await invoke(workbench.change_model(caller, model, "models_update", await body(request, schema.ModelPatch)))

    @router.delete("/models/{model}")
    async def delete_model(model: schema.NativeId, caller=Depends(manager)):
        async def delete():
            from deerflow_extension_knowledge_suite.management.administration import WeKnoraModelInUse

            try:
                return await workbench.change_model(caller, model, "models_delete")
            except WeKnoraModelInUse as exc:
                # Adapter-projected reference groups only; never echo its raw
                # request or provider error response.
                raise HTTPException(409, {"code": "model_in_use", "message": "Model is still in use", "usage": exc.details}) from None

        return await invoke(delete())

    @router.put("/models/{model}/credentials")
    async def save_credentials(model: schema.NativeId, request: Request, caller=Depends(manager)):
        return await invoke(workbench.change_model(caller, model, "credentials_set", await body(request, schema.Credentials)))

    @router.delete("/models/{model}/credentials/{field}", status_code=204)
    async def clear_credential(model: schema.NativeId, field: Literal["api_key", "app_secret"], caller=Depends(manager)):
        await invoke(workbench.change_model(caller, model, "credentials_clear", field=field))
