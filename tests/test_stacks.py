from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from gpu_game_guard import dialogs, runtimes
from gpu_game_guard.config import Config
from gpu_game_guard.model import Launch
from gpu_game_guard.state import State
from gpu_game_guard.model import Target as _Target
from tests.fakes import FakeRuntime, make_launch
from tests.test_guard import GuardCase
from tests.test_runtimes import FakeRunner, NVIDIA_REQUEST, PLAIN, record

IDS = {name: (name[0] * 64) for name in ("a", "b", "c", "d", "e")}


def stack_record(letter, name, base, project=None, service=None, depends=None):
    info = record(IDS[letter], name, f"{name}:1", base)
    labels = {}
    if project:
        labels["com.docker.compose.project"] = project
        labels["com.docker.compose.service"] = service or name
    if depends:
        labels["com.docker.compose.depends_on"] = depends
    info["Config"]["Labels"] = labels
    return info


RECORDS = [
    stack_record("a", "ai-ollama-1", NVIDIA_REQUEST, "ai", "ollama"),
    stack_record("b", "ai-agent-1", PLAIN, "ai", "agent", "ollama:service_started:true"),
    stack_record("c", "ai-ui-1", PLAIN, "ai", "ui", "agent:service_started:true,ollama:service_started:true"),
    stack_record("d", "media-db-1", PLAIN, "media", "db"),
    stack_record("e", "loose", PLAIN),
]


def runtime(records=RECORDS, extra=None):
    answers = {("docker", "ps", "-q"): "\n".join(info["Id"][:12] for info in records),
               ("docker", "inspect", *[info["Id"][:12] for info in records]): json.dumps(records)}
    answers.update(extra or {})
    runner = FakeRunner(answers)
    return runtimes.DockerLikeRuntime("docker", lambda: {}, runner), runner


class CompanionTests(unittest.TestCase):
    def companions(self, config=None):
        rt, _ = runtime()
        gpu_targets = rt.running_gpu_targets()
        return gpu_targets, rt.companions(gpu_targets, config or Config())

    def test_gpu_container_carries_its_project(self):
        gpu_targets, _ = self.companions()
        self.assertEqual([(t.name, t.stack) for t in gpu_targets], [("ai-ollama-1", "ai")])

    def test_other_containers_of_the_project_come_along(self):
        _, found = self.companions()
        self.assertEqual([t.name for t in found], ["ai-agent-1", "ai-ui-1"])
        self.assertTrue(all(t.vram_mib == 0 and t.note and t.stack == "ai" for t in found))

    def test_other_projects_and_loose_containers_stay(self):
        _, found = self.companions()
        self.assertNotIn("media-db-1", [t.name for t in found])
        self.assertNotIn("loose", [t.name for t in found])

    def test_switch_off(self):
        self.assertEqual(self.companions(Config(stop_stacks=False))[1], [])

    def test_solo_stack_pattern(self):
        self.assertEqual(self.companions(Config(solo_stacks=["a*"]))[1], [])
        self.assertEqual(len(self.companions(Config(solo_stacks=["media"]))[1]), 2)

    def test_ignored_member_stays_running(self):
        _, found = self.companions(Config(ignore_containers=["*-ui-*"]))
        self.assertEqual([t.name for t in found], ["ai-agent-1"])

    def test_no_gpu_container_means_no_companions(self):
        rt, _ = runtime(RECORDS[1:])
        self.assertEqual(rt.running_gpu_targets(), [])
        self.assertEqual(rt.companions([], Config()), [])

    def test_cache_is_dropped_when_nothing_runs(self):
        rt, runner = runtime()
        targets = rt.running_gpu_targets()
        runner.answers[("docker", "ps", "-q")] = ""
        rt.running_gpu_targets()
        self.assertEqual(rt.companions(targets, Config()), [])

    def test_running_keys(self):
        rt, _ = runtime(extra={("docker", "ps", "--format", "{{.Names}}"): "ai-ui-1\nloose\n"})
        self.assertEqual(rt.running_keys(), {("container", "docker", "ai-ui-1"), ("container", "docker", "loose")})


class StartOrderTests(unittest.TestCase):
    def test_waves_follow_depends_on(self):
        self.assertEqual(runtimes.start_waves(RECORDS[:3]), [["ai-ollama-1"], ["ai-agent-1"], ["ai-ui-1"]])

    def test_independent_containers_share_a_wave(self):
        self.assertEqual(runtimes.start_waves([RECORDS[3], RECORDS[4]]), [["loose", "media-db-1"]])

    def test_cycle_does_not_loop(self):
        a = stack_record("a", "x-a-1", PLAIN, "x", "a", "b:service_started:true")
        b = stack_record("b", "x-b-1", PLAIN, "x", "b", "a:service_started:true")
        self.assertEqual(runtimes.start_waves([a, b]), [["x-a-1", "x-b-1"]])

    def test_start_runs_dependencies_first(self):
        names = ["ai-ui-1", "ai-ollama-1", "ai-agent-1"]
        order = []
        answers = {("docker", "inspect", *names): json.dumps(RECORDS[:3])}
        for name in names:
            answers[("docker", "start", "--", name)] = lambda args, order=order: order.append(args[-1]) or ""
        rt, _ = runtime(extra=answers)
        refs = [{"kind": "container", "runtime": "docker", "name": name} for name in names]
        self.assertEqual(rt.start(refs), [])
        self.assertEqual(order, ["ai-ollama-1", "ai-agent-1", "ai-ui-1"])

    def test_failed_start_is_reported_and_later_waves_still_run(self):
        names = ["ai-ollama-1", "ai-agent-1"]
        answers = {("docker", "inspect", *names): json.dumps(RECORDS[:2]),
                   ("docker", "start", "--", "ai-ollama-1"): None,
                   ("docker", "start", "--", "ai-agent-1"): ""}
        rt, runner = runtime(extra=answers)
        refs = [{"kind": "container", "runtime": "docker", "name": name} for name in names]
        self.assertEqual(rt.start(refs), [refs[0]])
        self.assertIn(["docker", "start", "--", "ai-agent-1"], runner.calls)

    def test_unreadable_records_fall_back_to_one_group(self):
        names = ["a", "b"]
        answers = {("docker", "inspect", *names): "not json",
                   ("docker", "start", "--", "a"): "", ("docker", "start", "--", "b"): ""}
        rt, _ = runtime(extra=answers)
        refs = [{"kind": "container", "runtime": "docker", "name": name} for name in names]
        self.assertEqual(rt.start(refs), [])


class ConfigTests(unittest.TestCase):
    def test_defaults_and_round_trip(self):
        config = Config.from_json({"solo_stacks": ["media*"], "stop_stacks": True})
        self.assertTrue(config.stops_whole_stack("ai"))
        self.assertFalse(config.stops_whole_stack("media-db"))
        self.assertFalse(config.stops_whole_stack(""))
        self.assertEqual(Config.from_json(config.to_json()).solo_stacks, ["media*"])

    def test_off(self):
        self.assertFalse(Config.from_json({"stop_stacks": False}).stops_whole_stack("ai"))


class DialogTests(unittest.TestCase):
    def test_companion_row_sits_under_its_stack_without_a_memory_figure(self):
        _, found = CompanionTests().companions()
        text = dialogs.launch_message(Launch("steam", (1,), "steam:1", "Game"), found, None)
        self.assertIn("ai (stack · 2 containers)", text)
        self.assertNotIn("of GPU memory", text)
        mixed = dialogs.launch_message(Launch("steam", (1,), "steam:1", "Game"),
                                       CompanionTests().companions()[0] + found, None)
        self.assertIn("because this container has access to the GPU", mixed)


class GroupingTests(unittest.TestCase):
    def targets(self):
        rt, _ = runtime()
        found = rt.running_gpu_targets()
        return found + rt.companions(found, Config())

    def test_gpu_rows_lead_their_stack_and_loose_entries_come_last(self):
        groups = dialogs.group_by_stack([("loose", "", "", True), ("ai-ui-1", "ai", "ui", False),
                                         ("ai-ollama-1", "ai", "ollama", True)])
        self.assertEqual([(stack, [row.name for row in rows]) for stack, rows in groups],
                         [("ai", ["ollama", "ui"]), ("", ["loose"])])

    def test_replicas_keep_their_full_names(self):
        groups = dialogs.group_by_stack([("ai-w-1", "ai", "w", True), ("ai-w-2", "ai", "w", True)])
        self.assertEqual([row.name for row in groups[0][1]], ["ai-w-1", "ai-w-2"])

    def test_no_stack_means_no_groups(self):
        self.assertEqual(dialogs.group_by_stack([("a", "", "", True)]), [])

    def test_launch_message_heads_the_stack_and_marks_the_gpu_container(self):
        launch = Launch("steam", (1,), "steam:1", "Game")
        for markup in ("plain", "pango", "html"):
            with self.subTest(markup):
                text = dialogs.launch_message(launch, self.targets(), None, markup)
                self.assertIn("(stack · 3 containers)", text)
                self.assertIn("ollama (GPU)", text)
                self.assertNotIn("agent (GPU)", text)
                self.assertNotIn("ai-agent-1", text)

    def test_restart_message_is_grouped_from_saved_refs(self):
        refs = [dict(t.ref) for t in self.targets()]
        with tempfile.TemporaryDirectory() as folder:
            state = State(Path(folder) / "state.json")
            state.add(refs, 1.0)
            state.save()
            saved = State(Path(folder) / "state.json").stopped
        text = dialogs.restart_message([r["name"] for r in saved], "plain", None, saved)
        self.assertIn("ai (stack · 3 containers)", text)
        self.assertIn("• ollama (GPU)", text)
        self.assertIn("• agent", text)


class StackRuntime(FakeRuntime):
    """A runtime where `ollama` holds the GPU and `agent` and `ui` share its stack."""

    gpu = ("ollama",)

    def running_gpu_targets(self):
        return [_Target("container", self.name, n, "image:1", None, n, None, "ai") for n in self.running if n in self.gpu]

    def companions(self, targets, config):
        if not targets or not config.stops_whole_stack("ai"):
            return []
        return [_Target("container", self.name, n, "image:1", 0, n, None, "ai", "stops with the ai stack")
                for n in self.running if n not in self.gpu]

    def running_keys(self):
        return {("container", self.name, n) for n in self.running}


class StackFlowTests(GuardCase):
    def stack_env(self, **options):
        env = self.env(**options)
        env.docker = StackRuntime("docker", ("ollama", "agent", "ui"))
        env.runtimes[0] = env.docker
        env.guard = env.make_guard()
        return env

    def run_game(self, env):
        env.trigger.launches = [make_launch(10)]
        env.advance(1)
        env.trigger.launches = [make_launch(11)]
        env.advance(2)
        env.trigger.launches = []
        env.advance(env.config.exit_grace_seconds + 1)

    def test_the_whole_stack_stops_and_starts_again(self):
        env = self.stack_env()
        self.run_game(env)
        self.assertEqual(env.prompter.launch_asked, [["ollama", "agent", "ui"]])
        self.assertEqual(sorted(env.docker.stopped), ["agent", "ollama", "ui"])
        self.assertEqual([sorted(asked) for asked in env.prompter.restart_asked], [["agent", "ollama", "ui"]])
        self.assertEqual(sorted(env.docker.started), ["agent", "ollama", "ui"])
        self.assertEqual(env.state.stopped, [])

    def test_solo_config_stops_only_the_gpu_container(self):
        env = self.stack_env(config=Config(stop_stacks=False))
        self.run_game(env)
        self.assertEqual(env.docker.stopped, ["ollama"])

    def test_a_member_that_stays_up_is_not_recorded_as_stopped(self):
        env = self.stack_env()
        env.docker.refuse_stop = ["agent"]
        env.trigger.launches = [make_launch(10)]
        env.advance(1)
        self.assertEqual([r["name"] for r in env.state.stopped], ["ollama", "ui"])

    def test_nothing_stops_when_only_the_stack_members_run(self):
        env = self.stack_env()
        env.docker.running = ["agent", "ui"]
        env.trigger.launches = [make_launch(10)]
        env.advance(1)
        self.assertEqual((env.prompter.launch_asked, env.docker.stopped), ([], []))


if __name__ == "__main__":
    unittest.main()
