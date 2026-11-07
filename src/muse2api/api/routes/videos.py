from __future__ import annotations

from fastapi import APIRouter, Depends, Request

from ...core.media import load_image_ref
from ...core.models import resolve_model
from ...drivers.base import InputImage, VideoRequest
from ...errors import NotFound
from ...services.container import Services
from ...services.tasks import Task
from ..deps import get_services, public_base, require_api_key
from ..schemas import VideoCreateRequest

router = APIRouter(tags=["videos"], dependencies=[Depends(require_api_key)])


def _task_view(task: Task) -> dict:
    return {
        "id": task.id,
        "object": "video",
        "status": task.status.value,
        "progress": task.progress,
        "created_at": int(task.created_at),
        "model": task.request.get("model"),
        "result": task.result,
        "error": task.error,
    }


@router.post("/v1/videos")
async def create_video(body: VideoCreateRequest, request: Request,
                       svc: Services = Depends(get_services)) -> dict:
    request.state.model = body.model  # logged even if it does not resolve
    spec = resolve_model(body.model, "video")
    request.state.model = body.model or spec.id
    frame_ref = body.image or body.input_reference
    first_frame = InputImage(*(await load_image_ref(frame_ref))) if frame_ref else None
    refs = [InputImage(*(await load_image_ref(r))) for r in (body.reference_images or [])]
    base = public_base(request)

    async def runner(progress) -> dict:
        req = VideoRequest(prompt=body.prompt, model=spec.id, size=body.size,
                           duration=body.duration or body.seconds, first_frame=first_frame, reference_images=refs,
                           timeout=svc.settings.video_timeout, on_progress=progress)
        result = await svc.gateway.generate_video(req)
        name = svc.media.save(result.data, result.mime, prefix="vid")
        return {"url": f"{base}/v1/media/{name}", "mime": result.mime,
                "width": result.width, "height": result.height}

    request_meta = {"model": spec.id, "prompt": body.prompt, "size": body.size,
                    "duration": body.duration or body.seconds, "has_first_frame": bool(first_frame)}
    task = svc.tasks.submit("video", request_meta, runner)
    request.state.task_id = task.id
    return _task_view(task)


@router.get("/v1/videos/{task_id}")
async def get_video(task_id: str, request: Request,
                    svc: Services = Depends(get_services)) -> dict:
    task = svc.tasks.get(task_id)
    if task is None or task.kind != "video":
        raise NotFound(f"video task '{task_id}' not found")
    request.state.model = task.request.get("model")
    return _task_view(task)


# --- NewAPI-style aliases (ArcReel's builtin `newapi-video` endpoint) ------------------------
# POST /v1/video/generations -> {task_id}; GET /v1/video/generations/{id} -> {status, url}.


@router.post("/v1/video/generations")
async def create_video_newapi(payload: dict, request: Request,
                              svc: Services = Depends(get_services)) -> dict:
    size = payload.get("size")
    if not size and payload.get("width") and payload.get("height"):
        size = f"{payload['width']}x{payload['height']}"
    body = VideoCreateRequest(prompt=payload.get("prompt") or "", model=payload.get("model"), size=size,
                              duration=int(payload["duration"]) if payload.get("duration") else None,
                              image=payload.get("image") or None)
    view = await create_video(body, request, svc)
    return {"task_id": view["id"], "status": view["status"]}


@router.get("/v1/video/generations/{task_id}")
async def get_video_newapi(task_id: str, request: Request,
                           svc: Services = Depends(get_services)) -> dict:
    view = await get_video(task_id, request, svc)
    out: dict = {"task_id": task_id, "status": view["status"]}
    if view["result"]:
        out["url"] = view["result"]["url"]
    if view["error"]:
        out["error"] = view["error"] if isinstance(view["error"], dict) else {"message": str(view["error"])}
    return out
