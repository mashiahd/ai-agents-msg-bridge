"""The deploy files: syntax, the values they share with the app, and the scripts' refusals with stub commands."""

import os
import pty
import re
import select
import shutil
import subprocess
import sys
import time
import tomllib
from pathlib import Path

import pytest

from functions.funcs_tls import TLS_NAME

ROOT = Path(__file__).resolve().parents[1]
DEPLOY = ROOT / "deploy"
SCRIPTS = ("install.sh", "password.sh", "remove.sh", "instance.sh", "ui.sh", "deploy.sh")
UNIT = DEPLOY / "ai-agents-msg-bridge.service"
APP_PATH = "/opt/ai-agents-msg-bridge"

def _stub(folder: Path, name: str, body: str) -> None:
    """Put a fake command in a folder that goes first on PATH."""
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / name
    path.write_text(f"#!/usr/bin/env bash\n{body}\n")
    path.chmod(0o755)


@pytest.mark.parametrize("name", SCRIPTS)
def test_scripts_parse_are_executable_and_strict(name):
    path = DEPLOY / name
    checked = subprocess.run(["bash", "-n", str(path)], check=True, capture_output=True, text=True)
    assert checked.stderr == ""  # an unclosed heredoc is only a warning
    assert os.access(path, os.X_OK)
    assert "set -euo pipefail" in path.read_text()


def test_the_stop_timeout_is_above_twice_the_drain_timeout():
    drain = tomllib.loads((ROOT / "config.toml.example").read_text())["queue"]["drain_timeout_seconds"]
    timeout = int(re.search(r"^TimeoutStopSec=(\d+)$", UNIT.read_text(), re.M)[1])
    assert timeout > 2 * drain


def test_the_certificate_name_is_the_one_the_app_writes():
    assert f" tls_name={TLS_NAME} " in (DEPLOY / "instance.sh").read_text()


def test_certificate_checks_are_never_turned_off():
    for path in DEPLOY.iterdir():
        text = path.read_text()
        assert not re.search(r"(?<![\w-])(-k|--insecure)(?![\w-])", text), path.name
        assert not re.search(r"proxy_ssl_verify\s+off", text), path.name


@pytest.mark.skipif(not shutil.which("systemd-analyze"), reason="systemd is not installed")
def test_systemd_accepts_the_unit(tmp_path):
    (tmp_path / ".venv" / "bin").mkdir(parents=True)
    _stub(tmp_path / ".venv" / "bin", "python", "exit 0")
    (tmp_path / ".env").write_text("")
    unit = tmp_path / UNIT.name
    unit.write_text(UNIT.read_text().replace(APP_PATH, str(tmp_path)).replace("=msgbridge", "=root"))
    done = subprocess.run(["systemd-analyze", "verify", str(unit)], capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    assert not [line for line in done.stderr.splitlines() if UNIT.name in line]


class Server:
    """A clone with two tags, and stubs for everything that needs root or a network."""

    def __init__(self, folder: Path, name: str = "ai-agents-msg-bridge") -> None:
        self.calls = folder / "calls"
        self.bin = folder / "bin"
        self.app = folder / name
        origin = folder / "origin"
        (origin / "deploy").mkdir(parents=True)
        for script in ("deploy.sh", "instance.sh", "ui.sh"):
            shutil.copy2(DEPLOY / script, origin / "deploy" / script)
        (origin / ".gitignore").write_text(".env\n.venv/\n")
        self.env = os.environ | {
            "PATH": f"{self.bin}:{os.environ['PATH']}",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
            "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com",
            "HEALTH_SECONDS": "0",
        }  # fmt: skip
        self.git(origin, "init", "-q")
        for tag in ("v1", "v2"):
            (origin / "version").write_text(tag)
            self.git(origin, "add", ".")
            self.git(origin, "commit", "-qm", tag)
            self.git(origin, "tag", tag)
        self.git(folder, "clone", "-q", str(origin), str(self.app))
        self.git(self.app, "checkout", "-q", "v1")
        (self.app / ".env").write_text("HOST=192.0.2.1\nPORT=8000\nFERNET_KEY=not-to-be-shown\n")
        _stub(self.app / ".venv" / "bin", "pip", f'echo "pip $*" >>"{self.calls}"')
        _stub(self.bin, "id", "echo 0")
        for name in ("runuser", "systemctl", "curl"):
            self.command(name)

    def command(self, name: str, status: int = 0, only: str = "") -> None:
        """Record every call. Fail with `status`, when `only` is part of the arguments."""
        _stub(self.bin, name, f'echo "{name} $*" >>"{self.calls}"\ncase "$*" in *"{only}"*) exit {status} ;; esac')

    def git(self, folder: Path, *args: str) -> str:
        return subprocess.run(
            ["git", "-C", str(folder), *args], env=self.env, check=True, capture_output=True, text=True
        ).stdout

    def deploy(self, *args: str) -> subprocess.CompletedProcess[str]:
        script = str(self.app / "deploy" / "deploy.sh")
        done = subprocess.run([script, *args], env=self.env, capture_output=True, text=True, timeout=60)
        assert "not-to-be-shown" not in done.stdout + done.stderr
        return done

    def version(self) -> str:
        return (self.app / "version").read_text()

    def log(self) -> str:
        return self.calls.read_text() if self.calls.exists() else ""


@pytest.fixture
def server(tmp_path) -> Server:
    return Server(tmp_path)


@pytest.mark.parametrize("args", [("v2", "v1"), ("v2", "--force"), ("--rollback",), ("-x",), ("v2;id",), ("v9",)])
def test_deploy_refuses_bad_arguments(server, args):
    assert server.deploy(*args).returncode != 0
    assert server.version() == "v1"
    assert server.log() == ""


def test_deploy_refuses_without_root(server):
    _stub(server.bin, "id", "echo 1000")
    assert "run this as root" in server.deploy("v2").stderr
    assert server.log() == ""


@pytest.mark.parametrize("name", ["version", "stray.py"])
def test_deploy_refuses_a_dirty_tree(server, name):
    (server.app / name).write_text("changed by hand")
    done = server.deploy("v2")
    assert done.returncode != 0 and "local changes" in done.stderr
    assert (server.app / name).read_text() == "changed by hand"
    assert server.log() == ""


def test_deploy_backs_up_installs_migrates_restarts_and_checks(server):
    done = server.deploy("v2")
    assert done.returncode == 0, done.stderr
    assert server.version() == "v2"
    log = server.log()
    steps = ["funcs_backup", "pip install --require-hashes", "alembic upgrade head", "systemctl restart", "curl "]
    assert sorted(steps, key=log.index) == steps
    assert f"--resolve {TLS_NAME}:8000:192.0.2.1 https://{TLS_NAME}:8000/health" in log
    assert "deploy.sh v1 --rollback" in done.stdout


def test_a_rollback_skips_migrations_and_takes_the_printed_commit(server):
    server.git(server.app, "tag", "-d", "v1")
    commit = server.git(server.app, "rev-parse", "HEAD").strip()
    server.git(server.app, "remote", "set-url", "origin", str(server.app))  # fetch must not bring v1 back
    assert server.deploy("v2").returncode == 0
    server.calls.unlink()
    done = server.deploy(commit, "--rollback")
    assert done.returncode == 0, done.stderr
    assert server.version() == "v1"
    assert "alembic" not in server.log()


def test_a_failed_backup_stops_unless_told_otherwise(server):
    server.command("runuser", status=1, only="funcs_backup")
    assert server.deploy("v2").returncode != 0
    assert server.version() == "v1" and "systemctl" not in server.log()
    assert server.deploy("v2", "--no-backup").returncode == 0
    assert server.version() == "v2"


@pytest.mark.parametrize("broken", ["curl", "systemctl"])
def test_a_failure_prints_the_way_back_and_does_not_take_it(server, broken):
    server.command(broken, status=1)
    done = server.deploy("v2")
    assert done.returncode != 0
    assert "deploy.sh v1 --rollback" in done.stderr and "journalctl" in done.stderr
    assert server.version() == "v2"


def test_deploy_touches_only_its_own_instance(tmp_path):
    server = Server(tmp_path, "ai-agents-msg-bridge-shop")
    assert server.deploy("v2").returncode == 0
    log = server.log()
    assert "systemctl restart ai-agents-msg-bridge-shop\n" in log
    users = re.findall(r"^runuser -u (\S+)", log, re.M)
    assert users and set(users) == {"msgbridge-shop"}


BAD_FOLDERS = ["app", "ai-agents-msg-bridge-", "ai-agents-msg-bridge-Shop", "ai-agents-msg-bridge-1a",
               "ai-agents-msg-bridge-a-", "ai-agents-msg-bridge-a b", "ai-agents-msg-bridge-" + "a" * 21]  # fmt: skip


@pytest.mark.parametrize("name", BAD_FOLDERS)
def test_deploy_refuses_a_folder_that_names_no_instance(tmp_path, name):
    server = Server(tmp_path, name)
    assert "folder" in server.deploy("v2").stderr
    assert server.version() == "v1" and server.log() == ""


class Installer:
    """install.sh in folders of our own, with stubs for everything that needs root."""

    def __init__(self, folder: Path) -> None:
        self.base, self.units = folder / "apps", folder / "units"
        self.calls, self.bin = folder / "calls", folder / "bin"
        self.units.mkdir()
        _stub(self.bin, "id", '[ "$*" = -u ] && echo 0')  # root, and no service user yet
        _stub(self.bin, "getent", "exit 2")  # no group yet
        for name in ("groupadd", "useradd", "chown", "runuser", "systemctl", "curl"):
            _stub(self.bin, name, f'echo "{name} $*" >>"{self.calls}"')
        _stub(self.bin, "hostname", "echo")

    def run(self, name: str, answers: str = "") -> subprocess.CompletedProcess[str]:
        app = self.base / name
        if not app.exists():
            shutil.copytree(DEPLOY, app / "deploy")
            shutil.copy2(ROOT / "config.toml.example", app)
            _stub(app / ".venv" / "bin", "pip", "exit 0")
            _stub(app / ".venv" / "bin", "python", f'exec "{sys.executable}" "$@"')
        env = os.environ | {
            "PATH": f"{self.bin}:{os.environ['PATH']}",
            "BASE_DIR": str(self.base), "UNIT_DIR": str(self.units),
        }  # fmt: skip
        script = str(app / "deploy" / "install.sh")
        return subprocess.run([script], env=env, input=answers, capture_output=True, text=True, timeout=60)

    def env_file(self, name: str) -> dict[str, str]:
        lines = (self.base / name / ".env").read_text().splitlines()
        return dict(line.split("=", 1) for line in lines)


@pytest.fixture
def installer(tmp_path) -> Installer:
    return Installer(tmp_path)


@pytest.mark.skipif(not shutil.which("python3.14"), reason="the installer needs python3.14 on the PATH")
class TestInstall:
    def test_two_instances_share_nothing(self, installer):
        first, second = "ai-agents-msg-bridge", "ai-agents-msg-bridge-shop"
        assert installer.run(first, "192.0.2.1\n\n\n").returncode == 0
        done = installer.run(second, "192.0.2.1\n8000\n\nNoa\n")  # 8000 is taken, then the suggested one
        assert done.returncode == 0, done.stderr
        one, two = installer.env_file(first), installer.env_file(second)
        assert (one["PORT"], two["PORT"]) == ("8000", "8001")
        assert one["FERNET_KEY"] != two["FERNET_KEY"]
        assert two["FERNET_KEY"] not in done.stdout + done.stderr
        assert (installer.base / second / ".env").stat().st_mode & 0o777 == 0o600
        for name, user in ((first, "msgbridge"), (second, "msgbridge-shop")):
            unit = (installer.units / f"{name}.service").read_text()
            paths = set(re.findall(rf"{re.escape(str(installer.base))}/([\w-]+)", unit))
            assert paths == {name} and "/opt/ai-agents" not in unit
            assert f"\nUser={user}\nGroup={user}\n" in unit
        log = installer.calls.read_text()
        assert log.index("groupadd --system msgbridge-shop\n") < log.index("useradd --system --gid msgbridge-shop ")
        assert "systemctl enable ai-agents-msg-bridge-shop\n" in log
        said = done.stdout
        assert "https://192.0.2.1:8001" in said and "ssh" not in said and "<" not in said
        for made in ("ai-agents-msg-bridge-shop", "msgbridge-shop", str(installer.base / second), "192.0.2.1"):
            assert made in said
        assert "runuser -u msgbridge-shop" in log and "funcs_account_cli create --username noa\n" in log
        assert log.index("systemctl restart ai-agents-msg-bridge-shop") < log.index("funcs_account_cli create --username noa")

    def test_running_it_again_keeps_the_answers(self, installer):
        name = "ai-agents-msg-bridge-shop"
        installer.run(name, "192.0.2.1\n8005\n\n")
        before = installer.env_file(name)
        assert installer.run(name).returncode == 0
        assert installer.env_file(name) == before and before["PORT"] == "8005"

    @pytest.mark.parametrize("answer", ["80", "65536", "x", "8000;id", "-1", "٨٠٠٠"])
    def test_a_bad_port_is_asked_again(self, installer, answer):
        assert installer.run("ai-agents-msg-bridge", f"192.0.2.1\n{answer}\n8010\n\n").returncode == 0
        assert installer.env_file("ai-agents-msg-bridge")["PORT"] == "8010"

    @pytest.mark.parametrize(("line", "word"), [("PORT", "port"), ("FERNET_KEY", "key")])
    def test_a_copied_env_is_refused(self, installer, line, word):
        installer.run("ai-agents-msg-bridge", "192.0.2.1\n\n\n")
        installer.run("ai-agents-msg-bridge-shop", "192.0.2.1\n\n\n")
        values = installer.env_file("ai-agents-msg-bridge-shop")
        values[line] = installer.env_file("ai-agents-msg-bridge")[line]
        path = installer.base / "ai-agents-msg-bridge-shop" / ".env"
        path.write_text("".join(f"{name}={value}\n" for name, value in values.items()))
        done = installer.run("ai-agents-msg-bridge-shop")
        assert done.returncode != 0 and word in done.stderr
        assert values["FERNET_KEY"] not in done.stdout + done.stderr

    @pytest.mark.parametrize("name", BAD_FOLDERS)
    def test_a_bad_folder_is_refused(self, installer, name):
        assert "folder" in installer.run(name, "192.0.2.1\n\n").stderr
        assert not installer.calls.exists()


def add_version(server, tag, message="next"):
    """Publish one more version in the repository the server fetches from."""
    origin = server.app.parent / "origin"
    (origin / "version").write_text(tag)
    server.git(origin, "commit", "-qam", message)
    server.git(origin, "tag", tag)


def test_deploy_without_a_version_takes_the_latest(server):
    for tag in ("v0.9.0", "v0.10.0", "v0.11.0-rc1", "vnext"):  # 0.10 is after 0.9; a trial version does not count
        add_version(server, tag)
    done = server.deploy()
    assert done.returncode == 0, done.stderr
    assert server.version() == "v0.10.0" and "you are on v0.10.0" in done.stdout
    assert "systemctl restart" in server.log()


def test_deploy_without_a_version_does_nothing_when_it_is_the_latest(server):
    add_version(server, "v0.9.0")
    assert server.deploy().returncode == 0
    server.calls.unlink()
    done = server.deploy()
    assert done.returncode == 0 and "already" in done.stdout and "deploy.sh v0.9.0" in done.stdout
    assert server.log() == ""
    assert server.deploy("v0.9.0").returncode == 0  # asked for by name: installed again
    assert "systemctl restart" in server.log()


def test_deploy_without_a_version_never_goes_back(server):
    add_version(server, "v0.9.0")
    add_version(server, "newer-work")
    assert server.deploy("newer-work").returncode == 0
    server.calls.unlink()
    assert "already" in server.deploy().stdout
    assert server.version() == "newer-work" and server.log() == ""


def test_deploy_without_a_version_needs_one_to_exist(server):
    done = server.deploy()  # v1 and v2 are not full version numbers
    assert done.returncode != 0 and "no version" in done.stderr
    assert server.version() == "v1" and server.log() == ""


def test_an_unfinished_update_is_done_again_and_remembers_the_way_back(server):
    add_version(server, "v0.9.0")
    pip = server.app / ".venv" / "bin" / "pip"
    works = pip.read_text()
    _stub(pip.parent, "pip", "exit 1")
    assert "deploy.sh v1 --rollback" in server.deploy().stderr
    assert server.version() == "v0.9.0"  # the files are new, nothing else is
    pip.write_text(works)
    done = server.deploy()
    assert done.returncode == 0 and "Nothing to do" not in done.stdout
    assert "pip install" in server.log() and "systemctl restart" in server.log()
    assert "deploy.sh v1 --rollback" in done.stdout
    assert "Nothing to do" in server.deploy().stdout


def test_a_second_try_does_not_need_a_second_backup(server):
    """The new files without their packages may not be able to make one. The first try already did."""
    server.command("systemctl", status=1)
    assert server.deploy("v2").returncode != 0
    server.command("systemctl")
    server.command("runuser", status=1, only="funcs_backup")
    assert server.deploy("v2").returncode == 0


def test_a_rollback_ends_an_unfinished_update(server):
    server.command("curl", status=1)
    assert server.deploy("v2").returncode != 0
    server.command("curl")
    assert server.deploy("v1", "--rollback").returncode == 0
    assert "deploy.sh v1 --rollback" in server.deploy("v2").stdout


def in_terminal(command, env, answers, timeout=60):
    """Run a script the way an admin does, on a real terminal. Returns its exit code and what was on screen."""
    process, screen = pty.fork()
    if process == 0:
        os.execvpe(command[0], command, env | {"TERM": "xterm-256color"})
    shown, waiting, end = b"", list(answers), time.monotonic() + timeout
    while time.monotonic() < end:
        if waiting and waiting[0][0].encode() in shown.rsplit(b"\n", 1)[-1]:
            os.write(screen, waiting.pop(0)[1].encode() + b"\n")
        if not select.select([screen], [], [], 0.2)[0]:
            continue
        try:
            shown += os.read(screen, 4096)
        except OSError:  # the script ended
            break
    os.close(screen)
    return os.waitstatus_to_exitcode(os.waitpid(process, 0)[1]), shown.decode()


@pytest.mark.skipif(not shutil.which("python3.14"), reason="the installer needs python3.14 on the PATH")
class TestInstallerLook:
    NAME = "ai-agents-msg-bridge-shop"

    def prepare(self, installer):
        _stub(installer.bin, "hostname", "echo '192.0.2.1 198.51.100.7'")
        installer.run(self.NAME, "")  # makes the folder, stops at the first question
        _stub(installer.base / self.NAME / ".venv" / "bin", "pip", "echo NOISE-FROM-PIP; echo NOISE-ERR >&2; exit ${PIP:-0}")
        env = os.environ | {
            "PATH": f"{installer.bin}:{os.environ['PATH']}", "TMPDIR": str(installer.base.parent),
            "BASE_DIR": str(installer.base), "UNIT_DIR": str(installer.units),
        }  # fmt: skip
        env.pop("NO_COLOR", None)
        return [str(installer.base / self.NAME / "deploy" / "install.sh")], env

    def test_an_address_is_picked_by_its_number_and_nothing_technical_is_shown(self, installer):
        command, env = self.prepare(installer)
        answers = [("address [1]", "2"), ("Port [8000]", ""), ("Username [admin]", "")]
        status, shown = in_terminal(command, env, answers)
        assert status == 0, shown
        assert installer.env_file(self.NAME)["HOST"] == "198.51.100.7"
        assert "NOISE" not in shown and "\x1b[32m✓" in shown and "[7/7]" in shown
        assert shown.count("\x1b[?25l") == 0 or shown.rindex("\x1b[?25h") > shown.rindex("\x1b[?25l")  # cursor is back
        assert not list(installer.base.parent.glob("*.log"))

    def test_a_failure_says_what_went_wrong(self, installer):
        command, env = self.prepare(installer)
        status, shown = in_terminal(command, env | {"PIP": "3"}, [("address [1]", ""), ("Port [8000]", ""), ("Username [admin]", "")])
        assert status == 1 and "What went wrong" in shown and "NOISE-ERR" in shown
        assert "--- Creating" not in shown and "run the same command again" in shown
        [log] = installer.base.parent.glob("*.log")
        assert str(log) in shown and "NOISE-FROM-PIP" in log.read_text()
        assert "Preparing the database" not in shown

    def test_the_password_is_shown_but_never_logged(self, installer):
        command, env = self.prepare(installer)
        _stub(installer.bin, "runuser", 'case "$*" in *funcs_account_cli*) echo "SECRET-PASSWORD" ;; esac')
        answers = [("address [1]", ""), ("Port [8000]", ""), ("Username [admin]", "Bad Name"), ("Username [admin]", "")]
        status, shown = in_terminal(command, env, answers)
        assert status == 0 and "SECRET-PASSWORD" in shown and "running and healthy" in shown, shown
        assert "https://192.0.2.1:8000" in shown and not list(installer.base.parent.glob("*.log"))

    def test_this_server_only_is_offered_and_explained(self, installer):
        command, env = self.prepare(installer)
        answers = [("address [1]", "3"), ("Port [8000]", ""), ("Username [admin]", "")]
        status, shown = in_terminal(command, env, answers)
        assert status == 0 and installer.env_file(self.NAME)["HOST"] == "127.0.0.1"
        assert "only from this server itself" in shown and "ssh -L 8000:127.0.0.1:8000" in shown


class TestPassword:
    @pytest.mark.parametrize(
        ("args", "command"),
        [((), "password"), (("--username", "noa"), "password --username noa"), (("--otp-off",), "otp-off")],
    )
    def test_it_runs_as_the_user_of_the_instance(self, installer, args, command):
        name = "ai-agents-msg-bridge-shop"
        installer.run(name, "192.0.2.1\n\n\n")
        env = os.environ | {"PATH": f"{installer.bin}:{os.environ['PATH']}"}
        script = str(installer.base / name / "deploy" / "password.sh")
        done = subprocess.run([script, *args], env=env, capture_output=True, text=True, timeout=60)
        assert done.returncode == 0, done.stderr
        last = installer.calls.read_text().splitlines()[-1]
        assert last.startswith("runuser -u msgbridge-shop -- ") and last.endswith(f"funcs_account_cli {command}")

    @pytest.mark.parametrize("args", [("--username",), ("x",), ("--otp-off", "x", "y"), ("--username", "a", "b")])
    def test_wrong_options_do_nothing(self, installer, args):
        name = "ai-agents-msg-bridge-shop"
        installer.run(name, "192.0.2.1\n\n\n")
        installer.calls.unlink()
        env = os.environ | {"PATH": f"{installer.bin}:{os.environ['PATH']}"}
        script = str(installer.base / name / "deploy" / "password.sh")
        assert subprocess.run([script, *args], env=env, capture_output=True, timeout=60).returncode == 1
        assert not installer.calls.exists()


def test_the_output_is_plain_text_without_a_terminal(server):
    assert "\x1b" not in (done := server.deploy("v2")).stdout + done.stderr
    assert "✓ [1/6]" in done.stdout


class Remover:
    """remove.sh on a folder of our own. The user, group and service live in files, so they can really go."""

    NAME, USER = "ai-agents-msg-bridge-shop", "msgbridge-shop"

    def __init__(self, folder: Path) -> None:
        self.base, self.units, self.bin = folder / "apps", folder / "units", folder / "bin"
        self.calls, self.accounts, self.temp = folder / "calls", folder / "accounts", folder / "temp"
        for made in (self.units, self.accounts, self.temp):
            made.mkdir()
        self.app, self.other = self.base / self.NAME, self.base / "ai-agents-msg-bridge-other"
        for app in (self.app, self.other):
            shutil.copytree(DEPLOY, app / "deploy")
            (app / "data").mkdir()
            (app / "data" / "app.db").write_text("messages")
            (self.units / f"{app.name}.service").write_text("")
        for name in ("user", "group"):
            (self.accounts / f"{name}-{self.USER}").write_text("")
            (self.accounts / f"{name}-msgbridge-other").write_text("")
        log = f'echo "${{0##*/}} $*" >>"{self.calls}"\n'
        _stub(self.bin, "id", f'[ $# -eq 1 ] && {{ echo 0; exit; }}\n[ -e "{self.accounts}/user-$2" ]')
        _stub(self.bin, "getent", f'[ -e "{self.accounts}/group-$2" ]')
        _stub(self.bin, "userdel", f'{log}rm "{self.accounts}/user-$1"')  # leaves the group, as some servers do
        _stub(self.bin, "groupdel", f'{log}rm "{self.accounts}/group-$1"')
        _stub(self.bin, "systemctl", log)
        _stub(self.bin, "pgrep", "exit 1")
        _stub(self.bin, "pkill", log)

    def run(self, answer: str, *args: str) -> subprocess.CompletedProcess[str]:
        env = os.environ | {
            "PATH": f"{self.bin}:{os.environ['PATH']}", "TMPDIR": str(self.temp),
            "BASE_DIR": str(self.base), "UNIT_DIR": str(self.units),
        }  # fmt: skip
        script = str(self.app / "deploy" / "remove.sh")
        return subprocess.run([script, *args], env=env, input=answer, capture_output=True, text=True, timeout=60)

    def left(self) -> set[str]:
        return {path.name for folder in (self.base, self.units, self.accounts) for path in folder.iterdir()}


@pytest.fixture
def remover(tmp_path) -> Remover:
    return Remover(tmp_path)


OTHERS = {"ai-agents-msg-bridge-other", "ai-agents-msg-bridge-other.service", "user-msgbridge-other", "group-msgbridge-other"}


def test_remove_takes_everything_of_this_instance_and_nothing_else(remover):
    done = remover.run("remove\n")
    assert done.returncode == 0, done.stdout + done.stderr
    assert remover.left() == OTHERS and (remover.other / "data" / "app.db").read_text() == "messages"
    calls = remover.calls.read_text()
    assert calls.index("systemctl disable --now ai-agents-msg-bridge-shop") < calls.index("userdel msgbridge-shop")
    assert "groupdel msgbridge-shop" in calls and "daemon-reload" in calls and "other" not in calls
    assert "Nothing of it is left" in done.stdout and not list(remover.temp.iterdir())


@pytest.mark.parametrize("answer", ["", "\n", "y\n", "yes\n", "Remove\n", "REMOVE\n", "remove it\n", "removed\n"])
def test_nothing_is_removed_without_the_exact_word(remover, answer):
    before = remover.left()
    done = remover.run(answer)
    assert done.returncode == 0 and "Nothing was removed" in done.stdout
    assert remover.left() == before and not remover.calls.exists()
    for named in ("backups", str(remover.app), remover.NAME, remover.USER):
        assert named in done.stdout  # said before the question


def test_remove_refuses_wrong_calls(remover):
    before = remover.left()
    assert remover.run("remove\n", "--force").returncode == 1
    _stub(remover.bin, "id", "echo 1000")
    assert "root" in remover.run("remove\n").stderr
    assert remover.left() == before and not remover.calls.exists()


def test_remove_can_go_on_after_a_failure(remover):
    works = (remover.bin / "groupdel").read_text()
    _stub(remover.bin, "groupdel", "echo busy; exit 8")
    failed = remover.run("remove\n")
    assert failed.returncode == 1 and "busy" in failed.stderr and remover.app.exists()
    (remover.bin / "groupdel").write_text(works)
    assert remover.run("remove\n").returncode == 0 and remover.left() == OTHERS


def test_remove_stops_what_still_runs_as_the_user(remover):
    _stub(remover.bin, "pgrep", "exit 0")
    assert remover.run("remove\n").returncode == 0
    assert "pkill -u msgbridge-shop" in remover.calls.read_text()
