"""Sync control routes of the Local backend: status, comparison and its confirmation, sync now, pause and
resume, disconnect, conflicts and their resolution, integrity reports.

Writes are protected like every Local write (own origin and ``X-Inventory-Local``, or the API token).
No answer contains the credential secret.
"""

from fastapi import Request, Response

from ..contract import ApiResponse, ApiRouter, error_response, read_json
from ..sync.control import SyncControl, SyncRefused

NO_STORE = {"Cache-Control": "no-store"}


def _refused(error: SyncRefused) -> ApiResponse:
    return error_response(error.status, error.detail(), headers=NO_STORE)


def sync_routes(control: SyncControl) -> ApiRouter:
    router = ApiRouter()

    @router.get("/sync/status")
    async def status() -> ApiResponse:
        return ApiResponse(await control.status(), headers=NO_STORE)

    @router.post("/sync/comparison")
    async def compare() -> ApiResponse:
        try:
            return ApiResponse(await control.compare(), headers=NO_STORE)
        except SyncRefused as error:
            return _refused(error)

    @router.post("/sync/comparison/{preview_id}/confirm")
    async def confirm(preview_id: str, request: Request) -> ApiResponse:
        body = await read_json(request)
        choice = body.get("choice") if isinstance(body, dict) else None
        try:
            job = control.confirm(preview_id, choice)
        except SyncRefused as error:
            return _refused(error)
        return ApiResponse(job.public(), status_code=202, headers=NO_STORE)

    @router.post("/sync/run")
    async def run_now() -> ApiResponse:
        try:
            return ApiResponse(await control.run_now(), headers=NO_STORE)
        except SyncRefused as error:
            return _refused(error)

    @router.post("/sync/pause")
    async def pause() -> ApiResponse:
        try:
            return ApiResponse(await control.pause(), headers=NO_STORE)
        except SyncRefused as error:
            return _refused(error)

    @router.post("/sync/resume")
    async def resume() -> ApiResponse:
        try:
            return ApiResponse(await control.resume(), headers=NO_STORE)
        except SyncRefused as error:
            return _refused(error)

    @router.post("/sync/disconnect")
    async def disconnect() -> ApiResponse:
        try:
            return ApiResponse(await control.disconnect(), headers=NO_STORE)
        except SyncRefused as error:
            return _refused(error)

    @router.get("/sync/cases")
    async def cases() -> ApiResponse:
        return ApiResponse(await control.cases(), headers=NO_STORE)

    @router.get("/sync/integrity-reports")
    async def integrity_reports() -> ApiResponse:
        return ApiResponse(await control.integrity_reports(), headers=NO_STORE)

    @router.get("/sync/cases/{case_id}/choices")
    async def choices(case_id: str) -> ApiResponse:
        try:
            return ApiResponse(await control.case_choices(case_id), headers=NO_STORE)
        except SyncRefused as error:
            return _refused(error)

    @router.post("/sync/cases/{case_id}/resolution")
    async def resolve(case_id: str, request: Request) -> ApiResponse:
        body = await read_json(request)
        try:
            return ApiResponse(await control.resolve(case_id, body), status_code=202, headers=NO_STORE)
        except SyncRefused as error:
            return _refused(error)

    @router.delete("/sync/cases/{case_id}")
    async def dismiss(case_id: str) -> Response:
        try:
            await control.dismiss(case_id)
        except SyncRefused as error:
            return _refused(error)
        return Response(status_code=204)

    return router
