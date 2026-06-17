"""Admin onboarding endpoints for tracking early adopter progress."""

from typing import Any, Optional
from uuid import UUID
from fastapi import APIRouter, Depends, Query, UploadFile, File, HTTPException
import pandas as pd
import io
from starlette.concurrency import run_in_threadpool
from fastapi.responses import StreamingResponse
from app.core.config import settings
from app.api.v1.auth import get_current_user
from app.models.user import User
from app.services.invite_code_service import invite_code_service
from app.services.database import database_service
from app.core.logging import logger
from pydantic import BaseModel, EmailStr, Field, field_validator
from app.schemas.admin import PaginatedInviteesResponse

router = APIRouter()
db_service = database_service

CANONICAL_EDITABLE_COLUMNS = [
    "Invite Code",
    "Invite Type",
    "Name",
    "Email",
    "Region",
    "Host Name",
    "Email Request",
    "Followers",
    "LinkedIn / Facebook URL",
    "Title",
    "Location",
]

EXPORT_ONLY_COLUMNS = [
    "Status",
    "Redeemed Users",
    "Joined At",
    "Redemption Count",
    "Created At",
    "invite URL",
    "source",
]


def _find_column(columns: dict[str, str], candidates: list[str]) -> Optional[str]:
    for candidate in candidates:
        key = candidate.lower().strip()
        if key in columns:
            return columns[key]
    return None


def _cell_str(value: Any) -> Optional[str]:
    if value is None or pd.isna(value):
        return None
    text = str(value).strip()
    return text or None


def _cell_bool(value: Any) -> bool:
    text = (_cell_str(value) or "").lower()
    return text in {"yes", "true", "1", "y", "requested", "on"}


def _cell_int(value: Any) -> Optional[int]:
    text = _cell_str(value)
    if not text:
        return None
    digits = "".join(ch for ch in text if ch.isdigit())
    if not digits:
        return None
    return min(int(digits[:8]), 99999999)


def _cell_group_code(value: Any) -> bool:
    text = (_cell_str(value) or "").lower()
    return text in {"yes", "true", "1", "y", "group", "group / promo code", "group promo code", "group_promo_code"}


def _normalize_code(value: Any) -> Optional[str]:
    text = _cell_str(value)
    return text.upper() if text else None


def _row_error(row_number: int, message: str) -> str:
    return f"Row {row_number}: {message}"


def _extract_import_fields(row: pd.Series) -> Optional[dict[str, Any]]:
    cols = {str(c).lower().strip(): c for c in row.index}

    name_col = _find_column(cols, ["name", "full name", "full name / organization", "organization", "lead name", "user name", "invitee"])
    email_col = _find_column(cols, ["email", "e-mail", "email address", "mail", "contact email"])
    region_col = _find_column(cols, ["region"])
    host_name_col = _find_column(cols, ["host name", "host"])
    email_request_col = _find_column(cols, ["email request", "email requested", "requested access"])
    followers_col = _find_column(cols, ["followers", "follower", "# of followers", "follower count", "number of followers"])
    social_url_col = _find_column(cols, ["linkedin / facebook url", "linkedin/facebook url", "linkedin / facebook", "linkedin url", "facebook url", "social url", "linkedin id", "linkedin id / url"])
    invite_type_col = _find_column(cols, ["group / promo code", "invite type", "group promo code"])
    title_col = _find_column(cols, ["title", "job title"])
    location_col = _find_column(cols, ["location"])

    name = _cell_str(row.get(name_col, "")) if name_col else None
    email_text = _cell_str(row.get(email_col, "")) if email_col else None
    invalid_email_values = {"not available", "n/a", "na", "none", "null", "-", "unknown", ""}
    email = email_text if email_text and email_text.lower() not in invalid_email_values and "@" in email_text else None

    region_raw = _cell_str(row.get(region_col)) if region_col else None
    if not region_raw:
        return None
    try:
        region = invite_code_service.normalize_region(region_raw)
    except ValueError:
        return None

    return {
        "name": name or "",
        "email": email,
        "region": region,
        "host_name": _cell_str(row.get(host_name_col)) if host_name_col else None,
        "email_request": _cell_bool(row.get(email_request_col)) if email_request_col else False,
        "follower_count": _cell_int(row.get(followers_col)) if followers_col else None,
        "social_url": _cell_str(row.get(social_url_col)) if social_url_col else None,
        "is_group_code": _cell_group_code(row.get(invite_type_col)) if invite_type_col else False,
        "title": _cell_str(row.get(title_col)) if title_col else None,
        "location": _cell_str(row.get(location_col)) if location_col else None,
    }


class SingleInviteRequest(BaseModel):
    name: str
    email: EmailStr
    region: str
    host_name: Optional[str] = None
    email_request: bool = False
    follower_count: Optional[int] = Field(default=None, ge=0, le=99999999)
    social_url: Optional[str] = None
    is_group_code: bool = False
    title: Optional[str] = None
    location: Optional[str] = None

    @field_validator("region")
    @classmethod
    def validate_region(cls, value: str) -> str:
        return invite_code_service.normalize_region(value)


class UpdateInviteRequest(SingleInviteRequest):
    name: str
    host_name: Optional[str] = None
    email_request: bool = False
    follower_count: Optional[int] = Field(default=None, ge=0, le=99999999)
    social_url: Optional[str] = None
    title: Optional[str] = None
    location: Optional[str] = None


@router.get("/onboarding/stats")
async def get_onboarding_stats(user: User = Depends(get_current_user)):
    """Get aggregate stats for onboarding."""
    user_roles = await db_service.get_user_roles(user.id)
    if not any(role in ["admin", "super_admin"] for role in user_roles):
         from fastapi import HTTPException
         raise HTTPException(status_code=403, detail="Not authorized")
    
    return await invite_code_service.get_onboarding_stats()


@router.get("/onboarding/invitees", response_model=PaginatedInviteesResponse)
async def list_invitees(
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=100),
    status: Optional[str] = None,
    region: Optional[str] = None,
    search: Optional[str] = None,
    user: User = Depends(get_current_user)
):
    """List all invitees and their status."""
    user_roles = await db_service.get_user_roles(user.id)
    if not any(role in ["admin", "super_admin"] for role in user_roles):
         from fastapi import HTTPException
         raise HTTPException(status_code=403, detail="Not authorized")
         
    return await invite_code_service.list_invitees(
        page=page,
        page_size=page_size,
        status=status,
        region=region,
        search=search
    )


@router.post("/onboarding/create")
async def create_single_invite(
    payload: SingleInviteRequest,
    user: User = Depends(get_current_user)
):
    """Create a single invite manually."""
    user_roles = await db_service.get_user_roles(user.id)
    if not any(role in ["admin", "super_admin"] for role in user_roles):
         raise HTTPException(status_code=403, detail="Not authorized")
    
    if not payload.is_group_code:
        existing = await invite_code_service.get_invite_by_email(
            payload.email,
            include_group_codes=False,
            active_only=True,
        )
        if existing:
            raise HTTPException(status_code=400, detail=f"An invite for {payload.email} already exists with code {existing.code}")

    host_name = (payload.host_name or f"{user.first_name} {user.last_name or ''}").strip() or user.email

    # Combine metadata
    lead_data = invite_code_service.build_lead_data(
        host_name=host_name,
        email_request=payload.email_request,
        follower_count=payload.follower_count,
        social_url=payload.social_url,
        title=payload.title,
        location=payload.location,
        is_group_code=payload.is_group_code,
        source="manual_entry",
    )

    invite = await invite_code_service.create_invite(
        email=payload.email,
        name=payload.name,
        region=payload.region,
        lead_data=lead_data,
        host_name=host_name,
        email_request=payload.email_request,
        follower_count=payload.follower_count,
        social_url=payload.social_url,
        is_group_code=payload.is_group_code,
    )
    
    return {
        "message": "Invite created successfully",
        "code": invite.code,
        "invite_url": f"{settings.app.frontend_url.rstrip('/')}/signup?invite={invite.code}"
    }


@router.patch("/onboarding/invite/{invite_id}")
async def update_invite(
    invite_id: UUID,
    payload: UpdateInviteRequest,
    user: User = Depends(get_current_user),
):
    """Update onboarding support information for an invite."""
    user_roles = await db_service.get_user_roles(user.id)
    if not any(role in ["admin", "super_admin"] for role in user_roles):
        raise HTTPException(status_code=403, detail="Not authorized")

    updated = await invite_code_service.update_invite(
        invite_id,
        name=payload.name,
        host_name=payload.host_name,
        email_request=payload.email_request,
        follower_count=payload.follower_count,
        social_url=payload.social_url,
        title=payload.title,
        location=payload.location,
    )
    if not updated:
        raise HTTPException(status_code=400, detail="Invite cannot be edited.")

    return {"message": "Invite updated successfully"}


@router.post("/onboarding/invite/{invite_id}/unsubscribe")
async def unsubscribe_invite(
    invite_id: UUID,
    user: User = Depends(get_current_user),
):
    """Mark a pending onboarding invite as unsubscribed."""
    user_roles = await db_service.get_user_roles(user.id)
    if not any(role in ["admin", "super_admin"] for role in user_roles):
        raise HTTPException(status_code=403, detail="Not authorized")

    invite = await invite_code_service.mark_unsubscribed(invite_id)
    if not invite:
        raise HTTPException(status_code=400, detail="Invite cannot be marked as unsubscribed.")

    return {"message": "Invite marked as unsubscribed"}


@router.post("/onboarding/import")
async def import_leads(
    file: UploadFile = File(...),
    user: User = Depends(get_current_user)
):
    """Import leads from an Excel file via the UI."""
    user_roles = await db_service.get_user_roles(user.id)
    if not any(role in ["admin", "super_admin"] for role in user_roles):
         raise HTTPException(status_code=403, detail="Not authorized")

    if not file.filename.lower().endswith(('.xlsx', '.xls')):
        raise HTTPException(status_code=400, detail="Only Excel files (.xlsx, .xls) are supported.")

    try:
        content = await file.read()

        df = await run_in_threadpool(pd.read_excel, io.BytesIO(content), sheet_name=0)

        total_new = 0
        total_updated_by_code = 0
        total_updated_by_email = 0
        total_skipped = 0
        row_errors: list[str] = []
        pending_actions: list[dict[str, Any]] = []
        seen_import_codes: set[str] = set()
        seen_target_keys: dict[str, int] = {}

        logger.info(f"excel_import_start: {len(df)} rows")

        for index, row in df.iterrows():
            row_number = int(index) + 2
            extracted = _extract_import_fields(row)
            if extracted is None:
                total_skipped += 1
                continue

            name = extracted["name"]
            email = extracted["email"]

            if not name and not email:
                total_skipped += 1
                continue

            existing_code_in_file = _normalize_code(row.get("Invite Code"))
            if existing_code_in_file:
                if existing_code_in_file in seen_import_codes:
                    row_errors.append(_row_error(row_number, f"duplicate Invite Code '{existing_code_in_file}' in uploaded file"))
                    continue
                seen_import_codes.add(existing_code_in_file)

            if not extracted["is_group_code"] and not email:
                total_skipped += 1
                continue

            invite_by_code = None
            invite_by_email = None

            if existing_code_in_file:
                invite_by_code = await invite_code_service.get_invite_by_code(existing_code_in_file)

            if email:
                invite_by_email = await invite_code_service.get_invite_by_email(
                    email,
                    include_group_codes=True,
                    active_only=False,
                )

            if invite_by_code and invite_by_email and invite_by_code.id != invite_by_email.id:
                row_errors.append(
                    _row_error(
                        row_number,
                        f"Invite Code '{existing_code_in_file}' belongs to a different invite than email '{email}'",
                    )
                )
                continue

            action_kind = "create"
            target_key = f"create:row:{row_number}"
            target_invite_id = None
            create_code = existing_code_in_file

            if invite_by_code:
                action_kind = "update_by_code"
                target_invite_id = invite_by_code.id
                target_key = f"invite:{invite_by_code.id}"
            elif existing_code_in_file and invite_by_email:
                row_errors.append(
                    _row_error(
                        row_number,
                        f"Invite Code '{existing_code_in_file}' does not exist, but email '{email}' already belongs to code '{invite_by_email.code}'",
                    )
                )
                continue
            elif not existing_code_in_file and email and invite_by_email and not extracted["is_group_code"]:
                action_kind = "update_by_email"
                target_invite_id = invite_by_email.id
                target_key = f"invite:{invite_by_email.id}"

            if target_key in seen_target_keys:
                row_errors.append(
                    _row_error(
                        row_number,
                        f"conflicts with row {seen_target_keys[target_key]} because both rows target the same invite",
                    )
                )
                continue
            seen_target_keys[target_key] = row_number

            pending_actions.append(
                {
                    "row_number": row_number,
                    "action": action_kind,
                    "invite_id": target_invite_id,
                    "code": create_code,
                    "email": email,
                    "name": name or "",
                    "region": extracted["region"],
                    "host_name": extracted["host_name"],
                    "email_request": extracted["email_request"],
                    "follower_count": extracted["follower_count"],
                    "social_url": extracted["social_url"],
                    "is_group_code": extracted["is_group_code"],
                    "title": extracted["title"],
                    "location": extracted["location"],
                }
            )

        if row_errors:
            detail = "Import blocked due to conflicting rows: " + "; ".join(row_errors[:10])
            if len(row_errors) > 10:
                detail += f"; and {len(row_errors) - 10} more"
            raise HTTPException(status_code=400, detail=detail)

        for action in pending_actions:
            if action["action"] == "create":
                lead_data = invite_code_service.build_lead_data(
                    host_name=action["host_name"],
                    email_request=action["email_request"],
                    follower_count=action["follower_count"],
                    social_url=action["social_url"],
                    title=action["title"],
                    location=action["location"],
                    is_group_code=action["is_group_code"],
                    source="excel_import",
                )
                await invite_code_service.create_invite(
                    email=action["email"],
                    name=action["name"],
                    region=action["region"],
                    lead_data=lead_data,
                    host_name=action["host_name"],
                    email_request=action["email_request"],
                    follower_count=action["follower_count"],
                    social_url=action["social_url"],
                    is_group_code=action["is_group_code"],
                    code=action["code"],
                )
                total_new += 1
            elif action["action"] == "update_by_code":
                await invite_code_service.sync_invite_from_import(
                    action["invite_id"],
                    email=action["email"],
                    name=action["name"],
                    region=action["region"],
                    host_name=action["host_name"],
                    email_request=action["email_request"],
                    follower_count=action["follower_count"],
                    social_url=action["social_url"],
                    is_group_code=action["is_group_code"],
                    title=action["title"],
                    location=action["location"],
                    source=None,
                )
                total_updated_by_code += 1
            else:
                await invite_code_service.sync_invite_from_import(
                    action["invite_id"],
                    email=action["email"],
                    name=action["name"],
                    region=action["region"],
                    host_name=action["host_name"],
                    email_request=action["email_request"],
                    follower_count=action["follower_count"],
                    social_url=action["social_url"],
                    is_group_code=action["is_group_code"],
                    title=action["title"],
                    location=action["location"],
                    source=None,
                )
                total_updated_by_email += 1

        total_processed = total_new + total_updated_by_code + total_updated_by_email
        logger.info(
            "excel_import_complete: created=%s updated_by_code=%s updated_by_email=%s skipped=%s",
            total_new,
            total_updated_by_code,
            total_updated_by_email,
            total_skipped,
        )
        return {
            "message": (
                f"Processed {total_processed} rows. "
                f"{total_new} created, {total_updated_by_code} updated by code, "
                f"{total_updated_by_email} updated by email, {total_skipped} skipped."
            ),
            "created": total_new,
            "updated_by_code": total_updated_by_code,
            "updated_by_email": total_updated_by_email,
            "skipped": total_skipped,
            "errors": [],
        }
    except Exception as e:
        if isinstance(e, HTTPException):
            raise e
        logger.error(f"excel_import_failed: {str(e)}")
        raise HTTPException(status_code=500, detail=f"Failed to process Excel file: {str(e)}")


@router.get("/onboarding/export")
async def export_invites(
    user: User = Depends(get_current_user)
):
    """Export all invites to an Excel file with current status and URLs."""
    user_roles = await db_service.get_user_roles(user.id)
    if not any(role in ["admin", "super_admin"] for role in user_roles):
         raise HTTPException(status_code=403, detail="Not authorized")

    try:
        invitees = await invite_code_service.list_all_invitees()

        base_url = settings.app.frontend_url.rstrip("/")

        rows = []
        for invite in invitees:
            row = {
                "Invite Code": invite.code,
                "Invite Type": "Group / Promo Code" if invite.is_group_code else "Individual Invite",
                "Name": invite.name,
                "Email": invite.email,
                "Region": invite.region,
                "Host Name": invite.host_name,
                "Email Request": "Yes" if invite.email_request else "No",
                "Followers": invite.follower_count,
                "LinkedIn / Facebook URL": invite.social_url,
                "Title": (invite.lead_data or {}).get("Title"),
                "Location": (invite.lead_data or {}).get("Location"),
            }
            row["Status"] = invite.effective_status.upper()
            row["invite URL"] = f"{base_url}/signup?invite={invite.code}"
            row["Joined At"] = invite.latest_joined_at.strftime("%Y-%m-%d %H:%M") if invite.latest_joined_at else ""
            row["Redemption Count"] = invite.redemption_count
            row["Redeemed Users"] = ", ".join(
                f"{r.user.first_name} {r.user.last_name or ''} ({r.user.email})".strip()
                for r in invite.redemptions
                if r.user
            )
            row["Created At"] = invite.created_at.strftime("%Y-%m-%d %H:%M")
            row["source"] = (invite.lead_data or {}).get("source", "")
            rows.append(row)

        output = io.BytesIO()

        def generate_excel(all_rows, buffer):
            export_columns = CANONICAL_EDITABLE_COLUMNS + EXPORT_ONLY_COLUMNS
            df = pd.DataFrame(all_rows) if all_rows else pd.DataFrame(
                columns=export_columns
            )
            for column in export_columns:
                if column not in df.columns:
                    df[column] = ""
            df = df[export_columns]
            with pd.ExcelWriter(buffer, engine='openpyxl') as writer:
                df.to_excel(writer, sheet_name="Master", index=False)
            buffer.seek(0)
            return buffer

        await run_in_threadpool(generate_excel, rows, output)

        return StreamingResponse(
            output,
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={
                "Content-Disposition": "attachment; filename=GriidAi_Invites_Export.xlsx",
                "Access-Control-Expose-Headers": "Content-Disposition"
            }
        )
    except Exception as e:
        logger.error(f"excel_export_failed: {str(e)}")
        raise HTTPException(status_code=500, detail=f"Failed to export Excel file: {str(e)}")


@router.delete("/onboarding/invite/{invite_id}")
async def delete_invite(
    invite_id: UUID,
    user: User = Depends(get_current_user)
):
    """Delete a specific invite code (only if pending)."""
    user_roles = await db_service.get_user_roles(user.id)
    if not any(role in ["admin", "super_admin"] for role in user_roles):
         raise HTTPException(status_code=403, detail="Not authorized")
    
    success = await invite_code_service.delete_invite(invite_id)
    if not success:
        raise HTTPException(status_code=400, detail="Could not delete invite. It may not exist or is already used.")
    
    return {"message": "Invite deleted successfully"}
