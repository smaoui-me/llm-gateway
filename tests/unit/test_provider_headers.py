import httpx
import pytest
from pydantic import SecretStr

from llm_gateway.providers.base import ProviderError
from llm_gateway.providers.compatible import CompatibleProvider


@pytest.mark.parametrize(
    "value,expected",
    [
        ("7", "7"),
        ("Wed, 21 Oct 2015 07:28:00 GMT", "Wed, 21 Oct 2015 07:28:00 GMT"),
        ("provider-private", None),
        ("1\r\nx-secret: value", None),
        ("1" * 100, None),
    ],
)
def test_rate_limit_header_is_validated(value, expected):
    provider = CompatibleProvider(
        None,
        name="groq",
        key=SecretStr("synthetic"),
        base_url="http://mock",
        model="mock",
        timeout=1,
    )
    with pytest.raises(ProviderError) as exc:
        provider.check_status(httpx.Response(429, headers={"retry-after": value}))
    assert exc.value.retry_after == expected
    assert exc.value.code == "provider_rate_limited"
