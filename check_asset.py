import asyncio
from app.services.database import database_service
from app.models.files import Asset

async def run():
    async with database_service.get_session_maker() as db:
        a = await db.get(Asset, '019e12da-6f64-7a48-81b6-f9b371a27450')
        if a:
            print(f'Status: {a.status}')
            print(f'Metadata: {a.metadata_}')
        else:
            print('Not found')

asyncio.run(run())
