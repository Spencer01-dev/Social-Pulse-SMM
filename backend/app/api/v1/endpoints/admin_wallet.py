import uuid
from decimal import Decimal
from typing import Any, List, Optional
from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import desc, or_, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.api.deps import require_roles
from app.core.database import get_db
from app.models.child_panel import ChildPanel
from app.models.transaction import (
    PaymentMethod,
    Transaction,
    TransactionStatus,
    TransactionType,
)
from app.models.user import User, UserRole
from app.schemas.payment import AdminBalanceAdjustRequest, TransactionResponse

router = APIRouter(prefix="/admin/wallet", tags=["Admin Wallet & Ledger"])


@router.get("/transactions", response_model=List[TransactionResponse])
async def list_admin_transactions(
    user_id: Optional[uuid.UUID] = None,
    type: Optional[TransactionType] = None,
    skip: int = Query(0, ge=0),
    limit: int = Query(100, ge=1, le=500),
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_roles([UserRole.ADMIN, UserRole.SUPER_ADMIN]))
) -> Any:
    """
    Audit log of all platform financial movements.
    """
    query = select(Transaction).order_by(desc(Transaction.created_at)).offset(skip).limit(limit)

    if user_id:
        query = query.where(Transaction.user_id == user_id)
    if type:
        query = query.where(Transaction.type == type)

    result = await db.execute(query)
    return result.scalars().all()


def _panel_scope(actor: User) -> Optional[uuid.UUID]:
    """Child panel admins may only touch their own panel's customers; returns that panel id."""
    if actor.role == UserRole.SUPER_ADMIN:
        return None
    if actor.role == UserRole.ADMIN and actor.tenant_id:
        return actor.tenant_id
    raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Operation not permitted.")


funds_manager = require_roles([UserRole.SUPER_ADMIN, UserRole.ADMIN])


@router.get("/accounts")
async def list_fund_accounts(
    search: str = "",
    db: AsyncSession = Depends(get_db),
    actor: User = Depends(funds_manager)
) -> Any:
    """
    Super admin: child panel owners' wallets plus customers matching the search.
    Child panel admin: only the customers of their own panel.
    """
    panel_id = _panel_scope(actor)

    def row(u: User, panel: Optional[str]) -> dict:
        return {"id": str(u.id), "username": u.username, "email": u.email,
                "balance": float(u.balance), "panel": panel}

    owners: list = []
    if panel_id is None:
        owners = (await db.execute(
            select(User, ChildPanel.domain).join(ChildPanel, ChildPanel.user_id == User.id).order_by(ChildPanel.domain)
        )).all()

    query = (
        select(User, ChildPanel.domain)
        .outerjoin(ChildPanel, User.tenant_id == ChildPanel.id)
        .where(User.role.in_([UserRole.CUSTOMER, UserRole.RESELLER]))
        .order_by(desc(User.created_at))
        .limit(50)
    )
    if panel_id is not None:
        query = query.where(User.tenant_id == panel_id)
    if search:
        like = f"%{search}%"
        query = query.where(or_(User.email.ilike(like), User.username.ilike(like), User.phone_number.ilike(like)))
    customers = (await db.execute(query)).all()
    return {
        "scope": "platform" if panel_id is None else "panel",
        "owners": [row(u, d) for u, d in owners],
        "customers": [row(u, d) for u, d in customers],
    }


@router.post("/adjust", response_model=TransactionResponse)
async def adjust_user_balance(
    req: AdminBalanceAdjustRequest,
    db: AsyncSession = Depends(get_db),
    actor: User = Depends(funds_manager)
) -> Any:
    """
    Manually credit or debit a wallet with a ledger entry.
    Super admin: any wallet. Child panel admin: customers of their own panel only.
    """
    panel_id = _panel_scope(actor)
    target_id = req.user_id

    if panel_id is None:
        picked = await db.get(User, target_id)
        # A child panel admin login only mirrors the owner's wallet, so adjust the owner's
        if picked and picked.role == UserRole.ADMIN and picked.tenant_id:
            panel = await db.get(ChildPanel, picked.tenant_id)
            if panel:
                target_id = panel.user_id

    result = await db.execute(
        select(User).where(User.id == target_id).with_for_update().execution_options(populate_existing=True)
    )
    target_user = result.scalars().first()
    if not target_user:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Target user not found")

    if panel_id is not None and not (
        target_user.tenant_id == panel_id
        and target_user.role in (UserRole.CUSTOMER, UserRole.RESELLER)
    ):
        # Same message as a missing user so panel admins cannot probe other panels' accounts
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Target user not found")

    balance_before = target_user.balance
    balance_after = balance_before + req.amount
    if balance_after < 0:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="That would take the balance below zero.")
    target_user.balance = balance_after

    # Keep a child panel's admin logins mirroring the owner's wallet
    owned = select(ChildPanel.id).where(ChildPanel.user_id == target_user.id)
    await db.execute(
        update(User)
        .where(User.tenant_id.in_(owned), User.role == UserRole.ADMIN)
        .values(balance=balance_after)
        .execution_options(synchronize_session=False)
    )

    transaction = Transaction(
        user_id=target_user.id,
        tenant_id=target_user.tenant_id,
        type=TransactionType.MANUAL_ADJUSTMENT,
        amount=req.amount,
        balance_before=balance_before,
        balance_after=balance_after,
        currency="KES",
        payment_method=PaymentMethod.MANUAL,
        payment_reference=f"ADJUST-{actor.username[:6].upper()}-{int(uuid.uuid4().int % 100000)}",
        status=TransactionStatus.COMPLETED,
        description=f"Admin adjustment by {actor.username}: {req.reason}",
        metadata_json={
            "adjusted_by_admin_id": str(actor.id),
            "adjusted_by_admin_name": actor.username,
            "reason": req.reason
        }
    )

    db.add(target_user)
    db.add(transaction)
    await db.commit()
    await db.refresh(transaction)

    return transaction


@router.post("/purge-dummy-funds")
async def purge_all_dummy_funds(
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_roles([UserRole.SUPER_ADMIN]))
) -> Any:
    """
    Purge all dummy balances, test transactions, and test orders across the platform.
    """
    await db.execute(text("UPDATE users SET balance = 0.00;"))
    await db.execute(text("DELETE FROM transactions;"))
    await db.execute(text("DELETE FROM orders;"))
    await db.commit()
    return {"status": "success", "message": "All dummy balances reset to 0.00 KES, transactions and orders purged."}
