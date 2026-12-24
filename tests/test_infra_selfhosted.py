"""What the self-hosted scripts refuse to do.

`plan` checks the settings before it asks Docker for anything, so these need
the Compose plugin but no running daemon. Nothing is started.
"""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

INFRA = Path(__file__).resolve().parent.parent / "infra"
SELFHOSTED = INFRA / "selfhosted"
GOOD = {
    "SESSION_SECRET": "a1b2", "DATABASE_URI": "postgresql://u:p@db.example/x",
    "ADMIN_EMAIL": "admin@demo.example", "OIDC_CLIENT_ID": "id", "OIDC_CLIENT_SECRET": "s3cret",
}


def _has_compose() -> bool:
    if not shutil.which("docker"):
        return False
    return subprocess.run(["docker", "compose", "version"], check=False,
                          capture_output=True).returncode == 0


needs_compose = pytest.mark.skipif(not _has_compose(), reason="Docker Compose is not installed")


def _env(**extra):
    return {"PATH": os.environ["PATH"], "HOME": os.environ.get("HOME", "/"), **extra}


@pytest.fixture
def run(tmp_path):
    def _run(goal, **settings):
        env_file = tmp_path / "settings"
        env_file.write_text("".join(f"{k}={v}\n" for k, v in settings.items()), encoding="utf-8")
        done = subprocess.run(["bash", str(SELFHOSTED / "run.sh"), goal], check=False,
                              capture_output=True, text=True, env=_env(ENV_FILE=str(env_file)))
        return done.returncode, done.stdout + done.stderr
    return _run


@needs_compose
@pytest.mark.parametrize("mode", ["dev", "mock", "DEV", "' Mock '"])
@pytest.mark.parametrize("goal", ["plan", "deploy", "output"])
def test_sign_in_without_a_password_is_refused_on_a_public_name(run, mode, goal):
    code, out = run(goal, **{**GOOD, "AUTH_MODE": mode, "DOMAIN": "pitstop.example.com"})
    assert code != 0
    assert "no password" in out


@needs_compose
@pytest.mark.parametrize("change, names", [
    ({"SESSION_SECRET": ""}, ["SESSION_SECRET"]),
    ({"DATABASE_URI": ""}, ["DATABASE_URI"]),
    ({"AUTH_MODE": "", "ADMIN_EMAIL": ""}, ["ADMIN_EMAIL"]),
    ({"ENABLE_BOTS": "true"}, ["DISCORD_BOT_TOKEN", "GROQ_API_KEY"]),
    ({"ENABLE_SWEEP": "true"}, ["DISCORD_BOT_TOKEN", "DISCORD_CHANNEL_ID"]),
    ({"ENABLE_POSTGRES": "true", "DATABASE_URI": ""}, ["POSTGRES_PASSWORD"]),
    ({"ENABLE_POSTGRES": "true", "POSTGRES_PASSWORD": "abc"}, ["DATABASE_URI and ENABLE_POSTGRES"]),
    ({"DOMAIN": "https://pitstop.example.com"}, ["DOMAIN"]),
    ({"ENABLE_BOTS": "maybe"}, ["ENABLE_BOTS"]),
    ({"ENABLE_WEB": "false"}, ["nothing is enabled"]),
])
def test_plan_names_what_is_wrong_and_never_the_values(run, change, names):
    code, out = run("plan", **{**GOOD, **change})
    assert code != 0
    for name in names:
        assert name in out
    assert "s3cret" not in out and "u:p@" not in out


@needs_compose
def test_the_address_and_processes_follow_the_settings(run):
    assert run("output", DOMAIN="Pitstop.Example.com", ENABLE_BOTS="true") == (0, (
        'web_url = "https://pitstop.example.com"\n'
        'target = "selfhosted"\n'
        'enabled_processes = ["web", "bots"]\n'))
    assert 'web_url = "http://localhost:9000"' in run("output", HTTP_PORT="9000", AUTH_MODE="dev")[1]


def test_the_makefile_only_accepts_the_three_targets():
    for args in ([], ["TARGET=gcp"], ["TARGET=aws selfhosted"], ["TARGET=../selfhosted"]):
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
    shutil.copytree(SELFHOSTED, upload, ignore=shutil.ignore_patterns(".env"))
    home.mkdir()
    (home / ".env").write_text("SESSION_SECRET=keep\nIMAGE=old:1\nDOMAIN=a.example\n", encoding="utf-8")
    (upload / "run.sh").write_text(
        'echo "ran $1 $IMAGE $ENV_FILE"; exit "${FAKE_EXIT:-0}"\n', encoding="utf-8")

    def _run(action, image="ghcr.io/demo/app:abc", path=home, **env):
        done = subprocess.run(["bash", str(upload / "remote.sh"), action, image, str(path)],
                              check=False, capture_output=True, text=True, env=_env(**env))
        return done.returncode, done.stdout + done.stderr
    return _run, home


def test_a_remote_deploy_changes_only_the_image(server):
    run_remote, home = server
    code, out = run_remote("deploy")
    assert code == 0
    assert f"ran deploy ghcr.io/demo/app:abc {home}/.env" in out
    assert "old:1" in out                          # what to go back to
    assert sorted((home / ".env").read_text(encoding="utf-8").splitlines()) == [
        "DOMAIN=a.example", "IMAGE=ghcr.io/demo/app:abc", "SESSION_SECRET=keep"]


def test_a_failed_remote_deploy_keeps_the_last_good_image(server):
    run_remote, home = server
    assert run_remote("deploy", FAKE_EXIT="1")[0] != 0
    assert "IMAGE=old:1" in (home / ".env").read_text(encoding="utf-8")


def test_a_remote_plan_leaves_the_server_alone(server):
    run_remote, home = server
    assert run_remote("plan")[0] == 0
    assert [p.name for p in home.iterdir()] == [".env"]


def test_a_remote_run_refuses_odd_arguments(server, tmp_path):
    run_remote, _ = server
    assert run_remote("destroy")[0] != 0
    assert run_remote("deploy", image="x; touch y")[0] != 0
    assert run_remote("deploy", path="relative")[0] != 0
    code, out = run_remote("deploy", path=tmp_path)
    assert code != 0 and "no " in out
