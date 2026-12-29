"""Request shapes that more than one layer must agree on."""
from pydantic import BaseModel, Field


class Text(BaseModel):
    """A user's request or answer. Used by the API and by the workflow tests."""
    text: str = Field(min_length=1, max_length=8000, pattern=r"\S")
