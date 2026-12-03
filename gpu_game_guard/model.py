"""Types shared between the modules. Every module depends on this one and on nothing else of its siblings'
internals, which is what lets them be built and tested separately."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Protocol, Sequence, Tuple

# A reference to something the guard stopped, as stored in the state file and handed back to start it again.
# Required keys: kind ("container", "service", "command" or "process"), runtime (the provider's name) and name.
# Optional keys a provider may need to start the target again: "scope" (str), "unit" (str), "id" (str),
# "cmdline" (list of str) and "cwd" (str). Stack members also carry "stack", "service" and "role" ("gpu" or
# "member"), which only affect how they are listed.
Ref = Dict[str, Any]  # {"kind": "container", "runtime": "docker", "name": "ollama"}


@dataclass(frozen=True)
class Target:
    """Something that can be stopped before a game and started again after it."""

    kind: str  # "container", "service", "command" or "process"
    runtime: str  # the provider's name: "docker", "podman", "service", "command" or "process"
    name: str  # what the provider calls it (for configured targets, their label or unit)
    image: str = ""
    vram_mib: Optional[int] = None  # GPU memory its processes hold; 0 when measured and none is held; None when it could not be measured
    ref_id: str = ""  # the runtime's full id, used to match processes to it; never stored
    extra: Optional[Dict[str, Any]] = None  # provider data copied into the ref (see Ref), for example a process's cmdline
    stack: str = ""  # the compose project the container belongs to, empty for anything else
    note: str = ""  # what to show in place of the GPU memory line: a companion has no GPU access of its own
    service: str = ""  # the compose service name, the short name of a stack member

    @property
    def ref(self) -> Ref:
        ref: Ref = {"kind": self.kind, "runtime": self.runtime, "name": self.name}
        if self.stack:  # kept so that the restart question can be grouped the same way as the launch question
            ref.update(stack=self.stack, service=self.service, role="member" if self.note else "gpu")
        if self.extra:
            ref.update(self.extra)
        return ref


@dataclass(frozen=True)
class Launch:
    """One game launch seen by a trigger."""

    trigger: str  # name of the trigger that saw it, for example "steam"
    key: Tuple[Any, ...]  # identity of the launch, hashable and stable while its process lives
    game_id: str  # "<trigger>:<id>", for example "steam:730"; the key of per-game rules
    title: str  # what dialogs call the game
    payload: Any = None  # trigger-private data


class Trigger(Protocol):
    name: str

    def scan(self) -> List[Launch]:
        """Launches whose processes exist right now."""

    def end(self, launch: Launch) -> None:
        """End a launch that has only just begun, including everything it started."""

    def relaunch(self, launch: Launch) -> None:
        """Start the same game again."""


class Runtime(Protocol):
    """A provider of stoppable targets. Besides the methods below, a provider may define two optional hooks; the
    guard looks them up with `getattr`, so a provider without them works unchanged:

    - `adopt(refs: List[Ref]) -> None`, called once when the guard starts, with the refs loaded from the state
      file that belong to this provider (not called when there are none).
    - `companions(targets: List[Target], config) -> List[Target]`, called with the GPU targets that survived the
      ignore list; returns further targets that have to stop with them, such as the other containers of a compose
      stack. Their `note` says why, and `vram_mib` is 0.
    - `running_keys() -> Set[tuple]`, the `ref_key` of every target of this provider that is running, GPU or not;
      the guard uses it to see which companions are still up after a stop.
    - `release(refs: List[Ref]) -> None`, called when the guard drops stopped refs of this provider without
      starting them: after_game "leave", the user answering that they stay stopped, the no-game timeout with
      "leave", and `gpu-game-guard state clear`.

    Failures in either hook are logged and ignored."""

    name: str

    def installed(self) -> bool:
        """True when this runtime's command exists on PATH, whether or not its daemon is running."""

    def available(self) -> bool:
        """True when this runtime's command exists and answers."""

    def running_gpu_targets(self) -> List[Target]:
        """Running containers that have access to a GPU, with `vram_mib` filled in where it can be measured."""

    def stop(self, refs: Sequence[Ref]) -> None:
        """Stop the referenced targets (in parallel). Failures are logged, not raised."""

    def start(self, refs: Sequence[Ref]) -> Optional[List[Ref]]:
        """Start the referenced targets. Failures are logged, not raised. Returns the refs that could NOT be
        started; an empty list or None means none failed. The guard keeps the returned refs and asks again later."""


class Prompter(Protocol):
    name: str
    can_ask: bool  # False when the backend cannot present a choice; the guard then never ends a launch

    def available(self) -> bool:
        """True when this dialog backend can be used on this system."""

    def launch(self, launch: Launch, targets: List[Target], totals: Optional[Tuple[int, int]]) -> str:
        """Ask what to do about a launch. Returns "stop", "anyway" or "cancel". `totals` is (used, total) MiB."""

    def restart(self, refs: List[Ref]) -> Optional[bool]:
        """Ask whether to start what was stopped. True to start, False to leave stopped, None when no dialog could be shown."""

    def notify(self, title: str, body: str) -> None:
        """Show a passive notification; never raises."""

    def consume_remember(self) -> Optional[str]:
        """Optional. After `launch`, the per-game action the user asked to remember ("stop" or "ignore") or None;
        reading it clears it. Backends without a remember control return None."""
