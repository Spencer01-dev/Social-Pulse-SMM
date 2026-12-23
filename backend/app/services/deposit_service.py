"""
Single place where wallet deposits are confirmed and credited.

Rules:
  * A webhook is only a hint. Money is credited after the payment provider itself confirms it.
  * A deposit is credited at most once (the transaction row is locked while settling).
  * A child panel admin login mirrors the owner's wallet, so its deposits go to the owner.
"""
import logging
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Dict, Optional

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models.child_panel import ChildPanel
from app.models.transaction import PaymentMethod, Transaction, TransactionStatus, TransactionType
from app.models.user import User, UserRole
from app.payments.exchange_rate import exchange_rate_service
from app.payments.mpesa import mpesa_client
from app.payments.payhero import PayHeroClient
from app.payments.paystack import paystack_provider

logger = logging.getLogger("socialpulse.deposits")

# Daraja result codes that mean the customer definitely did not pay
DARAJA_FAILED_CODES = {"1", "1032", "1037", "2001"}


def payhero_credentials(panel: Optional[ChildPanel]) -> Optional[Dict[str, str]]:
    """PayHero credentials for a child panel, or None if it uses the platform account."""
    if panel is None:
        return None
    gw = (panel.metadata_json or {}).get("payment_gateway", {})
    domain = (panel.domain or "").lower()
    is_skake = "skakegains" in domain or "shakegains" in domain
    configured = (
        gw.get("is_active", True)
        and gw.get("gateway_provider") == "payhero"
        and bool(gw.get("payhero_channel_id"))
    )
    if not (is_skake or configured):
        return None
    return {
        "channel_id": str(gw.get("payhero_channel_id") or "14160"),
        "api_key": gw.get("payhero_api_key") or ("qrQKEw0HwQ73lnkXo7hP" if is_skake else settings.PAYHERO_API_KEY),
        "api_secret": gw.get("payhero_api_secret") or ("F9fPm9T1Qu7g0MGDLaFakTuqOF9iZIPRVo9PyynT" if is_skake else ""),
        "account_name": gw.get("payhero_account_name") or ("shakegains" if is_skake else panel.domain),
    }


async def _payhero_client_for(db: AsyncSession, tx: Transaction) -> PayHeroClient:
    """The same PayHero account that sent the STK push must be asked about it."""
    meta = tx.metadata_json or {}
    panel = None
    if meta.get("panel_id"):
        panel = await db.get(ChildPanel, uuid.UUID(meta["panel_id"]))
    creds = payhero_credentials(panel)
    if creds:
        return PayHeroClient(
            api_key=creds["api_key"],
            api_secret=creds["api_secret"],
            channel_id=creds["channel_id"],
        )
    return PayHeroClient()


async def _wallet_owner_id(db: AsyncSession, user_id: uuid.UUID) -> uuid.UUID:
    user = await db.get(User, user_id)
    if user and user.role == UserRole.ADMIN and user.tenant_id:
        panel = await db.get(ChildPanel, user.tenant_id)
        if panel and panel.user_id:
            return panel.user_id
    return user_id


async def _lock_transaction(db: AsyncSession, tx_id: uuid.UUID) -> Transaction:
    result = await db.execute(
        select(Transaction).where(Transaction.id == tx_id)
        .with_for_update().execution_options(populate_existing=True)
    )
    return result.scalars().one()


async def settle_deposit(
    db: AsyncSession,
    tx_id: uuid.UUID,
    *,
    amount: Optional[Decimal] = None,
    receipt: Optional[str] = None,
    description: str = "Deposit",
    extra: Optional[Dict[str, Any]] = None,
) -> bool:
    """Credit a provider-confirmed deposit. Returns False if it was already credited."""
    tx = await _lock_transaction(db, tx_id)
    # FAILED is allowed: a provider confirmation overrides an earlier failure notice
    if tx.type != TransactionType.DEPOSIT or tx.status not in (TransactionStatus.PENDING, TransactionStatus.FAILED):
        await db.commit()
        return False

    credit = amount if amount and amount > 0 else tx.amount
    owner_id = await _wallet_owner_id(db, tx.user_id)
    result = await db.execute(
        select(User).where(User.id == owner_id)
        .with_for_update().execution_options(populate_existing=True)
    )
    owner = result.scalars().one()

    # The history row stays with the account that started the deposit
    tx.balance_before = owner.balance
    owner.balance = owner.balance + credit
    tx.balance_after = owner.balance
    tx.amount = credit
    tx.status = TransactionStatus.COMPLETED
    if receipt:
        tx.payment_reference = str(receipt)[:100]
    tx.description = f"{description} (Receipt: {receipt})" if receipt else description
    tx.metadata_json = {**(tx.metadata_json or {}), **(extra or {}), **({"mpesa_receipt": receipt} if receipt else {})}

    owned = select(ChildPanel.id).where(ChildPanel.user_id == owner.id)
    await db.execute(
        update(User)
        .where(User.tenant_id.in_(owned), User.role == UserRole.ADMIN)
        .values(balance=owner.balance)
        .execution_options(synchronize_session=False)
    )
    await db.commit()
    logger.info(f"[+] Credited KES {credit} to {owner.username} (deposit {tx.id})")
    return True


async def fail_deposit(db: AsyncSession, tx_id: uuid.UUID, reason: str) -> None:
    tx = await _lock_transaction(db, tx_id)
    if tx.status == TransactionStatus.PENDING:
        tx.status = TransactionStatus.FAILED
        tx.description = f"M-Pesa Failed: {reason}"[:255]
    await db.commit()


def _decimal(value: Any) -> Optional[Decimal]:
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None


async def verify_and_settle(db: AsyncSession, tx: Transaction, *, receipt: Optional[str] = None) -> None:
    """Ask the payment provider about one deposit and apply the answer."""
    if tx.status not in (TransactionStatus.PENDING, TransactionStatus.FAILED):
        return
    meta = tx.metadata_json or {}
    mock_allowed = settings.USE_MOCK_PROVIDERS

    if tx.payment_method == PaymentMethod.PAYSTACK:
        if paystack_provider.is_simulator and not mock_allowed:
            return
        ref = meta.get("reference") or tx.payment_reference
        res = await paystack_provider.verify_transaction(ref)
        if res.get("is_verified"):
            currency = meta.get("currency_paid", "NGN")
            paid = _decimal(res.get("amount") if not paystack_provider.is_simulator else meta.get("amount_paid"))
            paid = paid or _decimal(meta.get("amount_paid"))
            await settle_deposit(
                db, tx.id,
                amount=exchange_rate_service.convert_to_kes(paid, currency),
                description=f"Paystack Deposit ({currency} {paid})",
            )

    elif meta.get("gateway") == "payhero":
        client = await _payhero_client_for(db, tx)
        if client.is_simulator and not mock_allowed:
            return
        # PayHero's own reference (returned when the STK push was sent)
        ref = meta.get("payhero_reference") or meta.get("checkout_request_id") or meta.get("external_reference")
        res = await client.check_payment_status(ref)
        state = str(res.get("status") or res.get("Status") or "").strip().upper()
        if state == "SUCCESS":
            external = res.get("external_reference")
            if external and external != meta.get("external_reference"):
                logger.warning(f"[!] PayHero reference mismatch for deposit {tx.id}; not credited")
                return
            await settle_deposit(
                db, tx.id,
                amount=_decimal(res.get("amount")),
                receipt=receipt or res.get("provider_reference") or res.get("receipt"),
                description="PayHero Till Deposit",
            )
        elif state == "FAILED":
            await fail_deposit(db, tx.id, "Payment cancelled or not completed")

    else:
        if mpesa_client._is_mock_mode() and not mock_allowed:
            return
        checkout_id = meta.get("checkout_request_id") or tx.payment_reference
        res = await mpesa_client.verify_payment(checkout_id)
        if res.result_code == "0":
            await settle_deposit(
                db, tx.id,
                # Daraja only charges whole shillings
                amount=Decimal(int(tx.amount)),
                receipt=receipt or res.mpesa_receipt,
                description="Lipa Na M-Pesa Deposit",
            )
        elif res.result_code in DARAJA_FAILED_CODES:
            await fail_deposit(db, tx.id, res.result_desc or "Payment not completed")


async def sweep_pending_deposits(db: AsyncSession) -> int:
    """
    Re-check recent unconfirmed deposits, so money is credited even if the webhook
    never arrives and the customer has closed the page.
    """
    since = datetime.now(timezone.utc) - timedelta(hours=settings.PENDING_DEPOSIT_LOOKBACK_HOURS)
    result = await db.execute(
        select(Transaction.id).where(
            Transaction.type == TransactionType.DEPOSIT,
            Transaction.status == TransactionStatus.PENDING,
            Transaction.payment_method.in_([PaymentMethod.MPESA, PaymentMethod.PAYSTACK]),
            Transaction.created_at >= since,
        ).order_by(Transaction.created_at.desc()).limit(50)
    )
    ids = result.scalars().all()
    await db.commit()
    for tx_id in ids:
        try:
            tx = await db.get(Transaction, tx_id, populate_existing=True)
            await verify_and_settle(db, tx)
            await db.commit()
        except Exception as exc:
            await db.rollback()
            logger.warning(f"[!] Could not verify deposit {tx_id}: {exc}")
    return len(ids)
