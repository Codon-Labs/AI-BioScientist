"""Shared pytest setup.

pytest-asyncio gives every test its own event loop, but app.db's engine is
module-level, so its pooled asyncpg connections stay bound to the loop of
whichever test touched the database first. Without this, the next DB test
fails with "another operation is in progress" and (because this suite's live-DB
tests skip when Postgres looks unreachable) silently turns into a SKIP. Dropping
the pool after each test makes every test open fresh connections on its own loop.
"""
import pytest


@pytest.fixture(autouse=True)
async def _dispose_db_pool_after_each_test():
    yield
    from app.db import engine

    await engine.dispose()
