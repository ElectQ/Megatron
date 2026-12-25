from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..core.db import get_session
from ..core.security import admin_auth, decrypt_secret, encrypt_secret, mask
from ..llm.provider import LLMProvider

router = APIRouter(prefix="/api/admin/providers", tags=["providers"])


class ProviderIn(BaseModel):
    name: str
    model: str
    api_base: str = ""
    api_key: str = ""
    temperature: float = 0.7
    max_tokens: int = 8192
    enabled: bool = True


class ProviderUpdate(BaseModel):
    name: str | None = None
    model: str | None = None
    api_base: str | None = None
    api_key: str | None = None
    temperature: float | None = None
    max_tokens: int | None = None
    enabled: bool | None = None


class ProviderOut(BaseModel):
    id: int
    name: str
    model: str
    api_base: str
    api_key_masked: str
    temperature: float
    max_tokens: int
    enabled: bool


def _validate(name: str, model: str, api_base: str, temperature: float, max_tokens: int) -> None:
    if not name.strip():
        raise HTTPException(400, "Provider name is required")
    if len(name) > 64:
        raise HTTPException(400, "Provider name is too long")
    if not model.strip():
        raise HTTPException(400, "Model is required")
    if api_base.strip() and not (
        api_base.strip().startswith("http://") or api_base.strip().startswith("https://")
    ):
        raise HTTPException(400, "api_base must be an http(s) URL")
    if not (0.0 <= float(temperature) <= 2.0):
        raise HTTPException(400, "temperature must be between 0 and 2")
    if not (1 <= int(max_tokens) <= 2_000_000):
        raise HTTPException(400, "max_tokens must be between 1 and 2000000")


async def _clean_name(session: AsyncSession, name: str, exclude_id: int | None = None) -> str:
    from ..core.engine_models import LLMProvider as M

    name = (name or "").strip()
    stmt = select(M.id).where(M.name == name)
    if exclude_id is not None:
        stmt = stmt.where(M.id != exclude_id)
    if (await session.execute(stmt)).scalars().first() is not None:
        raise HTTPException(400, f"Provider name '{name}' already exists")
    return name


def _to_out(p) -> ProviderOut:
    api_key = decrypt_secret(p.api_key) if p.api_key else ""
    return ProviderOut(
        id=p.id,
        name=p.name,
        model=p.model,
        api_base=p.api_base,
        api_key_masked=mask(api_key) if api_key else "",
        temperature=p.temperature,
        max_tokens=p.max_tokens,
        enabled=p.enabled,
    )


@router.get("", response_model=list[ProviderOut], dependencies=[Depends(admin_auth)])
async def list_providers(session: AsyncSession = Depends(get_session)):
    from ..core.engine_models import LLMProvider as M

    result = await session.execute(select(M).order_by(M.id))
    return [_to_out(p) for p in result.scalars().all()]


@router.post(
    "",
    response_model=ProviderOut,
    dependencies=[Depends(admin_auth)],
    status_code=201,
)
async def create_provider(body: ProviderIn, session: AsyncSession = Depends(get_session)):
    from ..core.engine_models import LLMProvider as M

    _validate(body.name, body.model, body.api_base, body.temperature, body.max_tokens)
    name = await _clean_name(session, body.name)
    p = M(
        name=name,
        model=body.model.strip(),
        api_base=body.api_base.strip(),
        api_key=encrypt_secret(body.api_key),
        temperature=body.temperature,
        max_tokens=body.max_tokens,
        enabled=body.enabled,
    )
    session.add(p)
    await session.commit()
    await session.refresh(p)
    return _to_out(p)


@router.put("/{pid}", response_model=ProviderOut, dependencies=[Depends(admin_auth)])
@router.patch("/{pid}", response_model=ProviderOut, dependencies=[Depends(admin_auth)])
async def update_provider(
    pid: int, body: ProviderUpdate, session: AsyncSession = Depends(get_session)
):
    from ..core.engine_models import LLMProvider as M

    p = await session.get(M, pid)
    if not p:
        raise HTTPException(404, "Provider not found")

    name = p.name if body.name is None else body.name
    model = p.model if body.model is None else body.model
    api_base = p.api_base if body.api_base is None else body.api_base
    temperature = p.temperature if body.temperature is None else body.temperature
    max_tokens = p.max_tokens if body.max_tokens is None else body.max_tokens
    _validate(name, model, api_base, temperature, max_tokens)

    if body.name is not None:
        p.name = await _clean_name(session, body.name, exclude_id=pid)
    if body.model is not None:
        p.model = body.model.strip()
    if body.api_base is not None:
        p.api_base = body.api_base.strip()
    if body.temperature is not None:
        p.temperature = body.temperature
    if body.max_tokens is not None:
        p.max_tokens = body.max_tokens
    # Blank input keeps the stored key; a non-empty value replaces it.
    if body.api_key is not None and body.api_key.strip():
        p.api_key = encrypt_secret(body.api_key)
    if body.enabled is not None:
        p.enabled = body.enabled

    await session.commit()
    await session.refresh(p)
    return _to_out(p)


@router.delete("/{pid}", dependencies=[Depends(admin_auth)])
async def delete_provider(pid: int, session: AsyncSession = Depends(get_session)):
    from ..core.engine_models import AnalysisModule, LLMProvider as M

    p = await session.get(M, pid)
    if not p:
        raise HTTPException(404, "Provider not found")
    used_by = (
        (
            await session.execute(
                select(AnalysisModule.name).where(AnalysisModule.provider_id == pid)
            )
        )
        .scalars()
        .first()
    )
    if used_by:
        raise HTTPException(409, f"Provider is used by module '{used_by}'")
    await session.delete(p)
    await session.commit()
    return {"deleted": pid}


@router.post("/{pid}/test", dependencies=[Depends(admin_auth)])
async def test_provider(pid: int, session: AsyncSession = Depends(get_session)):
    from ..core.engine_models import LLMProvider as M

    p = await session.get(M, pid)
    if not p:
        raise HTTPException(404, "Provider not found")
    try:
        llm = LLMProvider(
            {
                "model": p.model,
                "api_key": decrypt_secret(p.api_key),
                "api_base": p.api_base,
                "temperature": 0.0,
                "max_tokens": 16,
            }
        )
        resp = await llm.chat([{"role": "user", "content": "Say 'OK'."}])
    except Exception as e:
        return {"ok": False, "error": str(e)[:200]}

    # A 200 with an empty body is the failure this button exists to catch (a
    # retired model name does exactly that), so "ok" has to mean "it answered",
    # not "the call did not raise".
    reply = (resp.content or "").strip()
    if not reply:
        return {
            "ok": False,
            "model": p.model,
            "error": (
                f"模型返回了空内容 (finish_reason={resp.finish_reason or '?'}, "
                f"completion_tokens={resp.completion_tokens})。"
                " 常见原因:模型名已下线、或 max_tokens 全被思考占满。"
            ),
        }
    return {
        "ok": True,
        "model": p.model,
        "reply": reply[:60],
        "tokens": resp.prompt_tokens + resp.completion_tokens,
    }


__all__ = ["router"]
