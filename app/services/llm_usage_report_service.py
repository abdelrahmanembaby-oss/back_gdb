#app/services/llm_usage_report_service.py
from sqlalchemy import select
from collections import defaultdict

from app.models.llm_usage import LLMUsageLog
from app.services.database import database_service


def sum_fields(items):
    return {
        "input_tokens": sum(i.get("input_tokens", 0) for i in items),
        "cached_tokens": sum(i.get("cached_tokens", 0) for i in items),
        "output_tokens": sum(i.get("output_tokens", 0) for i in items),
        "total_tokens": sum(i.get("total_tokens", 0) for i in items),
         "total_cost_usd": sum(
            i.get("total_cost_usd", i.get("cost_usd", 0)) for i in items
        ),
    }


async def build_hierarchical_report(payload):
    async with database_service.session_maker() as db:

        #  1. Fetch data (FILTER BY DATE)
        query = select(LLMUsageLog).where(
            LLMUsageLog.created_at >= payload.start_date,
            LLMUsageLog.created_at <= payload.end_date,
        )

        result = await db.execute(query)
        rows = result.scalars().all()

        #  2. User map
        user_map = await database_service.get_all_users_map()

        users = {}

        #  3. Build hierarchy
        for row in rows:
            user_id = str(row.user_id)
            session_id = str(row.session_id)
            model = row.model

            if user_id not in users:
                users[user_id] = {
                    "user_id": user_id,
                    "user_name": user_map.get(row.user_id, {}).get("name"),
                    "user_email": user_map.get(row.user_id, {}).get("email"),
                    "sessions": {},
                }

            user = users[user_id]

            if session_id not in user["sessions"]:
                user["sessions"][session_id] = {
                    "session_id": session_id,
                    "session_start": row.created_at,
                    "models": {},
                }

            session = user["sessions"][session_id]

            if model not in session["models"]:
                session["models"][model] = {
                    "model": model,
                    "prompts": [],
                }

            session["models"][model]["prompts"].append({
                "prompt": row.prompt_preview,
                "input_tokens": row.input_tokens,
                "cached_tokens": row.cached_tokens,
                "output_tokens": row.output_tokens,
                "total_tokens": row.total_tokens,
                "cost_usd": row.cost_usd,
                "started_at": row.created_at,
            })

        #  4. Aggregate bottom-up
        users_list = []

        for user in users.values():
            sessions_list = []

            for session in user["sessions"].values():
                models_list = []

                for model in session["models"].values():
                    prompts = model["prompts"]

                    totals = {
                        "input_tokens": sum(p["input_tokens"] for p in prompts),
                        "cached_tokens": sum(p["cached_tokens"] for p in prompts),
                        "output_tokens": sum(p["output_tokens"] for p in prompts),
                        "total_tokens": sum(p["total_tokens"] for p in prompts),
                        "total_cost_usd": sum(p["cost_usd"] for p in prompts),
                    }

                    model.update(totals)
                    models_list.append(model)

                session_totals = sum_fields(models_list)
                session.update(session_totals)

                session["models"] = models_list
                sessions_list.append(session)

            user_totals = sum_fields(sessions_list)
            user.update(user_totals)

            user["sessions"] = sessions_list
            users_list.append(user)

        company_totals = sum_fields(users_list)

        return {
            "items": users_list,
            "company_totals": company_totals,
        }