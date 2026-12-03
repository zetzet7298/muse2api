from __future__ import annotations

import asyncio
import base64
import mimetypes
import time
from collections.abc import Iterable
from dataclasses import replace

from fastapi import APIRouter, Depends, Request
from pydantic import ValidationError
from starlette.datastructures import UploadFile

from ...accounts.model import Account
from ...core.media import load_image_ref
from ...core.models import resolve_model
from ...drivers.base import ImageRequest, InputImage, MediaResult
from ...errors import InvalidRequest, NoAccountAvailable, NotFound
from ...services.container import Services
from ...services.tasks import Task
from ..deps import get_services, public_base, require_api_key
from ..schemas import ImageBatchRequest, ImageGenerationRequest

router = APIRouter(tags=["images"], dependencies=[Depends(require_api_key)])

# Reference images attached to one muse.ai message.
MAX_REFERENCE_IMAGES = 4

# Asking muse.ai for a "transparent background" makes it reply with text only, so
# ask for an easy-to-cut plain background and remove it locally instead.
_CUTOUT_HINT = "Isolated subject on a plain, uncluttered studio background."


def _image_item(r: MediaResult, fmt: str, svc: Services, base: str) -> dict:
    item: dict = {"revised_prompt": r.revised_prompt}
    if fmt == "b64_json":
        item["b64_json"] = base64.b64encode(r.data).decode()
    else:
        name = svc.media.save(r.data, r.mime, prefix="img")
        item["url"] = f"{base}/v1/media/{name}"
    return item


def _task_view(task: Task) -> dict:
    return {
        "id": task.id,
        "object": "image.task",
        "status": task.status.value,
        "progress": task.progress,
        "created_at": int(task.created_at),
        "model": task.request.get("model"),
        "result": task.result,
        "error": task.error,
    }


async def _generate(body: ImageGenerationRequest, refs: list[InputImage],
                    request: Request, svc: Services) -> dict:
    request.state.model = body.model or resolve_model(body.model, "image").id
    if len(refs) > MAX_REFERENCE_IMAGES:
        raise InvalidRequest(f"at most {MAX_REFERENCE_IMAGES} reference images are supported")
    if body.async_:
        return _submit(body, refs, request, svc)
    return await _run(body, refs, public_base(request), svc)


def _submit(body: ImageGenerationRequest, refs: list[InputImage], request: Request,
            svc: Services) -> dict:
    """Run the generation as a background task; results are stored as media URLs."""
    spec = resolve_model(body.model, "image")
    body = body.model_copy(update={"response_format": "url"})  # keep base64 out of tasks.json
    base = public_base(request)

    async def runner(progress) -> dict:
        return await _run(body, refs, base, svc)

    meta = {"model": spec.id, "prompt": body.prompt, "size": body.size, "n": body.n,
            "references": len(refs)}
    task = svc.tasks.submit("image", meta, runner)
    request.state.task_id = task.id
    return _task_view(task)


async def _run(body: ImageGenerationRequest, refs: list[InputImage], base: str,
               svc: Services, *, exclude: Iterable[str] = (), failover: bool = True,
               only: str | None = None, timeout: float | None = None) -> dict:
    spec = resolve_model(body.model, "image")
    transparent = body.background == "transparent"
    prompt = f"{body.prompt.rstrip('. ')}. {_CUTOUT_HINT}" if transparent else body.prompt
    req = ImageRequest(prompt=prompt, model=spec.id, size=body.size, n=body.n,
                       reference_images=refs, timeout=svc.settings.image_timeout)
    results = await svc.gateway.generate_image(req, exclude=exclude, failover=failover,
                                               only=only, timeout=timeout)
    if transparent:
        # After the gateway call, so the account is not held during matting.
        results = [replace(r, data=await svc.matting.remove(r.data), mime="image/png")
                   for r in results]
    return {"created": int(time.time()),
            "data": [_image_item(r, body.response_format, svc, base) for r in results]}


@router.post("/v1/images/generations")
async def generate_images(body: ImageGenerationRequest, request: Request,
                          svc: Services = Depends(get_services)) -> dict:
    refs = body.image if isinstance(body.image, list) else [body.image] if body.image else []
    loaded = [InputImage(*(await load_image_ref(ref))) for ref in refs]
    return await _generate(body, loaded, request, svc)


@router.post("/v1/images/edits")
async def edit_images(request: Request, svc: Services = Depends(get_services)) -> dict:
    """OpenAI-style multipart edit: ``image`` / ``image[]`` files plus a prompt.

    muse.ai has no inpainting, so the images act as references for a new image
    and ``mask`` is rejected rather than silently ignored.
    """
    form = await request.form()
    if form.get("mask") is not None:
        raise InvalidRequest("mask is not supported; muse.ai cannot inpaint a region")
    files = [f for key in ("image", "image[]") for f in form.getlist(key)
             if isinstance(f, UploadFile)]
    if not files:
        raise InvalidRequest("at least one image file is required (field 'image' or 'image[]')")
    fields = {k: v for k, v in form.items() if isinstance(v, str) and k not in ("image", "image[]")}
    try:
        body = ImageGenerationRequest(**fields)
    except ValidationError as exc:
        raise InvalidRequest(exc.errors()[0].get("msg", "invalid request")) from exc
    refs = []
    for f in files:
        mime = f.content_type or ""
        if not mime.startswith("image/"):
            mime = mimetypes.guess_type(f.filename or "")[0] or "image/png"
        refs.append(InputImage(data=await f.read(), mime=mime))
    return await _generate(body, refs, request, svc)


@router.get("/v1/images/generations/{task_id}")
async def get_image_task(task_id: str, request: Request,
                         svc: Services = Depends(get_services)) -> dict:
    task = svc.tasks.get(task_id)
    if task is None or task.kind not in ("image", "image_batch"):
        raise NotFound(f"image task '{task_id}' not found")
    request.state.model = task.request.get("model")
    return _task_view(task)


# ---------------------------------------------------------------- batch
def _assign_accounts(svc: Services, count: int) -> list[Account]:
    """Spread ``count`` jobs over the usable accounts in proportion to their capacity.

    With two default accounts (5 slots each) a 10-job batch is 5/5. An account capped
    lower (``meta.max_concurrency``) gets fewer jobs, because an even split would make
    that one account the bottleneck of the whole batch. Jobs past an account's cap
    queue on it for a slot instead of being pushed onto another account.
    """
    now = time.time()
    usable = [a for a in svc.pool.all() if a.enabled and a.is_available(now)]
    if not usable:
        raise NoAccountAvailable("no usable account in pool")
    usable.sort(key=lambda a: (a.last_used_at, a.id))
    caps = [svc.pool.limit_of(a) for a in usable]
    total = sum(caps)
    # Largest-remainder apportionment: exact shares first, then the leftover jobs to
    # the accounts with the biggest fractional part.
    shares = [count * c / total for c in caps]
    quota = [min(int(s), count) for s in shares]
    rest = count - sum(quota)
    order = sorted(range(len(usable)), key=lambda i: shares[i] - int(shares[i]), reverse=True)
    for i in order:
        if rest <= 0:
            break
        quota[i] += 1
        rest -= 1
    # Interleave so both accounts start working at once instead of the first account
    # taking the first N jobs while the second idles.
    queues: list[list[Account]] = [[a] * q for a, q in zip(usable, quota, strict=True)]
    assigned: list[Account] = []
    while any(queues):
        for q in queues:
            if q:
                assigned.append(q.pop())
    return assigned


async def _run_batch(body: ImageBatchRequest, refs: list[list[InputImage]], base: str,
                     svc: Services, accounts: list[Account]) -> dict:
    """Run every job in parallel, each pinned to its assigned account.

    A job waits on its own account for a free slot (``only=``) instead of moving to a
    less busy one, so the split stays even and no account exceeds its cap.
    ``failover=False`` keeps that pin when the account fails: the job reports the
    error, the others keep going.
    """
    started = time.time()

    async def one(job: ImageGenerationRequest, job_refs: list[InputImage],
                  account: Account) -> dict:
        item: dict = {"prompt": job.prompt, "account_id": account.id, "task_id": None}
        try:
            pull = svc.settings.batch_balance == "pull"
            if pull:
                item["account_id"] = None  # picked by the pool when the job starts
            result = await _run(job, job_refs, base, svc, failover=pull,
                                only=None if pull else account.id,
                                timeout=svc.settings.batch_wait_timeout)
            item.update(ok=True, result=result, error=None)
        except Exception as exc:  # noqa: BLE001 - one job must not kill the batch
            item.update(ok=False, result=None, error={
                "message": getattr(exc, "message", None) or str(exc),
                "code": getattr(exc, "code", "internal_error")})
        item["seconds"] = round(time.time() - started, 2)
        return item

    items = await asyncio.gather(*(one(job, job_refs, acc)
                                   for job, job_refs, acc in zip(body.jobs, refs, accounts,
                                                                 strict=True)))
    return {
        "created": int(started),
        "seconds": round(time.time() - started, 2),
        "count": len(items),
        "failed": sum(1 for i in items if not i["ok"]),
        "tasks": items,
    }


@router.post("/v1/images/batch")
async def generate_images_batch(body: ImageBatchRequest, request: Request,
                                svc: Services = Depends(get_services)) -> dict:
    """Generate up to ``MUSE2API_IMAGE_BATCH_MAX_JOBS`` images at once.

    Jobs run in parallel and are split evenly over the account pool (5 jobs per account
    with two accounts), each on its own browser tab, so they never share a page.
    With ``"async": true`` the whole batch becomes one background task, polled at
    ``GET /v1/images/generations/{task_id}``.
    """
    limit = svc.settings.image_batch_max_jobs
    if len(body.jobs) > limit:
        raise InvalidRequest(f"at most {limit} jobs are supported in one batch")
    request.state.model = resolve_model(body.jobs[0].model, "image").id
    refs: list[list[InputImage]] = []
    for i, job in enumerate(body.jobs):
        raw = job.image if isinstance(job.image, list) else [job.image] if job.image else []
        if len(raw) > MAX_REFERENCE_IMAGES:
            raise InvalidRequest(f"jobs[{i}]: at most {MAX_REFERENCE_IMAGES} reference images "
                                 "are supported")
        refs.append([InputImage(*(await load_image_ref(ref))) for ref in raw])
    accounts = _assign_accounts(svc, len(body.jobs))
    base = public_base(request)
    if body.async_:
        # Every job's result is served as a media URL, so base64 never lands in tasks.json.
        jobs = [job.model_copy(update={"response_format": "url", "async_": False})
                for job in body.jobs]
        # Capacity was checked above; pick the accounts again when the task actually
        # runs, since an account may have gone invalid while the batch was queued.
        meta = {"jobs": len(jobs), "prompts": [job.prompt[:200] for job in jobs]}

        async def runner(progress) -> dict:
            return await _run_batch(body.model_copy(update={"jobs": jobs}), refs, base, svc,
                                    _assign_accounts(svc, len(jobs)))

        task = svc.tasks.submit("image_batch", meta, runner)
        request.state.task_id = task.id
        return _task_view(task)
    return await _run_batch(body, refs, base, svc, accounts)
