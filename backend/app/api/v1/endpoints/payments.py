import hashlib
import hmac
import json
import logging
import uuid
from decimal import Decimal
from typing import Any, Dict, Optional
from fastapi import APIRouter, Depends, Header, HTTPException, Request, status
from sqlalchemy import desc, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_active_user
from app.api.v1.endpoints.tenant import MAIN_PLATFORM_DOMAINS
from app.core.config import settings
from app.core.database import get_db
from app.models.child_panel import ChildPanel
from app.models.transaction import (
    PaymentMethod,
    Transaction,
    TransactionStatus,
    TransactionType,
)
from app.models.user import User
from app.payments.exchange_rate import exchange_rate_service
from app.payments.mpesa import mpesa_client, normalize_phone_number
from app.payments.payhero import PayHeroClient, payhero_client
from app.payments.paystack import paystack_provider
from app.services.deposit_service import payhero_credentials, verify_and_settle
from app.schemas.payment import (
    CurrenciesResponse,
    MpesaSTKPushRequest,
    MpesaSTKPushResponse,
    MpesaSTKStatusResponse,
    PaymentVerifyResponse,
    PaystackInitRequest,
    PaystackInitResponse,
)

router = APIRouter(prefix="/payments", tags=["Payments & Mobile Money"])
logger = logging.getLogger("socialpulse.payments")


@router.get("/currencies", response_model=CurrenciesResponse)
async def get_supported_currencies() -> Any:
    """
    Get all supported currencies with live exchange rates relative to KES.
    """
    return {
        "base_currency": "KES",
        "currencies": exchange_rate_service.get_supported_currencies()
    }


async def resolve_tenant_panel(
    request: Request,
    x_tenant_domain: Optional[str],
    current_user: User,
    db: AsyncSession
) -> Optional[ChildPanel]:
    """Helper to detect if request originated from a Child Panel domain."""
    raw_domain = x_tenant_domain or request.headers.get("x-tenant-domain") or request.headers.get("X-Tenant-Domain")
    if raw_domain:
        clean = raw_domain.strip().lower().replace("https://", "").replace("http://", "").rstrip("/")
        clean_no_www = clean[4:] if clean.startswith("www.") else clean
        clean_with_www = f"www.{clean_no_www}"
        if not any(clean_no_www == d or clean_no_www.endswith(f".{d}") for d in MAIN_PLATFORM_DOMAINS):
            q = await db.execute(
                select(ChildPanel).where(
                    or_(
                        ChildPanel.domain == clean,
                        ChildPanel.domain == clean_no_www,
                        ChildPanel.domain == clean_with_www,
                    )
                )
            )
            panel = q.scalars().first()
            if panel:
                return panel

    if current_user.tenant_id:
        q = await db.execute(select(ChildPanel).where(ChildPanel.id == current_user.tenant_id))
        return q.scalars().first()

    return None


def _payhero_callback_url(request: Request) -> str:
    """Send the callback to the same backend that is handling this deposit."""
    host = request.url.hostname or ""
    if host.endswith(".onrender.com"):
        return f"https://{host}{settings.API_V1_STR}/payments/payhero/callback"
    return settings.PAYHERO_CALLBACK_URL


async def _find_deposit(db: AsyncSession, refs, user_id=None) -> Optional[Transaction]:
    """Find a deposit by any reference we or the provider use for it."""
    filters = [Transaction.payment_reference.in_(refs)]
    for key in ("external_reference", "checkout_request_id", "payhero_reference", "mpesa_checkout_id", "reference"):
        filters.append(Transaction.metadata_json[key].astext.in_(refs))
    query = select(Transaction).where(Transaction.type == TransactionType.DEPOSIT, or_(*filters))
    if user_id:
        query = query.where(Transaction.user_id == user_id)
    result = await db.execute(query.order_by(desc(Transaction.created_at)).limit(1))
    return result.scalars().first()


# =========================================================================
# SAFARICOM M-PESA & PAYHERO TILL STK PUSH ENGINE
# =========================================================================

@router.post("/mpesa/stk-push", response_model=MpesaSTKPushResponse)
async def initiate_mpesa_stk_push(
    req: MpesaSTKPushRequest,
    request: Request,
    x_tenant_domain: Optional[str] = Header(None, alias="X-Tenant-Domain"),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_active_user)
) -> Any:
    """
    Initiate Lipa Na M-Pesa STK Push to the user's mobile device.
    If the request is from a Child Panel with a configured PayHero Till/Paybill,
    it automatically routes the customer payment directly into the Child Panel's Till!
    """
    if req.amount < 10:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Minimum deposit amount is KES 10.00.")

    try:
        formatted_phone = normalize_phone_number(req.phone_number)
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Incorrect phone number. Please enter a valid M-Pesa number (e.g. 0712345678 or 254712345678)."
        )

    panel = await resolve_tenant_panel(request, x_tenant_domain, current_user, db)
    child_creds = payhero_credentials(panel)
    use_child_payhero = child_creds is not None
    use_platform_payhero = (
        not use_child_payhero
        and bool(settings.PAYHERO_API_KEY)
        and bool(settings.PAYHERO_CHANNEL_ID)
    )

    if use_child_payhero or use_platform_payhero:
        if use_child_payhero:
            channel_id = child_creds["channel_id"]
            api_key = child_creds["api_key"]
            api_secret = child_creds["api_secret"]
            account_name = child_creds["account_name"]
        else:
            channel_id = str(settings.PAYHERO_CHANNEL_ID)
            api_key = settings.PAYHERO_API_KEY
            api_secret = settings.PAYHERO_API_SECRET
            account_name = "PICNIC TECHNOLOGIES"

        ph_client = PayHeroClient(
            api_key=api_key,
            api_secret=api_secret,
            channel_id=channel_id,
            callback_url=_payhero_callback_url(request),
        )
        external_ref = f"PH-{uuid.uuid4().hex[:12].upper()}"

        try:
            ph_resp = await ph_client.initiate_stk_push(
                phone=formatted_phone,
                amount=req.amount,
                external_reference=external_ref,
                account_name=account_name
            )
        except Exception as exc:
            err_str = str(exc)
            if "blocked for spamming" in err_str.lower():
                raise HTTPException(
                    status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                    detail="Payment rate limit reached: PayHero has temporarily placed a security cooldown due to repeated push attempts. Please wait a few minutes, or reach out to PayHero Support to unblock your channel."
                )
            if "merchant account inactive" in err_str.lower():
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="PayHero Account Inactive: Your PayHero account (shakegains) is currently pending activation or has zero service tokens. Please log into app.payhero.co.ke, top up your Service Wallet tokens (e.g. KES 50) on your PayHero dashboard to enable STK push."
                )
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail=f"Failed to initiate Till STK Push via PayHero: {err_str}"
            )

        checkout_id = ph_resp.get("checkout_request_id") or external_ref
        transaction = Transaction(
            user_id=current_user.id,
            tenant_id=panel.id if panel else None,
            type=TransactionType.DEPOSIT,
            amount=req.amount,
            balance_before=current_user.balance,
            balance_after=current_user.balance,
            currency="KES",
            payment_method=PaymentMethod.MPESA,
            payment_reference=external_ref,
            status=TransactionStatus.PENDING,
            description=f"Till Deposit ({account_name} Till {channel_id} - {formatted_phone})",
            metadata_json={
                "phone_number": formatted_phone,
                "channel_id": channel_id,
                "external_reference": external_ref,
                "checkout_request_id": checkout_id,
                "payhero_reference": (ph_resp.get("raw_response") or {}).get("reference") or checkout_id,
                "mpesa_checkout_id": (ph_resp.get("raw_response") or {}).get("CheckoutRequestID"),
                "gateway": "payhero",
                "panel_id": str(panel.id) if panel else None,
            }
        )
        db.add(transaction)
        await db.commit()

        return MpesaSTKPushResponse(
            checkout_request_id=checkout_id,
            merchant_request_id=external_ref,
            customer_message=f"STK Push prompt sent to {formatted_phone}. Pay directly to {account_name}.",
            status="pending"
        )

    # Standard Platform M-Pesa Daraja STK Push
    try:
        stk_resp = await mpesa_client.initiate_deposit(
            phone_or_wallet=formatted_phone,
            amount=req.amount,
            account_reference=f"SP-{current_user.username[:8]}",
            transaction_desc=f"Deposit {req.amount} KES"
        )
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"Failed to initiate M-Pesa STK Push: {str(exc)}"
        )

    # Record Pending Transaction in ledger
    transaction = Transaction(
        user_id=current_user.id,
        tenant_id=panel.id if panel else None,
        type=TransactionType.DEPOSIT,
        amount=req.amount,
        balance_before=current_user.balance,
        balance_after=current_user.balance,
        currency="KES",
        payment_method=PaymentMethod.MPESA,
        payment_reference=stk_resp.checkout_request_id,
        status=TransactionStatus.PENDING,
        description=f"Lipa Na M-Pesa deposit ({formatted_phone})",
        metadata_json={
            "phone_number": formatted_phone,
            "merchant_request_id": stk_resp.merchant_request_id,
            "checkout_request_id": stk_resp.checkout_request_id,
            "gateway": "daraja",
        }
    )

    db.add(transaction)
    await db.commit()

    return MpesaSTKPushResponse(
        checkout_request_id=stk_resp.checkout_request_id,
        merchant_request_id=stk_resp.merchant_request_id,
        customer_message=stk_resp.customer_message,
        status="pending"
    )


@router.post("/mpesa/callback")
async def mpesa_daraja_callback(
    request: Request,
    db: AsyncSession = Depends(get_db)
) -> Any:
    """
    Safaricom Daraja STK callback. The result is confirmed with Safaricom before crediting.
    """
    try:
        data = await request.json()
        stk_callback = data.get("Body", {}).get("stkCallback", {})
        checkout_request_id = stk_callback.get("CheckoutRequestID")
    except Exception:
        return {"ResultCode": 1, "ResultDesc": "Invalid JSON"}

    if not checkout_request_id:
        return {"ResultCode": 1, "ResultDesc": "Missing CheckoutRequestID"}

    transaction = await _find_deposit(db, [checkout_request_id])
    if not transaction:
        return {"ResultCode": 0, "ResultDesc": "Transaction not found locally, acknowledged."}

    items = stk_callback.get("CallbackMetadata", {}).get("Item", [])
    receipt = next((i.get("Value") for i in items if i.get("Name") == "MpesaReceiptNumber"), None)
    try:
        await verify_and_settle(db, transaction, receipt=receipt)
    except Exception as exc:
        logger.warning(f"[!] Daraja callback verification failed, will retry: {exc}")

    return {"ResultCode": 0, "ResultDesc": "Callback processed successfully"}


# =========================================================================
# PAYHERO WEBHOOK CALLBACK (Till / Paybill Direct Payments)
# =========================================================================

@router.post("/payhero/callback")
async def payhero_webhook_callback(
    request: Request,
    db: AsyncSession = Depends(get_db)
) -> Any:
    """
    PayHero webhook. Accepts both PayHero payload styles. The payload only tells us
    which deposit to check; PayHero's status API decides whether it is credited.
    """
    try:
        data = await request.json()
        response_data = data.get("response") or data
        refs = [
            response_data.get(key)
            for key in (
                "ExternalReference", "external_reference", "User_Reference",
                "CheckoutRequestID", "checkout_request_id", "reference",
            )
        ]
        receipt = response_data.get("MpesaReceiptNumber") or response_data.get("MPESA_Reference")
    except Exception:
        return {"status": "error", "message": "Invalid payload"}

    refs = [str(r) for r in refs if r]
    transaction = await _find_deposit(db, refs) if refs else None
    if not transaction:
        logger.warning(f"[!] PayHero callback did not match any deposit: {refs}")
        return {"status": "acknowledged", "message": "Transaction not found locally"}

    try:
        await verify_and_settle(db, transaction, receipt=receipt)
    except Exception as exc:
        logger.warning(f"[!] PayHero callback verification failed, will retry: {exc}")

    return {"status": "success", "message": "PayHero callback processed"}


@router.get("/mpesa/status/{checkout_request_id}", response_model=MpesaSTKStatusResponse)
async def query_mpesa_stk_status(
    checkout_request_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_active_user)
) -> Any:
    """
    Query the status of an ongoing STK Push deposit.
    Enables instant frontend polling and fallback validation.
    """
    transaction = await _find_deposit(db, [checkout_request_id], user_id=current_user.id)
    if not transaction:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Payment request not found.")

    try:
        await verify_and_settle(db, transaction)
    except Exception as exc:
        logger.warning(f"[!] Status check failed, will retry: {exc}")

    await db.refresh(transaction)
    await db.refresh(current_user)
    return MpesaSTKStatusResponse(
        checkout_request_id=checkout_request_id,
        status=transaction.status,
        mpesa_receipt=transaction.payment_reference if transaction.status == TransactionStatus.COMPLETED else None,
        amount=transaction.amount,
        new_balance=current_user.balance
    )


# =========================================================================
# PAYSTACK PAYMENT ENGINE
# =========================================================================

@router.post("/paystack/initialize", response_model=PaystackInitResponse)
async def initialize_paystack_checkout(
    req: PaystackInitRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_active_user)
) -> Any:
    """
    Initialize a Paystack 1-click checkout session.
    Supports NGN, GHS, KES, USD, ZAR.
    """
    curr = req.currency.upper()
    reference = f"PSTK-{uuid.uuid4().hex[:12].upper()}"
    callback_url = req.callback_url or f"{request.base_url}wallet/deposit"

    kes_equivalent = exchange_rate_service.convert_to_kes(req.amount, curr)

    try:
        pstk_resp = await paystack_provider.initialize_payment(
            user_email=current_user.email,
            amount=req.amount,
            currency=curr,
            callback_url=callback_url,
            custom_ref=reference
        )
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"Paystack initialization failed: {str(exc)}"
        )

    # Record Pending Transaction
    transaction = Transaction(
        user_id=current_user.id,
        tenant_id=current_user.tenant_id,
        type=TransactionType.DEPOSIT,
        amount=kes_equivalent,
        balance_before=current_user.balance,
        balance_after=current_user.balance,
        currency="KES",
        payment_method=PaymentMethod.PAYSTACK,
        payment_reference=reference,
        status=TransactionStatus.PENDING,
        description=f"Paystack Deposit ({curr} {req.amount})",
        metadata_json={
            "reference": reference,
            "currency_paid": curr,
            "amount_paid": float(req.amount),
            "kes_equivalent": float(kes_equivalent),
            "is_simulator": pstk_resp.get("is_simulator", False)
        }
    )

    db.add(transaction)
    await db.commit()

    pstk_data = pstk_resp.get("data", {})
    return PaystackInitResponse(
        status=True,
        message=pstk_resp.get("message", "Authorization URL created"),
        reference=reference,
        authorization_url=pstk_data.get("authorization_url", ""),
        access_code=pstk_data.get("access_code"),
        is_simulator=pstk_resp.get("is_simulator", False)
    )


@router.get("/paystack/verify/{reference}", response_model=PaymentVerifyResponse)
async def verify_paystack_payment(
    reference: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_active_user)
) -> Any:
    """
    Verify a Paystack transaction reference and credit user wallet atomically.
    """
    query = await db.execute(
        select(Transaction).where(
            or_(
                Transaction.payment_reference == reference,
                Transaction.metadata_json["reference"].astext == reference,
            ),
            Transaction.payment_method == PaymentMethod.PAYSTACK,
            Transaction.user_id == current_user.id
        )
    )
    transaction = query.scalars().first()

    if not transaction:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Paystack transaction reference not found.")

    await verify_and_settle(db, transaction)
    await db.refresh(transaction)
    await db.refresh(current_user)

    if transaction.status == TransactionStatus.COMPLETED:
        meta = transaction.metadata_json or {}
        return PaymentVerifyResponse(
            success=True,
            status="completed",
            message="Paystack payment verified and wallet balance credited!",
            tx_ref=reference,
            amount_paid=Decimal(str(meta.get("amount_paid", 0))),
            currency_paid=meta.get("currency_paid", "NGN"),
            credited_kes=transaction.amount,
            new_balance=current_user.balance
        )

    return PaymentVerifyResponse(
        success=False,
        status="pending",
        message="Paystack payment verification pending or failed.",
        tx_ref=reference
    )


@router.post("/paystack/webhook")
async def paystack_webhook_callback(
    request: Request,
    db: AsyncSession = Depends(get_db)
) -> Any:
    """
    Public Webhook endpoint for Paystack event callbacks (e.g. charge.success).
    """
    raw = await request.body()
    expected = hmac.new(paystack_provider.secret_key.encode(), raw, hashlib.sha512).hexdigest()
    signature = request.headers.get("x-paystack-signature", "")
    if not paystack_provider.secret_key or not hmac.compare_digest(expected.encode(), signature.encode()):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid signature")

    try:
        payload = json.loads(raw)
    except ValueError:
        return {"status": False, "message": "Invalid JSON"}

    reference = payload.get("data", {}).get("reference")
    if not reference or payload.get("event") != "charge.success":
        return {"status": True, "message": "Ignored non-charge event"}

    transaction = await _find_deposit(db, [reference])
    if transaction and transaction.payment_method == PaymentMethod.PAYSTACK:
        await verify_and_settle(db, transaction)

    return {"status": True, "message": "Webhook processed successfully"}
