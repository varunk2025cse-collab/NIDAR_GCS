"""The integration fixture drops and re-creates every table, so it must refuse
any database that holds real or environment data."""

from __future__ import annotations

import pytest

from tests.integration.conftest import PROTECTED_DATABASES, require_throwaway_database

URL = "postgresql+asyncpg://gcs:gcs@127.0.0.1:5432/{}"


@pytest.mark.parametrize("name", sorted(PROTECTED_DATABASES) + ["postgres", "gcs_prod"])
def test_protected_or_non_test_databases_are_refused(name: str) -> None:
    with pytest.raises(pytest.UsageError):
        require_throwaway_database(URL.format(name))


def test_throwaway_database_is_accepted() -> None:
    url = URL.format("nidar_gcs_itest")
    assert require_throwaway_database(url) == url
    assert {"nidar_gcs_test", "rescueswarm_bench", "nidar_gcs"} <= PROTECTED_DATABASES
