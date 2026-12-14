"""Quote a device selection without changing the subscription, then settle the chosen order."""

import secrets
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import select

from app.cabinet.dependencies import get_cabinet_db, get_current_cabinet_user
from app.cabinet.routes.balance import get_payment_methods
from app.cabinet.routes.subpage import SUBPAGE_SUPPORTED_METHODS, issue_renewal_payment
from app.config import settings
from app.database.crud.user import lock_user_for_pricing
from app.database.models import PaymentMethod, SubpageInvoice, Subscription
from app.services.pricing_engine import pricing_engine
from app.services.subpage_payment_service import (
    _subscription_load_options,
    create_invoice_record,
    is_subscription_renewable,
)
from app.services.subscription_renewal_service import SubscriptionRenewalService

router = APIRouter(prefix='/checkout')


async def _selection(db, user, sub_id, tariff_id, extra, *, lock=False):
    stmt = (
        select(Subscription)
        .options(*_subscription_load_options())
        .where(
            Subscription.id == sub_id,
            Subscription.user_id == user.id,
        )
    )
    if lock:
        stmt = stmt.with_for_update().execution_options(populate_existing=True)
    sub = await db.scalar(stmt)
    if not sub:
        raise HTTPException(404, 'Subscription not found')
    tariff = sub.tariff
    group = user.get_primary_promo_group()
    if (
        user.restriction_subscription
        or not settings.is_tariffs_mode()
        or not tariff
        or not tariff.is_active
        or tariff.id != tariff_id
        or tariff.is_daily
        or sub.is_trial
        or not is_subscription_renewable(sub)
        or not tariff.is_available_for_promo_group(group.id if group else None)
    ):
        raise HTTPException(409, 'This subscription cannot be renewed with these options')
    base = tariff.device_limit or 0
    current = sub.device_limit or 0
    if not base or (current <= base and extra != 0):
        raise HTTPException(409, 'Refresh the available subscription options')
    unit = tariff.device_price_kopeks if tariff.device_price_kopeks is not None else settings.PRICE_PER_DEVICE
    cap = tariff.max_device_limit if tariff.device_price_kopeks is not None else settings.MAX_DEVICES_LIMIT
    maximum = max(current, cap or 10000) if unit and unit > 0 else current
    limit = base + extra
    if limit > maximum:
        raise HTTPException(422, 'Device limit exceeds the tariff maximum')
    return sub, limit, maximum - base


@router.get('/quote')
async def quote(
    subscription_id: int,
    tariff_id: int,
    extra_devices: int = Query(ge=0, le=10000),
    user=Depends(get_current_cabinet_user),
    db=Depends(get_cabinet_db),
):
    sub, limit, maximum = await _selection(db, user, subscription_id, tariff_id, extra_devices)
    periods = {}
    for days, price in (sub.tariff.period_prices or {}).items():
        if int(price) >= 0 and 0 < int(days) <= 3650:
            result = await pricing_engine.calculate_tariff_purchase_price(
                sub.tariff, int(days), device_limit=limit, user=user
            )
            periods[days] = result.final_total
    return {
        'periods': periods,
        'extra_devices': extra_devices,
        'max_extra_devices': maximum,
        'balance_kopeks': user.balance_kopeks,
        'end_date': sub.end_date,
        'methods': SUBPAGE_SUPPORTED_METHODS,
    }


class CheckoutOrder(BaseModel):
    subscription_id: int = Field(gt=0)
    tariff_id: int = Field(gt=0)
    extra_devices: int = Field(ge=0, le=10000)
    period_days: int = Field(gt=0, le=3650)
    expected_total: int = Field(ge=0)
    expected_payable: int = Field(ge=0)
    expected_end_date: datetime
    method: str = Field(max_length=32)
    option: str | None = Field(None, max_length=64)


@router.post('/order')
async def order(body: CheckoutOrder, user=Depends(get_current_cabinet_user), db=Depends(get_cabinet_db)):
    user = await lock_user_for_pricing(db, user.id)
    sub, limit, _ = await _selection(db, user, body.subscription_id, body.tariff_id, body.extra_devices, lock=True)
    if sub.end_date != body.expected_end_date or (sub.tariff.period_prices or {}).get(str(body.period_days), -1) < 0:
        raise HTTPException(409, 'Refresh the order before paying')
    pricing = await pricing_engine.calculate_tariff_purchase_price(
        sub.tariff, body.period_days, device_limit=limit, user=user
    )
    total = pricing.final_total
    missing = max(0, total - user.balance_kopeks)
    if total != body.expected_total:
        raise HTTPException(409, 'The order price has changed')
    if body.method == 'balance':
        if missing or body.expected_payable:
            raise HTTPException(409, 'The available balance has changed')
        description = f'Продление тарифа {sub.tariff.name} на {body.period_days} дней'
        service = SubscriptionRenewalService()
        await service.finalize(
            db,
            user,
            sub,
            pricing,
            device_limit=limit,
            charge_balance_amount=total,
            payment_method=PaymentMethod.BALANCE,
            description=description,
        )
        return {'paid': True}

    if user.restriction_topup or not missing or body.method not in SUBPAGE_SUPPORTED_METHODS:
        raise HTTPException(409, 'Payment method unavailable for this order')
    method = next((m for m in await get_payment_methods(user, db) if m.id == body.method and m.is_available), None)
    if not method:
        raise HTTPException(400, 'Payment method unavailable')
    options = {o['id'] if isinstance(o, dict) else o.id for o in method.options or []}
    if (options and body.option not in options) or (not options and body.option is not None):
        raise HTTPException(400, 'Payment option unavailable')
    amount = max(missing, method.min_amount_kopeks or 0)
    if body.expected_payable != amount or (method.max_amount_kopeks and amount > method.max_amount_kopeks):
        raise HTTPException(409, 'The payable amount has changed')
    token = await create_invoice_record(
        db,
        short_uuid=secrets.token_urlsafe(18),
        user=user,
        subscription=sub,
        pricing=pricing,
        method=method.id,
        checkout_device_limit=limit,
        invoice_amount=amount,
    )
    return_url = (
        f'{settings.CABINET_URL.rstrip("/")}/subscription/purchase?checkout=1&subscriptionId={sub.id}&order={token}'
    )
    url, local_id, reference = await issue_renewal_payment(
        db, user, sub.id, body.period_days, method.id, token, amount, return_url, option=body.option, source='cabinet'
    )
    return {
        'payment_url': url,
        'payment_id': reference,
        'local_payment_id': local_id,
        'amount_kopeks': amount,
        'amount_rubles': amount / 100,
        'status': 'pending',
        'expires_at': None,
    }


@router.get('/order/{token}')
async def order_status(token: str, user=Depends(get_current_cabinet_user), db=Depends(get_cabinet_db)):
    order = await db.scalar(
        select(SubpageInvoice).where(SubpageInvoice.token == token, SubpageInvoice.user_id == user.id)
    )
    if not order or 'checkout_device_limit' not in (order.configuration or {}):
        raise HTTPException(404, 'Order not found')
    return {'status': order.status, 'period_days': order.period_days}
