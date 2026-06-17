"""CLI command to seed initial super admin user.

Usage:
    python -m app.cli.seed_admin

Or with arguments:
    python -m app.cli.seed_admin --email admin@example.com --password SecurePass123! --first-name Admin --last-name User

Or using environment variables:
    export ADMIN_EMAIL=admin@example.com
    export ADMIN_PASSWORD=SecurePass123!
    export ADMIN_FIRST_NAME=Admin
    export ADMIN_LAST_NAME=User
    python -m app.cli.seed_admin
"""

import asyncio
import argparse
import sys
import os
import getpass
from app.models.user import User
from app.services.database import database_service
from app.core.logging import logger
from app.constants.roles import ALL_ROLES


async def seed_roles_only():
    """Ensure all standard roles exist in the database."""
    try:
        for role_name in ALL_ROLES:
            await database_service.create_role(role_name)
        print("✓ Successfully ensured all standard roles exist")
        return True
    except Exception as e:
        logger.error("seed_roles_failed", error=str(e), exc_info=True)
        print(f"✗ Failed to seed roles: {str(e)}")
        return False


async def seed_superadmin(email: str, password: str, first_name: str, last_name: str = None):
    """Create a super admin user and ensure all standard roles exist."""
    try:
        # Ensure all standard roles exist
        await seed_roles_only()

        # Check if user already exists
        user = await database_service.get_user_by_email(email)

        if user:
            # Check if user already has super_admin role
            roles = await database_service.get_user_roles(user.id)
            if "super_admin" in roles:
                print(f"✓ User {email} already exists and has super_admin role")
                return user

            # Assign super_admin role to existing user
            success = await database_service.assign_role(user.id, "super_admin")
            if success:
                print(f"✓ Assigned super_admin role to existing user {email}")
                return user
            else:
                print(f"✗ Failed to assign super_admin role to user {email}")
                return None

        # Hash the password
        hashed_password = await User.hash_password(password)

        # Create superadmin user
        user = await database_service.create_superadmin(
            email=email, password=hashed_password, first_name=first_name, last_name=last_name
        )

        print("✓ Successfully created super admin user:")
        print(f"  Email: {email}")
        print(f"  Name: {first_name} {last_name or ''}")
        print(f"  User ID: {user.id}")

        return user

    except Exception as e:
        logger.error("seed_superadmin_failed", error=str(e), exc_info=True)
        print(f"✗ Failed to create super admin: {str(e)}")
        return None


def main():
    """Main CLI function."""
    parser = argparse.ArgumentParser(description="Seed initial roles and super admin user")
    parser.add_argument("--email", help="Admin email address")
    parser.add_argument("--password", help="Admin password (will prompt if not provided)")
    parser.add_argument("--first-name", help="Admin first name")
    parser.add_argument("--last-name", help="Admin last name (optional)")
    parser.add_argument("--roles-only", action="store_true", help="Only seed roles, do not create admin user")

    args = parser.parse_args()

    # If only seeding roles
    if args.roles_only:
        print("Seeding standard roles...")
        if asyncio.run(seed_roles_only()):
            sys.exit(0)
        else:
            sys.exit(1)

    # Get values from args, env vars, or prompt
    email = args.email or os.getenv("ADMIN_EMAIL")
    password = args.password or os.getenv("ADMIN_PASSWORD")
    first_name = args.first_name or os.getenv("ADMIN_FIRST_NAME")
    last_name = args.last_name or os.getenv("ADMIN_LAST_NAME")

    # Prompt for missing required fields
    if not email:
        email = input("Enter admin email: ").strip()

    if not email:
        print("✗ Error: Email is required")
        sys.exit(1)

    if not first_name:
        first_name = input("Enter admin first name: ").strip()

    if not first_name:
        print("✗ Error: First name is required")
        sys.exit(1)

    if not last_name:
        last_name = input("Enter admin last name (optional, press Enter to skip): ").strip()
        if not last_name:
            last_name = None

    if not password:
        password = getpass.getpass("Enter admin password: ").strip()
        password_confirm = getpass.getpass("Confirm admin password: ").strip()

        if password != password_confirm:
            print("✗ Error: Passwords do not match")
            sys.exit(1)

    if not password:
        print("✗ Error: Password is required")
        sys.exit(1)

    # Validate password strength
    from app.utils.sanitization import validate_password_strength

    try:
        validate_password_strength(password)
    except ValueError as e:
        print(f"✗ Error: {str(e)}")
        sys.exit(1)

    print("\nCreating super admin user...")
    print(f"Email: {email}")
    print(f"Name: {first_name} {last_name or ''}\n")

    # Run async seed function
    result = asyncio.run(seed_superadmin(email, password, first_name, last_name))

    if result:
        sys.exit(0)
    else:
        sys.exit(1)


if __name__ == "__main__":
    main()
