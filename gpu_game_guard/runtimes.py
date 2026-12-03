"""Docker and Podman as Runtime implementations."""
from __future__ import annotations

import json
import shutil
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from . import gpu, util
from .commands import CommandRuntime
from .model import Ref, Runtime, Target
from .processes import ProcessRuntime
from .services import ServiceRuntime

CHANGE_TIMEOUT = 120.0  # stopping a container waits for its own grace period first
KNOWN = ("docker", "podman")
PROJECT_LABELS = ("com.docker.compose.project", "io.podman.compose.project")
SERVICE_LABEL = "com.docker.compose.service"
DEPENDS_LABEL = "com.docker.compose.depends_on"  # "db:service_healthy:false,cache:service_started:true"
HOST = ("service", "command", "process")  # providers of configured host targets; they need the live config


def _has_gpu_name(value: Any) -> bool:
    return isinstance(value, str) and "gpu" in value.lower()


def _device_is_gpu(device: Any) -> bool:
    path = device.get("PathOnHost") if isinstance(device, dict) else device
    if not isinstance(path, str):
        return False
    return (path.startswith("/dev/nvidia") or path == "/dev/kfd" or path.rstrip("/") == "/dev/dri"
            or path.startswith("/dev/dri/") or _has_gpu_name(path))


def _items(value: Any) -> list:
    """The value when it is a list, otherwise an empty list, so malformed records iterate safely."""
    return value if isinstance(value, list) else []


def _request_is_gpu(request: Any) -> bool:
    if not isinstance(request, dict):
        return False
    for capability in _items(request.get("Capabilities")):
        if isinstance(capability, (list, tuple)) and "gpu" in capability:
            return True
    if str(request.get("Driver") or "").lower() == "cdi":
        return any(_has_gpu_name(device) for device in _items(request.get("DeviceIDs")))
    return False


def _annotations_are_gpu(annotations: Any) -> bool:
    if not isinstance(annotations, dict):
        return False
    return any(isinstance(key, str) and key.startswith("cdi.k8s.io/") and _has_gpu_name(value)
               for key, value in annotations.items())


def _hides_nvidia_devices(config: dict) -> bool:
    """True when the environment sets NVIDIA_VISIBLE_DEVICES to void or none."""
    for entry in _items(config.get("Env")):
        if isinstance(entry, str):
            name, _, value = entry.partition("=")
            if name == "NVIDIA_VISIBLE_DEVICES" and value.strip().lower() in ("void", "none"):
                return True
    return False


def is_gpu_container(info: dict) -> bool:
    """True when a single `inspect` record shows the container was given access to a GPU.

    Privileged containers see every device without naming any, so they are not detected. A container that
    only maps /dev/dri, for example for video decoding, is detected too: render nodes cannot be told apart
    from compute access, and such containers are excluded through `ignore_containers`. The nvidia runtime
    does not count when the environment hides every device, which matters when it is the daemon default.
    Malformed records are never detected.
    """
    if not isinstance(info, dict):
        return False
    host = info.get("HostConfig") or {}
    config = info.get("Config") or {}
    if not isinstance(host, dict) or not isinstance(config, dict):
        return False
    if any(_request_is_gpu(request) for request in _items(host.get("DeviceRequests"))):
        return True
    if host.get("Runtime") == "nvidia" and not _hides_nvidia_devices(config):
        return True
    if any(_device_is_gpu(device) for device in _items(host.get("Devices"))):
        return True
    return _annotations_are_gpu(config.get("Annotations")) or _annotations_are_gpu(host.get("Annotations"))


def _labels(info: Any) -> dict:
    config = info.get("Config") if isinstance(info, dict) else None
    labels = config.get("Labels") if isinstance(config, dict) else None
    return labels if isinstance(labels, dict) else {}


def compose_project(info: Any) -> str:
    """The compose project a container belongs to, or an empty string."""
    labels = _labels(info)
    for key in PROJECT_LABELS:
        value = labels.get(key)
        if isinstance(value, str) and value:
            return value
    return ""


def compose_service(info: Any) -> str:
    """The compose service a container runs, or an empty string."""
    value = _labels(info).get(SERVICE_LABEL)
    return value if isinstance(value, str) else ""


def start_waves(infos: Sequence[Any]) -> List[List[str]]:
    """The names of the `inspect` records `infos` grouped so that every container comes after those it depends on
    (compose's `depends_on`). Containers without that information form the first group; a dependency cycle ends in
    one last group instead of an error."""
    nodes: Dict[str, Tuple[str, str, set]] = {}  # name -> (project, service, services it depends on)
    for info in infos:
        name = str(info.get("Name") or "").lstrip("/") if isinstance(info, dict) else ""
        if not name:
            continue
        labels = _labels(info)
        depends = labels.get(DEPENDS_LABEL)
        needs = {part.split(":")[0] for part in depends.split(",") if part} if isinstance(depends, str) else set()
        nodes[name] = (compose_project(info), str(labels.get(SERVICE_LABEL) or ""), needs)
    placed: set = set()
    waves: List[List[str]] = []
    remaining = dict(nodes)
    while remaining:
        waiting = {(project, service) for name, (project, service, _needs) in remaining.items() if service}
        wave = sorted(name for name, (project, _service, needs) in remaining.items()
                      if not any((project, need) in waiting for need in needs))
        if not wave:  # a cycle
            wave = sorted(remaining)
        waves.append(wave)
        placed.update(wave)
        for name in wave:
            del remaining[name]
    return waves


class DockerLikeRuntime:
    """A container runtime whose command line matches Docker's, parametrised by the command name."""

    def __init__(self, command: str, vram: Callable[[], Optional[Dict[str, int]]] = gpu.vram_by_container,
                 run: Optional[gpu.Runner] = None):
        self.name = command
        self.command = command
        self._vram = vram
        self._run = run or gpu.run_command
        self._stacks: Dict[str, List[Target]] = {}  # compose project -> its running containers, from the latest scan

    def installed(self) -> bool:
        """True when the command exists on PATH, whether or not its daemon is running."""
        return shutil.which(self.command) is not None

    def available(self) -> bool:
        """True when the command exists and its daemon answers."""
        return self._run([self.command, "version"]) is not None

    def _names(self, refs: Sequence[Ref]) -> List[Tuple[Ref, Optional[str]]]:
        """(ref, container name) for each ref of this runtime; the name is None for one that cannot be used."""
        found: List[Tuple[Ref, Optional[str]]] = []
        for ref in refs:
            if not isinstance(ref, dict) or ref.get("kind") != "container" or ref.get("runtime") != self.name:
                continue
            name = ref.get("name")
            if not isinstance(name, str) or not name:
                found.append((ref, None))
            elif name.startswith("-"):  # a leading dash would be read as an option
                util.log(f"{self.command}: skipping container name '{name}'")
                found.append((ref, None))
            else:
                found.append((ref, name))
        return found

    def _change(self, verb: str, name: str) -> bool:
        """Run `stop` or `start` for one container; True when the command succeeded. A failure is logged and never
        raised."""
        try:
            return self._run([self.command, verb, "--", name], timeout=CHANGE_TIMEOUT) is not None
        except Exception as exc:
            util.log(f"{self.command} {verb}: {exc}")
            return False

    def running_gpu_targets(self) -> List[Target]:
        self._stacks = {}
        out = self._run([self.command, "ps", "-q"])
        ids = out.split() if out else []
        if not ids:
            return []
        # An id that vanished since `ps` makes inspect exit non-zero while still printing the other records.
        out = self._run([self.command, "inspect", *ids], keep_output=True)
        if not out:
            return []
        try:
            records = json.loads(out)
        except ValueError as exc:
            util.log(f"{self.command} inspect: unreadable output ({exc})")
            return []
        self._remember_stacks(records)
        found = [info for info in records if is_gpu_container(info)] if isinstance(records, list) else []
        if not found:
            return []
        try:
            vram = self._vram()
        except Exception as exc:  # a measuring failure must not hide the containers
            util.log(f"GPU memory lookup failed ({exc})")
            vram = None
        targets = []
        for info in found:
            name = str(info.get("Name") or "").lstrip("/")
            if not name:
                continue
            ref_id = str(info.get("Id") or "")
            config = info.get("Config")
            image = config.get("Image", "") if isinstance(config, dict) else ""
            if vram is None:
                measured = None
            else:  # a source that could not see every process cannot say that a missing container holds none
                measured = vram.get(ref_id, 0 if getattr(vram, "authoritative", True) else None)
                if ref_id in getattr(vram, "unknown", ()):  # a process of it holds memory that was not reported
                    measured = None
            targets.append(Target("container", self.name, name, str(image), measured, ref_id, None,
                                  compose_project(info), service=compose_service(info)))
        return sorted(targets, key=lambda target: target.name)

    def _remember_stacks(self, records: Any) -> None:
        stacks: Dict[str, List[Target]] = {}
        for info in records if isinstance(records, list) else []:
            project = compose_project(info)
            name = str(info.get("Name") or "").lstrip("/") if isinstance(info, dict) else ""
            if not project or not name:
                continue
            config = info.get("Config")
            image = config.get("Image", "") if isinstance(config, dict) else ""
            stacks.setdefault(project, []).append(
                Target("container", self.name, name, str(image), 0, str(info.get("Id") or ""), None, project,
                       f"stops with the {project} stack", compose_service(info)))
        self._stacks = stacks

    def companions(self, targets: Sequence[Target], config: Any) -> List[Target]:
        """The other running containers of the compose projects of the GPU `targets`, from the latest
        `running_gpu_targets`. Projects the config keeps whole-stack stops off for, and containers it ignores, add
        nothing."""
        chosen = {t.name for t in targets}
        found: Dict[str, Target] = {}
        for target in targets:
            project = target.stack
            if (target.runtime != self.name or not project
                    or not getattr(config, "stops_whole_stack", lambda _project: False)(project)):
                continue
            for member in self._stacks.get(project, []):
                if member.name in chosen or member.name in found:
                    continue
                if getattr(config, "is_ignored", lambda _name: False)(member.name):
                    continue
                found[member.name] = member
        return sorted(found.values(), key=lambda t: (t.stack, t.name))

    def running_keys(self) -> set:
        """The `ref_key` of every running container, GPU or not."""
        out = self._run([self.command, "ps", "--format", "{{.Names}}"])
        return {("container", self.name, name) for name in (out.split() if out else [])}

    def _waves(self, names: List[str]) -> List[List[str]]:
        """`names` in start order (see `start_waves`); one group when their records cannot be read."""
        if len(names) < 2:
            return [names]
        out = self._run([self.command, "inspect", *names], keep_output=True)
        try:
            records = json.loads(out) if out else None
        except ValueError:
            records = None
        waves = start_waves(records) if isinstance(records, list) else []
        unknown = [name for name in names if not any(name in wave for wave in waves)]
        return ([unknown] if unknown else []) + waves if waves else [names]

    def stop(self, refs: Sequence[Ref]) -> None:
        names = [name for _, name in self._names(refs) if name is not None]
        if not names:
            return
        with ThreadPoolExecutor(max_workers=len(names)) as pool:
            list(pool.map(lambda name: self._change("stop", name), names))

    def start(self, refs: Sequence[Ref]) -> Optional[List[Ref]]:
        """Start the containers; returns the refs that could not be started."""
        pairs = self._names(refs)
        failed = {id(ref) for ref, name in pairs if name is None}
        usable = {name: ref for ref, name in pairs if name is not None}
        for wave in self._waves(list(usable)):
            wave = [name for name in wave if name in usable]
            if not wave:
                continue
            with ThreadPoolExecutor(max_workers=len(wave)) as pool:
                results = list(pool.map(lambda name: self._change("start", name), wave))
            failed.update(id(usable[name]) for name, ok in zip(wave, results) if not ok)
        return [ref for ref, _name in pairs if id(ref) in failed]


def build(names: Sequence[str], get_config: Optional[Callable[[], Any]] = None) -> List[Runtime]:
    """The runtimes named, in order. The host providers (`service`, `command`, `process`) read the live
    config through `get_config` and are skipped, with one log line, when it is not given."""
    host = {"service": ServiceRuntime, "command": CommandRuntime, "process": ProcessRuntime}
    runtimes: List[Runtime] = []
    for name in names:
        if name in KNOWN:
            runtimes.append(DockerLikeRuntime(name))
        elif name in HOST:
            if get_config is None:
                gpu.log_once(f"runtime {name}", f"runtime '{name}' needs the configuration and was skipped")
            else:
                runtimes.append(host[name](get_config))
        else:
            util.log(f"unknown runtime '{name}' skipped")
    return runtimes
