import pytest

from agentbus.hub.models import is_valid_name


@pytest.mark.parametrize("name", ["default", "a", "reviewer1", "my-project_2", "0abc", "a" * 64])
def test_valid_names(name):
    assert is_valid_name(name)


@pytest.mark.parametrize("name", ["", "-a", "_a", "Upper", "has space", "a" * 65, "a.b", "é"])
def test_invalid_names(name):
    assert not is_valid_name(name)
