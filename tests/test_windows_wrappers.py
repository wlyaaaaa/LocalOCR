from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parent.parent
WINDOWS_AVAILABLE = os.name == "nt" or all(shutil.which(tool) for tool in ("pwsh.exe", "cmd.exe", "wslpath"))


def _decode_process_output(raw: bytes) -> str:
    if not raw:
        return ""
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw.decode("utf-16", errors="strict").lstrip("\ufeff")
    if raw.startswith(b"\xef\xbb\xbf"):
        return raw.decode("utf-8-sig", errors="strict")
    for encoding in ("utf-8", "gb18030", "utf-16-le", "utf-16-be"):
        try:
            decoded = raw.decode(encoding, errors="strict")
        except UnicodeDecodeError:
            continue
        if "\x00" not in decoded or encoding.startswith("utf-16"):
            return decoded
    # Preserve undecodable bytes in diagnostics instead of dropping them.
    return raw.decode("utf-8", errors="surrogateescape")


class WindowsWrapperTest(unittest.TestCase):
    def _windows_temp_dir(self) -> str | None:
        if os.name == "nt":
            return None
        try:
            windows_temp = _decode_process_output(subprocess.run(
                ["cmd.exe", "/d", "/c", "echo %TEMP%"], check=True, capture_output=True, timeout=10,
            ).stdout).strip()
            translated = subprocess.run(
                ["wslpath", "-u", windows_temp], check=True, capture_output=True,
                text=True, timeout=10,
            ).stdout.strip()
            if not translated or not Path(translated).is_dir():
                raise OSError("Windows TEMP is not accessible from WSL")
            return translated
        except (OSError, subprocess.SubprocessError) as exc:
            self.skipTest(f"Cannot obtain Windows temporary directory: {exc}")

    def _windows_script_path(self, path: Path) -> str:
        if os.name == "nt":
            return str(path)
        return subprocess.run(
            ["wslpath", "-w", str(path)],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    @unittest.skipUnless(WINDOWS_AVAILABLE, "Requires Windows or WSL Windows interop")
    def test_wsl_path_preserves_failure_diagnostics_and_separates_stderr(self) -> None:
        with tempfile.TemporaryDirectory(dir=self._windows_temp_dir()) as temp_dir:
            helper = Path(temp_dir) / "scripts/windows_paths.ps1"
            helper.parent.mkdir()
            helper.write_bytes((ROOT / "scripts/windows_paths.ps1").read_bytes())
            script = self._windows_script_path(helper).replace("'", "''")
            for exit_code, stdout, stderr, recover in (
                (7, "WSL stdout failure", "", False), (9, "", "WSL stderr failure", False),
                (0, "", "", False), (0, "/custom-mount/e/synthetic path.png", "WSL warning", False),
                (7, "transient stdout", "transient stderr", True),
                (7, "transient stdout", "transient stderr", "log_failure"),
            ):
                with self.subTest(exit_code=exit_code, recover=recover, stdout=stdout, stderr=stderr):
                    command = f"""
$ErrorActionPreference = 'Stop'
. '{script}'
$script:attempt = 0; $script:logWriteFailed = $false
{"function Add-Content { $script:logWriteFailed=$true; throw 'synthetic log write failure' }" if recover == "log_failure" else ""}
function Invoke-LocalOcrWslPathCommand {{
    param([string[]]$Arguments, [int]$TimeoutSec)
    $script:attempt++
    if ({'$true' if recover else '$false'} -and $script:attempt -gt 1) {{ return @{{exit_code=0;timed_out=$false;stdout='/recovered path';stderr=''}} }}
    return @{{exit_code={exit_code};timed_out=$false;stdout='{stdout}';stderr='{stderr}'}}
}}
$path=$null; $errorMessage=$null
try {{ $path = ConvertTo-LocalOcrWslPath -Path 'C:/synthetic/sample.png' }} catch {{ $errorMessage=$_.Exception.Message }}
$log=Join-Path (Split-Path (Split-Path '{script}')) '_server/wslpath-retries.log'
@{{path=$path;error=$errorMessage;attempts=$script:attempt;log_write_failed=$script:logWriteFailed;log=$(if(Test-Path $log){{Get-Content $log -Raw}}else{{''}})}} | ConvertTo-Json -Compress
"""
                    completed = subprocess.run(
                        ["pwsh" if os.name == "nt" else "pwsh.exe", "-NoProfile", "-Command", command],
                        capture_output=True, text=False, timeout=10,
                    )
                    self.assertEqual(completed.returncode, 0, _decode_process_output(completed.stderr))
                    payload = json.loads(_decode_process_output(completed.stdout))
                    self.assertEqual(payload["attempts"], 2 if recover else 3 if exit_code or not stdout else 1)
                    if (exit_code or not stdout) and not recover:
                        self.assertIsNone(payload["path"])
                        for attempt in range(1, 4):
                            self.assertIn(f"attempt {attempt}:", payload["error"])
                        self.assertIn(f"exit={exit_code}", payload["error"])
                        self.assertIn(stdout or stderr or "stdout=[]", payload["error"])
                    else:
                        self.assertEqual(payload["path"], "/recovered path" if recover else stdout)
                        self.assertIsNone(payload["error"])
                        if recover is True:
                            self.assertIn(stdout, payload["log"])
                            self.assertIn(stderr, payload["log"])
                        elif recover == "log_failure":
                            self.assertTrue(payload["log_write_failed"])

    @unittest.skipUnless(WINDOWS_AVAILABLE, "Requires Windows or WSL Windows interop")
    def test_start_converts_chinese_windows_path_before_cli(self) -> None:
        executable = "pwsh" if os.name == "nt" else "pwsh.exe"
        self._assert_start_converts_chinese_windows_path_before_cli(executable)

    @unittest.skipUnless(WINDOWS_AVAILABLE, "Requires Windows or WSL Windows interop")
    def test_start_resolves_relative_input_against_powershell_location(self) -> None:
        executable = "pwsh" if os.name == "nt" else "pwsh.exe"
        self._assert_start_converts_chinese_windows_path_before_cli(executable, relative=True)

    @unittest.skipUnless(WINDOWS_AVAILABLE, "Requires Windows or WSL Windows interop")
    def test_start_converts_new_path_options_without_rewriting_other_values(self) -> None:
        executable = "pwsh" if os.name == "nt" else "pwsh.exe"
        for option_form in ("separate", "equals", "wsl", "missing_out", "missing_tmp"):
            with self.subTest(option_form=option_form):
                self._assert_start_converts_chinese_windows_path_before_cli(
                    executable, relative=True, option_form=option_form
                )

    @unittest.skipUnless(WINDOWS_AVAILABLE, "Requires Windows or WSL Windows interop")
    def test_drag_drop_host_converts_chinese_windows_path_before_cli(self) -> None:
        batch = (ROOT / "start.bat").read_text(encoding="utf-8")
        launch = next(
            line for line in batch.splitlines()
            if "-File" in line and "start.ps1" in line
        )
        executable = launch.split()[0].strip('"')
        if os.name != "nt" and not executable.lower().endswith(".exe"):
            executable += ".exe"
        self._assert_start_converts_chinese_windows_path_before_cli(executable)

    @unittest.skipUnless(WINDOWS_AVAILABLE, "Requires Windows or WSL Windows interop")
    def test_drag_drop_batch_launches_selected_input(self) -> None:
        with tempfile.TemporaryDirectory(dir=self._windows_temp_dir()) as temp_dir:
            folder = Path(temp_dir)
            batch = folder / "start.bat"
            batch.write_bytes((ROOT / "start.bat").read_bytes())
            input_path = folder / "中文目录" / "示例 图片.png"
            input_path.parent.mkdir()
            input_path.write_bytes(b"\x89PNG\r\n\x1a\n")
            capture = folder / "selected-input.json"
            input_windows = self._windows_script_path(input_path)
            capture_windows = self._windows_script_path(capture).replace("'", "''")
            # The real batch must select its adjacent script and preserve the input.
            # This harmless script stops the chain before WSL or model execution.
            (folder / "start.ps1").write_text(
                "param([Parameter(ValueFromRemainingArguments = $true)][string[]]$Inputs)\n"
                f"[IO.File]::WriteAllText('{capture_windows}', "
                "(ConvertTo-Json -InputObject @($Inputs) -Compress), "
                "[Text.UTF8Encoding]::new($false))\n",
                encoding="utf-8-sig",
            )
            completed = subprocess.run(
                ["cmd.exe", "/d", "/c", self._windows_script_path(batch), input_windows],
                check=False,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=False,
                timeout=10,
            )
            self.assertEqual(completed.returncode, 0, _decode_process_output(completed.stderr))
            self.assertTrue(capture.is_file(), _decode_process_output(completed.stdout))
            self.assertEqual(json.loads(capture.read_text(encoding="utf-8")), [input_windows])

    def _assert_start_converts_chinese_windows_path_before_cli(
        self, executable: str, *, relative: bool = False, option_form: str | None = None
    ) -> None:
        with tempfile.TemporaryDirectory(dir=self._windows_temp_dir()) as temp_dir:
            # Run the exact release wrapper bytes from a real Windows temporary path,
            # even when its immutable source snapshot lives on the WSL filesystem.
            script_directory = Path(temp_dir) / "入口" if option_form else Path(temp_dir)
            script_directory.mkdir(exist_ok=True)
            script_copy = script_directory / "start.ps1"
            script_copy.write_bytes((ROOT / "start.ps1").read_bytes())
            (script_copy.parent / "scripts").mkdir()
            shutil.copy2(ROOT / "scripts/windows_paths.ps1", script_copy.parent / "scripts/windows_paths.ps1")
            with (script_copy.parent / "scripts/windows_paths.ps1").open("a", encoding="utf-8") as helper:
                helper.write("\nfunction Invoke-LocalOcrWslPathCommand { param([string[]]$Arguments)\n"
                             "$out = & wsl.exe @Arguments; @{exit_code=$LASTEXITCODE; timed_out=$false; stdout=($out -join \"`n\"); stderr=''}\n}\n")
            script_path = self._windows_script_path(script_copy)
            input_path = Path(temp_dir) / "中文目录" / "示例 $100 $(echo PWNED) `echo text` ' 图片.png"
            input_path.parent.mkdir()
            input_path.write_bytes(b"\x89PNG\r\n\x1a\n")
            capture_path = Path(temp_dir) / "wsl-arguments.json"
            input_windows = self._windows_script_path(input_path)
            capture_windows = self._windows_script_path(capture_path)
            normalized_input = input_windows.replace("\\", "/")
            self.assertRegex(normalized_input, r"^[A-Za-z]:/")
            expected_wsl_path = f"/mnt/{normalized_input[0].lower()}{normalized_input[2:]}"
            expected_root = self._windows_script_path(script_copy.parent).replace("\\", "/")
            expected_root = f"/mnt/{expected_root[0].lower()}{expected_root[2:]}"
            caller_root = self._windows_script_path(Path(temp_dir)).replace("\\", "/")
            caller_root = f"/mnt/{caller_root[0].lower()}{caller_root[2:]}"
            options: list[str] = []
            expected_options: list[str] = []
            if option_form:
                for value in ("ocr", "profile-id", "cpu", "30", "--out-dir"):
                    (Path(temp_dir) / value).mkdir()
                for key, value in (("--out-dir", "新的目录/识别 结果"), ("--tmp-dir", "新的目录/临时 空间")):
                    selected = "/tmp/" + value if option_form == "wsl" else value.replace("/", "\\")
                    expected = selected if option_form == "wsl" else caller_root + "/" + value
                    options += [f"{key}={selected}"] if option_form == "equals" else [key, selected]
                    expected_options += [f"{key}={expected}"] if option_form == "equals" else [key, expected]
                for key, value in (("--engine", "ocr"), ("--model", "profile-id"), ("--device", "cpu"), ("--timeout-sec", "30")):
                    pair = [f"{key}={value}"] if option_form == "equals" else [key, value]
                    options += pair
                    expected_options += pair
                options += ["--recursive", "--no-gpu-probe", "--", "--out-dir"]
                expected_options += ["--recursive", "--no-gpu-probe", "--", caller_root + "/--out-dir"]
                if option_form == "missing_out":
                    options = ["--out-dir", "--recursive"]
                elif option_form == "missing_tmp":
                    options = ["--tmp-dir", "--"]
                if option_form.startswith("missing_"):
                    expected_options = options.copy()

            quoted_script = script_path.replace("'", "''")
            selected_input = str(input_path.relative_to(Path(temp_dir))) if relative else input_windows
            quoted_arguments = " ".join("'" + value.replace("'", "''") + "'" for value in [selected_input, *options])
            quoted_capture = capture_windows.replace("'", "''")
            working_dir = self._windows_script_path(Path(temp_dir)).replace("'", "''")
            command = f"""
function wsl.exe {{
    if ($args[3] -eq 'wslpath') {{
        $full = $args[-1].Replace('\\', '/')
        '/mnt/' + $full.Substring(0, 1).ToLowerInvariant() + $full.Substring(2)
        $global:LASTEXITCODE = 0
        return
    }}
    [IO.File]::WriteAllText(
        '{quoted_capture}',
        (ConvertTo-Json -InputObject @($args) -Compress),
        [Text.UTF8Encoding]::new($false)
    )
    $global:LASTEXITCODE = 0
}}
Set-Location -LiteralPath '{working_dir}'
& '{quoted_script}' {quoted_arguments}
"""
            completed = subprocess.run(
                [executable, "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", command],
                check=False,
                capture_output=True,
                text=False,
                timeout=20,
            )

            stderr = _decode_process_output(completed.stderr)
            self.assertEqual(completed.returncode, 0, stderr)
            self.assertTrue(capture_path.is_file(), _decode_process_output(completed.stdout))
            wsl_arguments = json.loads(capture_path.read_text(encoding="utf-8"))
            self.assertEqual(wsl_arguments, ["-d", "Ubuntu", "-e", "bash", expected_root + "/scripts/run_in_wsl.sh", "-m", "localocr.cli", expected_wsl_path, *expected_options])
            if option_form:
                expected_output = "/tmp/新的目录/识别 结果" if option_form == "wsl" else self._windows_script_path(Path(temp_dir) / "新的目录" / "识别 结果")
                if option_form.startswith("missing_"):
                    expected_output = self._windows_script_path(script_copy.parent) + "\\outputs"
                self.assertIn(expected_output, _decode_process_output(completed.stdout))
                self.assertFalse((Path(temp_dir) / "新的目录").exists())
            self.assertNotIn("-c", wsl_arguments)
            self.assertNotIn("-lc", wsl_arguments)

    def test_start_server_uses_named_mutex(self) -> None:
        script = (ROOT / "start_server.ps1").read_text(encoding="utf-8")

        self.assertIn("System.Threading.Mutex", script)
        self.assertIn("WaitOne", script)
        self.assertIn("ReleaseMutex", script)
        self.assertIn("finally", script)

    def test_start_server_has_configurable_startup_timeout(self) -> None:
        script = (ROOT / "start_server.ps1").read_text(encoding="utf-8")

        self.assertIn("[int]$StartupTimeoutSec = 600", script)
        self.assertIn("WaitOne([TimeSpan]::FromSeconds($StartupTimeoutSec))", script)
        self.assertIn("AddSeconds($StartupTimeoutSec)", script)

    def test_start_server_rechecks_health_while_holding_startup_mutex(self) -> None:
        script = (ROOT / "start_server.ps1").read_text(encoding="utf-8")

        self.assertIn("Get-LocalOcrHealth", script)
        self.assertIn("System.Threading.Mutex", script)
        self.assertIn("WaitOne", script)
        self.assertIn("StartupTimeoutSec", script)
        self.assertNotIn("Get-LocalOcrProcess", script)

    def test_start_server_fails_fast_on_non_localocr_health(self) -> None:
        script = (ROOT / "start_server.ps1").read_text(encoding="utf-8")

        self.assertIn("Assert-LocalOcrHealthPayload", script)
        self.assertIn("service", script)
        self.assertIn("localocr", script)
        self.assertIn("legacy_unknown", script)
        self.assertIn("readiness_unknown", script)
        self.assertIn("non-LocalOCR service", script)

    def test_start_server_fails_fast_when_windows_cannot_bind_port(self) -> None:
        script = (ROOT / "start_server.ps1").read_text(encoding="utf-8")

        self.assertIn("Assert-LocalOcrPortBindable", script)
        self.assertIn("TcpListener", script)
        self.assertIn("excluded port ranges", script)

    def test_start_server_uses_detached_ported_launcher(self) -> None:
        script = (ROOT / "start_server.ps1").read_text(encoding="utf-8")

        self.assertIn("Start-LocalOcrServerProcess", script)
        self.assertIn("run_in_wsl.sh", script)
        self.assertIn("--host", script)
        self.assertIn("--port", script)
        self.assertIn("$ScriptDir,$LogPath", script)
        self.assertNotIn("'-lc'", script)
        self.assertNotIn("Start-Process", script)

    def test_stop_server_uses_verified_pid_start_identity_and_target_port(self) -> None:
        script = (ROOT / "stop_server.ps1").read_text(encoding="utf-8")

        self.assertIn("server_pid", script)
        self.assertIn("server_start_time", script)
        self.assertIn("Get-ServerByPid", script)
        self.assertIn("Assert-TargetOwnsPort", script)
        self.assertIn("Test-WindowsPortOccupied", script)
        self.assertIn("scripts/run_in_wsl.sh", script)
        self.assertNotIn("/root/localocr-venv/bin/python", script)
        self.assertIn("psutil", script)
        self.assertIn("GraceSec", script)
        self.assertIn('"TERM"', script)
        self.assertIn('"KILL"', script)
        self.assertNotIn("pgrep", script)
        self.assertNotIn("pkill", script)
        self.assertIn("wsl-server.pid", script)
        self.assertIn("Remove-Item", script)
        self.assertIn("$WslTimeoutSec", script)
        self.assertIn("WaitForExit", script)
        self.assertIn('throw "[LocalOCR] Stop failed:', script)

    def test_ocr_once_can_release_api_after_request(self) -> None:
        script = (ROOT / "ocr_once.ps1").read_text(encoding="utf-8")

        self.assertIn("[switch]$StopAfter", script)
        self.assertIn("stop_server.ps1", script)
        self.assertIn("finally", script)
        self.assertIn("cleanup_failed", script)
        self.assertIn("resource_release_failed", script)
        self.assertIn("ocr_result", script)

    def test_ocr_once_passes_startup_timeout_to_server(self) -> None:
        script = (ROOT / "ocr_once.ps1").read_text(encoding="utf-8")

        self.assertIn("[int]$StartupTimeoutSec = 600", script)
        self.assertIn("[int]$ExecutionTimeoutSec = 300", script)
        self.assertIn("timeout_sec = $ExecutionTimeoutSec", script)
        self.assertIn("-StartupTimeoutSec $StartupTimeoutSec", script)

    def test_release_resources_wrapper_calls_stop_server(self) -> None:
        script = (ROOT / "release_resources.ps1").read_text(encoding="utf-8")

        self.assertIn("stop_server.ps1", script)
        self.assertIn("Resource release failed", script)
        self.assertIn("try", script)
        self.assertIn("LocalOCR resources released", script)

    def test_ocr_smart_wrapper_exists(self) -> None:
        self.assertTrue((ROOT / "ocr_smart.ps1").exists())

    @unittest.skipUnless(WINDOWS_AVAILABLE, "Requires Windows or WSL Windows interop")
    def test_ocr_smart_triage_does_not_require_path(self) -> None:
        script_path = self._windows_script_path(ROOT / "ocr_smart.ps1")
        executable = "pwsh" if os.name == "nt" else "pwsh.exe"
        completed = subprocess.run(
            [
                executable,
                "-NoProfile",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                script_path,
                "-TriageOnly",
                "-Port",
                "1",
            ],
            check=False,
            capture_output=True,
            text=False,
            timeout=20,
        )

        stdout = _decode_process_output(completed.stdout)
        stderr = _decode_process_output(completed.stderr)
        self.assertEqual(completed.returncode, 0, stderr)
        payload = json.loads(stdout)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["status"], "triage_only")
        self.assertEqual(payload["route_reason"], "not_applicable_without_path")

    @unittest.skipUnless(WINDOWS_AVAILABLE, "Requires Windows or WSL Windows interop")
    def test_ocr_smart_normal_mode_reports_missing_path_as_json(self) -> None:
        script_path = self._windows_script_path(ROOT / "ocr_smart.ps1")
        executable = "pwsh" if os.name == "nt" else "pwsh.exe"
        completed = subprocess.run(
            [
                executable,
                "-NoProfile",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                script_path,
            ],
            check=False,
            capture_output=True,
            text=False,
            timeout=20,
        )

        stdout = _decode_process_output(completed.stdout)
        stderr = _decode_process_output(completed.stderr)
        self.assertEqual(completed.returncode, 2, stderr)
        payload = json.loads(stdout)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["status"], "missing_path")

    def test_ocr_smart_finalizes_child_exit_state(self) -> None:
        script = (ROOT / "ocr_smart.ps1").read_text(encoding="utf-8")

        self.assertIn("ReadToEndAsync", script)
        self.assertIn("$process.Refresh()", script)
        self.assertIn("$ProgressPreference = 'SilentlyContinue'", script)

    @unittest.skipUnless(WINDOWS_AVAILABLE, "Requires Windows or WSL Windows interop")
    def test_process_deadline_includes_inherited_output_pipes(self) -> None:
        executable = "pwsh" if os.name == "nt" else "pwsh.exe"
        fixture_dir = tempfile.TemporaryDirectory(dir=self._windows_temp_dir())
        self.addCleanup(fixture_dir.cleanup)
        folder = Path(fixture_dir.name)
        fixture = folder / "PipeHolder.ps1"
        fixture.write_text(r"""
param([string]$State, [string]$Mode)
$ErrorActionPreference = 'Stop'
$guard = [Diagnostics.Stopwatch]::StartNew()
if ($Mode -eq 'child') {
    [Console]::Out.WriteLine('child-out'); [Console]::Error.WriteLine('child-err')
    [IO.File]::WriteAllText($State + '.ready', '')
    $last = $maxPause = 0
    while (-not [IO.File]::Exists($State + '.release')) {
        if ($guard.Elapsed.TotalSeconds -ge 35) { exit 1 }
        Start-Sleep -Milliseconds 50
        $now = $guard.ElapsedMilliseconds
        $maxPause = [Math]::Max($maxPause, $now - $last); $last = $now
    }
    [IO.File]::WriteAllText($State + '.done', [string]$maxPause)
    exit 0
}
$start = [Diagnostics.ProcessStartInfo]::new((Get-Process -Id $PID).Path)
$start.UseShellExecute = $false
$start.CreateNoWindow = $true
foreach ($arg in @('-NoProfile', '-NonInteractive', '-File', $PSCommandPath, $State, 'child')) {
    $start.ArgumentList.Add($arg)
}
$child = [Diagnostics.Process]::Start($start)
[IO.File]::WriteAllText($State + '.tmp', (@{parent=$PID; child=$child.Id} | ConvertTo-Json -Compress))
[IO.File]::Move($State + '.tmp', $State)
$child.Dispose()
while ($Mode -eq 'wait' -and $guard.Elapsed.TotalSeconds -lt 35 -and -not [IO.File]::Exists($State + '.release')) {
    Start-Sleep -Milliseconds 50
}
""", encoding="utf-8")
        for filename, function, wait_parent in (("ocr_smart.ps1", "Invoke-BoundedProcess", False),
                ("stop_server.ps1", "Invoke-WslCommand", False),
                ("scripts/windows_paths.ps1", "Invoke-LocalOcrWslPathCommand", False),
                ("scripts/windows_paths.ps1", "Invoke-LocalOcrWslPathCommand", True)):
            with self.subTest(function=function, wait_parent=wait_parent):
                state = folder / f"{function}-{wait_parent}.json"
                paths = [ROOT / filename, fixture, state]
                quoted = ["'" + self._windows_script_path(p).replace("'", "''") + "'" for p in paths]
                command = f"""
$ErrorActionPreference = 'Stop'
$sourcePath, $fixturePath, $statePath = {', '.join(quoted)}
$fixtureExe = (Get-Process -Id $PID).Path
$functionName = '{function}'
$waitParent = ${str(wait_parent).lower()}
$wrapperWatch = $null
function Wait-FixtureReady($process, $started) {{
    if ($started -ne $false -and $process.StartInfo.ArgumentList.Contains($fixturePath)) {{
        $ready = [Diagnostics.Stopwatch]::StartNew()
        while (-not ([IO.File]::Exists($statePath + '.ready') -and [IO.File]::Exists($statePath) -and
                ($waitParent -or $process.HasExited))) {{
            if ($ready.ElapsedMilliseconds -ge 15000) {{ throw 'Pipe fixture readiness timed out' }}
            Start-Sleep -Milliseconds 50
        }}
        [IO.File]::WriteAllText($statePath + '.phase', 'wrapper_deadline')
        $script:wrapperWatch = [Diagnostics.Stopwatch]::StartNew()
    }}
    if ($null -ne $started) {{ return $started }}
    return $process
}}
$ast = [Management.Automation.Language.Parser]::ParseFile($sourcePath, [ref]$null, [ref]$null)
$definition = $ast.Find({{param($node)
    $node -is [Management.Automation.Language.FunctionDefinitionAst] -and $node.Name -eq $functionName
}}, $true).Extent.Text
# Substitute the executable and finish the fixture handshake before the wrapper starts its clock.
$definition = $definition.Replace('$psi.FileName = "wsl.exe"', '$psi.FileName = $fixtureExe')
$definition = $definition.Replace("::new('wsl.exe')", '::new($fixtureExe)')
$definition = $definition.Replace('$process.Start()', '(Wait-FixtureReady $process ($process.Start()))')
$definition = $definition.Replace('[System.Diagnostics.Process]::Start($psi)', '(Wait-FixtureReady ([Diagnostics.Process]::Start($psi)))')
Invoke-Expression $definition
$startupBudget = 15
$utf8 = $null
if ($functionName -eq 'Invoke-LocalOcrWslPathCommand') {{
    $savedEncoding = [Console]::OutputEncoding; $savedWslUtf8 = $env:WSL_UTF8
    try {{
        [Console]::OutputEncoding = [Text.Encoding]::GetEncoding('gb2312'); $env:WSL_UTF8 = '0'
        $utf8Script = '[Console]::OutputEncoding=[Text.UTF8Encoding]::new($false); [Console]::Out.Write("中文输出|"+$env:WSL_UTF8); [Console]::Error.Write("中文错误")'
        $utf8 = Invoke-LocalOcrWslPathCommand -Arguments @('-NoProfile', '-Command', $utf8Script) -TimeoutSec $startupBudget
    }} finally {{ [Console]::OutputEncoding = $savedEncoding; $env:WSL_UTF8 = $savedWslUtf8 }}
}}
$ordinary = foreach ($exitCode in @(0, 7)) {{
    $argsForExit = @('-NoProfile', '-Command', "[Console]::Out.Write('out'); [Console]::Error.Write('err'); exit $exitCode")
    if ($functionName -eq 'Invoke-BoundedProcess') {{
        $r = Invoke-BoundedProcess -FilePath $fixtureExe -ArgumentList $argsForExit -TimeoutSec $startupBudget
        @{{timed_out=$r.timed_out; start_failed=$r.start_failed; exit_code=$r.exit_code; stdout=$r.stdout; stderr=$r.stderr}}
    }} elseif ($functionName -eq 'Invoke-LocalOcrWslPathCommand') {{
        Invoke-LocalOcrWslPathCommand -Arguments $argsForExit -TimeoutSec $startupBudget
    }} else {{
        try {{ @{{stdout=(Invoke-WslCommand -Arguments $argsForExit -TimeoutSec $startupBudget)}} }}
        catch {{ @{{error=$_.Exception.Message}} }}
    }}
}}
$arguments = @('-NoProfile', '-NonInteractive', '-File', $fixturePath, $statePath, '{"wait" if wait_parent else "parent"}')
$deadline = 3
$timedOut = $false
try {{
    if ($functionName -eq 'Invoke-BoundedProcess') {{
        $result = Invoke-BoundedProcess -FilePath $fixtureExe -ArgumentList $arguments -TimeoutSec $deadline
        $timedOut = $result.timed_out
    }} elseif ($functionName -eq 'Invoke-LocalOcrWslPathCommand') {{
        $result = Invoke-LocalOcrWslPathCommand -Arguments $arguments -TimeoutSec $deadline
        $timedOut = $result.timed_out
    }} else {{ $result = Invoke-WslCommand -Arguments $arguments -TimeoutSec $deadline }}
}} catch {{ $result = $_.Exception.Message; $timedOut = $result.StartsWith("wsl.exe timed out after ${{deadline}}s:") }}
$elapsed = if ($wrapperWatch) {{ $wrapperWatch.ElapsedMilliseconds }} else {{ 0 }}
[IO.File]::WriteAllText($statePath + '.phase', 'fixture_cleanup')
$ids = if (Test-Path -LiteralPath $statePath) {{ Get-Content -LiteralPath $statePath -Raw | ConvertFrom-Json }}
$parent = if ($ids) {{ Get-Process -Id $ids.parent -ErrorAction SilentlyContinue }}
$parentExited = $null -ne $ids -and ($null -eq $parent -or $parent.HasExited)
$childProcess = if ($ids) {{ Get-Process -Id $ids.child -ErrorAction SilentlyContinue }}
$childAliveAtReturn = $null -ne $childProcess -and -not $childProcess.HasExited
[IO.File]::WriteAllText($statePath + '.release', '')
if (-not $parentExited -and $parent) {{ [void]$parent.WaitForExit(8000) }}
$childExited = $childProcess -and $childProcess.WaitForExit(8000)
$pause = if ($childExited -and (Test-Path -LiteralPath ($statePath + '.done'))) {{ [int](Get-Content ($statePath + '.done')) }}
$latest = $deadline * 1000 + 1500 + $(if ($functionName -eq 'Invoke-LocalOcrWslPathCommand') {{ 1000 }} else {{ 0 }})
$stage = if (-not $wrapperWatch) {{ 'fixture_ready' }}
    elseif (-not $timedOut -or -not $parentExited -or -not $childAliveAtReturn -or $elapsed -lt $deadline * 1000 - 100) {{ 'wrapper_deadline' }}
    elseif ($elapsed -gt $latest) {{ if ($pause -ge 1000 -and $elapsed -le $latest + $pause) {{ 'scheduler_delay' }} else {{ 'wrapper_deadline' }} }}
    elseif ($null -eq $pause) {{ 'fixture_cleanup' }}
@{{stage=$stage; elapsed_ms=$elapsed; pause_ms=[int]$pause; result=$result; ordinary=@($ordinary); utf8=$utf8}} | ConvertTo-Json -Depth 4 -Compress
"""
                label = f"pipe_deadline {function} {'live_parent' if wait_parent else 'exited_parent'}"
                try:
                    completed = subprocess.run([executable, "-NoProfile", "-Command", command],
                                               capture_output=True, text=False, timeout=65)
                except subprocess.TimeoutExpired:
                    phase = Path(f"{state}.phase")
                    self.fail(f"{label} {(phase.read_text() if phase.exists() else '') or 'harness_timeout'}")
                finally:
                    state.with_suffix(state.suffix + ".release").touch()
                if completed.returncode:
                    self.fail(f"{label} harness_error\n{_decode_process_output(completed.stderr)}")
                try:
                    payload = json.loads(_decode_process_output(completed.stdout))
                except ValueError:
                    self.fail(f"{label} harness_error\n{completed.stdout!r}")
                if payload["stage"]:
                    self.fail(f"{label} {payload['stage']} elapsed_ms={payload['elapsed_ms']} pause_ms={payload['pause_ms']}\n{payload}")
                expected = ([dict(timed_out=False, start_failed=False, exit_code=code, stdout="out", stderr="err")
                             for code in (0, 7)] if function == "Invoke-BoundedProcess"
                            else [dict(timed_out=False, exit_code=code, stdout="out", stderr="err")
                                  for code in (0, 7)] if function == "Invoke-LocalOcrWslPathCommand"
                            else [dict(stdout="out"), dict(error="wsl.exe failed: err")])
                utf8 = dict(exit_code=0, timed_out=False, stdout="中文输出|1", stderr="中文错误")
                if payload["ordinary"] != expected or (function == "Invoke-LocalOcrWslPathCommand" and payload["utf8"] != utf8):
                    self.fail(f"{label} ordinary_output\n{payload}")

    def test_ocr_smart_uses_smart_router_v2_preview(self) -> None:
        script = (ROOT / "ocr_smart.ps1").read_text(encoding="utf-8")

        self.assertIn("Resolve-SmartRoutePreview", script)
        self.assertIn('".pdf"', script)
        self.assertIn('$RequestedEngine -ne "auto"', script)
        self.assertIn("pdf_plain_text_prefers_ocr", script)
        self.assertNotIn("pdf_complex_layout_prefers_vl", script)
        self.assertNotIn("$complexKeywords", script)
        self.assertNotIn("simple_pdf_prefers_ocr", script)

    def test_ocr_smart_passes_requested_engine_to_api_router(self) -> None:
        script = (ROOT / "ocr_smart.ps1").read_text(encoding="utf-8")

        self.assertIn("-Engine $(Quote-PowerShellString $Engine)", script)
        self.assertNotIn("-Engine $(Quote-PowerShellString $route.engine)", script)

    def test_ocr_smart_has_outer_timeout_and_compact_timeout_json(self) -> None:
        script = (ROOT / "ocr_smart.ps1").read_text(encoding="utf-8")

        self.assertIn("[int]$OuterTimeoutSec = 330", script)
        self.assertIn("[int]$ExecutionTimeoutSec = 300", script)
        self.assertIn("-ExecutionTimeoutSec $ExecutionTimeoutSec", script)
        self.assertIn("-TimeoutSec $OuterTimeoutSec", script)
        self.assertIn("client_timeout", script)
        self.assertIn("do_not_blindly_retry", script)

    def test_ocr_smart_uses_health_active_jobs_as_the_only_activity_source(self) -> None:
        script = (ROOT / "ocr_smart.ps1").read_text(encoding="utf-8")

        self.assertIn("active_jobs", script)
        self.assertIn("health_active_jobs_unavailable", script)
        self.assertIn("active_localocr_task", script)
        self.assertNotIn("pgrep", script)

    def test_ocr_smart_does_not_infer_activity_from_process_names(self) -> None:
        script = (ROOT / "ocr_smart.ps1").read_text(encoding="utf-8")

        self.assertNotIn("Get-LocalOcrActiveTasks", script)
        self.assertNotIn("Process.GetProcesses", script)

    def test_api_wrappers_accept_model_profile_override(self) -> None:
        once = (ROOT / "ocr_once.ps1").read_text(encoding="utf-8")
        smart = (ROOT / "ocr_smart.ps1").read_text(encoding="utf-8")

        self.assertIn("[string]$Model", once)
        self.assertIn("body.model", once)
        self.assertIn("[string]$Model", smart)
        self.assertIn("-Model", smart)
        self.assertIn("requested_model", smart)

    def test_api_wrappers_accept_structure_engine(self) -> None:
        once = (ROOT / "ocr_once.ps1").read_text(encoding="utf-8")
        smart = (ROOT / "ocr_smart.ps1").read_text(encoding="utf-8")

        self.assertIn('[ValidateSet("auto", "ocr", "vl", "structure")]', once)
        self.assertIn('[ValidateSet("auto", "ocr", "vl", "structure")]', smart)

    def test_api_wrappers_accept_device_policy(self) -> None:
        for filename in ("ocr_once.ps1", "ocr_smart.ps1"):
            script = (ROOT / filename).read_text(encoding="utf-8-sig")
            self.assertIn('[ValidateSet("auto", "gpu", "cpu")]', script)
            self.assertIn('[string]$Device = "auto"', script)
            self.assertIn("device = $Device", script)


if __name__ == "__main__":
    unittest.main()
