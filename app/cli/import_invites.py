"""CLI utility for importing early adopter leads from multi-sheet Excel files."""

import argparse
import asyncio
import os
from typing import Any

import pandas as pd

from app.services.invite_code_service import invite_code_service
from app.core.config import settings


def _find_column(columns: dict[str, str], candidates: list[str]) -> str | None:
    for candidate in candidates:
        key = candidate.lower().strip()
        if key in columns:
            return columns[key]
    return None


def _cell_str(value: Any) -> str | None:
    if value is None or pd.isna(value):
        return None
    text = str(value).strip()
    return text or None


def _cell_bool(value: Any) -> bool:
    text = (_cell_str(value) or "").lower()
    return text in {"yes", "true", "1", "y", "requested", "on"}


def _cell_int(value: Any) -> int | None:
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


async def process_sheet(df: pd.DataFrame, region_name: str, base_url: str):
    """Process a single dataframe/sheet and generate codes."""
    results = []
    print(f"\nProcessing region: {region_name} ({len(df)} leads)")
    cols = {str(c).lower().strip(): c for c in df.columns}

    name_col = _find_column(cols, ["name", "full name", "full name / organization", "organization", "lead name", "user name", "invitee"])
    email_col = _find_column(cols, ["email", "e-mail", "email address", "mail", "contact email"])
    host_name_col = _find_column(cols, ["host name", "host"])
    email_request_col = _find_column(cols, ["email request", "email requested", "requested access"])
    followers_col = _find_column(cols, ["followers", "follower", "# of followers", "follower count", "number of followers"])
    social_url_col = _find_column(cols, ["linkedin / facebook url", "linkedin/facebook url", "linkedin / facebook", "linkedin url", "facebook url", "social url", "linkedin id", "linkedin id / url"])
    invite_type_col = _find_column(cols, ["group / promo code", "invite type", "group promo code"])
    
    for index, row in df.iterrows():
        name = _cell_str(row.get(name_col, "Unknown")) if name_col else "Unknown"
        email_text = _cell_str(row.get(email_col, "")) if email_col else None
        email = email_text if email_text and "@" in email_text else None
        
        # Use the sheet name as region if the 'Region' column is empty
        row_region = str(row.get("Region", region_name)).strip()
        host_name = _cell_str(row.get(host_name_col)) if host_name_col else None
        email_request = _cell_bool(row.get(email_request_col)) if email_request_col else False
        follower_count = _cell_int(row.get(followers_col)) if followers_col else None
        social_url = _cell_str(row.get(social_url_col)) if social_url_col else None
        is_group_code = _cell_group_code(row.get(invite_type_col)) if invite_type_col else False
        
        # Collect everything else as metadata (LinkedIn, Follower, etc.)
        lead_data = {k: v for k, v in row.to_dict().items() if pd.notna(v)}
        if host_name is not None:
            lead_data["Host Name"] = host_name
        lead_data["Email Request"] = email_request
        if follower_count is not None:
            lead_data["Followers"] = follower_count
        if social_url is not None:
            lead_data["LinkedIn / Facebook URL"] = social_url
        lead_data["Invite Type"] = "group_promo_code" if is_group_code else "individual_invite"
        
        try:
            invite = await invite_code_service.create_invite(
                email=email,
                name=name,
                region=row_region,
                lead_data={k: str(v) for k, v in lead_data.items() if pd.notna(v)},
                host_name=host_name,
                email_request=email_request,
                follower_count=follower_count,
                social_url=social_url,
                is_group_code=is_group_code,
            )
            
            # Update the row for the output file
            df.at[index, "Invite Code"] = invite.code
            df.at[index, "invite URL"] = f"{base_url}/signup?invite={invite.code}"
            print(f"  [+] Generated {invite.code} for {name}")
        except Exception as e:
            print(f"  [!] Failed for {name}: {str(e)}")
            
    return df


async def import_from_excel(file_path: str, output_path: str):
    """Import leads from Excel sheets and generate unique codes/URLs."""
    if not os.path.exists(file_path):
        print(f"Error: File {file_path} not found.")
        return

    # Regions defined in your requirement
    target_sheets = ["Asia", "America", "Europe", "Africa+Middle-east"]
    base_url = settings.app.frontend_url.rstrip("/")
    
    # Read the Excel file
    try:
        excel_file = pd.ExcelFile(file_path)
    except Exception as e:
        print(f"Error reading Excel file: {e}")
        return

    output_writer = pd.ExcelWriter(output_path, engine='openpyxl')
    
    for sheet_name in excel_file.sheet_names:
        df = pd.read_excel(file_path, sheet_name=sheet_name)
        
        # Only process the specific regions we want
        if sheet_name in target_sheets:
            updated_df = await process_sheet(df, sheet_name, base_url)
            updated_df.to_excel(output_writer, sheet_name=sheet_name, index=False)
        else:
            # Copy other sheets as-is
            df.to_excel(output_writer, sheet_name=sheet_name, index=False)

    output_writer.close()
    print(f"\nSuccess! Exported enriched spreadsheet to: {output_path}")


def main():
    parser = argparse.ArgumentParser(description="Import leads from Excel and generate invite codes.")
    parser.add_argument("--file", required=True, help="Path to the input .xlsx file.")
    parser.add_argument("--output", default="GriidAi_Invites_Enriched.xlsx", help="Path to save the output Excel file.")
    
    args = parser.parse_args()
    
    # Ensure pandas and openpyxl are available
    try:
        import openpyxl
    except ImportError:
        print("Error: 'openpyxl' is required for Excel support. Install it with: pip install openpyxl pandas")
        return

    asyncio.run(import_from_excel(args.file, args.output))


if __name__ == "__main__":
    main()
