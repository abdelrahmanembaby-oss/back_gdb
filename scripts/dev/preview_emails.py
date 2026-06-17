import os
import logging
from jinja2 import Environment, FileSystemLoader

# Set up logging as per GEMINI.md
logging.basicConfig(
    level=logging.DEBUG,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger(__name__)

# Constants
TEMPLATES_DIR = "app/templates/emails"
OUTPUT_DIR = "build/email_previews"
PROJECT_NAME = "GriidAi"

# Sample data for each template
SAMPLE_DATA = {
    "feedback_acknowledgement.html": {
        "user_name": "John Doe",
        "feedback_type": "Bug Report",
        "project_name": PROJECT_NAME
    },
    "feedback_internal.html": {
        "feedback_id": "FB-12345",
        "user_name": "John Doe",
        "user_email": "john.doe@example.com",
        "rating": 4,
        "feedback_type": "Feature Request",
        "stay_in_touch": "Yes",
        "message": "I would love to see more support for 3D geospatial data visualization in the platform. Great work so far!",
        "admin_profile_link": "https://admin.griidai.com/users/12345"
    },
    "otp_login.html": {
        "otp_code": "123456"
    },
    "password_reset.html": {
        "first_name": "John",
        "reset_link": "https://app.griidai.com/reset-password?token=abcdef123456",
        "project_name": PROJECT_NAME
    },
    "referral_invite.html": {
        "sender_name": "Alice Smith",
        "personal_message": "Hey John, I've been using GriidAi for my latest project and it's been a game changer for our spatial data pipelines. You should check it out!",
        "referral_link": "https://app.griidai.com/signup?ref=ALICE123",
        "referral_code": "ALICE123"
    },
    "support_request_acknowledgement.html": {
        "user_name": "John Doe",
        "user_subject": "Unable to upload GeoJSON files",
        "ticket_id": "TKT-67890"
    },
    "support_request_internal.html": {
        "user_name": "John Doe",
        "user_email": "john.doe@example.com",
        "category": "Technical Issue",
        "priority": "High",
        "user_subject": "Unable to upload GeoJSON files",
        "ticket_id": "TKT-67890",
        "user_message": "Every time I try to upload a GeoJSON file over 50MB, the request times out. Is there a size limit I should be aware of?",
        "timestamp": "2026-04-16 10:30:00 UTC"
    }
}

def generate_previews():
    """Generates HTML previews for all email templates in the specified directory."""
    if not os.path.exists(TEMPLATES_DIR):
        logger.error(f"Templates directory not found: {TEMPLATES_DIR}")
        return

    if not os.path.exists(OUTPUT_DIR):
        os.makedirs(OUTPUT_DIR)
        logger.debug(f"Created output directory: {OUTPUT_DIR}")

    # Initialize Jinja2 environment
    env = Environment(loader=FileSystemLoader(TEMPLATES_DIR))
    
    # Get all .html files in the templates directory
    templates = [f for f in os.listdir(TEMPLATES_DIR) if f.endswith('.html')]
    
    if not templates:
        logger.warning(f"No HTML templates found in {TEMPLATES_DIR}")
        return

    logger.info(f"Found {len(templates)} templates. Generating previews...")

    for template_name in templates:
        try:
            template = env.get_template(template_name)
            data = SAMPLE_DATA.get(template_name, {})
            
            # Default values for missing project_name if needed
            if "project_name" not in data:
                data["project_name"] = PROJECT_NAME
                
            rendered_html = template.render(**data)
            
            output_path = os.path.join(OUTPUT_DIR, template_name)
            with open(output_path, "w", encoding="utf-8") as f:
                f.write(rendered_html)
            
            logger.debug(f"Generated preview: {output_path}")
            
        except Exception as e:
            logger.error(f"Error rendering {template_name}: {str(e)}", exc_info=True)

    logger.info(f"Successfully generated previews for {len(templates)} templates in {OUTPUT_DIR}")
    print(f"\nPreviews generated successfully in: {os.path.abspath(OUTPUT_DIR)}")
    print("You can open these files in your browser to preview them.")

if __name__ == "__main__":
    generate_previews()
