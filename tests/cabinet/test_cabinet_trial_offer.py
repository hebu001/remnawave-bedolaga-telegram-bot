from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from app.cabinet.routes.subscription_modules import purchase
from app.cabinet.schemas.subscription import TrialActivateRequest
from app.config import settings


@pytest.fixture
def trial(monkeypatch):
    monkeypatch.setattr(settings, 'SALES_MODE', 'tariffs')
    monkeypatch.setattr(settings, 'TRIAL_DISABLED_FOR', 'none')
    monkeypatch.setattr(settings, 'TRIAL_DURATION_DAYS', 3)
    monkeypatch.setattr(settings, 'TRIAL_PAYMENT_ENABLED', False)
    monkeypatch.setattr(settings, 'TRIAL_TARIFF_ID', 19)
    user = SimpleNamespace(
        id=12, restriction_subscription=False, auth_type='telegram', is_trial_already_used=lambda: False
    )
    flagged = SimpleNamespace(
        id=7,
        name='Trial only',
        is_active=False,
        description='Included',
        trial_duration_days=5,
        traffic_limit_gb=0,
        device_limit=1,
        allowed_squads=[],
    )
    configured = SimpleNamespace(**{**vars(flagged), 'id': 19, 'name': 'Public plan', 'is_active': True})
    monkeypatch.setattr(purchase, 'get_trial_tariff', AsyncMock(return_value=flagged))
    monkeypatch.setattr(purchase, 'get_tariff_by_id', AsyncMock(return_value=configured))
    monkeypatch.setattr(purchase, 'lock_user_for_pricing', AsyncMock(return_value=user))
    return AsyncMock(), user, flagged, configured


async def test_hidden_tariff_precedes_configured_id_and_both_can_be_standalone(trial, monkeypatch):
    db, user, flagged, configured = trial
    info = await purchase.get_trial_info(user, db)
    assert (info.tariff_id, info.tariff_name, info.duration_days, info.traffic_limit_gb) == (
        flagged.id,
        flagged.name,
        5,
        0,
    )
    purchase.get_tariff_by_id.assert_not_awaited()
    purchase.get_trial_tariff.return_value = None
    assert (await purchase.get_trial_info(user, db)).tariff_id == configured.id
    monkeypatch.setattr(settings, 'TRIAL_TARIFF_ID', 0)
    standalone = await purchase.get_trial_info(user, db)
    assert standalone.tariff_id is None and standalone.is_available and standalone.duration_days == 3
    user.is_trial_already_used = lambda: True
    assert not (await purchase.get_trial_info(user, db)).is_available


@pytest.mark.parametrize('expected_id,expected_price', [(None, 0), (19, 0), (7, 100)])
async def test_changed_offer_rejected_before_creating_or_charging(trial, monkeypatch, expected_id, expected_price):
    db, user, _, _ = trial
    charge, create = AsyncMock(), AsyncMock()
    monkeypatch.setattr(purchase, 'subtract_user_balance', charge)
    monkeypatch.setattr(purchase, 'create_trial_subscription', create)
    with pytest.raises(HTTPException) as err:
        await purchase.activate_trial(
            TrialActivateRequest(expected_tariff_id=expected_id, expected_price_kopeks=expected_price), user, db
        )
    assert err.value.status_code == 409
    charge.assert_not_awaited()
    create.assert_not_awaited()


@pytest.mark.parametrize('kind', ['marked', 'hidden', 'fallback_id', 'standalone'])
async def test_activation_uses_the_offered_tariff(trial, monkeypatch, kind):
    db, user, flagged, configured = trial
    if kind == 'marked':
        flagged.is_active = True
    if kind in ('fallback_id', 'standalone'):
        purchase.get_trial_tariff.return_value = None
    if kind == 'standalone':
        monkeypatch.setattr(settings, 'TRIAL_TARIFF_ID', 0)
    monkeypatch.setattr(settings, 'ADMIN_NOTIFICATIONS_ENABLED', False)
    monkeypatch.setattr(
        'app.database.crud.server_squad.get_effective_tariff_squad_uuids', AsyncMock(return_value=['s'])
    )
    monkeypatch.setattr('app.database.crud.server_squad.get_random_trial_squad_uuid', AsyncMock(return_value='s'))
    monkeypatch.setattr('app.services.yandex_offline_conv_service.store_cid_and_fire_trial', AsyncMock())
    monkeypatch.setattr(purchase, 'SubscriptionService', lambda: SimpleNamespace(is_configured=False))
    create = AsyncMock(return_value=SimpleNamespace(id=1))
    monkeypatch.setattr(purchase, 'create_trial_subscription', create)
    monkeypatch.setattr(purchase, '_subscription_to_response', lambda sub, user: sub)
    offer = await purchase.get_trial_info(user, db)
    await purchase.activate_trial(
        TrialActivateRequest(expected_tariff_id=offer.tariff_id, expected_price_kopeks=0), user, db
    )
    args = create.await_args.kwargs
    assert (args['tariff_id'], args['duration_days'], args['traffic_limit_gb'], args['device_limit']) == (
        offer.tariff_id,
        offer.duration_days,
        offer.traffic_limit_gb,
        offer.device_limit,
    )


async def test_paid_trial_does_not_commit_a_charge_before_subscription_creation(trial, monkeypatch):
    db, user, _, _ = trial
    user.balance_kopeks = 5000
    monkeypatch.setattr(settings, 'TRIAL_PAYMENT_ENABLED', True)
    monkeypatch.setattr(settings, 'TRIAL_ACTIVATION_PRICE', 2500)
    monkeypatch.setattr(
        'app.database.crud.server_squad.get_effective_tariff_squad_uuids', AsyncMock(return_value=['s'])
    )
    charge = AsyncMock(return_value=True)
    receipt = AsyncMock()
    notify = AsyncMock()
    monkeypatch.setattr(purchase, 'subtract_user_balance', charge)
    monkeypatch.setattr(purchase, 'create_transaction', receipt)
    monkeypatch.setattr(purchase, 'emit_transaction_side_effects', notify)
    monkeypatch.setattr(purchase, 'create_trial_subscription', AsyncMock(side_effect=RuntimeError('creation failed')))
    offer = await purchase.get_trial_info(user, db)
    assert offer.requires_payment and offer.price_kopeks == 2500
    with pytest.raises(RuntimeError, match='creation failed'):
        await purchase.activate_trial(
            TrialActivateRequest(expected_tariff_id=offer.tariff_id, expected_price_kopeks=offer.price_kopeks),
            user,
            db,
        )
    assert charge.await_args.kwargs['commit'] is False
    assert receipt.await_args.kwargs['commit'] is False
    db.commit.assert_not_awaited()
    notify.assert_not_awaited()
