"""What the self-hosted scripts do around Terraform.

The rules about the settings themselves are tested in Terraform, by `run.sh
validate`. Here `terraform` and `docker` are stand-ins that only record what
they were asked, so nothing is started and neither has to be installed.
"""

import json
import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

INFRA = Path(__file__).resolve().parent.parent / "infra"
SELFHOSTED = INFRA / "selfhosted"
PRIVATE = ("settings.tfvars", "*.tfstate*", ".terraform")

# FAKE_EVAL holds the answers `terraform console` gives, one "question=answer"
# to a line.
FAKE_TERRAFORM = r'''#!/usr/bin/env bash
echo "terraform $*" >> "$CALLS"
for arg in "$@"; do
  case $arg in -var-file=*environment.tfvars.json)
    cp -p "${arg#-var-file=}" "$CALLS.json" ;;
  esac
done
case $1 in
  console)
    [ -z "${FAKE_ERROR:-}" ] || { printf '%s\n' "$FAKE_ERROR" >&2; exit 0; }
    read -r question
    printf '%s\n' "$FAKE_EVAL" | sed -n "s/^$question=//p" ;;
  apply)
    case "$*" in *-target*) exit "${FAKE_FIRST_APPLY:-0}" ;; esac ;;
esac
'''
FAKE_DOCKER = r'''#!/usr/bin/env bash
echo "docker $*" >> "$CALLS"
case "$*" in
  *ExitCode*) echo "${FAKE_MIGRATION:-0}" ;;
  *label=pitstop.stack=*) printf "${FAKE_LEFT:-}" ;;
  *StartedAt*) if [ -n "${FAKE_LOOP:-}" ]; then echo "$RANDOM$RANDOM running"; else echo "${FAKE_STATE:-then running}"; fi ;;
  logs*) echo 'failed for user "postgres.demoref"' ;;
esac
'''


def _env(**extra):
    return {"PATH": os.environ["PATH"], "HOME": os.environ.get("HOME", "/"), **extra}


@pytest.fixture
def run(tmp_path):
    """Runs a goal in a copy of the target. Returns (code, output, calls made)."""
    home, tools, calls = tmp_path / "home", tmp_path / "tools", tmp_path / "calls"
    shutil.copytree(SELFHOSTED, home, ignore=shutil.ignore_patterns(*PRIVATE))
    (home / "settings.tfvars").touch()
    tools.mkdir()
    for name, text in (("terraform", FAKE_TERRAFORM), ("docker", FAKE_DOCKER),
                       ("sleep", "#!/usr/bin/env bash\n")):
        (tools / name).write_text(text, encoding="utf-8")
        (tools / name).chmod(0o755)

    def _run(goal, answers=None, **env):
        answers = {"local.name": "demo-test", "var.image": "demo:1",
                   "var.docker_host": "unix:///nowhere", **(answers or {})}
        calls.write_text("", encoding="utf-8")
        done = subprocess.run(
            ["bash", str(home / "run.sh"), goal], check=False, capture_output=True, text=True,
            stdin=subprocess.DEVNULL,
            env={**_env(CALLS=str(calls), **env), "PATH": f"{tools}:{os.environ['PATH']}",
                 "FAKE_EVAL": "\n".join(f"{k}={v}" for k, v in answers.items())})
        return done.returncode, done.stdout + done.stderr, calls.read_text(encoding="utf-8")
    _run.home, _run.calls = home, calls
    return _run


def test_an_exported_setting_wins_and_stays_off_the_command_line(run):
    awkward = 'a"b\\c ${d}'
    code, out, calls = run("plan", SESSION_SECRET=awkward, HTTP_PORT="9000", DOMAIN="", ADMIN_EMAIL=" ")
    assert code == 0, out
    settings = Path(f"{run.calls}.json")
    assert json.loads(settings.read_text(encoding="utf-8")) == {
        "session_secret": awkward, "http_port": "9000"}
    assert stat.S_IMODE(settings.stat().st_mode) == 0o600
    # Read last, or the file would win.
    plan = next(line for line in calls.splitlines() if line.startswith("terraform plan"))
    assert plan.index("settings.tfvars") < plan.index("environment.tfvars.json")
    assert awkward not in calls


@pytest.mark.parametrize("goal", ["plan", "deploy", "destroy"])
def test_a_wrong_setting_stops_everything_and_its_line_is_not_shown(run, goal):
    """Terraform quotes the line a wrong value is on, secrets and all."""
    error = ('\x1b[31m│\x1b[0m \x1b[1mError: Invalid value\x1b[0m\n'
             '\x1b[31m│\x1b[0m \x1b[0m  12: session_secret = \x1b[4ms3cret\x1b[0m\n'
             '\x1b[31m│\x1b[0m auth_mode must be google')
    code, out, calls = run(goal, FAKE_ERROR=error, CONFIRM="selfhosted")
    assert code != 0
    assert "auth_mode must be google" in out
    assert "s3cret" not in out
    assert "docker" not in calls and "apply" not in calls and "terraform destroy" not in calls


@pytest.mark.parametrize("goal", ["plan", "deploy"])
def test_missing_settings_are_reported_before_docker_is_asked(run, goal):
    code, out, calls = run(goal, {'join("; ", local.problems)': "missing: session_secret"})
    assert code != 0
    assert "missing: session_secret" in out
    assert "docker" not in calls


def test_a_stack_with_settings_missing_can_still_be_removed(run):
    problem = {'join("; ", local.problems)': "missing: session_secret"}
    code, _, calls = run("destroy", problem, CONFIRM="selfhosted")
    assert code == 0
    assert "terraform destroy" in calls
    assert "volume" not in calls
    assert "docker volume rm --force demo-test_postgres_data demo-test_caddy_data" in run(
        "destroy", CONFIRM="selfhosted", DELETE_DATA="yes")[2]


def test_destroy_does_not_claim_what_a_lost_state_file_hides(run):
    code, out, calls = run("destroy", CONFIRM="selfhosted", DELETE_DATA="yes", FAKE_LEFT="abc123")
    assert code != 0
    assert "still there" in out and "Removed" not in out
    assert "volume rm" not in calls


def test_each_stack_has_its_own_state(run):
    """Sharing one, a second name would replace the first stack."""
    for goal in ("plan", "deploy", "destroy", "output"):
        calls = run(goal, {"local.name": "demo-staging"}, CONFIRM="selfhosted")[2]
        used = [line for line in calls.splitlines()
                if line.split()[1] in ("plan", "apply", "destroy", "output") and "docker" != line.split()[0]]
        assert used and all(f"-state={run.home}/demo-staging.tfstate" in line for line in used)


def test_destroy_asks_first(run):
    code, _, calls = run("destroy")
    assert code != 0
    assert calls == ""


def test_a_failed_migration_leaves_the_running_version_alone(run):
    postgres = {"var.enable_postgres": "true", "var.enable_web": "true"}
    code, _, calls = run("deploy", postgres)
    assert code == 0
    applies = [line for line in calls.splitlines() if line.startswith("terraform apply")]
    assert ["-target=docker_container.migrate[0]" in line for line in applies] == [True, False]
    assert "-replace" not in calls

    code, out, calls = run("deploy", postgres, FAKE_MIGRATION="1", FAKE_FIRST_APPLY="1", FAKE_LEFT="abc123")
    assert code != 0
    assert "demoref" in out                        # the reason, from its log
    assert calls.count("terraform apply") == 1
    assert "--pids-limit 200 abc123" in calls      # Postgres may be new
    assert "-replace=docker_container.migrate[0]" in calls


@pytest.mark.parametrize("public", [False, True])
@pytest.mark.parametrize("trouble", [{"FAKE_LOOP": "1"}, {"FAKE_STATE": "then restarting"}])
def test_a_crashing_worker_fails_the_deploy_and_is_not_quoted_in_a_public_log(run, trouble, public):
    code, out, _ = run("deploy", {"var.enable_bots": "true"}, **trouble,
                       **({"PUBLIC_LOG": "1"} if public else {}))
    assert code != 0
    assert "keeps exiting" in out
    assert ("demoref" in out) is not public


def test_only_a_local_image_is_built(run):
    assert "docker pull demo:1" in run("deploy")[2]
    code, out, calls = run("deploy", {"var.image": "demo:local"})
    assert code != 0 and "not a full checkout" in out
    assert "docker pull" not in calls and "apply" not in calls


def test_the_data_cannot_be_lost_by_terraform():
    code = "".join(path.read_text(encoding="utf-8") for path in SELFHOSTED.glob("*.tf"))
    # A volume it managed would go with `terraform destroy`.
    assert 'resource "docker_volume"' not in code
    # With this, `terraform init` copies the state onto itself and empties it.
    assert 'backend "local"' not in code


def test_every_setting_is_in_the_example():
    def names(path, start):
        lines = (SELFHOSTED / path).read_text(encoding="utf-8").splitlines()
        return {line.split()[start].strip('"') for line in lines
                if (line.startswith("variable ") if start else line[:1].islower())}
    assert names("settings.tfvars.example", 0) == names("variables.tf", 1)


def test_the_makefile_only_accepts_the_three_targets():
    for args in ([], ["TARGET=gcp"], ["TARGET=aws selfhosted"], ["TARGET=../selfhosted"],
                 ["TARGET=%"]):
        done = subprocess.run(["make", "-C", str(INFRA), "plan", *args], check=False,
                              capture_output=True, text=True, env=_env())
        assert done.returncode != 0
        assert "TARGET" in done.stderr


def test_destroy_does_nothing_until_the_target_is_typed():
    done = subprocess.run(["make", "-C", str(INFRA), "destroy", "TARGET=selfhosted"], check=False,
                          input="yes\n", capture_output=True, text=True, env=_env())
    assert done.returncode != 0
    assert "nothing was removed" in done.stderr


# ── the server's half of a deploy ────────────────────────────────────────


@pytest.fixture
def server(tmp_path):
    """A server directory, and an upload whose run.sh only records its call."""
    upload, home = tmp_path / "upload", tmp_path / "home"
    shutil.copytree(SELFHOSTED, upload, ignore=shutil.ignore_patterns(*PRIVATE))
    home.mkdir()
    (home / "settings.tfvars").write_text(
        'session_secret = "keep"\nimage          = "old:1"\ndomain = "a.example"\n', encoding="utf-8")
    (home / "terraform.tfstate").write_text("the state", encoding="utf-8")
    (home / "gone.tf").write_text("# from an older version", encoding="utf-8")
    (upload / "run.sh").write_text(
        'echo "ran $1 in $(dirname "$0") $IMAGE $SETTINGS_DIR public=$PUBLIC_LOG"\n'
        'exit "${FAKE_EXIT:-0}"\n', encoding="utf-8")

    def _run(action, image="ghcr.io/demo/app:abc", path=home, **env):
        done = subprocess.run(["bash", str(upload / "remote.sh"), action, image, str(path)],
                              check=False, capture_output=True, text=True, env=_env(**env))
        return done.returncode, done.stdout + done.stderr
    return _run, home


def test_a_remote_deploy_changes_only_the_image(server):
    run_remote, home = server
    code, out = run_remote("deploy")
    assert code == 0
    assert f"ran deploy in {home} ghcr.io/demo/app:abc {home} public=1" in out
    assert "old:1" in out                          # what to go back to
    assert (home / "settings.tfvars").read_text(encoding="utf-8").splitlines() == [
        'session_secret = "keep"', 'domain = "a.example"', 'image = "ghcr.io/demo/app:abc"']
    assert stat.S_IMODE((home / "settings.tfvars").stat().st_mode) == 0o600
    assert (home / "terraform.tfstate").read_text(encoding="utf-8") == "the state"
    assert not (home / "gone.tf").exists()
    assert {"main.tf", "containers.tf", "Caddyfile", ".terraform.lock.hcl"} <= {
        path.name for path in home.iterdir()}


def test_a_failed_remote_deploy_keeps_the_last_good_image(server):
    run_remote, home = server
    assert run_remote("deploy", FAKE_EXIT="1")[0] != 0
    assert '"old:1"' in (home / "settings.tfvars").read_text(encoding="utf-8")


def test_a_remote_plan_leaves_the_server_alone(server):
    run_remote, home = server
    code, out = run_remote("plan")
    assert code == 0 and f"{home} public=1" in out
    assert sorted(path.name for path in home.iterdir()) == [
        "gone.tf", "settings.tfvars", "terraform.tfstate"]


def test_a_remote_run_refuses_odd_arguments(server, tmp_path):
    run_remote, _ = server
    assert run_remote("destroy")[0] != 0
    assert run_remote("deploy", image="x; touch y")[0] != 0
    assert run_remote("deploy", path="relative")[0] != 0
    code, out = run_remote("deploy", path=tmp_path)
    assert code != 0 and "no " in out
