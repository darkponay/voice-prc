"""PRC on a host set up by voice-apps (voice-apps' docs/developers/contract.md): what
deploy/install.sh relies on and does (its steps run by bash, from the script itself), PRC's two
Apache snippets in the folders of voice-apps' sites, its product file (the shared login), and
CUCM's images, which voice-apps provides and Apache serves.

The installer's steps run in bash (Git Bash on Windows): the script is sourced without its last line
(`main`), its paths are then moved into a test folder, and voice-apps-update is a fake there. Nothing
is installed: every step that changes the system runs with --dry-run, or stops before any change."""

from __future__ import annotations

import os
import re
import shlex
import shutil
import subprocess
import tomllib
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import pytest
from voiceapps_client import pages

from tests.test_deploy import placed

ROOT = Path(__file__).resolve().parents[1]
INSTALL = ROOT / "deploy" / "install.sh"
APACHE_DIR = ROOT / "deploy" / "apache"
PRODUCT_FILE = ROOT / "deploy" / "voice-apps" / "voice-prc.toml"
WEB = ROOT / "src" / "voiceprc" / "web"
BASH = shutil.which("bash")
needs_bash = pytest.mark.skipif(BASH is None, reason="no bash here")

# What voice-apps provides at level 1 in /var/www/voice-apps/cucm/ (its docs/developers/contract.md,
# "CUCM's images"; its bin/voice-apps-update, CUCM_IMAGES). A page that needs another image needs the voice-apps
# level that adds it: add that level's names here, and raise VOICE_APPS_LEVEL in deploy/install.sh.
VOICE_APPS_IMAGES = {
    1: frozenset({
        "HeaderBegLTR.gif", "HeaderMidLTR.gif", "HeaderEndLTR.gif", "ciscoLogo12pxMargin.gif", "down-arrow.gif",
        "menuItemBg.gif", "toolbarGradient.gif", "Save24.gif", "RowDelete24.gif", "Delete24.gif", "New24.gif",
        "Back24.gif", "Information24.gif", "Warning24.gif", "Stop24.gif", "About24.gif", "required.gif",
        "SortAscending16.gif", "RowSelectAll24.gif", "Unlock24.gif", "Play24.gif", "masthead.jpg",
        "directory_number.gif", "favicon.ico", "ciscologo.gif",
    }),
}
VOICE_APPS_IMAGES[2] = VOICE_APPS_IMAGES[1]  # level 2 adds PRC's preset, no image
VOICE_APPS_IMAGES[3] = VOICE_APPS_IMAGES[2]  # level 3 adds Debian packages (git, curl...), no image
VOICE_APPS_IMAGES[4] = VOICE_APPS_IMAGES[3]  # level 4 adds CLM's preset, no image
VOICE_APPS_IMAGES[5] = VOICE_APPS_IMAGES[4]  # level 5 adds STM's preset, no image
VOICE_APPS_IMAGES[6] = VOICE_APPS_IMAGES[5]  # level 6 adds the shared login, no image
VOICE_APPS_IMAGES[7] = VOICE_APPS_IMAGES[6]  # level 7 adds the pages' common parts, no image
VOICE_APPS_IMAGES[8] = VOICE_APPS_IMAGES[7] | {  # level 8 adds the pages' kit and the images it uses
    "Next24.gif", "Copy24.gif", "Reset24.gif", "Restart24.gif", "appconf24.gif", "RowClearAll24.gif",
    "ResetFacDefaults24T.gif", "Refresh24.gif", "Submit24.gif", "Deploy24T.gif", "SortDescending16.gif", "FirstOn.gif",
    "PrevOn.gif", "NextOn.gif", "LastOn.gif", "wait.gif", "Add16T.gif", "Subtract16T.gif",
}
VOICE_APPS_IMAGES[9] = VOICE_APPS_IMAGES[8]  # level 9 adds CUCM's phones, no image
VOICE_APPS_IMAGES[10] = VOICE_APPS_IMAGES[9]  # level 10 says which CUCM they are of, no image

# A fake voice-apps-update: its level (FAKE_LEVEL), its sites' name (FAKE_SITE) and its host (FAKE_HOST).
FAKE_VOICE_APPS = """#!/usr/bin/env bash
level=${FAKE_LEVEL:-10}
case "${1:-}" in
    --version) echo "voice-apps 1.1.0 (level $level)" ;;
    --require) [ "$2" -le "$level" ] ;;
    --site) echo "${FAKE_SITE-svc}" ;;
    --host) echo "${FAKE_HOST-svc.example.net}" ;;
    "") echo "the page lists 1 application(s): Phone Remote Control" ;;
    *) exit 2 ;;
esac
"""
# Where the sourced script's paths go, in the test folder (relative: bash runs there).
PATHS = {"VOICE_APPS": "fake/voice-apps-update", "CONFIG": "etc/voice-prc/config.toml", "ETC": "etc/voice-prc",
         "APACHE": "etc/apache2", "APPS": "etc/voice-apps.d", "PRODUCT": "etc/voice-apps.d/voice-prc.toml",
         "PREFIX": "opt/voice-prc", "SRC": "opt/voice-prc/src", "VENV": "opt/voice-prc/venv",
         "VOICE_APPS_CLIENT": "opt/voice-apps/src/client", "CHECK_PAUSE": "0"}


def script_lines() -> list[str]:
    return INSTALL.read_text(encoding="utf-8").rstrip("\n").split("\n")


def installer(tmp_path: Path, body: str, env: dict[str, str] | None = None, voice_apps: bool = True,
              **settings: str) -> subprocess.CompletedProcess:
    """BODY, run by bash in tmp_path after deploy/install.sh without its last line (`main`), with its
    paths moved to PATHS and its variables then set to SETTINGS. No terminal: ask() takes its default."""
    lines = script_lines()
    assert lines[-1] == "main"
    (tmp_path / "deploy").mkdir(exist_ok=True)
    (tmp_path / "deploy" / "install.sh").write_bytes(("\n".join(lines[:-1]) + "\n").encode("utf-8"))
    if voice_apps:
        fake = tmp_path / PATHS["VOICE_APPS"]
        fake.parent.mkdir(exist_ok=True)
        fake.write_bytes(FAKE_VOICE_APPS.encode("utf-8"))
        fake.chmod(0o755)
    assigns = "\n".join(f"{name}={shlex.quote(value)}" for name, value in {**PATHS, **settings}.items())
    return subprocess.run([BASH, "-c", f"source deploy/install.sh\n{assigns}\n{body}\n"], cwd=tmp_path,
                          capture_output=True, encoding="utf-8", errors="replace", timeout=60,
                          stdin=subprocess.DEVNULL, env={**os.environ, **(env or {})})


def said(result: subprocess.CompletedProcess) -> str:
    """What the script printed (its notes and its warnings), each line without its indent."""
    return re.sub(r"^ +", "", result.stdout + result.stderr, flags=re.M)


def bootstrap(tmp_path: Path, url: str) -> None:
    """An earlier install's bootstrap file, its web.admin_base_url set to URL."""
    config = tmp_path / PATHS["CONFIG"]
    config.parent.mkdir(parents=True, exist_ok=True)
    text = (ROOT / "config.example.toml").read_text(encoding="utf-8").replace("https://svc.example.net/prc", url)
    assert f'admin_base_url = "{url}"' in text
    config.write_bytes(text.encode("utf-8"))


def body_of(name: str) -> str:
    """The body of one of install.sh's functions."""
    text = INSTALL.read_text(encoding="utf-8")
    start = text.index(f"\n{name}() {{\n")
    return text[start:text.index("\n}\n", start)]


# ----- voice-apps: installed first, at the level PRC relies on -------------------------------------


def test_the_installer_requires_voice_apps_and_its_level():
    lines = script_lines()
    assert "VOICE_APPS=/usr/local/sbin/voice-apps-update" in lines and "VOICE_APPS_LEVEL=10" in lines
    assert "APPS=/etc/voice-apps.d" in lines
    assert any(line.startswith("PRODUCT=$APPS/voice-prc.toml ") for line in lines)
    steps = [line.strip() for line in body_of("main").split("\n")[1:] if re.fullmatch(r" {4}[a-z_]+", line)]
    assert steps == ["check_system", "voice_apps", "find_code", "find_host", "system_user", "copy_code",
                     "python_env", "state_dir", "bootstrap_file", "service", "apache", "shared_login", "check_login"]


@needs_bash
def test_without_voice_apps_the_installer_stops_before_any_change(tmp_path):
    result = installer(tmp_path, "voice_apps; echo SITE=$SITE", voice_apps=False)
    assert result.returncode == 1 and "SITE=" not in result.stdout
    assert result.stderr.strip().endswith('error: install or upgrade voice-apps (level 10) first: it is not installed '
                                          'here (voice-apps\' docs/setup.md, "Install")')
    # A dry run says so and goes on: the sites are then taken as the host's first label (find_host).
    result = installer(tmp_path, "voice_apps; echo SITE=$SITE.", voice_apps=False, DRY_RUN="1")
    assert result.returncode == 0, result.stderr
    text = said(result)
    assert "WARNING: fake/voice-apps-update is not there: install or upgrade voice-apps (level 10) first" in text
    assert "without --dry-run: it stops here" in text and "SITE=." in text


@needs_bash
def test_an_older_voice_apps_must_be_upgraded_first(tmp_path):
    for level in ("7", "8", "9"):  # level 9 has CUCM's phones, not the name of their CUCM
        result = installer(tmp_path, "voice_apps; echo SITE=$SITE", env={"FAKE_LEVEL": level})
        assert result.returncode == 1 and "SITE=" not in result.stdout, level
        assert result.stderr.strip().endswith(
            "error: install or upgrade voice-apps (level 10) first: PRC needs its level 10 or later, not "
            f'voice-apps 1.1.0 (level {level}) (voice-apps\' docs/setup.md, "Upgrade")'), level
    result = installer(tmp_path, "voice_apps; echo SITE=$SITE.", env={"FAKE_LEVEL": "9"}, DRY_RUN="1")
    assert result.returncode == 0, result.stderr
    assert "WARNING: install or upgrade voice-apps (level 10) first: PRC needs its level 10 or later" in (
        result.stderr)
    assert "without --dry-run: it stops here" in said(result) and "SITE=svc." in result.stdout


@needs_bash
def test_the_sites_name_and_the_host_come_from_voice_apps(tmp_path):
    result = installer(tmp_path, 'voice_apps; echo "SITE=$SITE APPS_HOST=$APPS_HOST."',
                       env={"FAKE_SITE": "voice", "FAKE_HOST": "Voice.Example.Org"})
    assert result.returncode == 0, result.stderr
    assert "SITE=voice APPS_HOST=voice.example.org." in result.stdout
    assert "voice-apps 1.1.0 (level 10): installed" in said(result)
    assert "its sites: voice (port 80) and voice-ssl (port 443), for voice.example.org" in said(result)
    for bad in ("", "Bad Site", "svc/../x", "-svc"):
        result = installer(tmp_path, "voice_apps; echo SITE=$SITE", env={"FAKE_SITE": bad})
        assert result.returncode == 1 and "SITE=" not in result.stdout, bad
        assert "voice-apps-update --site names no site" in result.stderr, bad


# ----- the host's name: checked before anything is changed (lower case, the bootstrap file's) ------------


def find(tmp_path: Path, host: str = "", dry_run: str = "1", **env: str) -> subprocess.CompletedProcess:
    return installer(tmp_path, 'voice_apps; find_host; echo "HOST=$HOST SITE=$SITE."', env=env, HOST=host,
                     DRY_RUN=dry_run)


@needs_bash
def test_the_host_is_the_bootstrap_files_once_installed_in_lower_case(tmp_path):
    bootstrap(tmp_path, "https://SVC.Example.NET/prc")
    for given in ("", "svc.example.net", "Svc.Example.Net"):
        result = find(tmp_path, given, dry_run="0")
        assert result.returncode == 0, (given, result.stderr)
        assert "HOST=svc.example.net SITE=svc." in result.stdout, given
        assert "svc.example.net (web.admin_base_url in etc/voice-prc/config.toml)" in said(result)
        assert "WARNING" not in result.stderr
    # Another name is refused, before any change: Apache's snippets would no longer match the config page.
    result = find(tmp_path, "Other.Example.Net", dry_run="0")
    assert result.returncode == 1 and "HOST=" not in result.stdout
    assert ("error: PRC is installed for svc.example.net (web.admin_base_url in etc/voice-prc/config.toml), "
            "not other.example.net: to move it, edit web.admin_base_url there first") in result.stderr
    assert find(tmp_path, "other.example.net").returncode == 1  # a dry run too


@needs_bash
def test_a_new_install_takes_host_or_voice_apps_host_in_lower_case(tmp_path):
    result = find(tmp_path)  # no bootstrap file, no --host: voice-apps' host
    assert result.returncode == 0, result.stderr
    assert "HOST=svc.example.net SITE=svc." in result.stdout and "WARNING" not in result.stderr
    assert "https://svc.example.net/prc/ (the config page; http://svc.example.net/prc/ redirects there)" in said(
        result)
    # Another name than voice-apps' host: its sites must answer for it too (a ServerAlias): a warning only.
    result = find(tmp_path, "Directories.Example.Org", dry_run="0")
    assert result.returncode == 0, result.stderr
    assert "HOST=directories.example.org SITE=svc." in result.stdout
    assert ("WARNING: voice-apps' sites svc and svc-ssl are for svc.example.net, PRC's addresses for "
            "directories.example.org: a ServerAlias of theirs must name directories.example.org") in result.stderr


@needs_bash
def test_a_host_name_that_cannot_be_used_is_refused(tmp_path):
    for bad in ("svc", "svc_1.example.net", "svc.example.net.", "-svc.example.net", "svc.example.net/prc"):
        result = find(tmp_path, bad, dry_run="0")
        assert result.returncode == 1 and "HOST=" not in result.stdout, bad
        assert "error: not a full host name: '" in result.stderr, bad
    bootstrap(tmp_path, "https://svc_1.example.net/prc")  # the bootstrap file's is checked too
    result = find(tmp_path, dry_run="0")
    assert result.returncode == 1 and "not a full host name: 'svc_1.example.net'" in result.stderr


@needs_bash
def test_a_dry_run_without_voice_apps_takes_the_hosts_first_label_as_the_sites_name(tmp_path):
    result = installer(tmp_path, 'voice_apps; find_host; echo "HOST=$HOST SITE=$SITE."', voice_apps=False,
                       DRY_RUN="1", HOST="PDM.Example.Org")
    assert result.returncode == 0, result.stderr
    assert "HOST=pdm.example.org SITE=pdm." in result.stdout
    assert "voice-apps' sites taken as pdm and pdm-ssl (the host's first label) for this dry run" in said(result)


@needs_bash
def test_the_host_name_is_never_asked_and_the_installer_stops_without_one(tmp_path):
    """--host, else voice-apps' host: neither gives one, a clear stop before any change (a dry run too)."""
    stop = "error: no host name: voice-apps-update --host gives none; give one with --host, e.g. --host svc.example.net"
    result = installer(tmp_path, 'voice_apps; find_host; echo "HOST=$HOST"', voice_apps=False, DRY_RUN="1")
    assert result.returncode == 1 and "HOST=" not in result.stdout and result.stderr.strip().endswith(stop)
    for dry_run in ("0", "1"):
        result = find(tmp_path, dry_run=dry_run, FAKE_HOST="")
        assert result.returncode == 1 and "HOST=" not in result.stdout, dry_run
        assert result.stderr.strip().endswith(stop), dry_run
    result = find(tmp_path, "Svc.Example.Net", FAKE_HOST="")
    assert result.returncode == 0 and "HOST=svc.example.net " in result.stdout, result.stderr
    # Nor is it at a terminal: the only question the script reads an answer to is ask()'s, yes or no.
    code = [line.strip() for line in script_lines() if not line.lstrip().startswith("#")]
    assert [line for line in code if line.startswith("read ")] == [
        'read -r -p "$question [$hint] " answer || answer=""']
    assert not any("hostname" in line for line in code)


def test_the_bootstrap_file_has_no_host_logic_left():
    body = body_of("bootstrap_file")
    assert "admin_base_url" not in body and "found" not in body
    assert '"$HOST"' in body  # find_host()'s, checked before


# ----- the code: a dry run never stops on what it would ask -----------------------------------------------


@needs_bash
def test_a_dry_run_over_an_earlier_git_clone_says_what_it_would_ask_and_goes_on(tmp_path):
    (tmp_path / "opt/voice-prc/src/.git").mkdir(parents=True)
    (tmp_path / "checkout").mkdir()
    result = installer(tmp_path, "copy_code; echo DONE", DRY_RUN="1", FROM="copy", CHECKOUT="checkout")
    assert result.returncode == 0, result.stderr
    text = said(result)
    assert "WARNING: opt/voice-prc/src is a git clone (an earlier install)" in text
    assert "without --dry-run: asks whether to replace it with a copy of checkout (no: it stops here)" in text
    assert "would copy checkout to opt/voice-prc/src.new with tar" in text and "DONE" in result.stdout
    assert "[y/N]" not in text  # not asked: said
    # Without --dry-run (and no terminal: the default, no): it stops there, before any change.
    result = installer(tmp_path, "copy_code; echo DONE", DRY_RUN="0", FROM="copy", CHECKOUT="checkout")
    assert result.returncode == 1 and "DONE" not in result.stdout and "would" not in result.stdout
    assert "error: stopped: update that clone (git -C opt/voice-prc/src pull --ff-only)" in result.stderr


@needs_bash
def test_a_dry_run_over_a_folder_that_is_not_a_clone_goes_on_too(tmp_path):
    (tmp_path / "opt/voice-prc/src").mkdir(parents=True)
    result = installer(tmp_path, "copy_code; echo DONE", DRY_RUN="1", FROM="clone")
    assert result.returncode == 0, result.stderr
    assert "WARNING: opt/voice-prc/src is there but is not a git clone" in result.stderr
    assert "without --dry-run: it stops here (run opt/voice-prc/src/deploy/install.sh instead)" in said(result)
    assert "DONE" in result.stdout
    result = installer(tmp_path, "copy_code; echo DONE", DRY_RUN="0", FROM="clone")
    assert result.returncode == 1 and "DONE" not in result.stdout
    assert "error: opt/voice-prc/src is there but is not a git clone" in result.stderr


def test_the_installer_installs_no_debian_package():
    """Every Debian package is voice-apps' (level 3: git too, to clone and pull this repository): the
    installer only checks Python's version, which voice-apps' python3 gives."""
    text = INSTALL.read_text(encoding="utf-8")
    code = "\n".join(line for line in text.split("\n") if not line.lstrip().startswith("#"))
    for absent in ("apt-get", "apt ", "dpkg", "PACKAGES", "packages()"):
        assert absent not in code, absent
    assert "sys.version_info < (3, 11)" in body_of("python_env")


@needs_bash
def test_python_env_removes_an_earlier_build_folder_before_pip_installs_it(tmp_path):
    """pip builds in /opt/voice-prc/src: run from there again (a clone, updated), setuptools reuses its build/ and
    never removes from it, so a file deleted upstream would stay in the wheel."""
    body = body_of("python_env")
    assert body.index('run rm -rf "$SRC/build" "$VOICE_APPS_CLIENT/build"\n') < body.index('run "$VENV/bin/pip" install ')
    result = installer(tmp_path, "python_env", DRY_RUN="1")
    assert result.returncode == 0, result.stderr
    ran = [line for line in said(result).split("\n") if line.startswith("would run: ")]
    pip = "would run: opt/voice-prc/venv/bin/pip install --quiet --disable-pip-version-check --upgrade"
    assert ran[-4:] == [
        "would run: rm -rf opt/voice-prc/src/build opt/voice-apps/src/client/build",
        f"{pip} opt/voice-apps/src/client",  # voice-apps' library first, from its folder
        f"{pip} opt/voice-prc/src",
        "would run: ln -sfn opt/voice-prc/venv/bin/voice-prc /usr/local/bin/voice-prc"]


def test_the_library_is_never_asked_of_a_package_index():
    """voice-apps' library is on no index: a package of its name there would be someone else's."""
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    wanted = [*project["dependencies"], *(d for extra in project.get("optional-dependencies", {}).values() for d in extra)]
    assert wanted and not any("voice" in d.lower() for d in wanted)


@needs_bash
def test_run_from_its_own_folder_the_installer_uses_the_code_where_it_is(tmp_path):
    """/opt/voice-prc/src/deploy/install.sh run again by hand: the code is never copied onto itself (a clone would
    lose its .git), however its path is written."""
    (tmp_path / "opt/voice-prc/src/.git").mkdir(parents=True)
    for checkout in ("opt/voice-prc/src", "opt/voice-prc/./src"):
        result = installer(tmp_path, "copy_code; echo DONE", DRY_RUN="0", FROM="copy", CHECKOUT=checkout)
        assert result.returncode == 0, result.stderr
        assert "running from opt/voice-prc/src: the code is already there" in said(result)
        assert "DONE" in result.stdout and "WARNING" not in result.stderr
    assert (tmp_path / "opt/voice-prc/src/.git").is_dir() and not (tmp_path / "opt/voice-prc/src.new").exists()


def documents() -> dict[str, str]:
    """README.md and docs/*.md, by name."""
    return {path.relative_to(ROOT).as_posix(): path.read_text(encoding="utf-8")
            for path in (ROOT / "README.md", *sorted((ROOT / "docs").rglob("*.md")))}


def test_the_documentation_installs_and_upgrades_from_voice_apps_administration():
    """The repository's link, pasted in Software Upgrades > Install/Upgrade: voice-apps fetches the code and installs
    it, and gives the host's name, the login, the administrators, CUCM's settings and the time zone."""
    texts = documents()
    setup = texts["docs/setup.md"]
    link = "https://github.com/darkponay/voice-prc"
    assert f'REPO_URL="{link}.git"' in script_lines()  # the installer's default, run alone
    before = setup[setup.index("\n## Before you begin\n"):setup.index("\n## Install\n")]
    needed = re.search(r"level \d+ \(voice-apps ([\d.]+)\)", INSTALL.read_text(encoding="utf-8"))[1]
    assert f"https://github.com/darkponay/voice-apps, version {needed} or later" in before
    assert f"Voice Apps {needed} or later" in texts["README.md"]
    install = setup[setup.index("\n## Install\n"):setup.index("\n## CUCM setup\n")]
    assert f"\n   `{link}`\n" in install
    assert "`bash deploy/install.sh`" in texts["docs/develop.md"] and "deploy/install.sh" not in setup
    upgrade = setup[setup.index("\n## Upgrade\n"):setup.index("\n## Uninstall\n")]
    for part in (install, upgrade):
        assert "**Software Upgrades > Install/Upgrade**" in part and f"`voice-apps-install {link}`" in part
    # Nothing to copy, to fetch or to install by hand.
    for absent in ("git clone", "git -C", " archive ", "ssh ", "apt-get", "/home/", "setup code"):
        for name, text in texts.items():
            assert absent not in text, (name, absent)


# ----- Apache: PRC's two snippets, in the folders of voice-apps' sites ------------------------------

APACHE_STEP = 'id() { if [ "${1:-}" = -nG ]; then echo "www-data $WWW_DATA_GROUPS"; else command id "$@"; fi; }\napache'


def apache_run(tmp_path: Path, *, dry_run: str = "1", groups: str = "voice-prc", folders: bool = True,
               host: str = "svc.example.net", site: str = "svc") -> subprocess.CompletedProcess:
    if folders:
        for folder in (f"{site}.d", f"{site}-ssl.d"):
            (tmp_path / "etc/apache2" / folder).mkdir(parents=True, exist_ok=True)
    return installer(tmp_path, APACHE_STEP, env={"WWW_DATA_GROUPS": groups}, DRY_RUN=dry_run, HOST=host, SITE=site,
                     CODE=ROOT.as_posix())


def placed_snippets(tmp_path: Path, host: str = "svc.example.net", site: str = "svc") -> None:
    for name, folder in (("voice-prc.conf", f"{site}.d"), ("voice-prc-ssl.conf", f"{site}-ssl.d")):
        dest = tmp_path / "etc/apache2" / folder / name
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(placed((APACHE_DIR / name).read_text(encoding="utf-8"), host, site).encode("utf-8"))


@needs_bash
def test_apache_writes_the_two_snippets_and_restarts_only_then(tmp_path):
    result = apache_run(tmp_path)
    assert result.returncode == 0, result.stderr
    text = said(result)
    assert "etc/apache2/svc.d/voice-prc.conf: written" in text
    assert "etc/apache2/svc-ssl.d/voice-prc-ssl.conf: written" in text
    assert "would run: install -m 644 -o root -g root" in text
    assert "would run: apache2ctl configtest" in text and "would run: systemctl restart apache2" in text
    for absent in ("a2enmod", "a2ensite", "000-default", "sites-available", "certificate", "usermod"):
        assert absent not in text, absent


@needs_bash
def test_apache_is_not_restarted_when_nothing_changed(tmp_path):
    placed_snippets(tmp_path)
    result = apache_run(tmp_path)
    assert result.returncode == 0, result.stderr
    text = said(result)
    assert "etc/apache2/svc.d/voice-prc.conf: unchanged" in text
    assert "etc/apache2/svc-ssl.d/voice-prc-ssl.conf: unchanged" in text
    assert "www-data is in the voice-prc group (it opens PRC's socket)" in text
    assert "nothing changed: apache2 is not restarted" in text and "would run" not in text
    # www-data not yet in the group: Apache must be restarted (a reload keeps its old groups).
    result = apache_run(tmp_path, groups="www-data")
    text = said(result)
    assert "would run: usermod -aG voice-prc www-data" in text and "would run: systemctl restart apache2" in text


@needs_bash
def test_apache_shows_a_snippet_that_differs_and_replaces_it_unless_told(tmp_path):
    placed_snippets(tmp_path)
    ssl = tmp_path / "etc/apache2/svc-ssl.d/voice-prc-ssl.conf"
    ssl.write_bytes(ssl.read_bytes().replace(b"RequestHeader unset X-Voice-Prc-Https early\n", b""))  # an older one
    result = apache_run(tmp_path)
    assert result.returncode == 0, result.stderr
    text = said(result)
    assert "etc/apache2/svc-ssl.d/voice-prc-ssl.conf differs from PRC's version:" in text
    assert "+RequestHeader unset X-Voice-Prc-Https early" in text
    assert "Replace etc/apache2/svc-ssl.d/voice-prc-ssl.conf (kept as etc/apache2/svc-ssl.d/voice-prc-ssl.conf.bak)? " \
           "[Y/n] -> y" in text  # the shared login needs it
    assert "would run: cp -p etc/apache2/svc-ssl.d/voice-prc-ssl.conf etc/apache2/svc-ssl.d/voice-prc-ssl.conf.bak" in text
    assert "would run: systemctl restart apache2" in text
    # Kept when the admin says so, with a warning.
    result = installer(tmp_path, 'ask() { return 1; }\n' + APACHE_STEP, env={"WWW_DATA_GROUPS": "voice-prc"}, DRY_RUN="1",
                       HOST="svc.example.net", SITE="svc", CODE=ROOT.as_posix())
    assert ("WARNING: etc/apache2/svc-ssl.d/voice-prc-ssl.conf: kept as it is; PRC's login may not work with it"
            in result.stderr)
    assert "nothing changed: apache2 is not restarted" in said(result)


@needs_bash
def test_apache_needs_the_folders_of_voice_apps_sites(tmp_path):
    result = apache_run(tmp_path, dry_run="0", folders=False)
    assert result.returncode == 1
    assert "error: etc/apache2/svc.d is not there: voice-apps makes it (its deploy/install.sh)" in result.stderr
    result = apache_run(tmp_path, folders=False)
    assert result.returncode == 0, result.stderr
    assert "WARNING: etc/apache2/svc.d is not there (voice-apps makes it): without --dry-run, it stops here" in (
        result.stderr)
    assert "WARNING: etc/apache2/svc-ssl.d is not there" in result.stderr


@needs_bash
def test_the_snippets_go_in_the_sites_voice_apps_names_for_the_host_voice_prc_uses(tmp_path):
    result = apache_run(tmp_path, host="directories.example.org", site="voice")
    assert result.returncode == 0, result.stderr
    assert "etc/apache2/voice.d/voice-prc.conf: written" in said(result)
    assert "etc/apache2/voice-ssl.d/voice-prc-ssl.conf: written" in said(result)


# ----- the shared login: PRC's product file, then voice-apps-update ----------------------------------


def test_the_product_file_asks_for_the_shared_login_and_the_phones():
    raw = PRODUCT_FILE.read_bytes()
    assert raw.endswith(b"\n") and b"\r" not in raw
    assert tomllib.loads(raw.decode("utf-8")) == {
        "shared_login": True, "cucm_phones": True}  # voice-apps' preset gives the rest
    assert "Written by PRC's deploy/install.sh" in raw.decode("utf-8")


@needs_bash
def test_the_shared_login_step_writes_the_product_file_then_runs_voice_apps_update(tmp_path):
    (tmp_path / "etc/voice-apps.d").mkdir(parents=True)
    result = installer(tmp_path, "shared_login", DRY_RUN="1", HOST="svc.example.net", CODE=ROOT.as_posix())
    assert result.returncode == 0, result.stderr
    text = said(result)
    assert "The shared login, https://svc.example.net/: PRC's product file etc/voice-apps.d/voice-prc.toml" in (
        text)
    assert "etc/voice-apps.d/voice-prc.toml: written" in text
    assert re.search(r"would run: install -m 644 -o root -g root \S+/deploy/voice-apps/voice-prc\.toml "
                     r"etc/voice-apps\.d/voice-prc\.toml\n", text)
    assert text.rstrip().endswith("would run: fake/voice-apps-update")
    # Already there: unchanged; voice-apps-update runs all the same (it fetches the missing images).
    (tmp_path / "etc/voice-apps.d/voice-prc.toml").write_bytes(PRODUCT_FILE.read_bytes())
    result = installer(tmp_path, "shared_login", DRY_RUN="0", HOST="svc.example.net", CODE=ROOT.as_posix())
    assert result.returncode == 0, result.stderr
    assert "etc/voice-apps.d/voice-prc.toml: unchanged" in said(result)
    assert "the page lists 1 application(s): Phone Remote Control" in result.stdout


@needs_bash
def test_a_failed_voice_apps_update_is_a_warning(tmp_path):
    (tmp_path / "etc/voice-apps.d").mkdir(parents=True)
    (tmp_path / "etc/voice-apps.d/voice-prc.toml").write_bytes(PRODUCT_FILE.read_bytes())
    result = installer(tmp_path, "shared_login; echo DONE", DRY_RUN="0", HOST="svc.example.net", CODE=ROOT.as_posix(),
                       VOICE_APPS="false")
    assert result.returncode == 0 and "DONE" in result.stdout, result.stderr
    assert "WARNING: voice-apps-update failed (above): nobody may be able to log in to PRC yet" in result.stderr


@needs_bash
def test_the_last_step_tells_whether_the_login_answers(tmp_path):
    dry = installer(tmp_path, "check_login", DRY_RUN="1")
    assert dry.returncode == 0 and ("would run: runuser -u voice-prc -- opt/voice-prc/venv/bin/voice-prc -c "
                                    "etc/voice-prc/config.toml check --login") in said(dry)  # nothing to CUCM
    # The service of voice-apps opens PRC's socket after its update: a few tries.
    third = ('TRIES=$PWD/tries\n'  # the step runs it from /
             'runuser() { echo x >> "$TRIES"; [ "$(wc -l < "$TRIES")" -ge 3 ] || { echo "no answer"; return 1; }; }\n')
    result = installer(tmp_path, third + "check_login; echo DONE")
    assert result.returncode == 0 and "it answers" in said(result) and "DONE" in result.stdout, result.stderr
    assert (tmp_path / "tries").read_text().count("x") == 3 and "WARNING" not in result.stderr
    result = installer(tmp_path, 'runuser() { echo "Login does not answer"; return 1; }\ncheck_login; echo DONE')
    assert result.returncode == 0 and "DONE" in result.stdout and "Login does not answer" in said(result)
    assert "WARNING: the shared login does not answer PRC (above): systemctl status voice-apps" in result.stderr


@needs_bash
def test_the_help_is_the_scripts_header(tmp_path):
    result = subprocess.run([BASH, INSTALL.name, "--help"], cwd=INSTALL.parent, capture_output=True,
                            encoding="utf-8", timeout=60, stdin=subprocess.DEVNULL)
    assert result.returncode == 0, result.stderr
    header = INSTALL.read_text(encoding="utf-8").split("\n\n", 1)[0].split("\n")[1:]
    assert result.stdout.split("\n")[:-1] == [re.sub(r"^# ?", "", line) for line in header]
    assert result.stdout.startswith("Install or update PRC on Debian 13, on a host set up by voice-apps.")
    assert "--dry-run: says what each step would do" in result.stdout and "set -euo" not in result.stdout


# ----- the snippets -----------------------------------------------------------------------------------------


def directives(text: str) -> list[str]:
    """The snippet's lines that are not comments or blank."""
    return [line.strip() for line in text.splitlines() if line.strip() and not line.strip().startswith("#")]


@pytest.mark.parametrize("name", ["voice-prc.conf", "voice-prc-ssl.conf"])
def test_each_snippet_first_unsets_voice_prcs_https_marker(name):
    """In the vhost context, at the very top (so "early" is allowed), before Apache's other rules: a
    client never says its request came over HTTPS. voice-apps' sites no longer need to do it for PRC."""
    text = (APACHE_DIR / name).read_text(encoding="utf-8")
    assert directives(text)[0] == "RequestHeader unset X-Voice-Prc-Https early"
    assert text.count("X-Voice-Prc-Https early") == 1
    assert "\r" not in text


def test_the_https_marker_is_set_only_inside_the_https_snippets_location():
    ssl = (APACHE_DIR / "voice-prc-ssl.conf").read_text(encoding="utf-8")
    block = re.search(r"\n<Location /prc/>\n(.*?)\n</Location>\n", ssl, re.S).group(1)
    assert 'RequestHeader set X-Voice-Prc-Https "1"' in block
    assert ssl.count("RequestHeader set X-Voice-Prc-Https") == 1
    assert "RequestHeader set" not in (APACHE_DIR / "voice-prc.conf").read_text(encoding="utf-8")


def test_the_backend_has_a_host_name_of_its_own():
    # Apache shares one socket between ProxyPass lines whose URL after "unix:...|" is the same: with
    # another application of the host proxying to http://localhost/ too, one of them answers for both
    # (seen on a real host). The ProxyPassReverse line must name the same backend URL.
    ssl = directives((APACHE_DIR / "voice-prc-ssl.conf").read_text(encoding="utf-8"))
    proxy = [" ".join(line.split()) for line in ssl if re.match(r"ProxyPass(Reverse)? +/prc/ ", line)]
    assert proxy == ['ProxyPass /prc/ "unix:/run/voice-prc/http.sock|http://voice-prc/ui/" timeout=30 retry=0 ttl=60',
                     "ProxyPassReverse /prc/ http://voice-prc/ui/"]
    texts = [path.read_text(encoding="utf-8") for path in APACHE_DIR.iterdir()]
    assert not any(re.search(r"^\s*ProxyPass.*localhost", text, re.M) for text in texts)


def test_apache_serves_voice_apps_copy_of_cucms_images_where_the_pages_name_them():
    ssl = directives((APACHE_DIR / "voice-prc-ssl.conf").read_text(encoding="utf-8"))
    alias = "Alias /prc/static/cucm/ /var/www/voice-apps/cucm/"
    assert ssl.count("ProxyPass /prc/static/cucm/ !") == 1 and ssl.count(alias) == 1
    proxy = next(i for i, line in enumerate(ssl) if re.match(r"ProxyPass +/prc/ ", line))
    assert ssl.index("ProxyPass /prc/static/cucm/ !") < proxy and ssl.index(alias) < proxy  # never sent to PRC
    location = ssl[ssl.index("<Location /prc/static/cucm/>"):]
    location = location[:location.index("</Location>")]
    assert 'Header always set X-Content-Type-Options "nosniff"' in location
    assert 'Header set Cache-Control "max-age=86400"' in location
    # The pages name them next to the stylesheet (cucm/<file>) and under the config page's address: the
    # Alias's path, for the bootstrap file's web.admin_base_url.
    base = tomllib.loads((ROOT / "config.example.toml").read_text(encoding="utf-8"))["web"]["admin_base_url"]
    assert urlsplit(base).path + "/static/cucm/" == "/prc/static/cucm/"
    assert urljoin(f"{base}/static/voiceapps.css?v=0123456789ab", "cucm/Save24.gif") == (
        "https://svc.example.net/prc/static/cucm/Save24.gif")


def test_no_variant_on_a_site_of_its_own_is_left():
    texts = [path.read_text(encoding="utf-8") for path in (*APACHE_DIR.iterdir(), INSTALL)]
    for text in (*texts, *documents().values()):
        assert "site of its own" not in text and "name of its own" not in text
        assert "directories.example.net" not in text


# ----- CUCM's images: the ones the pages use, all of them voice-apps' -------------------------------------


def test_voice_prc_names_no_image_itself():
    """The library draws the pages: it alone names CUCM's images, all under static/cucm/."""
    for path in (path for path in WEB.rglob("*.*") if path.suffix in (".html", ".py", ".css", ".js")):
        text = path.read_text(encoding="utf-8").replace("picture.png", "")  # the bytes of a screen, in the code
        assert not re.search(r"[\w-]\.(?:gif|jpe?g|png|ico|svg)\b", text), path.name


def test_every_image_the_pages_use_is_one_voice_apps_provides_at_the_required_level():
    level = int(next(line for line in script_lines() if line.startswith("VOICE_APPS_LEVEL=")).split("=", 1)[1])
    used = set(pages.images())
    assert used <= VOICE_APPS_IMAGES[level], sorted(used - VOICE_APPS_IMAGES[level])
    assert not used <= VOICE_APPS_IMAGES[7]  # before the pages' kit, voice-apps would leave holes in the pages


def test_the_page_of_a_phone_has_only_classes_with_a_rule_and_the_sheet_only_classes_of_the_page():
    """templates/phone.html is the only page that the library does not draw, voice-prc.css the only sheet."""
    kit = "".join(path.read_text(encoding="utf-8") for path in Path(pages.__file__).parent.glob("static/*.css"))
    own = re.sub(r"/\*.*?\*/", "", (WEB / "static" / "voice-prc.css").read_text(encoding="utf-8"), flags=re.S)
    page = (WEB / "templates" / "phone.html").read_text(encoding="utf-8")
    page += (WEB / "phones.py").read_text(encoding="utf-8")  # how each row of keys is placed (_key_rows)
    script = (WEB / "static" / "remote.js").read_text(encoding="utf-8")
    known = set(re.findall(r"\.([A-Za-z][\w-]*)", re.sub(r"\{[^}]*\}", " ", kit + own)))
    used = {name for names in re.findall(r'class="([^"{}]*)', page) for name in names.split()}
    assert used and used <= known, sorted(used - known)
    selectors = set(re.findall(r"\.([A-Za-z][\w-]*)", re.sub(r"\{[^}]*\}", " ", own)))
    selectors -= {"cuesButton", "scripts"}  # the kit's: its button, and its script's word on the page
    # No other name is one of the kit's: the sheet is on every page, and would change the kit's own parts there.
    folder = Path(pages.__file__).parent
    parts = "".join(path.read_text(encoding="utf-8") for path in (*folder.glob("static/*.js"), *folder.rglob("*.html")))
    theirs = set(re.findall(r"\.([A-Za-z][\w-]*)", re.sub(r"\{[^}]*\}", " ", kit)))
    theirs |= {name for names in re.findall(r'class="([^"]*)"', parts) for name in re.findall(r"[A-Za-z][\w-]*", names)}
    theirs |= set(re.findall(r'classList\.\w+\("([\w-]+)"', parts))
    assert "keys" in theirs and selectors & theirs == set()
    assert [name for name in sorted(selectors) if not re.search(rf"\b{re.escape(name)}\b", page + script)] == []
    # Of a look, nothing: no color, no border, no font. All of that is the kit's.
    assert not re.search(r"#[0-9a-f]{3,6}\b(?=[^{]*\})|\b(?:rgb|color|background|border|font|box-shadow)\b", own)


@needs_bash
def test_snippets_apache_refuses_are_taken_back(tmp_path):
    """PRC shares the host's Apache: a configuration it refuses is never left in place."""
    for folder in ("svc.d", "svc-ssl.d"):
        (tmp_path / "etc/apache2" / folder).mkdir(parents=True)
    stubs = ('install() { cp "${@: -2:1}" "${@: -1}"; }\n'
             'apache2ctl() { echo "apache2ctl $*"; return 1; }\n'
             'systemctl() { echo "systemctl $*"; }\n')
    result = installer(tmp_path, stubs + APACHE_STEP, env={"WWW_DATA_GROUPS": "voice-prc"}, DRY_RUN="0",
                       HOST="svc.example.net", SITE="svc", CODE=ROOT.as_posix())
    assert result.returncode == 1
    assert "Apache refused PRC's snippets (above): they were taken back, apache2 was not restarted" in \
        result.stderr
    assert "etc/apache2/svc.d/voice-prc.conf: taken back" in said(result)
    assert not (tmp_path / "etc/apache2/svc.d/voice-prc.conf").exists()
    assert not (tmp_path / "etc/apache2/svc-ssl.d/voice-prc-ssl.conf").exists()
    assert "systemctl restart" not in result.stdout
