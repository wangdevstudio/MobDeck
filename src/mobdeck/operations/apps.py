"""Application lifecycle actions shared by interactive and machine clients."""

from mobdeck.core import Device, Driver, Error
from mobdeck.runtime import device_lock

from .devices import invalid


def query(driver: Driver, device: Device, app_id: str | None):
    if not app_id:
        return {"apps": driver.apps(device)}
    item = driver.app(device, app_id)
    if item is None:
        raise Error("APP_NOT_FOUND", f"未找到 {app_id}", stage="query")
    return {"apps": [item]}


def manage(
    driver: Driver,
    device: Device,
    action: str,
    app_id: str,
    *,
    confirmed=False,
    component=None,
    module=None,
):
    with device_lock(device.id):
        if action == "uninstall":
            if not confirmed:
                raise invalid("卸载需要明确确认。", "CONFIRMATION_REQUIRED")
            if not driver.app(device, app_id):
                raise Error("APP_NOT_FOUND", f"未找到 {app_id}", stage="preflight")
            driver.uninstall(device, app_id)
            if driver.app(device, app_id) is not None:
                raise Error("UNINSTALL_UNVERIFIED", "设备仍报告应用存在。", stage="verify", exit_code=7)
        elif action == "launch":
            driver.launch(device, app_id, component)
        elif action == "stop":
            driver.stop(device, app_id)
        elif action == "ability" and device.platform == "harmony":
            driver.launch_ability(device, app_id, component, module)
        else:
            raise invalid("未识别的应用操作。")
    return {"app_id": app_id, "completed": True}
