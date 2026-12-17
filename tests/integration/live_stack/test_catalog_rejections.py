"""Hermetic checks of the catalog cells' rejection table."""

from __future__ import annotations

from kdive.domain.errors import ErrorCategory
from tests.integration.test_catalog_tool_cells_live import _rejection


def test_foreign_image_delete_must_match_an_unknown_image() -> None:
    rejection = _rejection("images.delete", "project-isolation", "cov-owner")
    assert rejection.categories == {ErrorCategory.CONFIGURATION_ERROR.value}
    assert rejection.absent_twin is not None
    assert rejection.absent_twin.keys() == rejection.args.keys()
    assert rejection.absent_twin["image_id"] != rejection.args["image_id"]


def test_image_delete_without_the_role_is_still_denied() -> None:
    rejection = _rejection("images.delete", "authorization", "cov-owner")
    assert rejection.categories == {ErrorCategory.AUTHORIZATION_DENIED.value}
    assert rejection.absent_twin is None
