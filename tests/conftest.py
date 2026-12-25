import pytest

from mg_ismart_india_client import client as client_mod


@pytest.fixture
def old_server():
    """The one switch that keeps a test on the older server."""
    token = client_mod._OLD_SERVER_ONLY.set(True)
    yield
    client_mod._OLD_SERVER_ONLY.reset(token)
