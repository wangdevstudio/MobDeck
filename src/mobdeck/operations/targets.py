"""Execute a use case against a fixed list of devices, retaining partial batch evidence."""

from collections.abc import Callable
from dataclasses import dataclass, field

from mobdeck.core import Device, Driver, Error

from . import devices


@dataclass
class Outcome:
    operation: str
    target: str | None = None
    data: dict | None = None
    artifacts: list = field(default_factory=list)
    warnings: list = field(default_factory=list)
    error: dict | None = None

    def payload(self):
        status = "error" if self.error else "partial" if self.warnings else "ok"
        return {"schema_version": 1, "status": status, **vars(self)}


def execute(result: Outcome, targets: list[Device], operation: Callable[[Driver, Device], dict]):
    if len(targets) == 1:
        target = targets[0]
        result.target = target.id
        result.data = operation(devices.FACTORIES[target.platform](), target)
        return
    result.data = {"results": []}
    for i, target in enumerate(targets):
        try:
            data = operation(devices.FACTORIES[target.platform](), target)
        except (Error, OSError) as exc:
            raise Error(
                "BATCH_STOPPED",
                f"{target.id} 执行失败，已停止后续操作。",
                stage="batch",
                exit_code=getattr(exc, "exit_code", 6),
                failed_target=target.id,
                pending=[d.id for d in targets[i + 1 :]],
                cause=exc.as_dict() if isinstance(exc, Error) else {"message": str(exc)},
            ) from exc
        result.data["results"].append({"target": target.id, "data": data})
