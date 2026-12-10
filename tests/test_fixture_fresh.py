"""The committed fixture must match what make_fixture.py generates."""

import json

from tests.conftest import FIX
from tests.fixtures.make_fixture import patient_bundle, practitioner_bundle


def test_fixture_is_regenerated() -> None:
    assert json.loads((FIX / "patient_small.json").read_text()) == patient_bundle()
    assert json.loads((FIX / "practitioners_small.json").read_text()) == practitioner_bundle()
