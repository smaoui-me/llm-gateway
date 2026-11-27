import hashlib

import pytest
from pydantic import ValidationError

from llm_gateway.core.settings import BudgetPolicy, Settings
from llm_gateway.schemas.chat import Usage


@pytest.mark.parametrize("value", [0, -1, True, 1.5, "100"])
def test_invalid_budget_rejected(value):
    with pytest.raises(ValidationError):
        BudgetPolicy(daily_tokens=value)


def test_budget_requires_explicit_database_configuration():
    with pytest.raises(ValidationError, match="DATABASE_URL"):
        Settings(
            _env_file=None,
            database_url="",
            teams={
                "a": {
                    "api_key_sha256": hashlib.sha256(b"key").hexdigest(),
                    "allowed_providers": ["groq"],
                    "budget": {"daily_tokens": 100},
                }
            },
        )


@pytest.mark.parametrize(
    "usage",
    [
        {"prompt_tokens": 2, "completion_tokens": 3, "total_tokens": 0},
        {"prompt_tokens": True, "completion_tokens": 3, "total_tokens": 4},
        {"prompt_tokens": 2, "completion_tokens": 3.0, "total_tokens": 5},
    ],
)
def test_untrustworthy_usage_is_rejected(usage):
    with pytest.raises(ValidationError):
        Usage(**usage)
