from pathlib import Path
from unittest.mock import Mock

import pytest

from mobdeck.core import Device, Error, Package
from mobdeck.operations.deploy import _install_verified

PHONE = Device("ios", "FIXTURE")
PACKAGE = Package(
    Path("placeholder.ipa"), "ipa", "app.test", version="2.0", build="42", signing_id="X.app.test"
)
ENTRY = {"app_id": "app.test", "version": "2.0", "build": "42", "signing_id": "X.app.test"}


@pytest.mark.parametrize(
    "change", [{"version": "1.0"}, {"build": "41"}, {"app_id": "app.other"}, {"signing_id": "other"}]
)
def test_only_matching_metadata_proves_install(change):
    driver = Mock()
    driver.app.return_value = {**ENTRY, **change}
    with pytest.raises(Error) as err:
        _install_verified(driver, PHONE, PACKAGE)
    assert err.value.code == "INSTALL_UNVERIFIED"
    assert err.value.exit_code == 7
    driver.install.assert_called_once()
    driver.uninstall.assert_not_called()


def test_timeout_queries_device_once_even_if_same_build_was_present():
    driver = Mock()
    driver.install.side_effect = Error("TOOL_TIMEOUT", "time limit reached")
    driver.app.return_value = ENTRY
    with pytest.raises(Error) as err:
        _install_verified(driver, PHONE, PACKAGE)
    assert err.value.code == "INSTALL_UNVERIFIED"
    assert err.value.details["timed_out"]
    driver.app.assert_called_once_with(PHONE, PACKAGE.app_id)
    driver.install.assert_called_once()


def test_bad_build_id_aborts_before_writing():
    driver = Mock()
    with pytest.raises(Error) as err:
        _install_verified(driver, PHONE, Package(Path("invalid.ipa"), "ipa", "org.example"))
    assert err.value.code == "BUILD_MISSING"
    driver.install.assert_not_called()
