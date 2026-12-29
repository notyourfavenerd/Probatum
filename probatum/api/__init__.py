"""HTTP layer. Run: uvicorn --factory probatum.api:create_app"""
from probatum.api.app import create_app

__all__ = ["create_app"]
