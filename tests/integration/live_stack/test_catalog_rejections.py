"""Hermetic checks of the catalog cells' rejection table."""

from __future__ import annotations

from kdive.domain.errors import ErrorCategory
from tests.integration.live_stack.catalog import image_delete_rejection
from tests.integration.live_stack.tool_cells import Grants

_GRANTS = Grants("cov-owner", ("cov-owner",), {"cov-owner": "operator"})
_ARGS = {"image_id": "00000000-0000-4000-8000-000000000000"}


def test_foreign_image_delete_must_match_an_unknown_image() -> None:
    rejection = image_delete_rejection("project-isolation", _ARGS, _GRANTS)
    assert rejection.categories == {ErrorCategory.CONFIGURATION_ERROR.value}
    assert rejection.absent_twin is not None
    assert rejection.absent_twin.keys() == rejection.args.keys()
    assert rejection.absent_twin["image_id"] != rejection.args["image_id"]


def test_image_delete_without_the_role_is_still_denied() -> None:
    rejection = image_delete_rejection("authorization", _ARGS, _GRANTS)
    assert rejection.categories == {ErrorCategory.AUTHORIZATION_DENIED.value}
    assert rejection.absent_twin is None
