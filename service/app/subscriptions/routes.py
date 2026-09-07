"""订阅 REST 路由。"""

from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from .. import state
from ..auth.deps import get_current_user
from ..auth.schemas import TokenPayload
from .models import Subscription, SubscriptionFilter

router = APIRouter(prefix="/subscriptions", tags=["subscriptions"])


class CreateSubscription(BaseModel):
    name: str
    filter: SubscriptionFilter


@router.post("")
def create_subscription(
    req: CreateSubscription, user: TokenPayload = Depends(get_current_user)
) -> Subscription:
    sub = Subscription(
        tenant_id=user.tenant_id,
        user_id=user.user_id,
        name=req.name,
        filter=req.filter,
    )
    return state.store.add(sub)


@router.get("")
def list_subscriptions(user: TokenPayload = Depends(get_current_user)) -> list:
    return state.store.list(user.user_id)


@router.delete("/{sub_id}")
def delete_subscription(
    sub_id: UUID, user: TokenPayload = Depends(get_current_user)
) -> dict:
    if not state.store.remove(user.user_id, sub_id):
        raise HTTPException(status_code=404, detail="subscription not found")
    return {"deleted": str(sub_id)}
