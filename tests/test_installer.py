import logging
import os
import shutil
import subprocess

import pytest

from qubesbuilder.common import PROJECT_PATH
from qubesbuilder.executors import ExecutorError
from qubesbuilder.executors.container import ContainerExecutor

TEMPLATE = "qubes-template-titi"
TEMPLATE_RPM = f"{TEMPLATE}-4.3.0-1.noarch.rpm"

KICKSTART = """
repo --name=installer --baseurl=file:///tmp/qubes-installer/yum/installer/
repo --name=qubes-host --baseurl=file:///tmp/qubes-installer/yum/qubes-host/
repo --name=qubes-templates --gpgkey=file:///tmp/qubes-installer/qubes-release/RPM-GPG-KEY-qubes-templates-titi --baseurl=file:///builder/templates-repo/ --ignoregroups=true

%packages
qubes-template-titi
%end
"""

COMPS = """<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE comps PUBLIC "-//Red Hat, Inc.//DTD Comps info//EN" "comps.dtd">
<comps>
</comps>
"""

SPEC = f"""
Name: {TEMPLATE}
Version: 4.3.0
Release: 1
Summary: Titi template
License: GPLv2
BuildArch: noarch
%description
Titi template
%files
"""

# Makefile targets run by the installer plugin for each stage
TARGETS = {
    "init-cache": [
        "iso-parse-kickstart",
        "iso-templates-cache",
        "iso-templates-verify",
    ],
    "prep": [
        "iso-prepare",
        "iso-parse-kickstart",
        "iso-templates-verify",
        "iso-packages-anaconda",
    ],
}

pytestmark = pytest.mark.skipif(
    not (shutil.which("rpmbuild") and shutil.which("rpmsign")),
    reason="rpmbuild and rpmsign are required",
)


@pytest.fixture(scope="module")
def rpms(tmp_path_factory):
    """
    Template RPM unsigned, signed by trusted titi or by unknown toto
    """
    tmp = tmp_path_factory.mktemp("rpms")
    gnupg = tmp / "gnupg"
    gnupg.mkdir(mode=0o700)
    # We ignore user rpm macros and keyring
    env = {**os.environ, "HOME": str(tmp), "GNUPGHOME": str(gnupg)}
    for key in ("titi", "toto"):
        subprocess.run(
            ["gpg", "--batch", "--passphrase", "", "--quick-gen-key"]
            + [key, "ed25519", "sign", "never"],
            check=True,
            capture_output=True,
            env=env,
        )
    with open(tmp / "RPM-GPG-KEY-qubes-templates-titi", "w") as f:
        subprocess.run(
            ["gpg", "--armor", "--export", "titi"],
            check=True,
            stdout=f,
            env=env,
        )
    (tmp / "titi.spec").write_text(SPEC)
    subprocess.run(
        ["rpmbuild", "-bb", "-D", f"_topdir {tmp}/rpmbuild", tmp / "titi.spec"],
        check=True,
        capture_output=True,
        env=env,
    )
    result = {"key": tmp / "RPM-GPG-KEY-qubes-templates-titi"}
    for signer in ("unsigned", "titi", "toto"):
        (tmp / signer).mkdir()
        rpm = tmp / signer / TEMPLATE_RPM
        shutil.copy(tmp / "rpmbuild/RPMS/noarch" / TEMPLATE_RPM, rpm)
        if signer != "unsigned":
            subprocess.run(
                ["rpmsign", "--addsign", "-D", f"_gpg_name {signer}"]
                + ["-D", f"_gpg_path {gnupg}", rpm],
                check=True,
                capture_output=True,
                env=env,
            )
        result[signer] = rpm
    return result


def run_installer(tmp_path, rpms, stage, cache=None, repo=None):
    """
    Run installer stage Makefile targets as the installer plugin does
    """
    executor = ContainerExecutor("docker", "qubes-builder-fedora:latest")

    release = tmp_path / "qubes-release"
    (release / "comps").mkdir(parents=True)
    (release / "comps/comps-dom0.xml").write_text(COMPS)
    (release / "version").write_text("4.3\n")
    # Placeholder copied by iso-prepare and never imported
    shutil.copy(rpms["key"], release / "RPM-GPG-KEY-fedora-41-primary")
    shutil.copy(rpms["key"], release)

    kickstart = tmp_path / "titi.ks"
    kickstart.write_text(KICKSTART)

    # Installer templates cache and kickstart template repository
    templates = tmp_path / "templates"
    templates_repo = tmp_path / "templates-repo"
    templates.mkdir()
    templates_repo.mkdir()
    if cache:
        shutil.copy(rpms[cache], templates)
    if repo:
        shutil.copy(rpms[repo], templates_repo)

    out = tmp_path / "out"
    out.mkdir()

    environment = {
        "DIST": "fc41",
        "INSTALLER_KICKSTART": f"{executor.get_builder_dir()}/titi.ks",
        "TEMPLATE_PACKAGES": TEMPLATE,
    }
    copy_in = [
        (
            PROJECT_PATH / "qubesbuilder/plugins/installer",
            executor.get_plugins_dir(),
        ),
        (release, executor.get_sources_dir()),
        (kickstart, executor.get_builder_dir()),
        (templates, executor.get_repository_dir()),
        (templates_repo, executor.get_builder_dir()),
    ]
    if stage == "init-cache":
        copy_out = [(executor.get_repository_dir() / "templates", out)]
    else:
        copy_out = [(executor.get_plugins_dir() / "installer/work", out)]
    cmd = [
        f"createrepo_c -q {executor.get_builder_dir()}/templates-repo",
        f"sudo --preserve-env={','.join(environment)} make -C "
        f"{executor.get_plugins_dir()}/installer {' '.join(TARGETS[stage])}",
    ]
    executor.run(cmd, copy_in, copy_out, environment=environment)
    return out


def test_installer_init_cache_template_signed(tmp_path, rpms):
    out = run_installer(tmp_path, rpms, "init-cache", repo="titi")
    assert (out / "templates" / TEMPLATE_RPM).exists()


@pytest.mark.parametrize("signer", ["unsigned", "toto"])
def test_installer_init_cache_template_not_signed(
    tmp_path, rpms, signer, caplog
):
    caplog.set_level(logging.DEBUG, logger="executor")
    with pytest.raises(ExecutorError):
        run_installer(tmp_path, rpms, "init-cache", repo=signer)
    assert "SIGNATURES NOT OK" in caplog.text


@pytest.mark.parametrize("signer", ["unsigned", "toto"])
def test_installer_prep_repo_template_not_signed(
    tmp_path, rpms, signer, caplog
):
    # Relies on dnf-3 pinned by commit 6a69649084
    caplog.set_level(logging.DEBUG, logger="executor")
    with pytest.raises(ExecutorError):
        run_installer(tmp_path, rpms, "prep", repo=signer)
    assert "GPG check FAILED" in caplog.text


def test_installer_prep_cached_template_signed(tmp_path, rpms):
    out = run_installer(tmp_path, rpms, "prep", cache="titi")
    assert list(out.glob(f"work/*/x86_64/os/Packages/{TEMPLATE_RPM}"))


@pytest.mark.parametrize("signer", ["unsigned", "toto"])
def test_installer_prep_cached_template_not_signed(
    tmp_path, rpms, signer, caplog
):
    caplog.set_level(logging.DEBUG, logger="executor")
    with pytest.raises(ExecutorError):
        run_installer(tmp_path, rpms, "prep", cache=signer)
    assert "SIGNATURES NOT OK" in caplog.text


def test_installer_prep_cached_template_shadows_signed(tmp_path, rpms, caplog):
    caplog.set_level(logging.DEBUG, logger="executor")
    with pytest.raises(ExecutorError):
        run_installer(tmp_path, rpms, "prep", cache="unsigned", repo="titi")
    assert "SIGNATURES NOT OK" in caplog.text
