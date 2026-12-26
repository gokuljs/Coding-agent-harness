import shutil
import subprocess
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory


class FastLauncherTest(unittest.TestCase):
    def setUp(self):
        home = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.project = home / "cipher checkout"
        self.workspace = home / "my workspace"
        self.workspace.mkdir()
        (self.project / "tui/src").mkdir(parents=True)
        (self.project / "tui/src/main.tsx").touch()
        shutil.copy(Path(__file__).resolve().parents[1] / "start.sh", self.project)
        for path in ("pyproject.toml", "uv.lock", "tui/package.json", "tui/bun.lock"):
            (self.project / path).write_text("{}\n")
        self.calls = home / "calls"
        self.env = {
            "HOME": str(home), "PATH": f"{home}:/usr/bin:/bin",
            "PROJECT": str(self.project), "CALLS": str(self.calls),
        }
        for tool, script in {
            "uv": """
                [ "$1" = sync ] || exit 1
                echo sync >> "$CALLS"
                mkdir -p "$PROJECT/.venv/bin"
                touch "$PROJECT/.venv/bin/python"
                chmod +x "$PROJECT/.venv/bin/python"
            """,
            "bun": """
                case "$1" in
                    install)
                        echo install >> "$CALLS"
                        mkdir -p "$PROJECT/tui/node_modules/@opentui/core"
                        echo '{}' > "$PROJECT/tui/node_modules/@opentui/core/package.json" ;;
                    --no-env-file)
                        if [ "$2" = -e ]; then
                            echo probe >> "$CALLS"
                        else
                            printf '%s\\n' "$@"
                        fi ;;
                    *) exit 1 ;;
                esac
            """,
            "npm": "exit 1",
        }.items():
            stub = home / tool
            stub.write_text("#!/bin/sh\nset -eu\n" + script)
            stub.chmod(0o700)

    def launch(self):
        self.calls.write_text("")
        args = ["--workspace", str(self.workspace), "--execution", "local"]
        result = subprocess.run([self.project / "start.sh", *args], cwd=self.workspace, env=self.env,
                                capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        expected = ["--no-env-file", str(self.project / "tui/src/main.tsx"), *args]
        self.assertEqual(result.stdout.splitlines()[-len(expected):], expected)
        return self.calls.read_text().splitlines()

    def test_unchanged_launch_skips_installs_and_bun_probe(self):
        self.assertCountEqual(self.launch(), ["probe", "sync", "install"])
        self.assertEqual(self.launch(), [])

    def test_changed_lockfiles_refresh_dependencies(self):
        self.launch()
        for path, action in (("uv.lock", "sync"), ("tui/bun.lock", "install")):
            with self.subTest(path=path):
                (self.project / path).write_text("updated lockfile\n")
                self.assertIn(action, self.launch())
                self.assertEqual(self.launch(), [])

    def test_missing_installed_files_trigger_repair(self):
        self.launch()
        for path, action in (
            (".venv/bin/python", "sync"),
            ("tui/node_modules/@opentui/core/package.json", "install"),
        ):
            with self.subTest(path=path):
                (self.project / path).unlink()
                self.assertIn(action, self.launch())
                self.assertTrue((self.project / path).is_file())
                self.assertEqual(self.launch(), [])
