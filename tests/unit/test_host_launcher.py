"""Level-1 tests for the fixed host launcher and shell completion."""

import os
from pathlib import Path
import subprocess
import tempfile
import unittest


PROJECT_ROOT = Path(__file__).resolve().parents[2]
LAUNCHER = PROJECT_ROOT / "scripts/pyfinder"
BASH_COMPLETION = PROJECT_ROOT / "scripts/completion/pyfinder.bash"
ZSH_COMPLETION = PROJECT_ROOT / "scripts/completion/_pyfinder"

CONTAINER_NAME = "pyfinder-docker"
IMAGE_NAME = "pyfinder:dev"
DEPLOYMENT_ROOT = PROJECT_ROOT.parent / "pyfinder-deploy"
RUNTIME_ROOT = DEPLOYMENT_ROOT / "runtime"
SERVICE_ROOT = RUNTIME_ROOT / "pyfinder"
CONTAINER_RUNTIME = "/home/sysop/runtime"
REQUIRED_DIRECTORIES = tuple(
    str(SERVICE_ROOT / branch)
    for branch in ("state", "logs", "runs", "playbacks")
)
EXPECTED_MOUNT = "bind|{0}|{1}|true".format(
    RUNTIME_ROOT,
    CONTAINER_RUNTIME,
)
FAKE_DOCKER = r'''#!/bin/bash
set -eu

record_file="${FAKE_RECORD_FILE:?}"
printf 'docker' >> "$record_file"
for argument in "$@"; do
    printf '\t%s' "$argument" >> "$record_file"
done
printf '\n' >> "$record_file"

if [[ "${1:-}" == "container" && "${2:-}" == "ls" ]]; then
    if [[ "${FAKE_CONTAINER_QUERY_FAIL:-0}" == "1" ]]; then
        # Fail silently so that only the launcher's own diagnostic is tested.
        exit 42
    fi
    if [[ "${FAKE_CONTAINER_STATE:-missing}" != "missing" ]]; then
        printf '%s\n' "${FAKE_CONTAINER_LIST_OUTPUT:-pyfinder-docker}"
    fi
    exit 0
fi

if [[ "${1:-}" == "container" && "${2:-}" == "inspect" ]]; then
    if [[ "${FAKE_CONTAINER_STATE:-missing}" == "missing" ]]; then
        exit 1
    fi
    format="${4:-}"
    case "$format" in
        '{{.Id}}')
            printf '%s\n' "${FAKE_CONTAINER_ID:-container-id}"
            ;;
        *'.Config.Image'*)
            if [[ "${FAKE_CONTAINER_STATE}" == "running" ]]; then
                running=true
            else
                running=false
            fi
            printf '%s|%s|%s|%s|%s|%s\n' \
                "${FAKE_CONFIG_IMAGE:-pyfinder:dev}" \
                "${FAKE_CONTAINER_IMAGE_ID:-sha256:current}" \
                "${FAKE_CONFIG_USER:-1000:1000}" \
                "${FAKE_ENTRYPOINT:-[\"/usr/local/bin/pyfinder-entrypoint\"]}" \
                "${FAKE_COMMAND:-[\"continuous\"]}" \
                "$running"
            ;;
        *'.Config.Env'*)
            printf '%s' "${FAKE_SHAKEMAP_ENVIRONMENT:-}"
            ;;
        *'.Mounts'*)
            printf '%s\n' "${FAKE_MOUNTS:-${FAKE_EXPECTED_MOUNT}}"
            ;;
        '{{.State.Running}}')
            if [[ "${FAKE_CONTAINER_STATE}" == "running" ]]; then
                printf 'true\n'
            else
                printf 'false\n'
            fi
            ;;
        *)
            exit 2
            ;;
    esac
    exit 0
fi

if [[ "${1:-}" == "image" && "${2:-}" == "ls" ]]; then
    if [[ "${FAKE_IMAGE_QUERY_FAIL:-0}" == "1" ]]; then
        exit 43
    fi
    if [[ "${FAKE_IMAGE_PRESENT:-1}" != "1" ]]; then
        exit 0
    fi
    printf '%s|%s\n' \
        "${FAKE_IMAGE_REFERENCE:-pyfinder:dev}" \
        "${FAKE_LOCAL_IMAGE_ID:-sha256:current}"
    exit 0
fi

if [[ "${1:-}" == "exec" ]]; then
    exit "${FAKE_DOCKER_EXEC_STATUS:-0}"
fi

exit 0
'''


FAKE_MKDIR = r'''#!/bin/bash
set -eu

record_file="${FAKE_RECORD_FILE:?}"
printf 'mkdir' >> "$record_file"
for argument in "$@"; do
    printf '\t%s' "$argument" >> "$record_file"
done
printf '\n' >> "$record_file"
'''


class HostLauncherTests(unittest.TestCase):
    def setUp(self):
        self.temporary_directory = tempfile.TemporaryDirectory(
            prefix="pyfinder-host-launcher-"
        )
        self.temporary_root = Path(self.temporary_directory.name)
        self.fake_bin = self.temporary_root / "bin"
        self.outside_directory = self.temporary_root / "outside"
        self.record_file = self.temporary_root / "commands.tsv"
        self.fake_bin.mkdir()
        self.outside_directory.mkdir()
        self.write_executable("docker", FAKE_DOCKER)
        self.write_executable("mkdir", FAKE_MKDIR)

        self.environment = {
            key: value for key, value in os.environ.items()
            if not key.startswith("PYFINDER_SHAKEMAP_") and key != "PYFINDER_ALERT_CONFIG"
        }
        self.environment.update(
            {
                "PATH": os.pathsep.join(
                    (str(self.fake_bin), self.environment["PATH"])
                ),
                "FAKE_RECORD_FILE": str(self.record_file),
                "FAKE_CONTAINER_STATE": "missing",
                "FAKE_IMAGE_PRESENT": "1",
                "FAKE_EXPECTED_MOUNT": EXPECTED_MOUNT,
            }
        )

    def test_new_container_forwards_only_explicit_whitelisted_names(self):
        result = self.run_launcher(
            "continuous",
            PYFINDER_SHAKEMAP_ENABLED="true",
            PYFINDER_SHAKEMAP_URL="http://service:8080",
            PYFINDER_SHAKEMAP_SECRET="do-not-forward",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        run = next(row for row in self.records() if row[:2] == ["docker", "run"])
        forwarded = [run[index + 1] for index, value in enumerate(run) if value == "--env"]
        self.assertEqual(forwarded, [
            "PYFINDER_SHAKEMAP_ENABLED", "PYFINDER_SHAKEMAP_URL",
        ])
        self.assertNotIn("http://service:8080", run)
        self.assertNotIn("do-not-forward", run)

    def test_obsolete_profile_override_warns_and_does_not_block_or_forward(self):
        for command in ("continuous", "playback"):
            with self.subTest(command=command):
                self.record_file.unlink(missing_ok=True)
                result = self.run_launcher(
                    command,
                    PYFINDER_SHAKEMAP_CONFIGURATION="private-obsolete-value",
                    FAKE_CONTAINER_STATE="running" if command == "playback" else "missing",
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("PYFINDER_SHAKEMAP_CONFIGURATION", result.stderr)
                self.assertNotIn("private-obsolete-value", result.stdout + result.stderr)
                operation = "run" if command == "continuous" else "exec"
                dispatch = next(row for row in self.records() if row[:2] == ["docker", operation])
                self.assertNotIn("PYFINDER_SHAKEMAP_CONFIGURATION", dispatch)

    def test_retired_override_keeps_help_and_container_management_available(self):
        for command in ("--help", "status", "logs", "stop"):
            with self.subTest(command=command):
                self.record_file.unlink(missing_ok=True)
                result = self.run_launcher(
                    command,
                    PYFINDER_SHAKEMAP_CONFIGURATION="italy",
                    FAKE_CONTAINER_STATE="running",
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                if command == "--help":
                    self.assertIn("continuous", result.stdout)
                    self.assertEqual(self.records(), [])
                elif command in {"logs", "stop"}:
                    self.assertTrue(
                        any(row[:2] == ["docker", command] for row in self.records())
                    )
                else:
                    self.assertIn("pyfinder-docker", result.stdout)

    def test_existing_container_refuses_changed_setting_without_printing_values(self):
        for state in ("running", "stopped"):
            with self.subTest(state=state):
                result = self.run_launcher(
                    "continuous", FAKE_CONTAINER_STATE=state,
                    PYFINDER_SHAKEMAP_URL="http://private-host:8080",
                    FAKE_SHAKEMAP_ENVIRONMENT="PYFINDER_SHAKEMAP_URL=http://other-host:8080",
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("PYFINDER_SHAKEMAP_URL", result.stderr)
                self.assertNotIn("private-host", result.stdout + result.stderr)
                self.assertNotIn("other-host", result.stdout + result.stderr)
                self.assertEqual(self.lifecycle_records(self.records()), [])

    def test_existing_container_preserves_matching_explicit_environment(self):
        result = self.run_launcher(
            "continuous", FAKE_CONTAINER_STATE="running",
            PYFINDER_SHAKEMAP_ENABLED="true",
            FAKE_SHAKEMAP_ENVIRONMENT="PYFINDER_SHAKEMAP_ENABLED=true",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.lifecycle_records(self.records()), [])

    def tearDown(self):
        self.temporary_directory.cleanup()

    def write_executable(self, name, content):
        path = self.fake_bin / name
        path.write_text(content, encoding="utf-8")
        path.chmod(0o755)

    def run_launcher(self, *arguments, **environment_overrides):
        self.record_file.unlink(missing_ok=True)
        environment = self.environment.copy()
        environment.update(environment_overrides)
        return subprocess.run(
            [str(LAUNCHER), *arguments],
            cwd=self.outside_directory,
            env=environment,
            capture_output=True,
            text=True,
            check=False,
        )

    def records(self):
        if not self.record_file.exists():
            return []
        return [
            line.split("\t")
            for line in self.record_file.read_text(encoding="utf-8").splitlines()
        ]

    @staticmethod
    def lifecycle_records(records):
        lifecycle_actions = {
            "build",
            "create",
            "exec",
            "pull",
            "rm",
            "run",
            "start",
            "stop",
        }
        return [
            record
            for record in records
            if record[0] == "docker"
            and len(record) > 1
            and record[1] in lifecycle_actions
        ]

    @staticmethod
    def effect_records(records):
        effect_actions = {
            "build",
            "create",
            "exec",
            "logs",
            "pull",
            "rm",
            "run",
            "start",
            "stop",
        }
        return [
            record
            for record in records
            if record[0] == "docker"
            and len(record) > 1
            and record[1] in effect_actions
        ]

    def assert_no_mutation(self):
        records = self.records()
        self.assertEqual(self.lifecycle_records(records), [])
        self.assertFalse(any(record[0] == "mkdir" for record in records))

    def test_help_uses_no_docker_or_filesystem_command(self):
        for arguments in ((), ("--help",), ("help",)):
            with self.subTest(arguments=arguments):
                result = self.run_launcher(*arguments)
                self.assertEqual(result.returncode, 0, result.stderr)
                for command in ("continuous", "playback", "status", "logs", "stop"):
                    self.assertIn(command, result.stdout)
                self.assertEqual(self.records(), [])

    def test_missing_continuous_creates_fixed_directories_and_one_exact_run(self):
        # The host launcher delegates processing to the container.
        for command in ("python", "python3", "python3.12", "finder_run"):
            self.write_executable(
                command,
                '#!/bin/bash\necho "$0" >> "${FAKE_RECORD_FILE:?}"\nexit 1\n',
            )
        result = self.run_launcher(
            "continuous",
            CONTAINER_NAME="other-container",
            IMAGE_NAME="other:image",
            DEPLOYMENT_ROOT="/tmp/other-deployment",
            PYFINDER_CONTAINER_NAME="another-container",
            PYFINDER_IMAGE="another:image",
            PYFINDER_DEPLOYMENT_ROOT="/tmp/another-deployment",
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        records = self.records()
        self.assertEqual({row[0] for row in records}, {"mkdir", "docker"})
        mkdir_records = [record for record in records if record[0] == "mkdir"]
        self.assertEqual(
            mkdir_records,
            [["mkdir", "-p", *REQUIRED_DIRECTORIES]],
        )
        run_records = self.lifecycle_records(records)
        self.assertEqual(
            run_records,
            [[
                "docker",
                "run",
                "--detach",
                "--pull=never",
                "--name",
                CONTAINER_NAME,
                "--user",
                "1000:1000",
                "--mount",
                "type=bind,source={0},target={1}".format(
                    RUNTIME_ROOT,
                    CONTAINER_RUNTIME,
                ),
                IMAGE_NAME,
                "continuous",
            ]],
        )
        self.assertTrue(
            any(
                "name=^{0}$".format(CONTAINER_NAME) in record
                for record in records
                if record[:3] == ["docker", "container", "ls"]
            )
        )
        flattened = "\n".join("\t".join(record) for record in records)
        for forbidden in (
            "other-container",
            "other:image",
            "/tmp/other-deployment",
            "another-container",
            "another:image",
            "/tmp/another-deployment",
        ):
            self.assertNotIn(forbidden, flattened)

    def test_image_absence_and_docker_access_failure_are_distinct(self):
        missing = self.run_launcher(
            "continuous",
            FAKE_IMAGE_PRESENT="0",
        )

        self.assertNotEqual(missing.returncode, 0)
        self.assertIn(IMAGE_NAME, missing.stderr)
        self.assertEqual(self.records()[-1][:3], ["docker", "image", "ls"])
        self.assert_no_mutation()

        self.record_file.unlink()
        result = self.run_launcher(
            "continuous",
            FAKE_IMAGE_QUERY_FAIL="1",
        )

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("docker", result.stderr.lower())
        self.assertNotEqual(result.stderr.strip(), missing.stderr.strip())
        self.assertEqual(self.records()[-1][:3], ["docker", "image", "ls"])
        self.assert_no_mutation()

    def test_failed_container_query_blocks_every_container_command(self):
        commands = (
            ("continuous",),
            ("playback", "--list"),
            ("status",),
            ("logs",),
            ("stop",),
        )
        for arguments in commands:
            with self.subTest(command=arguments[0]):
                result = self.run_launcher(
                    *arguments,
                    FAKE_CONTAINER_QUERY_FAIL="1",
                    FAKE_CONTAINER_STATE="running",
                )
                self.assertNotEqual(result.returncode, 0)
                # A target name alone does not identify a Docker access failure.
                self.assertIn("docker", result.stderr.replace(CONTAINER_NAME, "").lower())
                self.assertFalse(result.stdout)
                records = self.records()
                self.assertEqual(self.effect_records(records), [])
                self.assertFalse(
                    any(record[0] == "mkdir" for record in records)
                )
                self.assertEqual(
                    [record[:3] for record in records],
                    [["docker", "container", "ls"]],
                )

    def test_running_compatible_continuous_is_preserved(self):
        result = self.run_launcher(
            "continuous",
            FAKE_CONTAINER_STATE="running",
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(CONTAINER_NAME, result.stdout)
        self.assertIn(["docker", "container", "inspect"], [row[:3] for row in self.records()])
        self.assert_no_mutation()

    def test_stopped_compatible_continuous_creates_directories_then_only_starts(self):
        result = self.run_launcher(
            "continuous",
            FAKE_CONTAINER_STATE="stopped",
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        records = self.records()
        self.assertEqual(
            [record for record in records if record[0] == "mkdir"],
            [["mkdir", "-p", *REQUIRED_DIRECTORIES]],
        )
        self.assertEqual(
            self.lifecycle_records(records),
            [["docker", "start", CONTAINER_NAME]],
        )

    def test_all_required_incompatibilities_block_continuous(self):
        # Each rejected setting should identify the affected container and
        # the conflicting value, without prescribing how the message is phrased.
        cases = (
            ("FAKE_CONFIG_IMAGE", "other:dev", "other:dev"),
            ("FAKE_CONTAINER_IMAGE_ID", "sha256:stale", "sha256:stale"),
            ("FAKE_CONFIG_USER", "0:0", "0:0"),
            ("FAKE_ENTRYPOINT", '["other"]', "other"),
            ("FAKE_COMMAND", '["playback"]', "playback"),
            ("FAKE_MOUNTS", f"volume|{RUNTIME_ROOT}|{CONTAINER_RUNTIME}|true", "volume"),
            ("FAKE_MOUNTS", f"bind|/wrong/runtime|{CONTAINER_RUNTIME}|true", "/wrong/runtime"),
            ("FAKE_MOUNTS", f"bind|{RUNTIME_ROOT}|/wrong/runtime|true", "/wrong/runtime"),
            ("FAKE_MOUNTS", f"bind|{RUNTIME_ROOT}|{CONTAINER_RUNTIME}|false", CONTAINER_RUNTIME),
            ("FAKE_MOUNTS", EXPECTED_MOUNT + " extra-mount", "extra-mount"),
        )
        for setting, value, conflict in cases:
            with self.subTest(setting=setting, value=value):
                result = self.run_launcher(
                    "continuous", FAKE_CONTAINER_STATE="running", **{setting: value}
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(CONTAINER_NAME, result.stderr)
                self.assertIn(conflict, result.stderr)
                self.assert_no_mutation()

    def test_arguments_cannot_override_fixed_host_identity_or_paths(self):
        continuous = self.run_launcher(
            "continuous",
            "--container",
            "other-container",
        )
        self.assertNotEqual(continuous.returncode, 0)
        self.assertEqual(self.records(), [])

        playback = self.run_launcher(
            "playback",
            "--container",
            "other-container",
            "--image",
            "other:image",
            FAKE_CONTAINER_STATE="running",
        )
        self.assertEqual(playback.returncode, 0, playback.stderr)
        exec_record = self.lifecycle_records(self.records())[-1]
        self.assertEqual(exec_record[2], CONTAINER_NAME)
        self.assertEqual(
            exec_record[3:],
            [
                "pyfinder",
                "playback",
                "--container",
                "other-container",
                "--image",
                "other:image",
            ],
        )

    def test_playback_forwards_arguments_through_one_exec(self):
        cases = (
            (
                "playback",
                ("--event-ids", "event-one", "event-two", "--list"),
            ),
            (
                "playback",
                ("--event-ids", "event-three", "--full-schedule", "--fast", "--verbosity", "DEBUG"),
            ),
        )
        for workflow, forwarded in cases:
            with self.subTest(workflow=workflow):
                result = self.run_launcher(
                    workflow,
                    *forwarded,
                    FAKE_CONTAINER_STATE="running",
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(
                    self.lifecycle_records(self.records()),
                    [[
                        "docker",
                        "exec",
                        CONTAINER_NAME,
                        "pyfinder",
                        workflow,
                        *forwarded,
                    ]],
                )
                self.assertFalse(
                    any(record[0] == "mkdir" for record in self.records())
                )

    def test_retired_on_demand_is_rejected_without_docker_access(self):
        result = self.run_launcher("on-demand", "--event-id", "event-one")
        self.assertEqual(result.returncode, 2)
        self.assertIn("on-demand", result.stderr)
        self.assertEqual(self.records(), [])

    def test_playback_forwards_only_explicit_allowed_environment_names(self):
        result = self.run_launcher(
            "playback", "--event-ids", "event-one",
            FAKE_CONTAINER_STATE="running",
            PYFINDER_SHAKEMAP_ENABLED="true",
            PYFINDER_SHAKEMAP_URL="http://service:8080",
            PYFINDER_ALERT_CONFIG="",
            PYFINDER_SHAKEMAP_SECRET="never-forward-this-value",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.lifecycle_records(self.records()), [[
            "docker", "exec",
            "--env", "PYFINDER_SHAKEMAP_ENABLED",
            "--env", "PYFINDER_SHAKEMAP_URL",
            "--env", "PYFINDER_ALERT_CONFIG",
            CONTAINER_NAME, "pyfinder", "playback", "--event-ids", "event-one",
        ]])
        self.assertNotIn("never-forward-this-value", str(self.records()))

    def test_playback_preserves_exact_docker_exec_failure_status(self):
        result = self.run_launcher(
            "playback",
            "--event-ids",
            "event-failure",
            "--verbosity",
            "DEBUG",
            FAKE_CONTAINER_STATE="running",
            FAKE_DOCKER_EXEC_STATUS="37",
        )

        self.assertEqual(result.returncode, 37)
        self.assertEqual(
            self.lifecycle_records(self.records()),
            [[
                "docker",
                "exec",
                CONTAINER_NAME,
                "pyfinder",
                "playback",
                "--event-ids",
                "event-failure",
                "--verbosity",
                "DEBUG",
            ]],
        )

    def test_additional_processes_reject_all_unusable_container_states(self):
        cases = (
            ("missing", {}),
            ("stopped", {"FAKE_CONTAINER_STATE": "stopped"}),
            (
                "stale",
                {
                    "FAKE_CONTAINER_STATE": "running",
                    "FAKE_CONTAINER_IMAGE_ID": "sha256:stale",
                },
            ),
            (
                "incompatible",
                {
                    "FAKE_CONTAINER_STATE": "running",
                    "FAKE_CONFIG_USER": "0:0",
                },
            ),
        )
        for workflow in ("playback",):
            for label, overrides in cases:
                with self.subTest(workflow=workflow, state=label):
                    result = self.run_launcher(
                        workflow,
                        "--event-ids",
                        "event-one",
                        **overrides,
                    )
                    self.assertNotEqual(result.returncode, 0)
                    self.assert_no_mutation()

    def test_status_is_read_only_for_absent_stopped_and_running_states(self):
        for state, expected in (
            ("missing", "absent"),
            ("stopped", "stopped"),
            ("running", "running"),
        ):
            with self.subTest(state=state):
                result = self.run_launcher(
                    "status",
                    FAKE_CONTAINER_STATE=state,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn(CONTAINER_NAME, result.stdout)
                self.assertIn(expected, result.stdout.lower())
                self.assertFalse(result.stderr)
                self.assert_no_mutation()
                query_record = self.records()[0]
                self.assertEqual(query_record[:3], ["docker", "container", "ls"])
                self.assertIn(
                    "name=^{0}$".format(CONTAINER_NAME),
                    query_record,
                )

    def test_logs_and_stop_target_only_the_canonical_container(self):
        logs_result = self.run_launcher(
            "logs",
            FAKE_CONTAINER_STATE="running",
        )
        self.assertEqual(logs_result.returncode, 0, logs_result.stderr)
        self.assertEqual(
            self.lifecycle_records(self.records()),
            [],
        )
        self.assertEqual(self.records()[-1], ["docker", "logs", CONTAINER_NAME])

        stop_result = self.run_launcher(
            "stop",
            FAKE_CONTAINER_STATE="running",
        )
        self.assertEqual(stop_result.returncode, 0, stop_result.stderr)
        self.assertEqual(
            self.lifecycle_records(self.records()),
            [["docker", "stop", CONTAINER_NAME]],
        )
        self.assertFalse(any("rm" in record for record in self.records()))

    def test_missing_logs_and_stop_are_clear_and_non_destructive(self):
        for command in ("logs", "stop"):
            with self.subTest(command=command):
                result = self.run_launcher(command)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(CONTAINER_NAME, result.stderr)
                self.assertEqual(self.effect_records(self.records()), [])
                self.assert_no_mutation()

    def test_relocated_checkout_with_spaces_and_symlinks_keeps_sibling_runtime(self):
        workspace = self.temporary_root.resolve() / "relocated checkout with spaces"
        launcher = workspace / "pyfinder/scripts/pyfinder"
        launcher.parent.mkdir(parents=True)
        launcher.write_text(LAUNCHER.read_text(encoding="utf-8"), encoding="utf-8")
        launcher.chmod(0o755)
        expected_runtime = workspace / "pyfinder-deploy/runtime"

        # Exercise a relative symlink followed by an absolute symlink, as well
        # as direct and PATH invocation from an unrelated working directory.
        entrypoints = self.temporary_root.resolve() / "entry points"
        entrypoints.mkdir()
        relative_link = entrypoints / "relative launcher"
        relative_link.symlink_to(os.path.relpath(launcher, entrypoints))
        command_link = entrypoints / "pyfinder"
        command_link.symlink_to(relative_link)
        environment = self.environment | {
            "PATH": str(entrypoints) + os.pathsep + self.environment["PATH"],
            "DEPLOYMENT_ROOT": str(workspace / "must-not-select-this"),
        }
        for command in (str(launcher), str(relative_link), str(command_link), "pyfinder"):
            with self.subTest(command=command):
                self.record_file.unlink(missing_ok=True)
                result = subprocess.run(
                    [command, "continuous"], cwd=self.outside_directory,
                    env=environment, capture_output=True, text=True, check=False,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                runs = [row for row in self.records() if row[:2] == ["docker", "run"]]
                self.assertEqual(len(runs), 1)
                self.assertIn(
                    "type=bind,source=" + str(expected_runtime) + ",target=/home/sysop/runtime",
                    runs[0],
                )
                self.assertFalse(expected_runtime.exists(), "fake mkdir must leave runtime untouched")
                self.assertNotIn("must-not-select-this", " ".join(runs[0]))

    def test_launcher_and_completion_files_pass_shell_syntax_checks(self):
        commands = (
            ("/bin/bash", "-n", str(LAUNCHER)),
            ("/bin/bash", "-n", str(BASH_COMPLETION)),
            ("/bin/zsh", "-n", str(LAUNCHER)),
            ("/bin/zsh", "-n", str(ZSH_COMPLETION)),
        )
        for command in commands:
            with self.subTest(command=command):
                result = subprocess.run(
                    command,
                    cwd=self.outside_directory,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(result.returncode, 0, result.stderr)

    def test_bash_completion_loads_and_exposes_commands_and_options(self):
        script = r'''
source "$1"
COMP_WORDS=(pyfinder "")
COMP_CWORD=1
_pyfinder_completion
printf '%s\n' "${COMPREPLY[@]}"
COMP_WORDS=(pyfinder playback "")
COMP_CWORD=2
_pyfinder_completion
printf '%s\n' "${COMPREPLY[@]}"
COMP_WORDS=(pyfinder playback --verbosity "")
COMP_CWORD=3
_pyfinder_completion
printf '%s\n' "${COMPREPLY[@]}"
'''
        result = subprocess.run(
            ["/bin/bash", "-c", script, "bash", str(BASH_COMPLETION)],
            cwd=self.outside_directory,
            env=self.environment,
            capture_output=True,
            text=True,
            check=False,
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        candidates = set(result.stdout.splitlines())
        self.assertTrue(
            {
                "continuous",
                "playback",
                "status",
                "logs",
                "stop",
                "help",
                "--help",
                "--event-ids",
                "--list",
                "--full-schedule",
                "--fast",
                "--verbosity",
                "DEBUG",
                "INFO",
                "WARNING",
                "ERROR",
                "CRITICAL",
            }.issubset(candidates)
        )
        self.assertTrue({"on-demand", "--event-id", "--test"}.isdisjoint(candidates))
        self.assertEqual(self.records(), [])

    def test_zsh_completion_loads_and_exposes_commands_and_options(self):
        script = r'''
compdef() { :; }
compadd() {
    local item
    for item in "$@"; do
        [[ "$item" == "--" ]] || print -r -- "$item"
    done
}
source "$1"
words=(pyfinder "")
CURRENT=2
_pyfinder
words=(pyfinder playback "")
CURRENT=3
_pyfinder
words=(pyfinder playback --verbosity "")
CURRENT=4
_pyfinder
'''
        result = subprocess.run(
            ["/bin/zsh", "-c", script, "zsh", str(ZSH_COMPLETION)],
            cwd=self.outside_directory,
            env=self.environment,
            capture_output=True,
            text=True,
            check=False,
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        candidates = set(result.stdout.splitlines())
        self.assertTrue(
            {
                "continuous",
                "playback",
                "status",
                "logs",
                "stop",
                "help",
                "--help",
                "--event-ids",
                "--list",
                "--full-schedule",
                "--fast",
                "--verbosity",
                "DEBUG",
                "INFO",
                "WARNING",
                "ERROR",
                "CRITICAL",
            }.issubset(candidates)
        )
        self.assertTrue({"on-demand", "--event-id", "--test"}.isdisjoint(candidates))
        self.assertEqual(self.records(), [])


if __name__ == "__main__":
    unittest.main()
