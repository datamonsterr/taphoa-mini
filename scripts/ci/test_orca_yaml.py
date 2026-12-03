"""Regression tests for Orca setup and archive hooks in orca.yaml.

Run: python3 -I -m unittest discover -s scripts/ci -p 'test_orca_yaml.py' -v
"""

import os
import pathlib
import stat
import subprocess
import tempfile
import unittest

REPO = pathlib.Path(__file__).resolve().parent.parent.parent
ORCA_YAML = REPO / "orca.yaml"


def load_orca_scripts():
    """Extract scripts.setup and scripts.archive literal blocks using stdlib only."""
    scripts, in_scripts, key, indent0, buf = {}, False, None, None, []
    for line in ORCA_YAML.read_text(encoding="utf-8").splitlines():
        if key is not None:
            if line == "":
                buf.append("")
                continue
            ind = len(line) - len(line.lstrip(" "))
            if indent0 is None and ind > 2:
                indent0 = ind
            if indent0 is not None and ind >= indent0:
                buf.append(line[indent0:])
                continue
            scripts[key] = "\n".join(buf) + "\n"
            key, indent0, buf = None, None, []
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        ind = len(line) - len(line.lstrip(" "))
        if ind == 0:
            in_scripts = line.strip() == "scripts:"
        elif in_scripts and ind == 2 and line.strip().endswith(": |"):
            key = line.strip()[:-3]
    if key is not None:
        scripts[key] = "\n".join(buf) + "\n"
    return scripts


def git(cwd, *args):
    return subprocess.check_output(["git", "-C", str(cwd), *args], text=True).strip()


def make_repo_and_worktree(base: pathlib.Path, name: str = "wt"):
    main_repo = base / "main-repo"
    main_repo.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=main_repo, check=True)
    subprocess.run(["git", "config", "user.email", "t@e.com"], cwd=main_repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=main_repo, check=True)
    (main_repo / "rust-toolchain.toml").write_text('[toolchain]\nchannel = "stable"\n')
    subprocess.run(["git", "add", "rust-toolchain.toml"], cwd=main_repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=main_repo, check=True)
    wt = base / name
    subprocess.run(["git", "worktree", "add", "-q", "-b", f"feat-{name}", str(wt)], cwd=main_repo, check=True)
    return main_repo, wt


class OrcaYamlTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.scripts = load_orca_scripts()

    def run_hook(self, shell, key, env, cwd):
        return subprocess.run(
            [shell, "-c", self.scripts[key]],
            cwd=cwd,
            env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "TERM": "dumb", **env},
            text=True,
            capture_output=True,
            check=False,
        )

    def fake_tools(self, base: pathlib.Path):
        bin_dir = base / "bin"
        bin_dir.mkdir(exist_ok=True)
        docker_log = base / "docker.log"
        (bin_dir / "docker").write_text(f'#!/bin/sh\nprintf "%s\\n" "$*" >> "{docker_log}"\n')
        (bin_dir / "mise").write_text("#!/bin/sh\nexit 0\n")
        for tool in ("docker", "mise"):
            (bin_dir / tool).chmod((bin_dir / tool).stat().st_mode | stat.S_IXUSR)
        return bin_dir, docker_log

    def test_shell_syntax_checks(self):
        self.assertEqual(subprocess.run(["bash", "-n"], input=self.scripts["setup"], text=True, capture_output=True).returncode, 0)
        for sh in ("sh", "bash"):
            res = subprocess.run([sh, "-n"], input=self.scripts["archive"], text=True, capture_output=True)
            self.assertEqual(res.returncode, 0, res.stderr)

    def test_setup_archive_and_git_worktree_remove_with_admin_target(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            home = base / "home"
            home.mkdir()
            main_repo, wt = make_repo_and_worktree(base)
            bin_dir, docker_log = self.fake_tools(base)
            (wt / "docker-compose.yml").write_text("services: {}\n")
            legacy_target = home / ".cache" / "cargo-target" / "wt" / "Feature.1_Test"
            (legacy_target / "keep").mkdir(parents=True)
            env = {
                "HOME": str(home),
                "ORCA_ROOT_PATH": str(main_repo),
                "ORCA_WORKTREE_PATH": str(wt),
                "ORCA_WORKSPACE_NAME": "Feature.1_Test",
                "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}",
            }

            self.assertEqual(self.run_hook("bash", "setup", env, base).returncode, 0)
            git_dir = pathlib.Path(git(wt, "rev-parse", "--absolute-git-dir")).resolve()
            target = git_dir / "cargo-target"
            cfg = wt / ".cargo" / "config.toml"
            self.assertEqual(cfg.read_text(), f'# orca-managed: worktree={wt.resolve()} git-dir={git_dir}\n[build]\ntarget-dir = "{target}"\n')
            (target / "debug").mkdir(parents=True)

            arch = self.run_hook("sh", "archive", env, base)
            self.assertEqual(arch.returncode, 0, arch.stderr)
            self.assertFalse(cfg.exists())
            self.assertFalse((wt / ".cargo").exists())
            self.assertFalse(target.exists())
            self.assertTrue((legacy_target / "keep").exists())
            self.assertEqual(
                docker_log.read_text().strip(),
                f"compose -f {wt.resolve()}/docker-compose.yml -p feature-1_test down --remove-orphans",
            )

            # Plain `git worktree remove` also reclaims files nested in the worktree admin dir.
            wt2 = base / "wt2"
            subprocess.run(["git", "worktree", "add", "-q", "-b", "feat-wt2", str(wt2)], cwd=main_repo, check=True)
            env2 = {**env, "ORCA_WORKTREE_PATH": str(wt2), "ORCA_WORKSPACE_NAME": "wt2"}
            self.assertEqual(self.run_hook("bash", "setup", env2, base).returncode, 0)
            git_dir2 = pathlib.Path(git(wt2, "rev-parse", "--absolute-git-dir")).resolve()
            (git_dir2 / "cargo-target" / "debug").mkdir(parents=True)
            subprocess.run(["git", "-C", str(main_repo), "worktree", "remove", "--force", str(wt2)], check=True)
            self.assertFalse(git_dir2.exists())

    def test_refuses_primary_checkout_mismatch_symlinks_and_preserves_custom_legacy_configs(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            home = base / "home"
            home.mkdir()
            main_repo, wt = make_repo_and_worktree(base)
            other_repo_dir = base / "other-main"
            other_repo_dir.mkdir()
            subprocess.run(["git", "init", "-q", "-b", "main"], cwd=other_repo_dir, check=True)
            bin_dir, docker_log = self.fake_tools(base)
            (main_repo / "docker-compose.yml").write_text("services: {}\n")
            (wt / "docker-compose.yml").write_text("services: {}\n")

            # Primary checkout and mismatched ORCA_ROOT_PATH refuse before docker/cleanup.
            for bad_env in (
                {"ORCA_WORKTREE_PATH": str(main_repo), "ORCA_ROOT_PATH": str(main_repo)},
                {"ORCA_WORKTREE_PATH": str(wt), "ORCA_ROOT_PATH": str(other_repo_dir)},
                {"ORCA_WORKTREE_PATH": str(base / "missing")},
            ):
                res = self.run_hook(
                    "sh",
                    "archive",
                    {"HOME": str(home), "ORCA_WORKSPACE_NAME": "ws", "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}", **bad_env},
                    base,
                )
                self.assertEqual(res.returncode, 0)
                self.assertFalse(docker_log.exists(), res.stdout)

            # Reject '.', '..', and '/' workspace names in setup and skip Compose in archive.
            for bad_name in ("", ".", "..", "a/b"):
                self.assertNotEqual(
                    self.run_hook("bash", "setup", {"HOME": str(home), "ORCA_ROOT_PATH": str(main_repo), "ORCA_WORKTREE_PATH": str(wt), "ORCA_WORKSPACE_NAME": bad_name}, base).returncode,
                    0,
                )
                self.assertEqual(
                    self.run_hook("sh", "archive", {"HOME": str(home), "ORCA_ROOT_PATH": str(main_repo), "ORCA_WORKTREE_PATH": str(wt), "ORCA_WORKSPACE_NAME": bad_name, "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}"}, base).returncode,
                    0,
                )
                self.assertFalse(docker_log.exists())

            # Preserve legacy/tracked/symlinked configs and symlinked target ancestry.
            git_dir = pathlib.Path(git(wt, "rev-parse", "--absolute-git-dir")).resolve()
            shared = home / ".cache" / "cargo-target" / "shared"
            shared.mkdir(parents=True)
            (shared / "keep").write_text("ok")
            (wt / ".cargo").mkdir()
            cfg = wt / ".cargo" / "config.toml"
            cfg.write_text(f'[build]\ntarget-dir = "{home}/.cache/cargo-target/wt/legacy"\n')
            env = {"HOME": str(home), "ORCA_ROOT_PATH": str(main_repo), "ORCA_WORKTREE_PATH": str(wt), "ORCA_WORKSPACE_NAME": "legacy", "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}"}
            self.assertIn("preserved existing Cargo config", self.run_hook("sh", "archive", env, base).stdout)
            self.assertTrue(cfg.exists())

            # Symlinked target inside git_dir must be rejected and preserve config + shared target.
            (git_dir / "cargo-target").symlink_to(shared)
            cfg.write_text(f'# orca-managed: worktree={wt.resolve()} git-dir={git_dir}\n[build]\ntarget-dir = "{git_dir}/cargo-target"\n')
            self.assertIn("preserved existing Cargo config", self.run_hook("sh", "archive", env, base).stdout)
            self.assertTrue(cfg.exists())
            self.assertTrue((git_dir / "cargo-target").is_symlink())
            self.assertTrue((shared / "keep").exists())

            # Tracked .cargo/config.toml must be preserved even if contents match managed format.
            (git_dir / "cargo-target").unlink()
            (git_dir / "cargo-target" / "debug").mkdir(parents=True)
            subprocess.run(["git", "-C", str(wt), "add", ".cargo/config.toml"], check=True)
            subprocess.run(["git", "-C", str(wt), "commit", "-q", "-m", "track cfg"], check=True)
            self.assertIn("preserved existing Cargo config", self.run_hook("sh", "archive", env, base).stdout)
            self.assertTrue(cfg.exists())
            self.assertTrue((git_dir / "cargo-target" / "debug").exists())

            # Symlinked .cargo parent must preserve config and target.
            subprocess.run(["git", "-C", str(wt), "rm", "-q", "-f", ".cargo/config.toml"], check=True)
            subprocess.run(["git", "-C", str(wt), "commit", "-q", "-m", "untrack cfg"], check=True)
            if (wt / ".cargo").exists():
                (wt / ".cargo").rmdir()
            real_cargo = base / "real-cargo"
            real_cargo.mkdir()
            (real_cargo / "config.toml").write_text(f'# orca-managed: worktree={wt.resolve()} git-dir={git_dir}\n[build]\ntarget-dir = "{git_dir}/cargo-target"\n')
            (wt / ".cargo").symlink_to(real_cargo)
            self.assertIn("preserved existing Cargo config", self.run_hook("sh", "archive", env, base).stdout)
            self.assertTrue((real_cargo / "config.toml").exists())


if __name__ == "__main__":
    unittest.main()
