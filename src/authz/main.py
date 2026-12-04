"""FastAPI application entry point."""

from fastapi import FastAPI

from authz.api import authorizations, cards, health, holds, webhooks

app = FastAPI(title="Card authorization service")
app.include_router(cards.router)
app.include_router(authorizations.router)
app.include_router(holds.router)
app.include_router(webhooks.router)
app.include_router(health.router)
