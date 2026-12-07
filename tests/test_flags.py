from __future__ import annotations

import pytest

from jobbot.flags import tag


@pytest.mark.parametrize("text,expected", [
    ("Must possess an active TS/SCI clearance.", ["clearance_active"]),
    ("Requires an active Secret clearance", ["clearance_active"]),
    ("Current top secret clearance required", ["clearance_active"]),
    ("Must hold a security clearance", ["clearance_active"]),
    ("Ability to obtain a security clearance", ["clearance"]),
    ("Must have the ability to obtain a clearance", ["clearance"]),
    ("Polygraph may be required", ["clearance"]),
    ("TS/SCI preferred", ["clearance"]),
    ("Clearance sale on our merchandise", []),
    ("Must be a U.S. citizen.", ["citizenship"]),
    ("United States citizenship is required", ["citizenship"]),
    ("US citizens only", ["citizenship"]),
    ("We do not discriminate based on race, national origin or citizenship status.", []),
    ("We will not sponsor visas.", ["no_sponsorship"]),
    ("The company cannot sponsor work visas", ["no_sponsorship"]),
    ("Does not currently offer visa sponsorship", ["no_sponsorship"]),
    ("No visa sponsorship available", ["no_sponsorship"]),
    ("Authorized to work without the need for visa sponsorship", ["no_sponsorship"]),
    ("Sponsorship is not available", ["no_sponsorship"]),
    ("Candidates who do not require sponsorship are welcome", []),
    ("PhD required", ["phd_required"]),
    ("This role requires a PhD in physics", ["phd_required"]),
    ("Must have a PhD", ["phd_required"]),
    ("A PhD in Computer Science is required", ["phd_required"]),
    ("PhD preferred", []),
    ("MS or PhD in a quantitative field", []),
    ("PhD in CS preferred; BS required", []),
    ("MS or PhD required", []),
    ("", []),
])
def test_tag(text, expected):
    assert tag(text) == expected


def test_ordered_and_unique():
    text = "PhD required. No sponsorship. U.S. citizen. Active TS/SCI. U.S. citizen. No sponsorship."
    assert tag(text) == ["clearance_active", "citizenship", "no_sponsorship", "phd_required"]
